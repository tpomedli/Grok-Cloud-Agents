#!/usr/bin/env python3
"""Scanner - bot 1 of 5 on the FOMO Overnight Desk.

Duties
  * reconcile db <-> FOMO /balances on start and after any crash (FOMO is the truth)
  * pre_buy_check(mint): fresh /balances before every buy (exposed to Brain/Executor)
  * new-pool watcher (pluggable source) -> filters.py layers 1-3 -> candidates -> bus.analyst
  * price loop: prefer fresh helius_prices (< helius_price_max_age_s) else DexScreener -> db.prices for open positions + waiting mints + opened tonight. Never opens Helius RPC/WS.
  * poll FOMO api.py every [60]s (skips if not configured)

CLI:  python3 scanner.py {run|reconcile|price-once|pools-once|api-once|init} [--max-ticks N]
"""
import argparse
import json
import logging
import logging.handlers
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone, timedelta

import api
import bus
import db
import dexscreener
import filters
import requests

SENDER = "scanner"
LOG_PATH = os.path.join(db.DESK_DIR, "logs", "scanner.log")
log = logging.getLogger("scanner")


def setup_logging():
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=5_000_000, backupCount=3)
    fh.setFormatter(fmt)
    log.addHandler(fh)
    # Supervisor already captures stdout into scanner.log; skip the stream
    # handler in daemon mode so lines are not written twice.
    if os.environ.get("FOMO_SCANNER_DAEMON") != "1":
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        log.addHandler(sh)


# ------------------------------------------------------------------ reconcile / pre-buy
def _ignore_mints(conn):
    return {m.strip() for m in db.get_setting(conn, "balances_ignore_mints", str, "").split(",") if m.strip()}


def reconcile(conn=None, client=api):
    """Compare FOMO /balances (truth) with db positions.
    held on FOMO, not open in db -> insert position source='adopted' at API qty/entry_price + push
    open in db, absent on FOMO   -> close 'not found on FOMO' + push
    Never mutates anything if the API is unconfigured, errors, or returns an unparseable shape.
    Returns {'adopted':[...], 'closed':[...], 'skipped': reason|None}."""
    own = conn is None
    conn = conn or db.connect()
    res = {"adopted": [], "closed": [], "skipped": None}
    try:
        try:
            held = client.parse_balances(client.balances(), _ignore_mints(conn))
        except api.NotConfigured as e:
            res["skipped"] = f"not configured: {e}"
            log.warning("reconcile skipped: %s", e)
            return res
        except api.ApiError as e:
            res["skipped"] = f"api error: {e}"
            log.error("reconcile skipped (db untouched): %s", e)
            return res
        held_by_mint = {h["mint"]: h for h in held}
        open_rows = {r["mint"]: r for r in conn.execute("SELECT * FROM positions WHERE status='open'")}
        now = db.now_iso()
        for mint, h in held_by_mint.items():
            if mint in open_rows:
                continue
            conn.execute(
                "INSERT INTO positions(mint,status,entry_price,qty,opened_at,source,meta) VALUES(?,?,?,?,?,?,?)",
                (mint, "open", h["entry_price"], h["qty"], now, "adopted", db.jdump({"api": h["raw"]})))
            conn.execute("INSERT OR IGNORE INTO opened_tonight(mint,opened_at,source,note) VALUES(?,?,?,?)",
                         (mint, now, "adopted", "adopted from FOMO /balances"))
            bus.push("adopted", f"Adopted {mint} held on FOMO but not open in db "
                     f"(qty={h['qty']}, entry_price={h['entry_price']})", SENDER,
                     {"mint": mint, "qty": h["qty"], "entry_price": h["entry_price"]}, conn=conn)
            res["adopted"].append(mint)
            log.warning("ADOPTED %s qty=%s entry=%s", mint, h["qty"], h["entry_price"])
        for mint, r in open_rows.items():
            if mint not in held_by_mint:
                conn.execute("UPDATE positions SET status='closed', closed_at=?, close_reason=? WHERE id=?",
                             (now, "not found on FOMO", r["id"]))
                bus.push("closed_not_found", f"Closed {mint}: open in db but not found on FOMO", SENDER,
                         {"mint": mint, "position_id": r["id"]}, conn=conn)
                res["closed"].append(mint)
                log.warning("CLOSED %s: not found on FOMO", mint)
        log.info("reconcile done adopted=%d closed=%d (fomo holds %d)", len(res["adopted"]), len(res["closed"]), len(held))
        return res
    finally:
        if own:
            conn.close()


