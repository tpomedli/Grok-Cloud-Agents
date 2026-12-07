#!/usr/bin/env python3
"""Helius on-chain price feed for FOMO Risk: PROTOTYPE, paper mode, open positions only, NOT wired into the guard.

For every mint in the same set Scanner's 60s loop prices (open positions, waiting_mints, opened_tonight within
`opened_tonight_window_h` [24] hours) either subscribe over the Helius standard WebSocket
(`accountSubscribe`, free tier) to the accounts that determine the price and write a USD price to a NEW table
`helius_prices(mint, price_usd, source, slot, ts, liq_usd, tracked_reason)`. db.prices and every other existing table are never touched.
tracked_reason is one of position|waiting|opened_tonight|sol_ref (additive column). The guard keys only on mint + freshness.

  pump.fun bonding curve   one account: virtual SOL / virtual token reserves   (owner 6EF8rrec...)
  PumpSwap AMM pool        two token vaults (pool_base / pool_quote)           (owner pAMMBay6...)
  Raydium AMM v4 pool      two token vaults (coin / pc)                        (owner 675kPX9M...)
Anything else is logged once as unsupported (DexScreener stays the only price for it).
wSOL is NEVER subscribed by websocket; its USD price is the 60s getMultipleAccounts poll already used as SOL/USD
and is also written to helius_prices with tracked_reason='sol_ref'. Mints trading more than HOT_VOL_USD_DAY
[$300k/day] are priced with batched getMultipleAccounts polls, not a websocket. Open positions have top priority;
if the subscription cap is close, waiting mints are dropped first, then opened_tonight. The mint set is re-read
from the db every 5s (cheap SQL); dropouts are unsubscribed immediately; volume (ws vs poll) is re-checked every 30s.

SOL/USD reference: the Raydium SOL/USDC pool vaults, read over HTTP getMultipleAccounts every HELIUS_SOLUSD_POLL_S [60]s
while at least one position is open (1 credit per call); if that fails the DexScreener SOL price is used. The `source`
column says which: "...|sol=raydium" or "...|sol=dexscreener".

Key: ONLY from env HELIUS_API_KEY (the supervisor script sources /home/box/.fomo-secrets/helius.env). It is never printed,
logged, stored in the db or put in a URL that is logged; every log line and error text goes through redact().
No key -> prints a clear message and exits 0.

Freshness: a real row is written whenever a vault/curve changes (max 1 per mint per 0.5s). While the socket is provably
alive (a pong or any message within 25s) and nothing changed, a "|keepalive" row repeating the last price and slot is written
every 5s, so a quiet pool does not look stale. A keepalive is NEVER written after the bonding curve says complete (migrated).

Usage (run with venv-risk/bin/python, which has websocket-client):
  python3 risk/helius_feed.py run                         # loop: reconnect w/ backoff, follow open positions
  python3 risk/helius_feed.py watch --pool P --mint M [--seconds 60]   # smoke test: print only, no db writes
  env FOMO_DESK_DB=/path/copy.db ...                      # point at a COPY for tests
"""
import argparse
import base64
import hashlib
import json
import logging
import os
import queue
import random
import re
import sqlite3
import struct
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DESK_DIR = os.path.dirname(HERE)
DB_PATH = os.environ.get("FOMO_DESK_DB") or os.path.join(DESK_DIR, "desk.db")
LOG_PATH = os.path.join(HERE, "helius_feed.log")
HB_PATH = os.path.join(HERE, "helius_heartbeat.json")
BACKUP_DIR = "/workspace/fomo-backups"
KEY_ENV = "HELIUS_API_KEY"

WS_URL = "wss://mainnet.helius-rpc.com/?api-key={key}"
HTTP_URL = "https://mainnet.helius-rpc.com/?api-key={key}"
DEX_SOL_URL = "https://api.dexscreener.com/tokens/v1/solana/So11111111111111111111111111111111111111112"

WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
STABLES = {USDC: 6, USDT: 6}
PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMPSWAP_PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
RAYDIUM_V4_PROGRAM = "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8"
RAYDIUM_SOL_USDC_POOL = "58oQChx4yWmvKdwLLZzBi4ChoCc2fqCUWBkwMihLYQo2"
PUMP_TOKEN_DECIMALS = 6

COMMITMENT = os.environ.get("HELIUS_COMMITMENT", "confirmed")
HOT_VOL_USD_DAY = 20_000_000  # above this, batched polls; websocket is cheaper below ~$70M/day (measured 12 B per $ traded)
MAX_WS_ACCOUNTS = 900      # leave headroom under the free-tier 1,000 subscriptions per connection
HOT_POLL_S = 15.0          # poll interval for hot mints (under Executor's 30s high10 gap; keepalives fill the 15s freshness window)
VOL_RECHECK_S = 30.0       # how often to re-classify a mint as ws vs poll from latest DexScreener volume
RESOLVE_PER_PASS = 5       # cap HTTP resolves per 5s sync (10 req/s shared with Analyst)
REASON_RANK = {"position": 0, "opened_tonight": 1, "waiting": 2}
WRITE_MIN_S = 0.5          # max one real row per mint per this many seconds
KEEPALIVE_S = 5.0          # repeat the last price this often while the socket is alive and nothing changed
ALIVE_WINDOW_S = 25.0      # socket counts as alive if a pong/message arrived within this
PENDING_FLUSH_S = 0.5      # one vault changed, sibling did not: price anyway after this long
CREDITS_PER_100KB = 2      # Helius docs: 2 credits per 0.1 MB streamed (standard WS), 1 per connection, 1 per HTTP RPC

log = logging.getLogger("helius")

# ----------------------------------------------------------------------------- secrets hygiene
_SECRETS = set()


def register_secret(s):
    if s and len(s) >= 8:
        _SECRETS.add(s)


def redact(text):
    """Strip the key (and any api-key=... query value) from anything that is about to be logged or printed."""
    t = str(text)
    for s in _SECRETS:
        t = t.replace(s, "<redacted>")
    return re.sub(r"(api[-_]?key=)[^&\s'\")]+", r"\1<redacted>", t, flags=re.I)


