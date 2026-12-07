#!/usr/bin/env python3
"""Risk — bot 5 of 5. Owns every open position from verified buy to close.

Every `risk_poll_s` [5] seconds: ONE DexScreener call
  GET https://api.dexscreener.com/tokens/v1/solana/{mint1,mint2,...}
for all open positions (plus Brain waiting mints, for Executor dip entry); writes price,
liquidity, volume.m5 to db.prices (source='risk'); then per open position, in order:

  1 stop         price <= stop_line = entry*(1-stop_fire_pct) [22%, Trevor t6u]; hard stop -25% bound
  2 dead money   open >= dead_money_hours and price < entry*(1+dead_money_min_gain_pct)
  3 pulled       liquidity.usd == 0, or down > pulled_liq_drop_pct since the previous poll
  4 dev dumping  every 60s: creator token balance (Solana RPC) down > dev_dump_pct since buy
  5 FOMO warns   every 60s: token warnings say selling is disabled -> push first, then sell
  - no price     no price for no_price_polls consecutive polls
  - night loss   loss tonight >= night_loss_stop_pct of session-start equity (same side as Brain) -> desk_flags
                 'no_buys_tonight' + bus.brain message (not a sell)

A trigger inserts a top-priority (100) Sell 100% into click_queue, cancels queued Executor
jobs for that mint, writes JSON (risk_events + logs), activity_log, and a push
"Stopped X • -25% • -$N" with a FOMO button. Stop only tightens. Never invents data:
a source that is unavailable is logged as check='unavailable', never guessed.

Usage:
  python3 risk/risk_guard.py run            # loop (use risk/start_risk.sh)
  python3 risk/risk_guard.py once           # one tick, print JSON summary
  env FOMO_DESK_DB=/path/copy.db ...        # point at a COPY for tests
"""
import json
import logging
import os
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
DESK_DIR = os.path.dirname(HERE)
sys.path.insert(0, DESK_DIR)
sys.path.insert(0, HERE)

import requests  # noqa: E402
import db  # noqa: E402
import bus  # noqa: E402
import desk_schema as S  # noqa: E402

DEX_URL = "https://api.dexscreener.com/tokens/v1/solana/{mints}"
RUGCHECK_URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report"
DEFAULT_RPC = "https://api.mainnet-beta.solana.com"
LOG_PATH = os.path.join(HERE, "risk_guard.log")
EVENTS_PATH = os.path.join(HERE, "risk_events.jsonl")
PID_PATH = os.path.join(HERE, "risk_guard.pid")
HEARTBEAT_PATH = os.path.join(HERE, "heartbeat.json")

# Hard limits so the 5s poll can never be held up by a slow source or a locked db.
DEX_TIMEOUT = (2.0, 4.0)          # (connect, read) seconds per request
SLOW_TIMEOUT = (3.0, 5.0)         # Rugcheck / RPC / FOMO warnings: per request
DEX_DEADLINE_S = 6.0              # TOTAL wall time the main loop waits for DexScreener (covers DNS hangs)
SLOW_DEADLINE_S = 20.0            # TOTAL wall time a background 60s check may run before it is abandoned
STALL_WARN_S = 15.0               # watchdog: warn when one tick runs longer than this
GUARD_BUSY_MS = 1500              # sqlite busy_timeout for the guard (was 30000): retry next tick instead
STALE_PRICE_S = 30.0              # ALERT-ONLY: open position with no fresh price this long (monotonic). Never sells.
HELIUS_FRESH_S = 10.0             # a helius_prices row counts as a fresh price only while it is younger than this
MAX_ABANDONED = 4                 # hung worker threads tolerated per kind before refusing new ones

log = logging.getLogger("risk")


# ---------------------------------------------------------------- real data sources
def dex_fetch(mints, timeout=DEX_TIMEOUT):
    """One call per <=30 mints. Returns list of pairs; raises on transport/HTTP error."""
    pairs = []
    for i in range(0, len(mints), 30):
        part = mints[i:i + 30]
        r = requests.get(DEX_URL.format(mints=",".join(part)), timeout=timeout,
                         headers={"Accept": "application/json"})
        r.raise_for_status()
        data = r.json()
        if isinstance(data, list):
            pairs.extend(data)
    return pairs


def best_pair(pairs, mint, pool=None):
    cand = [p for p in pairs or [] if (p.get("baseToken") or {}).get("address") == mint]
    if pool:
        for p in cand:
            if p.get("pairAddress") == pool:
                return p
    cand.sort(key=lambda p: ((p.get("liquidity") or {}).get("usd") or 0), reverse=True)
    return cand[0] if cand else None


def rugcheck_creator(mint, timeout=SLOW_TIMEOUT):
    """Creator wallet from Rugcheck's public report (identity only; balance comes from RPC)."""
    r = requests.get(RUGCHECK_URL.format(mint=mint), timeout=timeout)
    r.raise_for_status()
    return (r.json() or {}).get("creator") or None