def pre_buy_check(mint, client=api):
    """Call before EVERY buy (Brain/Executor). Fetches fresh /balances.
    True  = mint NOT held on FOMO, OK to buy.
    False = already held (or already an open position in db) -> do not buy.
    Raises api.NotConfigured / api.ApiError if FOMO can't be checked: treat as NO BUY."""
    conn = db.connect()
    try:
        held = client.parse_balances(client.balances(), _ignore_mints(conn))
        if any(h["mint"] == mint for h in held):
            return False
        if conn.execute("SELECT 1 FROM positions WHERE mint=? AND status='open'", (mint,)).fetchone():
            log.warning("pre_buy_check: %s open in db but not on FOMO; blocking buy until reconcile", mint)
            return False
        return True
    finally:
        conn.close()


# ------------------------------------------------------------------ new-pool sources
class PoolSource:
    """Pluggable. fetch(conn) -> list of normalised pools:
    {mint, pool, dex, symbol, liquidity_usd, price_usd, pool_created_ms, raw}  (raw = DexScreener pair)"""
    name = "base"

    def fetch(self, conn):
        raise NotImplementedError


class MintFeed:
    """A feed that only yields Solana mints. CombinedSource resolves them to pairs via DexScreener."""
    name = "base"

    def mints(self, conn):
        raise NotImplementedError


class DexScreenerFeed(MintFeed):
    """token-profiles/latest + token-boosts/latest (solana). Tokens that recently got a DexScreener profile/boost."""
    name = "dexscreener"

    def mints(self, conn):
        out = []
        for fn in (dexscreener.latest_profile_mints, dexscreener.latest_boost_mints):
            try:
                out += fn()
            except RuntimeError as e:
                log.error("dexscreener feed failed: %s", e)
        return out