class RedactFilter(logging.Filter):
    def filter(self, record):
        try:
            record.msg = redact(record.getMessage())
            record.args = ()
        except Exception:
            record.msg, record.args = "<unprintable log record>", ()
        return True


# ----------------------------------------------------------------------------- base58 / PDA (no extra deps)
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58decode(s):
    n = 0
    for ch in s:
        n = n * 58 + B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    pad = len(s) - len(s.lstrip("1"))
    return b"\0" * pad + raw


def b58encode(b):
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


_P = 2 ** 255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def _on_curve(b):
    y = int.from_bytes(b, "little") & ((1 << 255) - 1)
    x2 = ((y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)) % _P
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * pow(2, (_P - 1) // 4, _P)) % _P
    return (x * x - x2) % _P == 0


def find_program_address(seeds, program_b58):
    pid = b58decode(program_b58)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + pid + b"ProgramDerivedAddress").digest()
        if not _on_curve(h):
            return b58encode(h), bump
    raise ValueError("no viable bump")


def bonding_curve_address(mint):
    return find_program_address([b"bonding-curve", b58decode(mint)], PUMP_PROGRAM)[0]


# ----------------------------------------------------------------------------- account parsers + price math
def _u64(d, o):
    return struct.unpack_from("<Q", d, o)[0]


def _pk(d, o):
    return b58encode(d[o:o + 32])


def parse_bonding_curve(d):
    """pump.fun BondingCurve: 8 disc | vTokenRes u64 | vSolRes u64 | rTokenRes u64 | rSolRes u64 | supply u64 | complete u8"""
    if len(d) < 49:
        raise ValueError("bonding curve account too short")
    return {"v_token": _u64(d, 8), "v_sol": _u64(d, 16), "r_token": _u64(d, 24), "r_sol": _u64(d, 32),
            "supply": _u64(d, 40), "complete": bool(d[48])}


def bonding_curve_price_sol(v_sol_lamports, v_token_raw, token_decimals=PUMP_TOKEN_DECIMALS):
    """SOL per whole token = (vSol / 1e9) / (vToken / 10^dec)."""
    if v_token_raw <= 0 or v_sol_lamports <= 0:
        return None
    return (v_sol_lamports / 1e9) / (v_token_raw / 10 ** token_decimals)


def parse_pumpswap_pool(d):
    """PumpSwap Pool: 8 disc | bump u8 | index u16 | creator | base_mint | quote_mint | lp_mint | base_vault | quote_vault | lp_supply u64"""
    if len(d) < 203:
        raise ValueError("pumpswap pool account too short")
    return {"base_mint": _pk(d, 43), "quote_mint": _pk(d, 75), "base_vault": _pk(d, 139), "quote_vault": _pk(d, 171)}


def parse_raydium_v4(d):
    """Raydium AmmInfo: coinDecimals u64 @32 | pcDecimals u64 @40 | coin_vault @336 | pc_vault @368 | coin_mint @400 | pc_mint @432"""
    if len(d) < 464:
        raise ValueError("raydium amm account too short")
    return {"base_decimals": _u64(d, 32), "quote_decimals": _u64(d, 40), "base_vault": _pk(d, 336),
            "quote_vault": _pk(d, 368), "base_mint": _pk(d, 400), "quote_mint": _pk(d, 432)}


def parse_mint_decimals(d):
    if len(d) < 45:
        raise ValueError("mint account too short")
    return d[44]


def token_account_amount(d):
    """SPL token account: mint(32) owner(32) amount u64 @64."""
    if len(d) < 72:
        raise ValueError("token account too short")
    return _u64(d, 64)


def amm_price(token_amt_raw, token_dec, quote_amt_raw, quote_dec, quote_mint, sol_usd):
    """USD price of one whole token from vault reserves. Quote WSOL needs sol_usd; USDC/USDT are $1. Else None."""
    if token_amt_raw <= 0 or quote_amt_raw <= 0:
        return None
    q = (quote_amt_raw / 10 ** quote_dec) / (token_amt_raw / 10 ** token_dec)
    if quote_mint == WSOL:
        return None if not sol_usd else q * sol_usd
    if quote_mint in STABLES:
        return q
    return None


# ----------------------------------------------------------------------------- db
def utc_ms(t=None):
    t = time.time() if t is None else t
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % int((t % 1) * 1000)