def rpc_token_balance(owner, mint, rpc_url=None, timeout=SLOW_TIMEOUT):
    """Sum of `owner`'s token balance for `mint` via getTokenAccountsByOwner. Empty = 0."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "getTokenAccountsByOwner",
            "params": [owner, {"mint": mint}, {"encoding": "jsonParsed"}]}
    url = rpc_url or os.environ.get("RISK_RPC_URL") or DEFAULT_RPC
    r = requests.post(url, json=body, timeout=timeout)
    # 429 (public RPC rate limit) raises -> 'unavailable'; the next 60s check tries again. No sleep, no retry loop.
    r.raise_for_status()
    d = r.json()
    if "error" in d:
        raise RuntimeError(f"rpc error: {d['error']}")
    total = 0.0
    for acc in d["result"]["value"]:
        amt = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
        total += float(amt.get("uiAmountString") or amt.get("uiAmount") or 0)
    return total


def fomo_warnings(mint, timeout=SLOW_TIMEOUT):
    """Returns {'selling_disabled': bool, 'raw': ...} or None if no real source is configured.

    Source: FOMO_API_BASE/coin/{mint} (same as Analyst). The public FOMO app has no documented
    API, so in paper mode this returns None -> check='unavailable'."""
    base = os.environ.get("FOMO_API_BASE")
    if not base:
        return None
    r = requests.get(f"{base.rstrip('/')}/coin/{mint}", timeout=timeout)
    r.raise_for_status()
    tw = (r.json() or {}).get("tokenWarnings")
    if not isinstance(tw, dict):
        return None
    disabled = tw.get("disableSelling") is True or tw.get("selling") is False
    return {"selling_disabled": disabled, "raw": tw}


# ---------------------------------------------------------------- hard deadlines
class DeadlineError(TimeoutError):
    pass


_abandoned = {}  # kind -> [threads that missed their deadline and may still be hung in DNS/TLS/socket]


def abandoned_alive(kind):
    live = [t for t in _abandoned.get(kind, []) if t.is_alive()]
    _abandoned[kind] = live
    return len(live)


def call_with_deadline(fn, args, deadline_s, kind):
    """Run fn(*args) in a daemon thread; wait at most deadline_s of TOTAL wall time.

    requests' timeout is per socket operation and does not cover a hung DNS lookup or a slow drip, so the
    caller must never wait on the call itself. A thread that misses the deadline is abandoned (daemon) and
    counted; after MAX_ABANDONED hung threads of one kind no new one is started (raise instead)."""
    n = abandoned_alive(kind)
    if n >= MAX_ABANDONED:
        raise DeadlineError(f"{kind}: {n} earlier calls are still hung; not starting another")
    box = {}

    def target():
        try:
            box["v"] = fn(*args)
        except BaseException as e:  # noqa: BLE001 - re-raised in the caller
            box["e"] = e

    t = threading.Thread(target=target, daemon=True, name=f"risk-{kind}")
    t.start()
    t.join(deadline_s)
    if t.is_alive():
        _abandoned.setdefault(kind, []).append(t)
        raise DeadlineError(f"{kind}: no answer within {deadline_s:g}s (call abandoned)")
    if "e" in box:
        raise box["e"]
    return box.get("v")


# ---------------------------------------------------------------- helpers
def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fnum(x):
    try:
        v = float(x)
        return v
    except (TypeError, ValueError):
        return None


def night_window(now, reset_hour, tz_name):
    local = now.astimezone(ZoneInfo(tz_name))
    start = local.replace(hour=int(reset_hour), minute=0, second=0, microsecond=0)
    if local < start:
        start -= timedelta(days=1)
    return start, start + timedelta(days=1)


def money_signed(v):
    return ("-" if v < 0 else "+") + f"${abs(v):,.2f}"


# ---------------------------------------------------------------- helius price reader (monotonic-safe ages)
class HeliusReader:
    """Newest helius_prices row per mint, aged with the MONOTONIC clock so a wall-clock jump or VM freeze cannot make an
    old price look fresh. A row's age is measured once, the first time this reader sees it (wall now - row ts, clamped at
    0; rows from the future beyond 2s are rejected), then grown with monotonic time. reset() (called after a CLOCK JUMP)
    forgets every row, so each must be re-measured against the new wall clock. One reader per sqlite connection/thread."""
    def __init__(self, conn, mono=time.monotonic, max_age=HELIUS_FRESH_S):
        self.conn, self.mono, self.max_age = conn, mono, max_age
        self.seen = {}  # mint -> {"key", "mono", "age0"}

    def reset(self):
        self.seen.clear()

    def poll(self, mint, now_wall):
        """-> {"price","age_s","ts","slot","source","liq_usd","new"} for a row younger than max_age, else None."""
        try:
            r = self.conn.execute("SELECT rowid AS _rid, * FROM helius_prices WHERE mint=? ORDER BY ts DESC, rowid DESC LIMIT 1",
                                  (mint,)).fetchone()
        except sqlite3.OperationalError:
            return None  # table missing (optional) or db busy
        if r is None:
            return None
        key = (r["_rid"], r["ts"])
        t = self.mono()
        s = self.seen.get(mint)
        new = False
        if s is None or s["key"] != key:
            try:
                age0 = (now_wall - datetime.fromisoformat(str(r["ts"]).replace("Z", "+00:00"))).total_seconds()
            except Exception:
                age0 = float("inf")
            if age0 < -2.0:
                age0 = float("inf")
            s = self.seen[mint] = {"key": key, "mono": t, "age0": max(0.0, age0)}
            new = True
        age = s["age0"] + (t - s["mono"])
        price = fnum(r["price_usd"])
        if age >= self.max_age or price is None or price <= 0:
            return None
        cols = r.keys()
        return {"price": price, "age_s": round(age, 2), "ts": r["ts"], "slot": r["slot"], "source": r["source"],
                "liq_usd": fnum(r["liq_usd"]) if "liq_usd" in cols else None, "new": new}


# ---------------------------------------------------------------- the guard
class Guard:
    def __init__(self, conn, fetch=dex_fetch, creator_lookup=rugcheck_creator,
                 creator_balance=rpc_token_balance, warnings=fomo_warnings, clock=utcnow,
                 events_path=EVENTS_PATH, background=False, dex_deadline_s=DEX_DEADLINE_S,
                 slow_deadline_s=SLOW_DEADLINE_S, stall_warn_s=STALL_WARN_S, mono=time.monotonic):
        """background=True (the live loop): the 60s dev / FOMO-warning checks run in worker threads with a hard
        total deadline; the 5s tick only starts them and reads finished results. background=False (default, used
        by unit tests) runs them inline so one tick() call is deterministic."""
        self.conn = conn
        self.background = background
        self.dex_deadline_s = dex_deadline_s
        self.slow_deadline_s = slow_deadline_s
        self.stall_warn_s = stall_warn_s
        self.jobs = {}          # (position_id, kind) -> {"t0","done","res","thread"}
        self.phase = "idle"     # what the main loop is doing right now (read by the watchdog)
        self.tick_started = None
        self.tick_no = 0
        self._wd_warned = 0
        self.phase_t0 = None
        self.phase_times = {}   # phase -> seconds spent in the current tick
        self.fetch = fetch
        self.creator_lookup = creator_lookup
        self.creator_balance = creator_balance
        self.warnings = warnings
        self.clock = clock
        self.events_path = events_path
        self.last_dev = {}     # position_id -> datetime of last dev check
        self.last_warn = {}    # position_id -> datetime of last warnings check
        self.creator_miss = {}  # mint -> datetime of last failed creator lookup
        # stale-price ALERT (never a sell): monotonic bookkeeping per open mint
        self.mono = mono
        self.fresh_dex = {}      # mint -> monotonic of last successful DexScreener price (or first sight of the position)
        self.fresh_helius = {}   # mint -> monotonic when a NEW helius_prices row (<HELIUS_FRESH_S old) was last seen
        self.hreader = HeliusReader(conn, mono)   # price source #1 for every rule while a row is < 10s old
        self.tick_hel = {}       # mint -> fresh helius info for the current tick
        self.dex_fetched_mono = None
        self.liq_logged = {}     # mint -> monotonic of the last "liquidity compare" log line
        self.fast = None         # FastStop (live loop only), for the heartbeat
        self.last_price_src = {}  # position_id -> "helius"|"dexscreener"|None (last tick)
        self.stale_alerted = set()  # mints alerted in the current stale episode
        self.last_checks = {}  # position_id -> latest 60s check results (carried into JSON)
        S.ensure_schema(conn)

    def setting(self, key, cast, default):
        return db.get_setting(self.conn, key, cast, default)

    # ---------------- phase tracking + stall watchdog
    def set_phase(self, name):
        now = time.monotonic()
        if self.phase_t0 is not None and self.phase:
            self.phase_times[self.phase] = self.phase_times.get(self.phase, 0.0) + (now - self.phase_t0)
        self.phase, self.phase_t0 = name, now

    def slowest_phase(self):
        if not self.phase_times:
            return None
        k = max(self.phase_times, key=self.phase_times.get)
        return f"{k}={self.phase_times[k]:.1f}s"

    def watchdog_msg(self, now_mono=None):
        """Message if the current tick has run longer than stall_warn_s (re-warns every stall_warn_s), else None.
        Called from the watchdog thread; it only logs, it never touches the heartbeat."""
        t = self.tick_started
        if t is None:
            return None
        el = (now_mono if now_mono is not None else time.monotonic()) - t
        k = int(el // self.stall_warn_s)
        if k >= 1 and k > self._wd_warned:
            self._wd_warned = k
            return (f"STALL: tick #{self.tick_no} has been running {el:.1f}s (> {self.stall_warn_s:g}s), "
                    f"blocked in phase={self.phase}")
        return None

    # ---------------- poll
    def tick(self):
        self.tick_no += 1
        self.tick_started = time.monotonic()
        self._wd_warned = 0
        self.phase, self.phase_t0, self.phase_times = "load_positions", self.tick_started, {}
        try:
            return self._tick()
        finally:
            self.set_phase("idle")
            self.tick_started = None

    def _tick(self):
        now = self.clock()
        now_s = iso(now)
        c = self.conn
        positions = [dict(r) for r in c.execute(
            "SELECT * FROM positions WHERE status='open' AND COALESCE(qty,0) > 0 ORDER BY id")]
        waiting = [r["mint"] for r in c.execute(
            "SELECT DISTINCT mint FROM waiting_mints WHERE state='waiting'")]
        mints = list(dict.fromkeys([p["mint"] for p in positions] + waiting))
        summary = {"ts": now_s, "open": len(positions), "waiting": len(waiting), "fetch": None,
                   "triggers": [], "db_locked": 0}
        if not mints:
            summary["fetch"] = "skipped: nothing open or waiting"
            self._stale_safe(positions, {}, now, summary)
            self._night_loss_safe(now, summary)
            return summary

        self.tick_hel = {}
        for p_ in positions:  # price source #1: helius_prices (cheap local read; table is optional)
            try:
                hi = self.hreader.poll(p_["mint"], now)
            except Exception:
                hi = None
            if hi:
                self.tick_hel[p_["mint"]] = hi
        pairs, fetch_err = None, None
        self.set_phase("dex_fetch")
        try:
            pairs = call_with_deadline(self.fetch, (mints,), self.dex_deadline_s, "dex")
            summary["fetch"] = f"ok: {len(pairs)} pairs for {len(mints)} mints"
        except Exception as e:  # never invent a price on failure
            fetch_err = f"{type(e).__name__}: {e}"[:300]
            summary["fetch"] = "error: " + fetch_err
            log.warning("dexscreener fetch failed: %s", fetch_err)

        self.dex_fetched_mono = self.mono()
        pos_pool = {p["mint"]: p.get("pool") for p in positions}
        chosen = {}
        if pairs is not None:
            for m in mints:
                p = best_pair(pairs, m, pos_pool.get(m))
                if p is not None and fnum(p.get("priceUsd")) is not None:
                    chosen[m] = p
            self.set_phase("price_write")
            try:  # one short write transaction; if the db is locked, rules below still run on in-memory prices
                c.execute("BEGIN IMMEDIATE")
                try:
                    for m, p in chosen.items():
                        c.execute(
                            "INSERT INTO prices(mint,pool,price_usd,liquidity_usd,volume_h1,volume_m5,price_change_h1,ts,raw,source)"
                            " VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (m, p.get("pairAddress"), fnum(p.get("priceUsd")),
                             fnum((p.get("liquidity") or {}).get("usd")),
                             fnum((p.get("volume") or {}).get("h1")),
                             fnum((p.get("volume") or {}).get("m5")),
                             fnum((p.get("priceChange") or {}).get("h1")),
                             now_s, json.dumps(p, separators=(",", ":")), "risk"))
                    c.execute("COMMIT")
                except BaseException:
                    c.execute("ROLLBACK")
                    raise
            except sqlite3.OperationalError as e:
                summary["db_locked"] += 1
                log.warning("db busy while writing prices (%s): skipped this tick's price rows, rules still run", e)

        for pos in positions:
            self.set_phase(f"check:{pos.get('symbol') or pos['mint'][:6]}")
            try:
                t = self.check_position(pos, chosen.get(pos["mint"]), fetch_err, now, hel=self.tick_hel.get(pos["mint"]))
            except sqlite3.OperationalError as e:  # locked: the same rule fires again next tick (price persists)
                summary["db_locked"] += 1
                log.warning("db busy during checks for %s (%s): retrying next tick", pos.get("symbol"), e)
                continue
            if t:
                summary["triggers"].append(t)
        summary["price_src"] = {p_.get("symbol") or p_["mint"][:6]: self.last_price_src.get(p_["id"]) for p_ in positions}
        self._stale_safe(positions, chosen, now, summary)
        self._night_loss_safe(now, summary)
        return summary

    # ---------------- stale-price ALERT (Trevor-approved): alert only, never queues a sell
    def reset_stale_clock(self):
        """After a CLOCK JUMP (VM freeze/resume) measure staleness from the resume, not from before the freeze."""
        t = self.mono()
        for m in self.fresh_dex:
            self.fresh_dex[m] = t
        for m in self.fresh_helius:
            self.fresh_helius[m] = t
        self.hreader.reset()  # helius ages are re-measured against the post-freeze wall clock
        self.tick_hel = {}
        self.stale_alerted.clear()

    def _stale_safe(self, positions, chosen, now, summary):
        self.set_phase("stale_check")
        try:
            summary["stale"] = self.check_stale(positions, chosen, now)
        except Exception:  # the alert must never take down a tick
            log.exception("stale-price check failed (ignored; sells unaffected)")

    def check_stale(self, positions, chosen, now):
        """One call per tick. Fresh = a successful DexScreener price this tick, or a new helius_prices row < 10s old.
        More than stale_price_s [30] monotonic seconds without either -> ONE alert per stale episode (log WARNING,
        risk_events.jsonl line, risk_events row, activity, push). Re-arms only after a fresh price. Never sells."""
        limit = self.setting("stale_price_s", float, STALE_PRICE_S)
        t = self.mono()
        open_mints = {p["mint"] for p in positions}
        for d in (self.fresh_dex, self.fresh_helius):
            for m in [m for m in d if m not in open_mints]:
                del d[m]
        self.stale_alerted &= open_mints
        alerts = []
        for pos in positions:
            m = pos["mint"]
            self.fresh_dex.setdefault(m, t)  # first sight: grace of `limit`s measured from now (restart / new buy)
            if m in chosen:
                self.fresh_dex[m] = t
            hi = self.tick_hel.get(m)
            if hi and hi.get("new"):  # a NEW fresh helius_prices row is evidence of a fresh price (keepalives count)
                self.fresh_helius[m] = t
            last = max(self.fresh_dex[m], self.fresh_helius.get(m, float("-inf")))
            age = t - last
            if age <= limit:
                self.stale_alerted.discard(m)  # a fresh price ends the episode: next staleness alerts again
                continue
            if limit <= 0 or m in self.stale_alerted:
                continue
            if self._stale_alert(pos, age, limit, t, now):
                self.stale_alerted.add(m)
                alerts.append(m)
        return {"alerts": alerts}

    def _stale_alert(self, pos, age, limit, t, now):
        c = self.conn
        pid, mint = pos["id"], pos["mint"]
        sym = pos.get("symbol") or mint[:6]
        now_s = iso(now)
        hl = self.fresh_helius.get(mint)
        out = {"bot": "risk", "stage": "alert", "reason": "stale price", "position_id": pid, "mint": mint, "symbol": sym,
               "stale_s": round(age, 1), "threshold_s": limit, "sell_queued": False,
               "last_price_usd": fnum(pos.get("last_price_usd")),
               "sources": {"dexscreener_last_ok_s_ago": round(t - self.fresh_dex[mint], 1),
                           "helius_last_fresh_s_ago": None if hl is None else round(t - hl, 1)},
               "no_price_streak": int(pos.get("no_price_streak") or 0),
               "link": S.DESK_URL, "ts": now_s}
        msg = f"STALE PRICE: {sym} has had no fresh price for {age:.0f}s (alert only, no sell)"
        try:  # one transaction: all three or none (retry next tick; never a half-written alert)
            c.execute("BEGIN IMMEDIATE")
            try:
                c.execute("INSERT INTO risk_events(ts,mint,reason,payload) VALUES(?,?,?,?)",
                          (now_s, mint, "stale price", db.jdump(out)))
                S.add_activity(c, "Risk", "warn", f"{msg} / Risk • {S.ct_label(now_s)}", symbol=sym, mint=mint,
                               reason="stale price", payload={"stale_s": out["stale_s"]}, ts=now_s)
                bus.push("risk_stale_price", msg, sender="risk",
                         payload={"reason": "stale price", "mint": mint, "position_id": pid, "json": out,
                                  "button": {"label": "FOMO", "url": S.DESK_URL}}, conn=c)
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        except sqlite3.OperationalError as e:
            log.warning("STALE PRICE %s: db busy, alert retried next tick (%s)", sym, e)
            return False
        try:
            with open(self.events_path, "a") as f:
                f.write(json.dumps(out, default=str) + "\n")
        except OSError as e:
            log.warning("could not append %s: %s", self.events_path, e)
        log.warning("STALE PRICE %s: no fresh price for %.1fs (> %gs). ALERT ONLY: no sell queued; the 'no price' "
                    "rule is unchanged (%s polls)", sym, age, limit, self.setting("no_price_polls", int, 12))
        return True

    def _night_loss_safe(self, now, summary):
        self.set_phase("night_loss")
        try:
            self.check_night_loss(now)
        except sqlite3.OperationalError as e:
            summary["db_locked"] = summary.get("db_locked", 0) + 1
            log.warning("db busy during night-loss check (%s): retrying next tick", e)

    # ---------------- rules for one position
    def check_position(self, pos, pair, fetch_err, now, hel=None):
        c = self.conn
        pid, mint = pos["id"], pos["mint"]
        sym = pos.get("symbol") or mint[:6]
        entry = fnum(pos.get("entry_price"))
        qty = fnum(pos.get("qty"))
        checks = {}
        dex_price = fnum(pair.get("priceUsd")) if pair else None
        # price for EVERY rule (stop, dead money, peak, P/L): a fresh (<10s) Helius price, else DexScreener
        if hel and self.setting("price_prefer_helius", int, 1):
            price, src, src_age = hel["price"], "helius", hel["age_s"]
        elif dex_price is not None:
            price, src = dex_price, "dexscreener"
            src_age = round(max(0.0, self.mono() - self.dex_fetched_mono), 2) if self.dex_fetched_mono is not None else None
        else:
            price, src, src_age = None, None, None
        self.last_price_src[pid] = src
        price_src = {"source": src, "age_s": src_age, "helius_price": hel["price"] if hel else None,
                     "helius_age_s": hel["age_s"] if hel else None, "dex_price": dex_price,
                     "diff_pct": (round((hel["price"] / dex_price - 1) * 100, 3) if hel and dex_price else None)}
        liq = fnum((pair.get("liquidity") or {}).get("usd")) if pair else None
        vol_m5 = fnum((pair.get("volume") or {}).get("m5")) if pair else None
        prev_liq = fnum(pos.get("last_liq_usd"))

        # no-price streak
        if price is None:
            streak = int(pos.get("no_price_streak") or 0) + 1
            checks["price"] = "missing: " + (fetch_err or "no pair/price on DexScreener")
        else:
            streak = 0
            checks["price"] = "ok"
        checks["price_source"] = price_src
        c.execute("UPDATE positions SET no_price_streak=?, last_poll_ts=? WHERE id=?", (streak, iso(now), pid))

        # stop line: set at buy, only tightens
        stop_line = S.tighten_stop(c, pid, entry, fnum(pos.get("stop_line")))
        if entry is None:
            checks["entry"] = "missing entry_price: stop/dead-money/P&L unavailable"

        peak = fnum(pos.get("peak"))
        if price is not None:
            new_peak = max(peak or entry or price, price)
            if peak is None or new_peak > peak:
                c.execute("UPDATE positions SET peak=? WHERE id=?", (new_peak, pid))
            peak = new_peak
            c.execute("UPDATE positions SET last_price_usd=? WHERE id=?", (price, pid))

        reason = None
        # 1 stop
        if price is not None and stop_line is not None:
            hit = price <= stop_line
            checks["stop"] = {"hit": hit, "stop_line": stop_line, "fire_pct": S.fire_stop_pct(c)}
            if hit:
                reason = "stop"
        else:
            checks["stop"] = "unavailable"
        # 2 dead money
        if reason is None:
            try:
                age_h = (now - db.iso_to_dt(pos["opened_at"])).total_seconds() / 3600
            except Exception:
                age_h = None
            hours = self.setting("dead_money_hours", float, 3)
            gain = self.setting("dead_money_min_gain_pct", float, 0.05)
            if price is not None and entry is not None and age_h is not None:
                hit = age_h >= hours and price < entry * (1 + gain)
                checks["dead_money"] = {"hit": hit, "age_h": round(age_h, 3)}
                if hit:
                    reason = "dead money"
            else:
                checks["dead_money"] = "unavailable"
        # 3 pulled
        if reason is None:
            drop_lim = self.setting("pulled_liq_drop_pct", float, 0.80)
            if liq is not None:
                drop = (1 - liq / prev_liq) if prev_liq and prev_liq > 0 else None
                hit = liq == 0 or (drop is not None and drop > drop_lim)
                checks["pulled"] = {"hit": hit, "liq_usd": liq, "prev_liq_usd": prev_liq,
                                    "drop_pct": None if drop is None else round(drop * 100, 2)}
                if hit:
                    reason = "pulled"
            else:
                checks["pulled"] = "unavailable"
        if hel and hel.get("liq_usd") is not None:  # comparison only: the pulled rule above still acts on DexScreener
            checks["liquidity_compare"] = {"dex_usd": liq, "helius_usd": round(hel["liq_usd"], 2), "acted_on": "dexscreener",
                                           "diff_pct": None if not liq else round((hel["liq_usd"] / liq - 1) * 100, 2)}
            tm = self.mono()
            if tm - self.liq_logged.get(mint, -1e9) >= 60:
                self.liq_logged[mint] = tm
                log.info("%s: liquidity compare dex=%s helius=%.0f | price helius=%s dex=%s", sym, liq, hel["liq_usd"],
                         hel["price"], dex_price)
        if liq is not None:
            c.execute("UPDATE positions SET last_liq_usd=? WHERE id=?", (liq, pid))
        # 4 dev dumping (every 60s)
        if reason is None:
            res = self.slow_check("dev", pos, now)
            if isinstance(res, dict) and res.get("hit"):
                reason = "dev dumping"
        checks["dev"] = self.last_checks.get(pid, {}).get("dev", "not yet checked")
        # 5 FOMO warns (every 60s)
        if reason is None:
            res = self.slow_check("warn", pos, now)
            if isinstance(res, dict) and res.get("selling_disabled"):
                bus.push("fomo_selling_off", f"FOMO turned selling off for {sym}", sender="risk",
                         payload={"mint": mint, "position_id": pid, "warnings": res.get("raw"),
                                  "button": {"label": "FOMO", "url": S.DESK_URL}}, conn=c)
                S.add_activity(c, "Risk", "warn", f"FOMO turned selling off for {sym} / Risk • {S.ct_label()}",
                               symbol=sym, mint=mint, reason="FOMO warns")
                reason = "FOMO warns"
        checks["fomo_warnings"] = self.last_checks.get(pid, {}).get("fomo_warnings", "not yet checked")
        # edge: no price N polls
        n = self.setting("no_price_polls", int, 12)
        checks["no_price_streak"] = streak
        if reason is None and streak >= n:
            reason = "no price"

        if reason is None:
            return None
        return self.trigger(pos, reason, price, liq, prev_liq, vol_m5, stop_line, peak, checks, pair, now,
                            price_src=price_src)

    def _due(self, table, pid, now, key):
        iv = self.setting(key, float, 60)
        last = table.get(pid)
        if last is None or (now - last).total_seconds() >= iv:
            table[pid] = now
            return True
        return False

    # ---------------- 60s checks: network part never runs inside the 5s loop when background=True
    def slow_check(self, kind, pos, now):
        """kind 'dev' | 'warn'. Returns a fresh result to act on this tick, or None (not due / still running).
        The latest result is always kept in self.last_checks for the JSON output."""
        pid = pos["id"]
        table = self.last_dev if kind == "dev" else self.last_warn
        ikey = "dev_check_interval_s" if kind == "dev" else "warnings_check_interval_s"
        slot = "dev" if kind == "dev" else "fomo_warnings"
        cache = self.last_checks.setdefault(pid, {})
        if not self.background:  # inline (unit tests): identical logic, same thread
            if not self._due(table, pid, now, ikey):
                return None
            res = self._slow_apply(kind, pos, self._slow_fetch(kind, dict(pos), now), now)
            cache[slot] = res
            return res
        job = self.jobs.get((pid, kind))
        if job is not None:
            if job["done"].is_set():
                del self.jobs[(pid, kind)]
                res = self._slow_apply(kind, pos, job["box"]["res"], now)
                cache[slot] = res
                return res
            if time.monotonic() - job["t0"] > self.slow_deadline_s:
                del self.jobs[(pid, kind)]
                _abandoned.setdefault("slow", []).append(job["thread"])
                res = f"unavailable: {kind} check timed out after {self.slow_deadline_s:g}s (worker abandoned)"
                log.warning("%s: %s", pos.get("symbol") or pos["mint"][:6], res)
                cache[slot] = res
                return res
            return None
        if self._due(table, pid, now, ikey):
            if abandoned_alive("slow") >= MAX_ABANDONED:
                cache[slot] = f"unavailable: {kind} check skipped, {MAX_ABANDONED} earlier workers still hung"
                return None
            done, box = threading.Event(), {}
            snap = dict(pos)

            def work():
                try:
                    box["res"] = self._slow_fetch(kind, snap, now)
                except BaseException as e:  # noqa: BLE001
                    box["res"] = {"unavail": f"unavailable: {kind} worker failed ({type(e).__name__})"}
                finally:
                    done.set()
            th = threading.Thread(target=work, daemon=True, name=f"risk-{kind}-{pid}")
            self.jobs[(pid, kind)] = {"t0": time.monotonic(), "done": done, "thread": th, "box": box}
            th.start()
        return None

    def _slow_fetch(self, kind, pos, now):
        """NETWORK ONLY (no db access): safe to run in a worker thread."""
        if kind == "dev":
            return self._dev_fetch(pos, now)
        return {"warn": self.check_warnings(pos["mint"])}

    def _slow_apply(self, kind, pos, fetched, now):
        if kind == "dev":
            return self._dev_apply(pos, fetched, now)
        return fetched["warn"]

    def _dev_fetch(self, pos, now):
        mint = pos["mint"]
        creator = pos.get("creator")
        if not creator:
            try:
                meta = json.loads(pos.get("meta") or "{}")
            except ValueError:
                meta = {}
            creator = meta.get("creator")
        looked_up = False
        if not creator:
            miss = self.creator_miss.get(mint)
            if miss and (now - miss).total_seconds() < 600:
                return {"unavail": "unavailable: creator unknown (lookup retried every 10 min)"}
            try:
                creator = self.creator_lookup(mint)
            except Exception as e:
                self.creator_miss[mint] = now
                return {"unavail": f"unavailable: creator lookup failed ({type(e).__name__})"}
            if not creator:
                self.creator_miss[mint] = now
                return {"unavail": "unavailable: creator unknown"}
            looked_up = True
        try:
            bal = self.creator_balance(creator, mint)
        except Exception as e:
            return {"unavail": f"unavailable: RPC failed ({type(e).__name__}: {str(e)[:80]})",
                    "creator": creator, "looked_up": looked_up}
        return {"creator": creator, "bal": bal, "looked_up": looked_up}

    def _dev_apply(self, pos, f, now):
        """Main-thread part: db writes + the comparison against the buy-time baseline."""
        c, pid = self.conn, pos["id"]
        creator = f.get("creator")
        if f.get("looked_up") and creator:
            c.execute("UPDATE positions SET creator=? WHERE id=?", (creator, pid))
        if "unavail" in f:
            return f["unavail"]
        bal = f["bal"]
        base = fnum(pos.get("creator_balance_at_buy"))
        if base is None:
            c.execute("UPDATE positions SET creator_balance_at_buy=?, creator_baseline_ts=? WHERE id=?",
                      (bal, iso(now), pid))
            pos["creator_balance_at_buy"] = bal
            return {"hit": False, "creator": creator, "balance": bal, "baseline": bal,
                    "note": "baseline recorded now (first reading since buy)"}
        if base <= 0:
            return {"hit": False, "creator": creator, "balance": bal, "baseline": base,
                    "note": "n/a: creator held 0 at baseline"}
        drop = 1 - bal / base
        lim = self.setting("dev_dump_pct", float, 0.50)
        return {"hit": drop > lim, "creator": creator, "balance": bal, "baseline": base,
                "drop_pct": round(drop * 100, 2)}

    def check_dev(self, pos, now):  # inline helper kept for callers/tests
        return self._dev_apply(pos, self._dev_fetch(dict(pos), now), now)

    def check_warnings(self, mint):
        try:
            res = self.warnings(mint)
        except Exception as e:
            return f"unavailable: warnings source failed ({type(e).__name__})"
        if res is None:
            return "unavailable: no FOMO token-warnings source configured"
        return res

    # ---------------- trigger: queue sell + JSON + activity + push
    def trigger(self, pos, reason, price, liq, prev_liq, vol_m5, stop_line, peak, checks, pair, now, price_src=None):
        c = self.conn
        pid, mint = pos["id"], pos["mint"]
        sym = pos.get("symbol") or mint[:6]
        entry, qty = fnum(pos.get("entry_price")), fnum(pos.get("qty"))
        if pos.get("sell_pending"):
            log.info("%s: %s again, exit lock held by click_queue #%s", sym, reason, pos["sell_pending"])
            return None
        bu = pos.get("sell_blocked_until")
        if bu and iso(now) < bu:
            log.warning("%s: %s but sells blocked until %s (clicker gave up) - POSITION UNGUARDED", sym, reason, bu)
            return None
        pnl_pct = pnl_usd = None
        if price is not None and entry:
            pnl_pct = (price / entry - 1) * 100
            pnl_usd = (price - entry) * qty if qty is not None else None
        now_s = iso(now)
        c.execute("BEGIN IMMEDIATE")
        try:
            cur_pos = c.execute("SELECT sell_pending, status, qty FROM positions WHERE id=?", (pid,)).fetchone()
            locked = cur_pos["sell_pending"]
            if locked:
                c.execute("ROLLBACK")
                log.info("%s: %s, exit lock already held by #%s", sym, reason, locked)
                return None
            if cur_pos["status"] != "open" or not (fnum(cur_pos["qty"]) or 0) > 0:
                c.execute("ROLLBACK")  # the other loop's sell already completed: never queue a second one
                log.info("%s: %s, but the position is already %s", sym, reason, cur_pos["status"])
                return None
            cur = c.execute(
                "INSERT INTO click_queue(ts,priority,kind,mint,symbol,position_id,side,pct,reason,status,actor,qty_at_enqueue)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (now_s, S.PRIO_RISK_SELL, "risk_sell", mint, sym, pid, "sell", 100, reason, "queued", "risk", qty))
            qid = cur.lastrowid
            S.acquire_exit_lock(c, pid, qid)
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        c.execute("UPDATE click_queue SET status='cancelled', result_json=? WHERE mint=? AND status='queued' "
                  "AND kind IN ('executor_tp','executor_buy')",
                  (db.jdump({"cancelled_by": "risk", "risk_queue_id": qid}), mint))
        link = S.DESK_URL
        out = {
            "bot": "risk", "order": f"risk-sell-{qid}", "queue_id": qid, "position_id": pid,
            "mint": mint, "symbol": sym, "side": "sell", "pct": 100, "status": "queued",
            "reason": reason,
            "prices": {"entry": entry, "price": price, "peak": peak, "stop_line": stop_line,
                       "liquidity_usd": liq, "liquidity_prev": prev_liq, "volume_m5": vol_m5,
                       "source": (price_src or {}).get("source"), "age_s": (price_src or {}).get("age_s"),
                       "helius_price": (price_src or {}).get("helius_price"), "dex_price": (price_src or {}).get("dex_price")},
            "pnl": {"pct": None if pnl_pct is None else round(pnl_pct, 2),
                    "usd": None if pnl_usd is None else round(pnl_usd, 2)},
            "checks": checks,
            "link": link,
            "pair_url": (pair or {}).get("url"),
            "ts": now_s,
        }
        c.execute("INSERT INTO risk_events(ts,mint,reason,payload) VALUES(?,?,?,?)", (now_s, mint, reason, db.jdump(out)))
        try:
            with open(self.events_path, "a") as f:
                f.write(json.dumps(out, default=str) + "\n")
        except OSError as e:
            log.warning("could not append %s: %s", self.events_path, e)
        if pnl_pct is not None and pnl_usd is not None:
            msg = f"Stopped {sym} • {pnl_pct:+.0f}% • {money_signed(pnl_usd)}".replace("+-", "-")
        else:
            msg = f"Stopped {sym} • P/L unknown • {reason}"
        bus.push("risk_stop", msg, sender="risk",
                 payload={"reason": reason, "queue_id": qid, "mint": mint, "json": out,
                          "button": {"label": "FOMO", "url": link}}, conn=c)
        S.add_activity(c, "Risk", "sell",
                       f"Queued Sell 100% {sym} / Risk • {S.ct_label(now_s)} / {reason}"
                       + (f" / {pnl_pct:+.1f}% {money_signed(pnl_usd)}" if pnl_usd is not None else ""),
                       symbol=sym, mint=mint, reason=reason, pct=100, usd=pnl_usd,
                       payload={"queue_id": qid}, ts=now_s)
        log.warning("TRIGGER %s %s -> click_queue #%s | %s", sym, reason, qid, msg)
        return out

    # ---------------- night loss -> Brain flag
    def night_reset(self, key):
        """desk_flags 'night_loss_reset' row for THIS night_key -> {"since_ts", "equity"}, else None.
        payload JSON: {"since_ts": "<ISO Z>", "session_start_equity": <float>}. Malformed rows are ignored."""
        r = self.conn.execute("SELECT night_key, payload FROM desk_flags WHERE key='night_loss_reset'").fetchone()
        if not r or r["night_key"] != key:
            return None
        try:
            pl = json.loads(r["payload"] or "{}")
            since, eq = str(pl["since_ts"]), float(pl["session_start_equity"])
        except (ValueError, KeyError, TypeError):
            log.warning("night_loss_reset row is malformed; ignored")
            return None
        if eq <= 0:
            return None
        return {"since_ts": since, "equity": eq}

    def check_night_loss(self, now):
        c = self.conn
        pct = self.setting("night_loss_stop_pct", float, None)
        if pct is None:
            return "unavailable: night_loss_stop_pct not set"
        start, end = night_window(now, self.setting("night_reset_hour", int, 12),
                                  self.setting("night_timezone", str, "UTC"))
        key = iso(start)
        row = c.execute("SELECT session_start_equity FROM paper_account WHERE id=1").fetchone()
        equity = fnum(row["session_start_equity"]) if row else None
        s, e = iso(start), iso(end)
        # Trevor-approved mid-night restart of the loss budget (desk_flags key 'night_loss_reset'): only applies to
        # the night it was written for; counts fills / open positions from since_ts and uses its own equity.
        reset = self.night_reset(key)
        if reset:
            s, equity = max(s, reset["since_ts"]), reset["equity"]
        if not equity or equity <= 0:
            return "unavailable: no session_start_equity yet"
        realized, realized_unknown = 0.0, 0
        db.ensure_fill_cost_columns(c)
        for r in c.execute(
            "SELECT qty, price, realized_pnl_usd, cost_basis_usd FROM paper_fills "
            "WHERE side='sell' AND ts>=? AND ts<?", (s, e)):
            if r["realized_pnl_usd"] is not None:
                realized += float(r["realized_pnl_usd"])
            elif r["cost_basis_usd"] is not None and r["price"] is not None and r["qty"] is not None:
                # same fallback as brain.night_pnl: frozen cost basis without a stored P/L
                realized += (float(r["price"]) - float(r["cost_basis_usd"])) * float(r["qty"])
            else:
                # both NULL: unknown — never re-derive from today's positions.entry_price
                realized_unknown += 1
        unrealized, unpriced = 0.0, 0
        for p in c.execute("SELECT * FROM positions WHERE status='open' AND COALESCE(qty,0)>0"):
            if reset and (p["opened_at"] or "") < reset["since_ts"]:
                continue  # opened before the reset: belongs to the old budget
            mark = db.latest_dex_price(c, p["mint"])
            if mark is None or p["entry_price"] is None:
                unpriced += 1
                continue
            unrealized += (mark - float(p["entry_price"])) * float(p["qty"])
        loss = max(0.0, -(realized + unrealized))
        limit = pct * equity
        if not (loss > 0 and loss >= limit):  # same side as Brain: stop at loss >= limit
            return {"hit": False, "loss": loss, "limit": limit, "realized": realized, "unrealized": unrealized,
                    "unpriced": unpriced, "realized_unknown": realized_unknown}
        flag = c.execute("SELECT night_key FROM desk_flags WHERE key='no_buys_tonight'").fetchone()
        if flag and flag["night_key"] == key:
            return {"hit": True, "already_flagged": True}
        payload = {"night_key": key, "loss_usd": round(loss, 2), "limit_usd": round(pct * equity, 2),
                   "session_start_equity": equity, "realized": round(realized, 2),
                   "unrealized": round(unrealized, 2), "unpriced_positions": unpriced,
                   "realized_unknown_fills": realized_unknown}
        if reset:
            payload["night_loss_reset_since_ts"] = reset["since_ts"]
        c.execute("INSERT INTO desk_flags(key,value,night_key,reason,set_by,set_at,payload) VALUES(?,?,?,?,?,?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value, night_key=excluded.night_key, "
                  "reason=excluded.reason, set_by=excluded.set_by, set_at=excluded.set_at, payload=excluded.payload",
                  ("no_buys_tonight", "1", key, "night loss", "risk", iso(now), db.jdump(payload)))
        bus.publish("bus.brain", {"type": "risk_no_buys_tonight", **payload}, sender="risk", conn=c)
        msg = f"No more buys tonight • night loss -${loss:,.2f} >= {pct*100:.0f}% of ${equity:,.2f}"
        bus.push("risk_night_stop", msg, sender="risk", payload=payload, conn=c)
        S.add_activity(c, "Risk", "flag", f"{msg} / Risk • {S.ct_label(iso(now))}", reason="night loss",
                       usd=-loss, payload=payload)
        out = {"bot": "risk", "reason": "night loss", "status": "flagged", "checks": payload,
               "link": S.DESK_URL, "ts": iso(now)}
        c.execute("INSERT INTO risk_events(ts,mint,reason,payload) VALUES(?,?,?,?)",
                  (iso(now), None, "night loss", db.jdump(out)))
        log.warning("NIGHT LOSS flag set: %s", msg)
        return {"hit": True, **payload}


# ---------------------------------------------------------------- fast stop-only loop (Helius prices, 1s)
FAST_STOP_S = 1.0


class FastStop:
    """Stop-only check every ~1s on FRESH (<10s) helius_prices rows. Own sqlite connection + thread, so it can never
    block the 5s loop. It fires the SAME 100% 'stop' sell as the main loop, through Guard.trigger (priority-100
    click_queue row + exit lock taken inside one BEGIN IMMEDIATE, status/qty re-read under the lock), so the main loop
    and this loop can never queue two sells for one position. Same fire line (stop_fire_pct [22], capped by
    risk_hard_stop_pct [25]); the line is max(stored stop_line, entry*(1-fire)): it only tightens. No other rule runs here."""
    def __init__(self, conn, events_path=EVENTS_PATH, clock=utcnow, mono=time.monotonic, wall=time.time):
        self.conn, self.clock, self.mono, self.wall = conn, clock, mono, wall
        self.g = Guard(conn, clock=clock, events_path=events_path, mono=mono)
        self.reader = HeliusReader(conn, mono)
        self.last_mono = self.last_wall = None
        self.ticks = self.fired = self.errors = 0
        self.last_step_mono = None
        self.last_error = None

    def status(self):
        return {"ticks": self.ticks, "fired": self.fired, "errors": self.errors, "last_error": self.last_error,
                "last_step_age_s": None if self.last_step_mono is None else round(self.mono() - self.last_step_mono, 2)}

    def step(self):
        """One pass. Returns the list of sell JSONs it queued."""
        m, w = self.mono(), self.wall()
        if self.last_mono is not None and (w - self.last_wall) - (m - self.last_mono) > 5.0:
            self.reader.reset()  # VM freeze / clock jump: re-measure helius row ages against the new wall clock
            log.warning("fast-stop: CLOCK JUMP (wall +%.1fs, monotonic +%.1fs): helius ages re-measured",
                        w - self.last_wall, m - self.last_mono)
        self.last_mono, self.last_wall = m, w
        self.ticks += 1
        self.last_step_mono = m
        c, g = self.conn, self.g
        if not g.setting("price_prefer_helius", int, 1) or not g.setting("fast_stop_enabled", int, 1):
            return []
        now = self.clock()
        out = []
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM positions WHERE status='open' AND COALESCE(qty,0) > 0 AND sell_pending IS NULL ORDER BY id")]
        for pos in rows:
            entry = fnum(pos.get("entry_price"))
            if entry is None:
                continue
            bu = pos.get("sell_blocked_until")
            if bu and iso(now) < bu:
                continue  # the clicker gave up; the main loop already logs that loudly
            hi = self.reader.poll(pos["mint"], now)
            if not hi:
                continue
            line = max(fnum(pos.get("stop_line")) or 0.0, entry * (1 - S.fire_stop_pct(c)))
            if hi["price"] > line:
                continue
            price_src = {"source": "helius", "age_s": hi["age_s"], "helius_price": hi["price"], "helius_age_s": hi["age_s"],
                         "dex_price": None, "diff_pct": None}
            checks = {"price": "ok", "price_source": price_src, "fast_stop": True,
                      "stop": {"hit": True, "stop_line": line, "fire_pct": S.fire_stop_pct(c), "loop": "fast (1s)"}}
            liq = fnum(pos.get("last_liq_usd"))
            t = g.trigger(pos, "stop", hi["price"], liq, liq, None, line, fnum(pos.get("peak")), checks, None, now,
                          price_src=price_src)
            if t:
                self.fired += 1
                log.warning("FAST STOP fired for %s at helius price %s (<= %s), age %.1fs", pos.get("symbol"),
                            hi["price"], line, hi["age_s"])
                out.append(t)
        return out


def start_fast_stop(stop_evt, events_path=EVENTS_PATH):
    """Daemon thread with its OWN connection. Any error is logged and the loop carries on; never touches the 5s loop."""
    holder = {}

    def loop():
        try:
            conn = db.connect()
            conn.execute(f"PRAGMA busy_timeout={GUARD_BUSY_MS}")
            fs = FastStop(conn, events_path=events_path)
            holder["fs"] = fs
        except Exception:
            log.exception("fast-stop could not start (main loop unaffected)")
            return
        while not stop_evt.is_set():
            t0 = time.monotonic()
            try:
                fs.step()
            except sqlite3.OperationalError as e:
                fs.errors += 1
                fs.last_error = str(e)[:120]
            except Exception as e:
                fs.errors += 1
                fs.last_error = f"{type(e).__name__}: {e}"[:120]
                log.exception("fast-stop step failed (continuing)")
            try:
                iv = db.get_setting(conn, "fast_stop_s", float, FAST_STOP_S)
            except Exception:
                iv = FAST_STOP_S
            stop_evt.wait(max(0.1, iv - (time.monotonic() - t0)))
        try:
            conn.close()
        except Exception:
            pass
    th = threading.Thread(target=loop, daemon=True, name="risk-fast-stop")
    th.start()
    th.holder = holder
    return th


# ---------------------------------------------------------------- loop
STOP = False


def _on_term(signum, _frame):
    global STOP
    STOP = True


def setup_logging():
    log.setLevel(logging.INFO)
    h = logging.FileHandler(LOG_PATH)
    h.setFormatter(logging.Formatter("%(asctime)sZ %(levelname)s %(message)s", "%Y-%m-%dT%H:%M:%S"))
    logging.Formatter.converter = time.gmtime
    log.addHandler(h)
    if sys.stdout.isatty():
        log.addHandler(logging.StreamHandler())


CLICKER_HB = os.path.join(HERE, "clicker_heartbeat.json")


def clicker_status(path=CLICKER_HB, now=None):
    try:
        with open(path) as fh:
            c = json.load(fh)
        age = ((now or utcnow()) - db.iso_to_dt(c["ts"])).total_seconds()
        c["age_s"] = round(age, 1)
        c["stale"] = age > 60
        return c
    except (OSError, ValueError, KeyError):
        return {"ok": False, "stale": True, "error": "no clicker heartbeat"}


def write_heartbeat(ok, summary, err, conn, path=HEARTBEAT_PATH, extra=None):
    """Written ONLY from the main loop, after a tick finishes. If the loop blocks, ts stops advancing and the
    external check (ts older than 60s) goes stale. The watchdog thread never writes this file.
    External check: alarm if ts is older than 60s or last_poll_ok is false."""
    try:
        mode = db.get_setting(conn, "mode", str)
    except sqlite3.OperationalError:
        mode = None  # db locked right now: still write the heartbeat, next tick fills it in
    hb = {"ts": iso(utcnow()), "pid": os.getpid(), "last_poll_ok": bool(ok),
          "mode": mode,
          "open": (summary or {}).get("open"), "fetch": (summary or {}).get("fetch"),
          "triggers": len((summary or {}).get("triggers") or []), "error": err, "db": db.DB_PATH}
    if extra:
        hb.update(extra)
    ck = clicker_status()
    hb["clicker"] = {k: ck.get(k) for k in ("ok", "ts", "pid", "age_s", "stale", "bridge_ok", "chrome_ok", "queued",
                                           "last_result", "error", "mode")}
    hb["all_ok"] = bool(ok) and bool(ck.get("ok")) and not ck.get("stale")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(hb, f)
    os.replace(tmp, path)


class LoopState:
    """Gap/duration bookkeeping for the main loop (measurable tick cadence without a log line per tick)."""
    def __init__(self):
        self.last_mono = None
        self.last_wall = None
        self.win_start = time.monotonic()
        self.n = 0
        self.max_gap = 0.0
        self.max_tick = 0.0
        self.last_tick_s = None
        self.last_gap_s = None


def start_watchdog(g, period=1.0, stop_evt=None):
    """Daemon thread: logs WARNING with the blocked phase when one tick runs > g.stall_warn_s. Log only."""
    stop_evt = stop_evt or threading.Event()

    def loop():
        while not stop_evt.wait(period):
            try:
                msg = g.watchdog_msg()
                if msg:
                    log.warning(msg)
            except Exception:  # never let the watchdog die
                log.exception("watchdog error")
    th = threading.Thread(target=loop, daemon=True, name="risk-watchdog")
    th.start()
    th.stop_evt = stop_evt
    return th


def loop_iteration(g, conn, st, hb_path=HEARTBEAT_PATH, log_every_s=60.0):
    """One pass of the main loop: tick, gap bookkeeping, per-minute stats, heartbeat. Returns seconds to sleep."""
    t0, w0 = time.monotonic(), time.time()
    gap = None
    if st.last_mono is not None:
        gap, wgap = t0 - st.last_mono, w0 - st.last_wall
        st.last_gap_s = gap
        st.max_gap = max(st.max_gap, wgap, gap)
        if wgap - gap > 5.0:
            log.warning("CLOCK JUMP: wall clock advanced %.1fs but monotonic only %.1fs since last tick: the box/VM "
                        "was paused or frozen (not a guard stall)", wgap, gap)
            g.reset_stale_clock()  # stale-price age is measured from the resume
        elif max(gap, wgap) > 10.0:
            log.warning("TICK GAP %.1fs between tick starts (monotonic %.1fs); slowest phase last tick: %s",
                        wgap, gap, g.slowest_phase())
    st.last_mono, st.last_wall = t0, w0
    ok, s, err = False, None, None
    try:
        s = g.tick()
        ok = not str(s.get("fetch") or "").startswith("error")
        if s["triggers"]:
            log.info("tick open=%s waiting=%s fetch=%s triggers=%s", s["open"], s["waiting"], s["fetch"],
                     [t["reason"] + ":" + t["symbol"] for t in s["triggers"]])
    except Exception as e:
        err = f"{type(e).__name__}: {e}"[:300]
        log.exception("tick failed (continuing; never pausing with positions open)")
    dur = time.monotonic() - t0
    st.last_tick_s = dur
    st.max_tick = max(st.max_tick, dur)
    st.n += 1
    if dur > g.stall_warn_s:
        log.warning("SLOW TICK: %.1fs (> %gs); slowest phase: %s", dur, g.stall_warn_s, g.slowest_phase())
    if time.monotonic() - st.win_start >= log_every_s:
        log.info("tick-stats last %.0fs: ticks=%d max_gap=%.1fs max_tick=%.2fs open=%s waiting=%s fetch=%s",
                 time.monotonic() - st.win_start, st.n, st.max_gap, st.max_tick,
                 (s or {}).get("open"), (s or {}).get("waiting"), (s or {}).get("fetch"))
        st.win_start, st.n, st.max_gap, st.max_tick = time.monotonic(), 0, 0.0, 0.0
    try:
        fs = getattr(g, "fast", None)
        fst = None
        if fs is not None:
            fobj = fs.holder.get("fs") if hasattr(fs, "holder") else fs
            fst = {"alive": fs.is_alive() if hasattr(fs, "is_alive") else True}
            if fobj is not None:
                fst.update(fobj.status())
        write_heartbeat(ok, s, err, conn, hb_path, extra={"tick_s": round(dur, 3),
                                                          "gap_s": None if gap is None else round(gap, 2),
                                                          "tick_no": g.tick_no,
                                                          "price_src": (s or {}).get("price_src"),
                                                          "fast_stop": fst})
    except Exception:
        log.exception("heartbeat write failed")
    try:
        poll = db.get_setting(conn, "risk_poll_s", float, 5)
    except sqlite3.OperationalError:
        poll = 5
    return max(0.2, poll - (time.monotonic() - t0))


def run():
    setup_logging()
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    conn = db.connect()
    conn.execute(f"PRAGMA busy_timeout={GUARD_BUSY_MS}")  # short: a locked db costs one tick, never half a minute
    g = Guard(conn, background=True)
    S.ensure_paper_mode(conn)
    log.info("risk guard start pid=%s db=%s mode=%s busy_timeout=%dms dex_deadline=%gs slow_deadline=%gs stall_warn=%gs",
             os.getpid(), db.DB_PATH, db.get_setting(conn, "mode", str), GUARD_BUSY_MS, g.dex_deadline_s,
             g.slow_deadline_s, g.stall_warn_s)
    start_watchdog(g)
    g.fast = start_fast_stop(threading.Event())
    st = LoopState()
    while not STOP:
        time.sleep(loop_iteration(g, conn, st))
    n = conn.execute("SELECT COUNT(*) FROM positions WHERE status='open' AND COALESCE(qty,0)>0").fetchone()[0]
    if n:
        bus.push("risk_stopped", f"Risk guard stopped with {n} open position(s) — positions are UNGUARDED",
                 sender="risk", conn=conn)
        log.error("stopped with %s open positions (unguarded)", n)
    log.info("risk guard exit")


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "run"
    if cmd == "run":
        run()
    elif cmd == "once":
        conn = db.connect()
        print(json.dumps(Guard(conn).tick(), indent=2, default=str))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