class GeckoTerminalFeed(MintFeed):
    """GeckoTerminal public API (no key, ~30 req/min): /networks/solana/new_pools - a true new-pool feed
    (all DEXes incl. pumpswap, raydium, meteora). Returns the base-token mint of each new pool."""
    name = "geckoterminal"
    URL = "https://api.geckoterminal.com/api/v2/networks/solana/new_pools"

    def mints(self, conn):
        try:
            r = requests.get(self.URL, params={"page": 1}, timeout=15, headers={"Accept": "application/json"})
            r.raise_for_status()
            data = r.json()["data"]
        except (requests.RequestException, ValueError, KeyError) as e:
            log.error("geckoterminal feed failed: %s", e)
            return []
        out = []
        for pool in data:
            tid = (((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
            if tid.startswith("solana_"):
                out.append(tid[len("solana_"):])
        return out


class FomoFeed(MintFeed):
    """TODO: FOMO exposes NO documented new-coin feed (see README). Implement here if one appears."""
    name = "fomo"

    def mints(self, conn):
        raise NotImplementedError("FOMO new-pool feed not known (TODO)")


FEEDS = {"dexscreener": DexScreenerFeed, "geckoterminal": GeckoTerminalFeed, "fomo": FomoFeed}


class CombinedSource(PoolSource):
    """Union of mint feeds -> one DexScreener tokens/v1 batch lookup -> highest-liquidity pair per mint."""

    def __init__(self, feed_names):
        self.feeds = [FEEDS[n]() for n in feed_names]
        self.name = "+".join(feed_names)

    def fetch(self, conn):
        mints = []
        for f in self.feeds:
            try:
                got = f.mints(conn)
                log.info("feed %s: %d mints", f.name, len(got))
                mints += got
            except NotImplementedError as e:
                log.warning("feed %s: %s", f.name, e)
        mints = list(dict.fromkeys(mints))
        pairs = dexscreener.tokens_batch(mints, batch=db.get_setting(conn, "dexscreener_batch_size", int, 30))
        out = []
        for m in mints:
            p = dexscreener.best_pair(pairs, m)  # highest-liquidity pool where mint is base
            if not p:
                continue
            out.append({"mint": m, "pool": p["pairAddress"], "dex": p.get("dexId"),
                        "symbol": (p.get("baseToken") or {}).get("symbol"),
                        "liquidity_usd": (p.get("liquidity") or {}).get("usd"),
                        "price_usd": float(p["priceUsd"]) if p.get("priceUsd") else None,
                        "pool_created_ms": p.get("pairCreatedAt"), "raw": p})
        return out


def default_source(conn):
    names = [n.strip() for n in db.get_setting(conn, "pool_sources", str, "dexscreener").split(",") if n.strip()]
    return CombinedSource([n for n in names if n in FEEDS])


def scan_pools(conn, source=None):
    """One pass of the new-pool watcher. Returns list of (mint, status, reject_reason) newly stored.
    wait/error results are NOT stored (retried next cycle)."""
    cfg = db.all_settings(conn)
    source = source or default_source(conn)
    forward_pending = cfg.get("forward_pending", "0") == "1"
    max_age_min = float(cfg.get("l2_max_age_h", 24)) * 60
    ignore = _ignore_mints(conn)
    now = datetime.now(timezone.utc)
    inserted, skipped_old, waiting = [], 0, 0
    for p in source.fetch(conn):
        if p["mint"] in ignore or not p["pool_created_ms"]:
            continue
        created = datetime.fromtimestamp(p["pool_created_ms"] / 1000, timezone.utc)
        age_min = (now - created).total_seconds() / 60
        if age_min > max_age_min:  # not a new pool; don't even record
            skipped_old += 1
            continue
        if conn.execute("SELECT 1 FROM candidates WHERE mint=? AND pool=?", (p["mint"], p["pool"])).fetchone():
            continue
        cand = dict(p, pool_created_at=db.ms_to_iso(p["pool_created_ms"]), age_min=round(age_min, 2))
        layers, overall, reason = filters.run_layers(cand, cfg, conn)
        if overall in ("wait", "error"):
            waiting += 1
            log.debug("hold %s %s: %s", p["symbol"], p["mint"], reason)
            continue
        if overall == "fail":
            status = "rejected"
        elif overall == "pass":
            status = "forwarded"
        else:
            status = "forwarded_untested" if forward_pending else "pending_rules"
        liq = p["liquidity_usd"]
        conn.execute(
            "INSERT INTO candidates(mint,pool,dex,symbol,liquidity_usd,scanner_liq_usd,price_usd,pool_created_at,"
            "source,layers_1_3,status,ts,raw,reject_reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (p["mint"], p["pool"], p["dex"], p["symbol"], liq, liq, p["price_usd"], cand["pool_created_at"],
             source.name, db.jdump(layers), status, db.now_iso(), db.jdump(p["raw"]), reason))
        if status in ("forwarded", "forwarded_untested"):
            bus.publish("bus.analyst", {
                "mint": p["mint"], "pool": p["pool"], "dex": p["dex"], "symbol": p["symbol"],
                "liquidity_usd": liq, "scanner_liq_usd": liq, "price_usd": p["price_usd"],
                "pool_created_at": cand["pool_created_at"], "layers_1_3": layers, "status": status,
                "source": source.name}, SENDER, conn=conn)
        inserted.append((p["mint"], status, reason))
        if status == "rejected":
            log.info("REJECT %s %s pool=%s: %s", p["symbol"], p["mint"], p["pool"], reason)
        else:
            log.info("CANDIDATE %s %s pool=%s liq=%s age=%.0fmin -> %s", p["symbol"], p["mint"], p["pool"], liq, age_min, status)
    log.info("scan: stored=%d (fwd=%d rej=%d) held-for-retry=%d old-skipped=%d", len(inserted),
             sum(1 for i in inserted if i[1].startswith("forwarded")), sum(1 for i in inserted if i[1] == "rejected"),
             waiting, skipped_old)
    return inserted


# ------------------------------------------------------------------ price loop
def price_targets(conn):
    """Mints to price: open positions + waiting mints + opened tonight. -> {mint: pool|None}"""
    t = {}
    win = db.get_setting(conn, "opened_tonight_window_h", float, 24)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=win)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for r in conn.execute("SELECT mint FROM opened_tonight WHERE opened_at>=?", (cutoff,)):
        t.setdefault(r["mint"], None)
    for r in conn.execute("SELECT mint,pool FROM waiting_mints WHERE state='waiting'"):
        t[r["mint"]] = r["pool"] or t.get(r["mint"])
    for r in conn.execute("SELECT mint,pool FROM positions WHERE status='open'"):
        t[r["mint"]] = r["pool"] or t.get(r["mint"])
    return t


# wSOL must never be read from helius_prices (Risk never subscribes it; keep us off that mint).
WSOL_MINT = "So11111111111111111111111111111111111111112"
_helius_prices_missing_logged = False


def parse_helius_ts(ts):
    """Parse helius_prices.ts (UTC, often with milliseconds) -> aware datetime, or None."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def helius_age_s(ts, now=None):
    """Wall-clock age in seconds of a helius_prices.ts, or None if unparseable."""
    dt = parse_helius_ts(ts)
    if dt is None:
        return None
    now = now or datetime.now(timezone.utc)
    return (now - dt).total_seconds()


def latest_helius_price(conn, mint, max_age_s=10.0, now=None):
    """Newest helius_prices row for mint if it is fresh (age < max_age_s).

    Missing table, empty table, unreadable ts, non-positive price, wSOL, or a row
    more than 2s in the future -> None. Never calls Helius RPC or opens a websocket.
    """
    global _helius_prices_missing_logged
    if not mint or mint == WSOL_MINT:
        return None
    try:
        row = conn.execute(
            "SELECT rowid AS _rid, * FROM helius_prices "
            "WHERE mint=? AND price_usd IS NOT NULL AND price_usd > 0 "
            "ORDER BY ts DESC, rowid DESC LIMIT 1",
            (mint,),
        ).fetchone()
    except sqlite3.OperationalError as e:
        msg = str(e).lower()
        if "no such table" in msg or "no such column" in msg:
            if not _helius_prices_missing_logged:
                log.info("helius_prices not available (%s); falling back to DexScreener", e)
                _helius_prices_missing_logged = True
            else:
                log.debug("helius_prices not available: %s", e)
        else:
            log.debug("helius_prices read failed: %s", e)
        return None
    if row is None:
        return None
    age = helius_age_s(row["ts"], now)
    if age is None:
        return None
    # Small clock-skew futures (>= -2s) count as fresh (age clamped at 0); farther ahead is refused.
    if age < -2.0:
        return None
    if age >= max_age_s:
        return None
    return row


def _prices_columns(conn):
    return {r["name"] for r in conn.execute("PRAGMA table_info(prices)")}


def _ensure_prices_source(conn, cols):
    """Additive: record helius|dexscreener on prices.source when the column is missing."""
    if "source" not in cols:
        conn.execute("ALTER TABLE prices ADD COLUMN source TEXT")
        cols = set(cols)
        cols.add("source")
    return cols


def _insert_price(conn, cols, mint, pool, price_usd, liquidity_usd, volume_h1,
                  price_change_h1, ts, raw, source, volume_m5=None):
    if "source" in cols and "volume_m5" in cols:
        conn.execute(
            "INSERT INTO prices(mint,pool,price_usd,liquidity_usd,volume_h1,volume_m5,"
            "price_change_h1,ts,raw,source) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (mint, pool, price_usd, liquidity_usd, volume_h1, volume_m5,
             price_change_h1, ts, raw, source),
        )
    elif "source" in cols:
        conn.execute(
            "INSERT INTO prices(mint,pool,price_usd,liquidity_usd,volume_h1,"
            "price_change_h1,ts,raw,source) VALUES(?,?,?,?,?,?,?,?,?)",
            (mint, pool, price_usd, liquidity_usd, volume_h1, price_change_h1, ts, raw, source),
        )
    else:
        conn.execute(
            "INSERT INTO prices(mint,pool,price_usd,liquidity_usd,volume_h1,"
            "price_change_h1,ts,raw) VALUES(?,?,?,?,?,?,?,?)",
            (mint, pool, price_usd, liquidity_usd, volume_h1, price_change_h1, ts, raw),
        )


def _row_get(row, key, default=None):
    try:
        return row[key] if key in row.keys() else default
    except Exception:
        return default


def price_loop_once(conn, extra_mints=(), fetch=None):
    """One price pass -> prices rows. Prefer a fresh helius_prices row (age < helius_price_max_age_s);
    otherwise the existing DexScreener batch. Never opens Helius RPC/WS. Returns number of rows written."""
    targets = price_targets(conn)
    for m in extra_mints:
        targets.setdefault(m, None)
    if not targets:
        log.info("price loop: no targets")
        return 0
    max_age = db.get_setting(conn, "helius_price_max_age_s", float, 10)
    now = datetime.now(timezone.utc)
    ts = db.now_iso()
    cols = _ensure_prices_source(conn, _prices_columns(conn))
    helius_hits = {}
    for mint in targets:
        row = latest_helius_price(conn, mint, max_age_s=max_age, now=now)
        if row is not None:
            helius_hits[mint] = row
    fallback = {m: p for m, p in targets.items() if m not in helius_hits}
    n_hel = n_dex = 0
    for mint, row in helius_hits.items():
        raw = db.jdump({
            "helius": {
                "price_usd": row["price_usd"],
                "source": _row_get(row, "source"),
                "slot": _row_get(row, "slot"),
                "ts": row["ts"],
                "liq_usd": _row_get(row, "liq_usd"),
                "tracked_reason": _row_get(row, "tracked_reason"),
            }
        })
        # Liquidity / volume stay on DexScreener: helius-only rows leave those columns NULL
        # (liq_usd is kept in raw only, not copied into liquidity_usd).
        _insert_price(
            conn, cols, mint, targets.get(mint), float(row["price_usd"]),
            None, None, None, ts, raw, "helius",
        )
        n_hel += 1
    if fallback:
        batch = db.get_setting(conn, "dexscreener_batch_size", int, 30)
        fetch_fn = fetch or dexscreener.tokens_batch
        try:
            pairs = fetch_fn(list(fallback), batch=batch)
        except RuntimeError as e:
            log.error("price loop: %s", e)
            pairs = None
        if pairs is not None:
            for mint, pool in fallback.items():
                p = dexscreener.best_pair(pairs, mint, pool)
                if not p:
                    log.warning("price loop: no DexScreener pair for %s", mint)
                    continue
                vol = p.get("volume") or {}
                _insert_price(
                    conn, cols, mint, p.get("pairAddress"),
                    float(p["priceUsd"]) if p.get("priceUsd") else None,
                    (p.get("liquidity") or {}).get("usd"),
                    vol.get("h1"),
                    (p.get("priceChange") or {}).get("h1"),
                    ts, db.jdump(p), "dexscreener",
                    volume_m5=vol.get("m5"),
                )
                n_dex += 1
    log.info(
        "price loop: wrote %d/%d rows (prices: helius=%d dexscreener=%d)",
        n_hel + n_dex, len(targets), n_hel, n_dex,
    )
    return n_hel + n_dex


# ------------------------------------------------------------------ api poll
def api_poll_once(conn, client=api):
    """Poll FOMO /balances and /state into api_snapshots (latest per endpoint). Skips if not configured."""
    if not client.is_configured():
        log.info("api poll skipped: FOMO API not configured")
        return False
    for name in ("balances", "state"):
        try:
            payload = getattr(client, name)()
            conn.execute("INSERT OR REPLACE INTO api_snapshots(endpoint,ts,ok,payload) VALUES(?,?,1,?)",
                         (name, db.now_iso(), db.jdump(payload)))
        except api.ApiError as e:
            conn.execute("INSERT OR REPLACE INTO api_snapshots(endpoint,ts,ok,payload) VALUES(?,?,0,?)",
                         (name, db.now_iso(), str(e)))
            log.error("api poll %s failed: %s", name, e)
    if db.get_setting(conn, "reconcile_on_poll", str, "0") == "1":
        reconcile(conn, client)
    return True


# ------------------------------------------------------------------ main loop
def run(max_ticks=None):
    """Main loop. On ANY unexpected exception: log, push, reconcile, resume."""
    setup_logging()
    db.init_db()
    ticks, backoff = 0, 1
    while True:
        conn = db.connect()
        try:
            reconcile(conn)  # on start and after every crash
            nxt = {"price": 0, "api": 0, "pools": 0}
            backoff = 1
            while True:
                now = time.time()
                if now >= nxt["price"]:
                    nxt["price"] = now + db.get_setting(conn, "price_loop_interval_s", float, 60)
                    price_loop_once(conn)
                if now >= nxt["api"]:
                    nxt["api"] = now + db.get_setting(conn, "api_poll_interval_s", float, 60)
                    api_poll_once(conn)
                if now >= nxt["pools"]:
                    nxt["pools"] = now + db.get_setting(conn, "pool_scan_interval_s", float, 45)
                    try:
                        scan_pools(conn)
                    except NotImplementedError as e:
                        log.error("pool source: %s", e)
                        nxt["pools"] = now + 300
                ticks += 1
                if max_ticks and ticks >= max_ticks:
                    return
                time.sleep(1)
        except KeyboardInterrupt:
            log.info("stopped")
            return
        except Exception:
            log.exception("scanner crashed; will reconcile and resume in %ss", backoff)
            try:
                bus.push("scanner_crash", "Scanner crashed; reconciling and resuming (see scanner.log)", SENDER, conn=conn)
            except Exception:
                pass
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
        finally:
            conn.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "reconcile", "price-once", "pools-once", "api-once", "init"])
    ap.add_argument("--max-ticks", type=int)
    ap.add_argument("--extra-mints", default="", help="comma list added to price-once targets")
    a = ap.parse_args(argv)
    setup_logging()
    db.init_db()
    if a.cmd == "run":
        run(a.max_ticks)
        return 0
    conn = db.connect()
    try:
        if a.cmd == "reconcile":
            print(json.dumps(reconcile(conn)))
        elif a.cmd == "price-once":
            print("rows written:", price_loop_once(conn, [m for m in a.extra_mints.split(",") if m]))
        elif a.cmd == "pools-once":
            print("candidates:", scan_pools(conn))
        elif a.cmd == "api-once":
            print("polled:", api_poll_once(conn))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