def connect_db(path=None, busy_ms=1500):
    c = sqlite3.connect(path or DB_PATH, timeout=busy_ms / 1000, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute(f"PRAGMA busy_timeout={busy_ms}")
    return c


def backup_db_once(path, tag):
    """Before the first CREATE of helius_prices: sqlite online backup into /workspace/fomo-backups (never overwritten)."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    dst = os.path.join(BACKUP_DIR, f"desk.db.pre-{tag}.{int(time.time())}")
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    out = sqlite3.connect(dst)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    return dst


def ensure_table(conn, path=None, backup=True):
    """Additive only: CREATE TABLE/INDEX IF NOT EXISTS helius_prices. Backs the db up first when the table is new."""
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='helius_prices'").fetchone()
    if not exists and backup:
        log.info("helius_prices missing: backing up db before creating it: %s", backup_db_once(path or DB_PATH, "helius_prices"))
    conn.execute("CREATE TABLE IF NOT EXISTS helius_prices ("
                 " mint TEXT NOT NULL, price_usd REAL NOT NULL, source TEXT, slot INTEGER, ts TEXT NOT NULL)")
    cols = [r[1] for r in conn.execute("PRAGMA table_info(helius_prices)")]
    if "liq_usd" not in cols:  # additive: liquidity implied by the reserves (comparison only; the guard does not act on it)
        conn.execute("ALTER TABLE helius_prices ADD COLUMN liq_usd REAL")
    if "tracked_reason" not in cols:  # additive: position | waiting | opened_tonight | sol_ref
        conn.execute("ALTER TABLE helius_prices ADD COLUMN tracked_reason TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_helius_prices_mint_ts ON helius_prices(mint, ts)")


def open_positions(conn):
    return [dict(r) for r in conn.execute(
        "SELECT mint, pool, symbol FROM positions WHERE status='open' AND COALESCE(qty,0)>0 ORDER BY id")]


def _safe_rows(conn, sql, args=()):
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    except sqlite3.OperationalError:
        return []


def daily_volume_usd(volume_m5=None, volume_h1=None):
    """Estimate 24h USD volume from a DexScreener snapshot. Prefer volume.m5 (x 288 five-minute windows)."""
    if volume_m5 is not None:
        return float(volume_m5) * 288.0
    if volume_h1 is not None:
        return float(volume_h1) * 24.0
    return 0.0


def latest_daily_volume(conn, mint):
    try:
        r = conn.execute("SELECT volume_m5, volume_h1 FROM prices WHERE mint=? ORDER BY ts DESC, rowid DESC LIMIT 1",
                         (mint,)).fetchone()
    except sqlite3.OperationalError:
        return 0.0
    if r is None:
        return 0.0
    m5 = r["volume_m5"] if "volume_m5" in r.keys() else None
    h1 = r["volume_h1"] if "volume_h1" in r.keys() else None
    return daily_volume_usd(m5, h1)


def watch_targets(conn, now=None):
    """The same mint set Scanner.price_targets uses, with a reason and a pool, excluding wSOL.

    Priority if a mint appears in more than one place: position > opened_tonight > waiting.
    Missing pools are filled from any positions row, then the latest prices row.
    Returns (targets, skipped_wsol) where targets is a list of {mint, pool, reason, symbol}.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key='opened_tonight_window_h'").fetchone()
        win = float(row[0] if not isinstance(row, sqlite3.Row) else row["value"]) if row else 24.0
    except (TypeError, ValueError, sqlite3.OperationalError):
        win = 24.0
    cutoff = (now - timedelta(hours=win)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out, skipped_wsol = {}, False

    def add(mint, pool, reason, symbol=None):
        nonlocal skipped_wsol
        if not mint:
            return
        if mint == WSOL:
            skipped_wsol = True
            return
        cur = out.get(mint)
        if cur is None or REASON_RANK[reason] < REASON_RANK[cur["reason"]]:
            out[mint] = {"mint": mint, "pool": pool or (cur["pool"] if cur else None),
                         "reason": reason, "symbol": symbol or (cur["symbol"] if cur else None)}
        else:
            if pool and not cur["pool"]:
                cur["pool"] = pool
            if symbol and not cur.get("symbol"):
                cur["symbol"] = symbol

    for r in _safe_rows(conn, "SELECT mint FROM opened_tonight WHERE opened_at>=?", (cutoff,)):
        add(r["mint"], None, "opened_tonight")
    for r in _safe_rows(conn, "SELECT mint, pool FROM waiting_mints WHERE state='waiting'"):
        add(r["mint"], r.get("pool"), "waiting")
    for r in _safe_rows(conn, "SELECT mint, pool, symbol FROM positions WHERE status='open' AND COALESCE(qty,0)>0"):
        add(r["mint"], r.get("pool"), "position", r.get("symbol"))
    need = [m for m, v in out.items() if not v["pool"]]
    if need:
        q = ",".join("?" * len(need))
        for r in _safe_rows(conn, f"SELECT mint, pool FROM positions WHERE mint IN ({q}) AND pool IS NOT NULL", need):
            if not out[r["mint"]]["pool"]:
                out[r["mint"]]["pool"] = r["pool"]
        still = [m for m in need if not out[m]["pool"]]
        for m in still:
            rows = _safe_rows(conn, "SELECT pool FROM prices WHERE mint=? AND pool IS NOT NULL ORDER BY ts DESC, rowid DESC LIMIT 1", (m,))
            if rows:
                out[m]["pool"] = rows[0]["pool"]
    return list(out.values()), skipped_wsol


def classify_targets(rows, volumes, max_ws_accounts=MAX_WS_ACCOUNTS, hot_usd_day=HOT_VOL_USD_DAY, accounts_per=None):
    """Assign each target a mode (ws|poll) and drop lowest-priority websocket mints if the account cap is close.

    volumes: mint -> estimated USD volume per day. A mint above hot_usd_day is polled (does not use a subscription).
    Positions are never dropped. Waiting mints are dropped first, then opened_tonight.
    Returns (items, dropped) where each item is {mint, pool, reason, mode, daily_vol}.
    """
    accounts_per = accounts_per or {}
    items = []
    for r in rows:
        if r["mint"] == WSOL:
            continue
        vol = float(volumes.get(r["mint"]) or 0.0)
        mode = "poll" if vol > hot_usd_day else "ws"
        items.append({**r, "mode": mode, "daily_vol": vol})
    items.sort(key=lambda x: (REASON_RANK.get(x["reason"], 9), x["mint"]))
    used, out, dropped = 0, [], []
    for it in items:
        if it["mode"] == "poll":
            out.append(it)
            continue
        n = int(accounts_per.get(it["mint"], 2))
        if it["reason"] != "position" and used + n > max_ws_accounts:
            dropped.append({**it, "why": "ws_account_cap"})
            continue
        out.append(it)
        used += n
    return out, dropped


# ----------------------------------------------------------------------------- price book (pure logic, unit-tested)
class Track:
    """Everything needed to price one mint: kind, the accounts to watch and the latest values seen."""
    def __init__(self, mint, kind, accounts, **kw):
        self.mint, self.kind, self.accounts = mint, kind, list(accounts)
        self.vals = {}            # account -> (amount_or_curve, slot)
        self.pending_since = None
        self.last_price = None    # (price_usd, source, slot, liq_usd)
        self.last_write = 0.0
        self.last_row = 0.0
        self.complete = False
        self.reason = None          # position | waiting | opened_tonight
        self.mode = "ws"            # ws | poll
        self.last_poll_ok = None    # monotonic of last successful hot-mint poll
        self.__dict__.update(kw)


class PriceBook:
    def __init__(self):
        self.tracks = {}      # mint -> Track
        self.by_account = {}  # account -> mint
        self.sol_usd = None   # (price, "raydium"|"dexscreener", t_monotonic)

    def add(self, tr):
        self.tracks[tr.mint] = tr
        for a in tr.accounts:
            self.by_account[a] = tr.mint

    def remove(self, mint):
        tr = self.tracks.pop(mint, None)
        if tr:
            for a in tr.accounts:
                self.by_account.pop(a, None)
        return tr

    def set_sol(self, price, src, t):
        if price and price > 0:
            self.sol_usd = (price, src, t)

    def on_account(self, account, slot, data, now):
        """Feed one decoded account notification. Returns a (mint, price_usd, source, slot) row to write, or None."""
        mint = self.by_account.get(account)
        if mint is None:
            return None
        tr = self.tracks[mint]
        if tr.kind == "bc":
            bc = parse_bonding_curve(data)
            tr.vals[account] = (bc, slot)
            if bc["complete"]:
                tr.complete = True
                return None
            p_sol = bonding_curve_price_sol(bc["v_sol"], bc["v_token"], tr.token_decimals)
            # liquidity of a curve = the real SOL sitting in it, in USD (pump.fun has no two-sided pool)
            liq = bc["r_sol"] / 1e9 * self.sol_usd[0] if self.sol_usd else None
            return self._emit(tr, p_sol, slot, now, liq=liq)
        amt = token_account_amount(data)
        prev = tr.vals.get(account)
        if prev and slot < prev[1]:
            return None  # out-of-order notification
        tr.vals[account] = (amt, slot)
        a, b = tr.vals.get(tr.token_vault), tr.vals.get(tr.quote_vault)
        if a is None or b is None:
            return None
        if a[1] != b[1] and tr.pending_since is None:
            tr.pending_since = now   # one side moved first: wait briefly for the sibling vault of the same slot
            return None
        if a[1] == b[1]:
            tr.pending_since = None
            return self._emit_amm(tr, a, b, now)
        return None

    def flush_pending(self, now):
        rows = []
        for tr in self.tracks.values():
            if tr.kind == "amm" and tr.pending_since is not None and now - tr.pending_since >= PENDING_FLUSH_S:
                tr.pending_since = None
                a, b = tr.vals.get(tr.token_vault), tr.vals.get(tr.quote_vault)
                if a and b:
                    r = self._emit_amm(tr, a, b, now)
                    if r:
                        rows.append(r)
        return rows

    def _emit_amm(self, tr, a, b, now):
        sol = self.sol_usd[0] if self.sol_usd else None
        p = amm_price(a[0], tr.token_decimals, b[0], tr.quote_decimals, tr.quote_mint, sol)
        slot = max(a[1], b[1])
        quote_usd = None
        if tr.quote_mint == WSOL:
            quote_usd = (b[0] / 10 ** tr.quote_decimals) * sol if sol else None
        elif tr.quote_mint in STABLES:
            quote_usd = b[0] / 10 ** tr.quote_decimals
        liq = None if quote_usd is None else 2 * quote_usd   # both sides of a constant-product pool are worth the same
        return self._finish(tr, p, slot, now, uses_sol=(tr.quote_mint == WSOL), liq=liq)

    def _emit(self, tr, p_sol, slot, now, liq=None):
        if p_sol is None or not self.sol_usd:
            return None
        return self._finish(tr, p_sol * self.sol_usd[0], slot, now, uses_sol=True, liq=liq)

    def _finish(self, tr, p, slot, now, uses_sol, liq=None):
        if p is None or p <= 0:
            return None
        src = f"helius:{tr.label}"
        if uses_sol and self.sol_usd:
            src += f"|sol={self.sol_usd[1]}"
        tr.last_price = (p, src, slot, liq)
        if now - tr.last_write < WRITE_MIN_S:
            return None  # coalesced: the newest price is still in last_price and goes out as keepalive/next change
        tr.last_write = tr.last_row = now
        return (tr.mint, p, src, slot, liq, getattr(tr, "reason", None))

    def keepalives(self, now, alive):
        """Rows repeating the last real price while the source is alive. Never for a migrated (complete) curve.
        `alive` is the websocket; poll-mode tracks use their own last successful poll instead."""
        rows = []
        for tr in self.tracks.values():
            if tr.last_price is None or tr.complete or now - tr.last_row < KEEPALIVE_S:
                continue
            if getattr(tr, "mode", "ws") == "poll":
                if not tr.last_poll_ok or now - tr.last_poll_ok >= ALIVE_WINDOW_S:
                    continue
            elif not alive:
                continue
            p, src, slot, liq = tr.last_price
            tr.last_row = now
            rows.append((tr.mint, p, src.split("|keepalive")[0] + "|keepalive", slot, liq, getattr(tr, "reason", None)))
        return rows


def make_track(mint, owner, pool, pool_data, mint_decimals=None):
    """Build a Track for a position from its pool account (owner program decides the layout). Raises ValueError if unsupported."""
    if owner == PUMP_PROGRAM:
        bc = parse_bonding_curve(pool_data)
        return Track(mint, "bc", [pool], label="pumpfun_bc", token_decimals=PUMP_TOKEN_DECIMALS, complete=bc["complete"])
    if owner == PUMPSWAP_PROGRAM:
        p = parse_pumpswap_pool(pool_data)
        if mint not in (p["base_mint"], p["quote_mint"]):
            raise ValueError("pool does not hold this mint")
        if mint != p["base_mint"]:
            raise ValueError("position mint is the QUOTE side of this pool: unsupported")
        if mint_decimals is None:
            raise ValueError("need mint decimals")
        qd = 9 if p["quote_mint"] == WSOL else STABLES.get(p["quote_mint"])
        if qd is None:
            raise ValueError(f"unsupported quote mint {p['quote_mint']}")
        return Track(mint, "amm", [p["base_vault"], p["quote_vault"]], label="pumpswap", token_vault=p["base_vault"],
                     quote_vault=p["quote_vault"], token_decimals=mint_decimals, quote_decimals=qd, quote_mint=p["quote_mint"])
    if owner == RAYDIUM_V4_PROGRAM:
        p = parse_raydium_v4(pool_data)
        if mint == p["base_mint"]:
            tv, qv, td, qd, qm = p["base_vault"], p["quote_vault"], p["base_decimals"], p["quote_decimals"], p["quote_mint"]
        elif mint == p["quote_mint"]:
            tv, qv, td, qd, qm = p["quote_vault"], p["base_vault"], p["quote_decimals"], p["base_decimals"], p["base_mint"]
        else:
            raise ValueError("pool does not hold this mint")
        if qm != WSOL and qm not in STABLES:
            raise ValueError(f"unsupported quote mint {qm}")
        return Track(mint, "amm", [tv, qv], label="raydium_v4", token_vault=tv, quote_vault=qv, token_decimals=td,
                     quote_decimals=qd, quote_mint=qm)
    raise ValueError(f"unsupported pool program {owner}")


# ----------------------------------------------------------------------------- reconnect backoff
def backoff_delay(attempt, base=1.0, cap=30.0, rnd=random.random):
    """1s, 2s, 4s ... capped at 30s, +/-25% jitter (Helius' own retry recommendation)."""
    d = min(cap, base * (2 ** max(0, attempt)))
    return d * (0.75 + rnd() * 0.5)


# ----------------------------------------------------------------------------- network (HTTP RPC + WebSocket)
class Rpc:
    def __init__(self, key):
        import requests
        self.s = requests.Session()
        self.url = HTTP_URL.format(key=key)
        self.calls = 0

    def call(self, method, params, timeout=8):
        self.calls += 1
        try:
            r = self.s.post(self.url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=timeout)
            r.raise_for_status()
            j = r.json()
        except Exception as e:
            raise RuntimeError(redact(f"{type(e).__name__}: {e}")) from None
        if "error" in j:
            raise RuntimeError(redact(f"rpc error: {j['error']}"))
        return j["result"]

    def account(self, addr):
        """-> (owner, bytes) or None"""
        v = self.call("getAccountInfo", [addr, {"encoding": "base64", "commitment": COMMITMENT}])["value"]
        if not v:
            return None
        return v["owner"], base64.b64decode(v["data"][0])

    def accounts(self, addrs):
        return self.accounts_with_slot(addrs)[1]

    def accounts_with_slot(self, addrs):
        """-> (slot, [(owner, bytes)|None, ...]). slot is None when addrs is empty."""
        if not addrs:
            return None, []
        res = self.call("getMultipleAccounts", [addrs, {"encoding": "base64", "commitment": COMMITMENT}])
        slot = (res.get("context") or {}).get("slot")
        vals = [None if v is None else (v["owner"], base64.b64decode(v["data"][0])) for v in res["value"]]
        return slot, vals


_SOL_VAULTS = {}


def sol_usd_raydium(rpc):
    """SOL/USD from the Raydium SOL/USDC pool vault ratio. The vault addresses are parsed once, then every poll is
    ONE getMultipleAccounts call (1 credit)."""
    if "v" not in _SOL_VAULTS:
        owner, d = rpc.account(RAYDIUM_SOL_USDC_POOL)
        if owner != RAYDIUM_V4_PROGRAM:
            raise ValueError("SOL/USDC reference pool is not a Raydium v4 account")
        p = parse_raydium_v4(d)
        if WSOL not in (p["base_mint"], p["quote_mint"]):
            raise ValueError("reference pool has no SOL side")
        _SOL_VAULTS["v"] = (p["base_vault"], p["quote_vault"], p["base_mint"] == WSOL)
    bv, qv, base_is_sol = _SOL_VAULTS["v"]
    va = rpc.accounts([bv, qv])
    if va[0] is None or va[1] is None:
        raise ValueError("reference vault missing")
    sol_v, usd_v = (va[0], va[1]) if base_is_sol else (va[1], va[0])
    sol, usd = token_account_amount(sol_v[1]), token_account_amount(usd_v[1])
    if sol <= 0:
        raise ValueError("empty SOL vault")
    return (usd / 1e6) / (sol / 1e9)


def sol_usd_dexscreener():
    import requests
    r = requests.get(DEX_SOL_URL, timeout=(2, 4))
    r.raise_for_status()
    best = max((p for p in r.json() if p.get("priceUsd")), key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0))
    return float(best["priceUsd"])


class Feed:
    """Owns the websocket, subscriptions, the PriceBook and the writer queue."""
    def __init__(self, key, db_path=None, write_db=True, only=None):
        self.key = key
        self.db_path = db_path or DB_PATH
        self.write_db = write_db
        self.only = only            # [(mint, pool)] fixed list for `watch`, else the Scanner watch set
        self.rpc = Rpc(key)
        self.book = PriceBook()
        self.q = queue.Queue()
        self.ws = None
        self.connected = False
        self.last_alive = 0.0
        self.req_id = 0
        self.req_acct = {}          # request id -> account
        self.sub_of = {}            # account -> subscription id
        self.acct_of_sub = {}       # subscription id -> account
        self.wanted = set()         # accounts that should be subscribed
        self.unsupported = {}       # mint -> reason (logged once)
        self.bytes = 0
        self.msgs = 0
        self.connects = 0
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.rows_written = 0
        self.last_row_ts = None
        self.fatal = None
        self.sol_last = 0.0
        self.t_start = time.time()
        self.dropped_for_cap = []
        self.skipped_wsol = False
        self.last_vol_check = 0.0
        self.last_hot_poll = 0.0
        self.last_modes = {}        # mint -> "ws"|"poll" at the last volume re-check
        self.poll_ok = 0
        self.poll_err = 0

    # --- websocket thread
    def _send(self, method, params):
        with self.lock:
            self.req_id += 1
            rid = self.req_id
            self.ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}))
            return rid

    def _subscribe(self, acct):
        rid = self._send("accountSubscribe", [acct, {"encoding": "base64", "commitment": COMMITMENT}])
        self.req_acct[rid] = acct

    def _unsubscribe(self, acct):
        sid = self.sub_of.pop(acct, None)
        if sid is not None:
            self.acct_of_sub.pop(sid, None)
            try:
                self._send("accountUnsubscribe", [sid])
            except Exception:
                pass

    def on_open(self, ws):
        self.connected = True
        self.last_alive = time.monotonic()
        self.connects += 1
        self.req_acct.clear()
        self.sub_of.clear()
        self.acct_of_sub.clear()
        log.info("websocket connected (#%d); subscribing %d account(s)", self.connects, len(self.wanted))
        for a in list(self.wanted):
            self._subscribe(a)

    def on_message(self, ws, msg):
        self.last_alive = time.monotonic()
        self.msgs += 1
        self.bytes += len(msg)
        try:
            j = json.loads(msg)
            if "method" in j and j["method"] == "accountNotification":
                p = j["params"]
                acct = self.acct_of_sub.get(p["subscription"])
                if acct is None:
                    return
                res = p["result"]
                data = base64.b64decode(res["value"]["data"][0])
                row = self.book.on_account(acct, res["context"]["slot"], data, time.monotonic())
                if row:
                    self.q.put(row)
            elif "id" in j and j["id"] in self.req_acct:
                acct = self.req_acct.pop(j["id"])
                if "result" in j:
                    self.sub_of[acct] = j["result"]
                    self.acct_of_sub[j["result"]] = acct
                else:
                    log.warning("subscribe failed for %s: %s", acct[:8], redact(j.get("error")))
        except Exception as e:
            log.warning("bad ws message ignored: %s", redact(f"{type(e).__name__}: {e}"))

    def on_pong(self, ws, data):
        self.last_alive = time.monotonic()

    def on_close(self, ws, code, reason):
        self.connected = False
        log.info("websocket closed code=%s", code)

    def on_error(self, ws, err):
        self.connected = False
        status = getattr(err, "status_code", None)
        if status in (401, 403):
            self.fatal = f"Helius rejected the key (HTTP {status}); not retrying"
            self.stop.set()
        log.warning("websocket error: %s", redact(f"{type(err).__name__}: {err}"))

    def ws_thread(self):
        import websocket
        attempt = 0
        while not self.stop.is_set():
            t0 = time.monotonic()
            self.ws = websocket.WebSocketApp(WS_URL.format(key=self.key), on_open=self.on_open, on_message=self.on_message,
                                             on_error=self.on_error, on_close=self.on_close, on_pong=self.on_pong)
            try:
                self.ws.run_forever(ping_interval=15, ping_timeout=8)
            except Exception as e:
                log.warning("run_forever crashed: %s", redact(f"{type(e).__name__}: {e}"))
            self.connected = False
            if self.stop.is_set():
                break
            attempt = 0 if time.monotonic() - t0 > 60 else attempt + 1
            d = backoff_delay(attempt)
            log.info("reconnecting in %.1fs (attempt %d)", d, attempt)
            self.stop.wait(d)

    # --- main loop pieces
    def load_want(self, reclassify=False):
        """Read the Scanner watch set from the db and classify each mint as ws or poll. No network."""
        c = connect_db(self.db_path)
        try:
            rows, skipped = watch_targets(c)
            vols = {r["mint"]: latest_daily_volume(c, r["mint"]) for r in rows}
        finally:
            c.close()
        if not reclassify:
            # pin each mint's mode until the 30s volume re-check, so a noisy volume.m5 cannot flip it every tick
            for r in rows:
                if r["mint"] in self.last_modes and self.last_modes[r["mint"]] == "poll":
                    vols[r["mint"]] = max(vols[r["mint"]], HOT_VOL_USD_DAY + 1)
                elif r["mint"] in self.last_modes and self.last_modes[r["mint"]] == "ws":
                    vols[r["mint"]] = min(vols[r["mint"]], HOT_VOL_USD_DAY)
        items, dropped = classify_targets(rows, vols)
        self.skipped_wsol = skipped
        self.dropped_for_cap = dropped
        if reclassify or not self.last_modes:
            self.last_modes = {it["mint"]: it["mode"] for it in items}
        return items, dropped

    def _drop_track(self, mint, why):
        tr = self.book.remove(mint)
        if not tr:
            return
        log.info("%s: dropping (%s) mode=%s reason=%s", mint[:8], why, getattr(tr, "mode", "?"), getattr(tr, "reason", None))
        for a in tr.accounts:
            self.wanted.discard(a)
            if self.connected and getattr(tr, "mode", "ws") == "ws":
                self._unsubscribe(a)

    def _add_track(self, item):
        mint, pool, mode, reason = item["mint"], item.get("pool"), item["mode"], item["reason"]
        try:
            tr = self._resolve(mint, pool)
        except Exception as e:
            self.unsupported[mint] = redact(str(e))
            log.warning("%s: no Helius feed (%s); DexScreener stays the only price", mint[:8], self.unsupported[mint])
            return False
        tr.reason, tr.mode, tr.daily_vol = reason, mode, item.get("daily_vol")
        self.refresh_sol(time.monotonic(), force=True)
        self.book.add(tr)
        if mode == "ws":
            for a in tr.accounts:
                self.wanted.add(a)
                if self.connected:
                    self._subscribe(a)
        log.info("%s: watching %s via %s (%d account(s), reason=%s)", mint[:8], tr.label,
                 "websocket" if mode == "ws" else "poll", len(tr.accounts), reason)
        if tr.kind == "bc" and tr.complete:
            log.warning("%s: bonding curve already complete (migrated): no keepalive for it", mint[:8])
        self._prime_track(tr)  # write a price now; quiet pools may not send a websocket notification until they trade
        return True

    def _prime_track(self, tr):
        """One getMultipleAccounts snapshot so a quiet mint has a row (and keepalives) immediately."""
        try:
            slot, vals = self.rpc.accounts_with_slot(tr.accounts)
            if slot is None:
                return
            now = time.monotonic()
            for acct, val in zip(tr.accounts, vals):
                if val is None:
                    continue
                r = self.book.on_account(acct, slot, val[1], now)
                if r:
                    self.q.put(r)
            if getattr(tr, "mode", "ws") == "poll":
                tr.last_poll_ok = now
        except Exception as e:
            log.warning("%s: initial snapshot failed (%s)", tr.mint[:8], redact(f"{type(e).__name__}: {e}"))

    def sync_watch_set(self, reclassify=False):
        """Follow the Scanner watch set: add new mints, unsubscribe dropouts, switch ws <-> poll when volume says so."""
        if self.only is not None:
            want = [{"mint": m, "pool": p, "reason": "position", "mode": "ws", "daily_vol": 0.0} for m, p in self.only if m != WSOL]
            dropped = []
            self.skipped_wsol = any(m == WSOL for m, _ in self.only)
        else:
            want, dropped = self.load_want(reclassify=reclassify)
        want_map = {w["mint"]: w for w in want}
        for m in [m for m in list(self.book.tracks) if m not in want_map]:
            self._drop_track(m, "left the watch set")
        for m, w in want_map.items():
            tr = self.book.tracks.get(m)
            if tr is None:
                continue
            tr.reason = w["reason"]
            if getattr(tr, "mode", "ws") != w["mode"]:
                self._drop_track(m, f"switch {tr.mode} -> {w['mode']}")
        added = 0
        for w in want:
            if w["mint"] in self.book.tracks or w["mint"] in self.unsupported:
                continue
            if added >= RESOLVE_PER_PASS:
                self.resolves_deferred = getattr(self, "resolves_deferred", 0) + 1
                break  # positions come first in `want`; the rest wait for the next 5s pass
            if self._add_track(w):
                added += 1
        for m in [m for m in self.unsupported if m not in want_map]:
            del self.unsupported[m]
        if dropped:
            log.warning("ws account cap: dropped %d mint(s) (waiting first): %s",
                        len(dropped), ",".join(d["mint"][:8] for d in dropped))

    def sync_positions(self):
        """Back-compat alias used by a couple of call sites / older comments."""
        return self.sync_watch_set()

    def _positions(self):
        c = connect_db(self.db_path)
        try:
            return open_positions(c)
        finally:
            c.close()

    def poll_hot(self, now):
        """One batched getMultipleAccounts pass over every poll-mode track (hot mints)."""
        tracks = [tr for tr in self.book.tracks.values() if getattr(tr, "mode", "ws") == "poll"]
        if not tracks:
            return []
        addrs, owner = [], []
        for tr in tracks:
            for a in tr.accounts:
                addrs.append(a)
                owner.append(tr)
        rows = []
        try:
            for i in range(0, len(addrs), 100):
                chunk = addrs[i:i + 100]
                slot, vals = self.rpc.accounts_with_slot(chunk)
                if slot is None:
                    continue
                for acct, val in zip(chunk, vals):
                    if val is None:
                        continue
                    r = self.book.on_account(acct, slot, val[1], now)
                    if r:
                        rows.append(r)
            for tr in tracks:
                tr.last_poll_ok = now
            self.poll_ok += 1
        except Exception as e:
            self.poll_err += 1
            log.warning("hot-mint poll failed (%s): those prices may go stale", redact(f"{type(e).__name__}: {e}"))
        return rows

    def _resolve(self, mint, pool):
        acct = None
        if pool:
            acct = self.rpc.account(pool)
        if acct is None and mint.endswith("pump"):
            pool = bonding_curve_address(mint)
            acct = self.rpc.account(pool)
        if acct is None:
            raise ValueError("pool account not found on chain")
        owner, data = acct
        dec = None
        if owner == PUMPSWAP_PROGRAM:
            m = self.rpc.account(mint)
            dec = parse_mint_decimals(m[1]) if m else None
        return make_track(mint, owner, pool, data, dec)

    def refresh_sol(self, now, force=False):
        """Poll SOL/USD at most every HELIUS_SOLUSD_POLL_S, while any mint is tracked (force=True: a new one
        is about to be priced, so never use an hours-old SOL value). Also used as the wSOL row (no websocket)."""
        if self.book.sol_usd and now - self.sol_last < float(os.environ.get("HELIUS_SOLUSD_POLL_S", "60")):
            return False
        if not self.book.tracks and self.book.sol_usd and not force:
            return False
        self.sol_last = now
        try:
            self.book.set_sol(sol_usd_raydium(self.rpc), "raydium", now)
            return True
        except Exception as e:
            log.warning("SOL/USD from Raydium vaults failed (%s): falling back to DexScreener", redact(e))
        try:
            self.book.set_sol(sol_usd_dexscreener(), "dexscreener", now)
            return True
        except Exception as e:
            log.warning("SOL/USD fallback failed too (%s): no new prices until one works", redact(e))
            return False

    def sol_row(self):
        if not self.book.sol_usd:
            return None
        p, src, _ = self.book.sol_usd
        return (WSOL, p, f"helius:sol_usd|sol={src}", None, None, "sol_ref")

    def write_rows(self, rows, conn):
        ts = utc_ms()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.executemany(
                    "INSERT INTO helius_prices(mint,price_usd,source,slot,ts,liq_usd,tracked_reason) VALUES(?,?,?,?,?,?,?)",
                    [(r[0], r[1], r[2], r[3], ts, r[4], r[5] if len(r) > 5 else None) for r in rows])
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            self.rows_written += len(rows)
            self.last_row_ts = ts
        except sqlite3.OperationalError as e:
            log.warning("db busy: dropped %d row(s) (%s)", len(rows), e)

    def credits_est(self):
        return self.bytes * CREDITS_PER_100KB / 100000.0 + self.connects + self.rpc.calls

    def heartbeat(self, now_mono):
        by = {"position": [], "waiting": [], "opened_tonight": []}
        ws_mints, poll_mints = [], []
        for m, tr in self.book.tracks.items():
            rsn = getattr(tr, "reason", None) or "waiting"
            by.setdefault(rsn, []).append(m)
            (poll_mints if getattr(tr, "mode", "ws") == "poll" else ws_mints).append(m)
        elapsed = max(1.0, time.time() - self.t_start)
        cph = self.credits_est() / elapsed * 3600.0
        hb = {"ts": utc_ms(), "pid": os.getpid(), "connected": self.connected,
              "alive_age_s": round(now_mono - self.last_alive, 1) if self.last_alive else None,
              "tracked": sorted(self.book.tracks), "by_reason": {k: sorted(v) for k, v in by.items()},
              "ws_mints": sorted(ws_mints), "poll_mints": sorted(poll_mints),
              "ws_accounts": len(self.wanted), "accounts": len(self.wanted),
              "skipped_wsol": self.skipped_wsol,
              "dropped_for_cap": [d["mint"] for d in self.dropped_for_cap],
              "unsupported": self.unsupported,
              "ws_msgs": self.msgs, "ws_bytes": self.bytes, "http_calls": self.rpc.calls, "connects": self.connects,
              "poll_ok": self.poll_ok, "poll_err": self.poll_err,
              "est_credits_session": round(self.credits_est(), 2),
              "est_credits_per_hour": round(cph, 2),
              "est_credits_per_month": round(cph * 24 * 30, 0),
              "rows_written": self.rows_written,
              "last_row_ts": self.last_row_ts, "sol_usd": None if not self.book.sol_usd else
              {"price": round(self.book.sol_usd[0], 4), "src": self.book.sol_usd[1]}}
        tmp = HB_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(hb, f)
        os.replace(tmp, HB_PATH)

    def run(self, seconds=None, on_row=None):
        conn = None
        if self.write_db:
            conn = connect_db(self.db_path)
            ensure_table(conn, self.db_path)
        th = threading.Thread(target=self.ws_thread, daemon=True, name="helius-ws")
        th.start()
        t_end = None if seconds is None else time.monotonic() + seconds
        last_sync = last_hb = last_stat = last_sol_row = 0.0
        while not self.stop.is_set() and (t_end is None or time.monotonic() < t_end):
            now = time.monotonic()
            try:
                if now - last_sync >= 5.0:
                    last_sync = now
                    reclass = (now - self.last_vol_check) >= VOL_RECHECK_S
                    if reclass:
                        self.last_vol_check = now
                    self.sync_watch_set(reclassify=reclass)
                    if self.refresh_sol(now) or (self.book.sol_usd and last_sol_row == 0.0):
                        last_sol_row = now
                        row = self.sol_row()
                        if row:
                            self.q.put(row)
                if now - self.last_hot_poll >= HOT_POLL_S:
                    self.last_hot_poll = now
                    for r in self.poll_hot(now):
                        self.q.put(r)
                rows = []
                while True:
                    try:
                        rows.append(self.q.get_nowait())
                    except queue.Empty:
                        break
                rows += self.book.flush_pending(now)
                alive = self.connected and (now - self.last_alive) < ALIVE_WINDOW_S
                rows += self.book.keepalives(now, alive)
                if rows:
                    if on_row:
                        for r in rows:
                            on_row(r)
                    if conn is not None:
                        self.write_rows(rows, conn)
                if now - last_hb >= 5.0:
                    last_hb = now
                    self.heartbeat(now)
                if now - last_stat >= 60.0:
                    last_stat = now
                    log.info("stats: connected=%s tracked=%d ws=%d poll=%d ws_msgs=%d ws_bytes=%d http=%d rows=%d est_credits=%.1f (%.0f/mo)",
                             self.connected, len(self.book.tracks),
                             sum(1 for t in self.book.tracks.values() if getattr(t, "mode", "ws") == "ws"),
                             sum(1 for t in self.book.tracks.values() if getattr(t, "mode", "ws") == "poll"),
                             self.msgs, self.bytes, self.rpc.calls, self.rows_written, self.credits_est(),
                             self.credits_est() / max(1.0, time.time() - self.t_start) * 3600 * 24 * 30)
            except Exception as e:
                log.warning("loop error (continuing): %s", redact(f"{type(e).__name__}: {e}"))
            self.stop.wait(0.2)
        self.stop.set()
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass
        return self.fatal


# ----------------------------------------------------------------------------- cli
def setup_logging(to_file=True):
    log.setLevel(logging.INFO)
    h = logging.FileHandler(LOG_PATH) if to_file else logging.StreamHandler(sys.stderr)
    h.setFormatter(logging.Formatter("%(asctime)sZ %(levelname)s %(message)s", "%Y-%m-%dT%H:%M:%S"))
    h.addFilter(RedactFilter())
    logging.Formatter.converter = time.gmtime
    log.addHandler(h)


def get_key():
    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        print(f"{KEY_ENV} is not set: Helius feed not started (nothing was written, DexScreener guard unaffected). "
              f"Put the key in /home/box/.fomo-secrets/helius.env as {KEY_ENV}=... and start via risk/start_risk.sh.")
        return None
    register_secret(key)
    return key


def dex_price(mint):
    import requests
    r = requests.get(f"https://api.dexscreener.com/tokens/v1/solana/{mint}", timeout=(2, 4))
    r.raise_for_status()
    ps = [p for p in r.json() if p.get("priceUsd")]
    p = max(ps, key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0))
    return float(p["priceUsd"])


def cmd_watch(args):
    key = get_key()
    if not key:
        return 0
    setup_logging(to_file=False)
    feed = Feed(key, write_db=False, only=[(args.mint, args.pool)])
    t0 = time.time()
    out = []

    def on_row(r):
        out.append((time.time() - t0, r))

    stop = threading.Event()
    dex = []

    def dex_loop():
        while not stop.is_set():
            try:
                dex.append((time.time() - t0, dex_price(args.mint)))
            except Exception as e:
                print("dex err", redact(e))
            stop.wait(args.dex_every)
    threading.Thread(target=dex_loop, daemon=True).start()
    feed.run(seconds=args.seconds, on_row=on_row)
    stop.set()
    print(json.dumps({"rows": [(round(t, 2), r[1], r[2], r[3], r[4]) for t, r in out], "dex": [(round(t, 2), p) for t, p in dex],
                      "ws_msgs": feed.msgs, "ws_bytes": feed.bytes, "http_calls": feed.rpc.calls, "connects": feed.connects,
                      "est_credits": round(feed.credits_est(), 2), "sol": feed.book.sol_usd and feed.book.sol_usd[:2],
                      "unsupported": feed.unsupported}))
    return 0


def cmd_run(_args):
    key = get_key()
    if not key:
        return 0
    setup_logging()
    log.info("helius feed start pid=%s db=%s commitment=%s", os.getpid(), DB_PATH, COMMITMENT)
    feed = Feed(key)
    fatal = feed.run()
    if fatal:
        log.error(fatal)
        print(fatal, file=sys.stderr)
        return 3
    log.info("helius feed exit")
    return 0


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run")
    w = sub.add_parser("watch")
    w.add_argument("--pool", required=True)
    w.add_argument("--mint", required=True)
    w.add_argument("--seconds", type=float, default=60)
    w.add_argument("--dex-every", type=float, default=5.0)
    a = ap.parse_args(argv[1:])
    if a.cmd == "watch":
        return cmd_watch(a)
    if a.cmd in (None, "run"):
        return cmd_run(a)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
