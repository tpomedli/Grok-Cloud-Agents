#!/usr/bin/env python3
"""Executor — bot 4 of 5 on the FOMO Overnight Desk.  PAPER MODE ONLY.

Consumes Brain's sized orders on bus.executor, waits for a dip entry, re-checks, then records a
paper buy; on open positions it takes profit (50% at entry*tp_multiple) and trails (100% at
peak*(1-trail_pct)) once tp_done.  Never picks a coin, never changes a size, never a 2nd buy on an
open mint, never averages down, never re-clicks an unverified order.

No browser, no wallet, no swap, no HTTP.  Fills go through desk_bridge.do_buy / do_sell IN-PROCESS
(the same code the desk tab's Buy / Sell 50% / Sell 100% buttons call), which wrap
db.paper_fill(...) and also keep peak / stop_line / tp_done / exit lock / dip_entry_waits /
activity_log / pushes consistent with what Risk expects.  Dip-wait polls, high10 history, and pre-buy price re-checks prefer desk.db `helius_prices`
(written by Risk's helius_feed; Executor never calls the Helius API or reads the key) when a row
is fresh (< helius_max_age_s). Otherwise they fall back to desk.db `prices` (DexScreener; Risk
every 5s for open + waiting mints, Scanner every 60s) with the existing freshness rules.
Liquidity checks stay on DexScreener. high10 is a merged per-timestamp series that prefers
Helius, so a source switch does not trip the 30s gap rule.

Refuses to run (exit 3 with a log line) unless settings.mode == 'paper' and FOMO_MODE (if set) is
paper.  Re-checks mode every tick and exits 3 if it changes.

State (restart-safe): table executor_orders keyed by bus id (original dip deadline is stored, so a
restart/box-sleep resumes the same deadline).  Output JSON per decision: table executor_events +
logs/executor.log.  A bus message is acked only after its order is filled or skipped.

CLI:  python3 executor.py {init|once|run|status}
"""
import argparse
import json
import logging
import logging.handlers
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

DESK_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DESK_DIR)
sys.path.insert(0, os.path.join(DESK_DIR, "risk"))

import db  # noqa: E402
import bus  # noqa: E402

SENDER = CONSUMER = "executor"
TOPIC_IN = "bus.executor"
LOG_PATH = os.environ.get("FOMO_EXECUTOR_LOG", os.path.join(DESK_DIR, "logs", "executor.log"))
EXIT_NOT_PAPER = 3
log = logging.getLogger("executor")

EXECUTOR_SETTINGS = {
    "dip_wait_min": ("30", "SPECIFIED [30] Executor: minutes a Brain order waits for a dip entry (from Executor receipt)"),
    "dip_pct": ("0.15", "SPECIFIED [15%] Executor: buy only when price < high10*(1-dip_pct)"),
    "crash_pct": ("0.35", "SPECIFIED [35%] Executor: deeper than this under high10 = crash, skip"),
    "dip_sell_buy_ratio": ("1.5", "SPECIFIED [1.5x] Executor: buy only if sells5m <= ratio*buys5m"),
    "high10_window_min": ("10", "SPECIFIED [10] Executor: high10 lookback, minutes"),
    "recheck_liq_drop_pct": ("0.20", "SPECIFIED [20%] Executor re-check: skip if liquidity down more than this vs Scanner"),
    "recheck_price_run_pct": ("0.15", "SPECIFIED [15%] Executor re-check: skip if price up more than this vs Analyst"),
    "recheck_price_down_pct": ("0.15", "SPECIFIED [15%] Executor re-check: skip if price down this much or more vs Analyst pass price. Approved by Trevor at 4:18 AM CT on 11/28/2026."),
    "recheck_liq_down_vs_analyst_pct": ("0.10", "SPECIFIED [10%] Executor re-check: skip if liquidity down this much or more vs Analyst liquidity. Approved by Trevor at 4:18 AM CT on 11/28/2026."),
    "recheck_price_down_on_dip": ("0", "SPECIFIED [0] Executor: apply price-down-vs-Analyst re-check on dip-entry buys (0=no, 1=yes). Approved by Trevor at 4:54 AM CT on 11/28/2026 (option A): off for dip buys, because a 15% dip under high10 is usually also >=15% under the Analyst pass price."),
    "high10_hold_s": ("120", "Executor spike filter: a price only counts toward high10 if it held (every poll in a window this long was at or above it). 0 = raw max tick"),
    "high10_max_gap_s": ("30", "Executor spike filter: max gap between price rows inside a hold window (box sleep / missing polls break the window)"),
    "executor_poll_s": ("5", "Executor loop interval (matches Risk's 5s poll)"),
    "executor_price_max_age_s": ("90", "Executor: a db price older than this is stale -> wait, never act on it"),
    "executor_use_helius_prices": ("1", "SPECIFIED [1] Executor: use helius_prices (written by Risk's helius_feed) for dip-wait polls, high10 history, and pre-buy price re-checks when a row is fresh. Liquidity stays on DexScreener. Executor never calls the Helius API or reads the key. Trevor 5:16 AM CT 11/28/2026: use helius for everything."),
    "helius_max_age_s": ("10", "SPECIFIED [10] Executor: a helius_prices row is used as the current price only while younger than this many seconds (under 10s). Older or missing rows fall back to DexScreener. Trevor 5:16 AM CT 11/28/2026."),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS executor_orders (
  bus_id       INTEGER PRIMARY KEY,           -- bus.executor message id (idempotency key)
  mint         TEXT NOT NULL,
  symbol       TEXT,
  pool         TEXT,
  size_usd     REAL NOT NULL,                 -- Brain's locked size; never changed
  received_at  TEXT NOT NULL,                 -- dip wait starts here
  deadline     TEXT NOT NULL,                 -- received_at + dip_wait_min (survives restarts)
  status       TEXT NOT NULL DEFAULT 'waiting', -- waiting | filling | filled | skipped
  reason       TEXT,
  last_price   REAL,
  last_high10  REAL,
  last_poll_at TEXT,
  decided_at   TEXT,
  acked_at     TEXT,
  output       TEXT,                          -- final output JSON
  updated_at   TEXT
);
CREATE INDEX IF NOT EXISTS ix_executor_orders_status ON executor_orders(status);
CREATE TABLE IF NOT EXISTS executor_events (   -- every Executor output JSON (buy / skip / tp / trail)
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  ts       TEXT NOT NULL,
  bus_id   INTEGER,
  mint     TEXT,
  side     TEXT,
  status   TEXT,
  reason   TEXT,
  payload  TEXT NOT NULL
);
"""

TERMINAL = ("filled", "skipped")


# ---------------------------------------------------------------- helpers
def setup_logging():
    os.makedirs(os.path.dirname(LOG_PATH) or ".", exist_ok=True)
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    fh = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=5_000_000, backupCount=3)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(fh)
    if sys.stdout.isatty():
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(sh)


def fnum(x):
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def first_num(*vals):
    """First parseable number, including 0.0.  None/'' are skipped; 0 is not treated as missing."""
    for v in vals:
        if v is None or v == "":
            continue
        n = fnum(v)
        if n is not None:
            return n
    return None


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utcnow():
    return datetime.now(timezone.utc)


def paper_guard(conn):
    """(ok, why). Paper only: settings.mode must literally be paper AND FOMO_MODE, if set, must be paper."""
    setting = (db.get_setting(conn, "mode", str, "") or "").strip().lower()
    env = os.environ.get("FOMO_MODE")
    if setting != "paper":
        return False, f"settings.mode={setting!r} (need 'paper')"
    if env is not None and env.strip().lower() != "paper":
        return False, f"FOMO_MODE={env!r} (need paper)"
    if not db.is_paper_mode(conn):
        return False, "db.is_paper_mode() is False"
    return True, "paper"


def init_executor(conn):
    import desk_schema as S
    S.ensure_schema(conn)  # additive; idempotent (click_queue, activity_log, positions cols)
    conn.executescript(SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(executor_orders)")}
    if "analyst" not in have:  # Brain's analyst pass-through, stored for restart-safe re-checks
        conn.execute("ALTER TABLE executor_orders ADD COLUMN analyst TEXT")
    for k, (v, d) in EXECUTOR_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO settings(key,value,description,updated_at) VALUES(?,?,?,?)",
                     (k, v, d, db.now_iso()))


def cfg(conn):
    g = lambda k, d: db.get_setting(conn, k, float, d)  # noqa: E731
    return {
        "dip_wait_min": g("dip_wait_min", 30.0), "dip_pct": g("dip_pct", 0.15), "crash_pct": g("crash_pct", 0.35),
        "ratio": g("dip_sell_buy_ratio", 1.5), "high10_min": g("high10_window_min", 10.0),
        "liq_drop": g("recheck_liq_drop_pct", 0.20), "price_run": g("recheck_price_run_pct", 0.15),
        "price_down": g("recheck_price_down_pct", 0.15), "liq_down_analyst": g("recheck_liq_down_vs_analyst_pct", 0.10),
        "price_down_on_dip": g("recheck_price_down_on_dip", 0.0),
        "hold_s": g("high10_hold_s", 120.0), "max_gap_s": g("high10_max_gap_s", 30.0),
        "poll_s": g("executor_poll_s", 5.0), "max_age_s": g("executor_price_max_age_s", 90.0),
        "use_helius": g("executor_use_helius_prices", 1.0), "helius_max_age_s": g("helius_max_age_s", 10.0),
        "tp_multiple": g("tp_multiple", 2.0), "trail_pct": g("trail_pct", 0.40),
    }


# ---------------------------------------------------------------- pure decision logic (tested)
def dip_decision(price, high10, buys5m, sells5m, now, deadline, c):
    """-> (action, reason) with action in {'buy','wait','skip'}.
    Order: timeout -> crash -> dip+flow -> wait."""
    if now >= deadline:
        return "skip", "no dip"
    if price is None or high10 is None or high10 <= 0:
        return "wait", "no price or no sustained high10 yet (spike filter needs continuous history)"
    drop = 1.0 - price / high10
    if drop > c["crash_pct"]:
        return "skip", f"crash -{drop * 100:.0f}%"
    if price < high10 * (1.0 - c["dip_pct"]):
        if buys5m is None or sells5m is None:
            return "wait", f"dip -{drop * 100:.1f}% but txns5m unavailable"
        if sells5m <= c["ratio"] * buys5m:
            return "buy", f"dip -{drop * 100:.1f}% under high10, sells5m {sells5m} <= {c['ratio']}x buys5m {buys5m}"
        return "wait", f"dip -{drop * 100:.1f}% but sells5m {sells5m} > {c['ratio']}x buys5m {buys5m}"
    return "wait", f"no dip yet ({-drop * 100:+.1f}% vs high10)" if drop < 0 else f"no dip yet (-{drop * 100:.1f}% vs high10)"


def sustained_high(rows, hold_s, max_gap_s):
    """Spike-proof high10. rows = [(ts_datetime, price)] oldest first, already limited to the high10 window.
    A price level counts only if it HELD: for some window of >= hold_s seconds (covered by rows, no gap > max_gap_s)
    every row was at or above it.  Result = max over windows of (min price in window), i.e. the highest level the
    coin sat at or above for hold_s.  hold_s <= 0 -> plain max.  None = not enough continuous history yet (caller
    waits; never guesses)."""
    rows = [(t, p) for t, p in rows if p is not None and p > 0]
    if not rows:
        return None
    if hold_s <= 0:
        return max(p for _, p in rows)
    best = None
    for i in range(len(rows)):
        ti = rows[i][0]
        j = i
        while j > 0 and (ti - rows[j - 1][0]).total_seconds() <= hold_s:
            j -= 1
        win = rows[j:i + 1]
        if (ti - win[0][0]).total_seconds() < hold_s - max_gap_s:
            continue  # window not long enough yet
        if any((win[k + 1][0] - win[k][0]).total_seconds() > max_gap_s for k in range(len(win) - 1)):
            continue  # hole in the data (box sleep / missed polls): do not assume the price held
        lvl = min(p for _, p in win)
        best = lvl if best is None else max(best, lvl)
    return best


def warnings_status(w):
    """-> (selling_off: bool, check_text).
    token_warnings shape: {buying, selling, disableSelling, source, risks}.
    The three booleans are null until FOMO /coin is wired (RugCheck risks may still be present).
    disableSelling is True, or selling/buying is False -> skip 'FOMO: selling off'.
    All three null / missing object -> unavailable (do not treat as ok, do not skip on risks alone).
    0 is not involved here; booleans only.
    """
    if not isinstance(w, dict):
        return False, "unavailable: no FOMO tokenWarnings source configured"
    buying, selling, disable = w.get("buying"), w.get("selling"), w.get("disableSelling")
    off = (selling is False) or (buying is False) or (disable is True)
    known = any(v is True or v is False for v in (buying, selling, disable))
    src = w.get("source") or "unknown"
    extra = ""
    if w.get("risks"):
        extra = f"; rugcheck risks={len(w['risks'])} (logged only, not a FOMO selling flag)"
    if off:
        return True, f"FAIL: selling/buying off or disableSelling (source={src}, buying={buying}, selling={selling}, disableSelling={disable}){extra}"
    if not known:
        return False, f"unavailable: tokenWarnings booleans are null (source={src}; FOMO /coin not wired){extra}"
    return False, f"ok: source={src} buying={buying} selling={selling} disableSelling={disable}{extra}"


def recheck(ctx, c):
    """Pre-buy re-check. ctx keys (None = unavailable, 0.0 is a real number): size_usd, liq_now, scanner_liq,
    analyst_liq_usd, price_now, analyst_price, free_cash, warnings (dict or None), creator_now, creator_at_analyst
    (+ optional creator_at_analyst_ts), already_open, dip_buy.
    -> (skip_reason or None, checks dict).  Unavailable data is logged as unavailable, never invented.
    Downside re-check (Trevor, 4:18 AM CT 11/28/2026): price down >= price_down vs Analyst, or liquidity
    down >= liq_down_analyst vs Analyst liquidity, skips. None/missing Analyst baseline does not block.
    Option A (Trevor, 4:54 AM CT 11/28/2026): on a dip-entry buy, price_down is not applied when
    price_down_on_dip is 0 (the default); liquidity-vs-Analyst and price-run still apply. Non-dip
    buys still run price_down."""
    checks = {}
    skip = None

    def first(r):
        nonlocal skip
        if skip is None:
            skip = r

    if ctx.get("already_open"):
        checks["open_position"] = "open position on this mint"
        first("already holding (never a 2nd buy)")
    liq, sl = ctx.get("liq_now"), ctx.get("scanner_liq")
    if liq is None or sl is None or sl <= 0:
        checks["liquidity"] = f"unavailable: liq_now={liq} scanner_liq={sl}"
    else:
        chg = liq / sl - 1
        checks["liquidity"] = f"{'FAIL' if chg < -c['liq_drop'] else 'ok'}: now ${liq:,.0f} vs Scanner ${sl:,.0f} ({chg * 100:+.1f}%)"
        if chg < -c["liq_drop"]:
            first("liquidity dropping")
    al = ctx.get("analyst_liq_usd")
    if liq is None or al is None or al <= 0:
        checks["liquidity_vs_analyst"] = f"unavailable: liq_now={liq} analyst_liq={al}"
    else:
        chg = liq / al - 1
        # multiplicative compare so "down >= threshold" is exact at the boundary (avoids 45000/50000 float)
        fail = liq <= al * (1.0 - c["liq_down_analyst"])
        checks["liquidity_vs_analyst"] = (
            f"{'FAIL' if fail else 'ok'}: now ${liq:,.0f} vs Analyst ${al:,.0f} ({chg * 100:+.1f}%)"
        )
        if fail:
            first("liquidity dropping")
    px, ap = ctx.get("price_now"), ctx.get("analyst_price")
    price_down_unavail = None
    down, chg = False, None
    if px is None or ap is None:
        note = f"unavailable: {ctx.get('analyst_price_note') or 'no Analyst price recorded'}"
        checks["price_run"] = note
        price_down_unavail = note
    elif ap <= 0:
        note = f"unavailable: Analyst price is {ap} (cannot compute % change)"
        checks["price_run"] = note
        price_down_unavail = note
    else:
        chg = px / ap - 1
        checks["price_run"] = f"{'FAIL' if chg > c['price_run'] else 'ok'}: now {px:.10g} vs Analyst {ap:.10g} ({chg * 100:+.1f}%)"
        if chg > c["price_run"]:
            first("ran before the click")
        # multiplicative compare so "down >= threshold" is exact at the boundary
        down = px <= ap * (1.0 - c["price_down"])
    # Option A: dip-entry buys do not apply price_down (default price_down_on_dip=0).
    # Non-dip buys, or dip buys with the toggle on, still run it.
    if ctx.get("dip_buy") and not c.get("price_down_on_dip", 0):
        checks["price_down"] = "skipped: dip buy (Trevor 11/28 4:54 AM CT option A)"
    elif price_down_unavail:
        checks["price_down"] = price_down_unavail
    else:
        checks["price_down"] = f"{'FAIL' if down else 'ok'}: now {px:.10g} vs Analyst {ap:.10g} ({chg * 100:+.1f}%)"
        if down:
            first(f"fell before the click -{abs(chg) * 100:.0f}%")
    fc, size = ctx.get("free_cash"), ctx.get("size_usd")
    if fc is None:
        checks["free_cash"] = "unavailable: api.balances() gave no cash"
        first("no free cash")  # cannot verify cash -> never buy
    else:
        checks["free_cash"] = f"{'FAIL' if fc < size else 'ok'}: /balances cash ${fc:,.2f} vs size ${size:,.2f}"
        if fc < size:
            first("no free cash")
    w = ctx.get("warnings")
    selling_off, warn_text = warnings_status(w)
    checks["token_warnings"] = warn_text
    if selling_off:
        first("FOMO: selling off")
    cn, ca = ctx.get("creator_now"), ctx.get("creator_at_analyst")
    ca_ts = ctx.get("creator_at_analyst_ts")
    if ca is None:
        checks["creator"] = "unavailable: Analyst recorded no creator balance (None = RPC 429/error, not a zero holding)"
    elif cn is None:
        checks["creator"] = (f"unavailable: no current creator balance "
                             f"(baseline at Analyst was {ca} at {ca_ts or 'unknown'})")
    else:
        checks["creator"] = f"{'FAIL' if cn < ca else 'ok'}: now {cn} vs at Analyst {ca}" + (f" ({ca_ts})" if ca_ts else "")
        if cn < ca:
            first("dev sold while we waited")
    return skip, checks


def tp_decision(price, entry, peak, tp_done, c):
    """-> ('tp50'|'trail100'|None, new_peak, reason). Trail arms only after tp_done."""
    if price is None or entry is None or entry <= 0:
        return None, peak, "no price/entry"
    new_peak = max(peak if peak is not None else entry, price)
    if not tp_done:
        if price >= entry * c["tp_multiple"]:
            return "tp50", new_peak, f"take profit: {price:.10g} >= entry {entry:.10g} x{c['tp_multiple']}"
        return None, new_peak, "below tp"
    if price <= new_peak * (1 - c["trail_pct"]):
        return "trail100", new_peak, f"trail: {price:.10g} <= peak {new_peak:.10g} x{1 - c['trail_pct']:.2f}"
    return None, new_peak, "trailing"


# ---------------------------------------------------------------- db reads
def latest_price_row(conn, mint):
    r = conn.execute("SELECT * FROM prices WHERE mint=? AND price_usd IS NOT NULL ORDER BY id DESC LIMIT 1",
                     (mint,)).fetchone()
    if not r:
        return None, {}
    try:
        raw = json.loads(r["raw"] or "{}")
    except ValueError:
        raw = {}
    return r, raw


def price_age_s(row, now):
    try:
        return (now - db.iso_to_dt(row["ts"])).total_seconds()
    except (TypeError, ValueError):
        return None


def merge_price_series(dex_rows, helius_rows, prefer_window_s=2.0):
    """Merge DexScreener and Helius (ts, price) histories into one timeline, oldest first.

    Within prefer_window_s of a Helius tick, the Dex tick is dropped (Helius wins). Ticks outside
    that window are kept, so a mint that only has Dex history, or that Helius starts covering mid-
    wait, stays continuous. The 30s spike-filter gap is then a real hole in time, never an artifact
    of switching sources.
    """
    helius = [(t, p) for t, p in helius_rows if p is not None and p > 0]
    dex = [(t, p) for t, p in dex_rows if p is not None and p > 0]
    if not helius:
        return sorted(dex, key=lambda x: x[0])
    out = list(helius)
    for t, p in dex:
        if any(abs((t - ht).total_seconds()) <= prefer_window_s for ht, _ in helius):
            continue
        out.append((t, p))
    out.sort(key=lambda x: x[0])
    return out


def helius_history(conn, mint, since):
    """Helius (ts, price) rows for high10. Missing table or rows -> []. Never calls the API."""
    try:
        rs = conn.execute(
            "SELECT ts, price_usd FROM helius_prices WHERE mint=? AND ts>=? AND price_usd IS NOT NULL "
            "AND price_usd > 0 ORDER BY ts, rowid",
            (mint, since)).fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    for r in rs:
        try:
            out.append((db.iso_to_dt(r["ts"]), float(r["price_usd"])))
        except (TypeError, ValueError):
            continue
    return out


def latest_helius_row(conn, mint):
    """Newest helius_prices row for mint, or None. Missing table -> None. No API calls."""
    try:
        return conn.execute(
            "SELECT mint, price_usd, source, slot, ts, liq_usd FROM helius_prices "
            "WHERE mint=? AND price_usd IS NOT NULL AND price_usd > 0 "
            "ORDER BY ts DESC, rowid DESC LIMIT 1", (mint,)).fetchone()
    except sqlite3.OperationalError:
        return None


def resolve_poll_price(conn, mint, now, c):
    """Current price for dip-wait polls and pre-buy price re-checks.

    A Helius row is used only when executor_use_helius_prices is on and the row is under
    helius_max_age_s old (default 10s; age >= max is stale). Otherwise DexScreener `prices`,
    with executor_price_max_age_s freshness on that fallback path. Liquidity and txns always
    come from the latest DexScreener row. Never calls the Helius API.

    -> dict with price, ts, age_s, source ('helius'|'dexscreener'|None), dex_row, raw,
    dex_price, dex_age_s, helius_age_s, fresh.
    """
    dex_row, raw = latest_price_row(conn, mint)
    dex_age = price_age_s(dex_row, now) if dex_row else None
    dex_price = fnum(dex_row["price_usd"]) if dex_row else None
    hel, hel_age = None, None
    if c.get("use_helius", 1):
        hel = latest_helius_row(conn, mint)
        hel_age = price_age_s(hel, now) if hel else None
        # under max_age: age < helius_max_age_s. Small clock-skew futures (>= -2s) count as fresh.
        max_h = c.get("helius_max_age_s", 10.0)
        if (hel is not None and hel_age is not None and -2.0 <= hel_age < max_h
                and fnum(hel["price_usd"])):
            return {
                "price": fnum(hel["price_usd"]), "ts": hel["ts"], "age_s": max(0.0, hel_age),
                "source": "helius", "fresh": True, "dex_row": dex_row, "raw": raw,
                "dex_price": dex_price, "dex_age_s": dex_age, "helius_age_s": max(0.0, hel_age),
            }
    dex_fresh = dex_row is not None and dex_age is not None and -2.0 <= dex_age <= c.get("max_age_s", 90.0)
    return {
        "price": dex_price if dex_row else None, "ts": dex_row["ts"] if dex_row else None,
        "age_s": (max(0.0, dex_age) if dex_age is not None else None),
        "source": "dexscreener" if dex_row else None, "fresh": dex_fresh,
        "dex_row": dex_row, "raw": raw, "dex_price": dex_price, "dex_age_s": dex_age,
        "helius_age_s": (max(0.0, hel_age) if hel_age is not None else None),
    }


def high10(conn, mint, now, minutes, hold_s=0.0, max_gap_s=30.0, use_helius=True):
    """-> (high10, raw_max, n_rows).  high10 = spike-filtered (sustained_high); raw_max = max tick, logged only.

    History is a merged DexScreener + Helius series that prefers Helius at the same timestamp
    (see merge_price_series). Missing helius_prices table/rows is a seamless Dex-only fallback.
    use_helius=False keeps the original Dex-only series.
    """
    since = iso(now - timedelta(minutes=minutes))
    rs = conn.execute("SELECT ts, price_usd FROM prices WHERE mint=? AND ts>=? AND price_usd IS NOT NULL ORDER BY ts, id",
                      (mint, since)).fetchall()
    dex_rows = [(db.iso_to_dt(r["ts"]), float(r["price_usd"])) for r in rs]
    hel_rows = helius_history(conn, mint, since) if use_helius else []
    rows = merge_price_series(dex_rows, hel_rows)
    raw = max((p for _, p in rows), default=None)
    return sustained_high(rows, hold_s, max_gap_s), raw, len(rows)


def _parse_analyst_dict(d, source):
    """Pull Executor re-check fields out of a Brain analyst block or a raw Analyst bus.brain payload.
    0.0 is a real number (empty creator balance); only None means unavailable."""
    d = d or {}
    px = first_num(d.get("price_usd"), d.get("priceUsd"))
    ca = first_num(d.get("creator_balance"), d.get("creatorBalance"))
    warnings = d.get("token_warnings") if "token_warnings" in d else None
    return {
        "analyst_price": px,
        "analyst_price_ts": d.get("price_ts") or d.get("priceTs"),
        "analyst_price_note": (f"{source} price_usd={px} at {d.get('price_ts')}" if px is not None
                               else f"{source} has no price_usd"),
        "analyst_liq_usd": first_num(d.get("liquidity_usd")),
        "scanner_liq": first_num(d.get("scanner_liq_usd"), d.get("scannerLiqUsd")),
        "creator": d.get("creator"),
        "creator_at_analyst": ca,
        "creator_at_analyst_ts": d.get("creator_balance_ts") or d.get("creatorBalanceTs"),
        "warnings": warnings if isinstance(warnings, dict) or warnings is None else None,
        "coin_url": d.get("coin_url"),
        "analyst_bus_id": d.get("bus_id"),
        "analyst_source": source,
    }


def load_analyst_block(o):
    raw = o["analyst"] if (o is not None and "analyst" in o.keys() and o["analyst"]) else None
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def analyst_reference(conn, mint, before_bus_id, order=None):
    """Re-check baselines, preferring Brain's stored analyst block, then a new-style Analyst bus.brain
    message (top-level price_usd etc.), then a 5-min db.prices fallback for old messages with no price."""
    block = load_analyst_block(order) if order is not None else None
    if isinstance(block, dict) and block:
        ref = _parse_analyst_dict(block, f"Brain analyst block (bus.executor #{before_bus_id})")
        if ref["analyst_price"] is not None or ref["creator_at_analyst"] is not None or ref["warnings"] is not None or ref["scanner_liq"] is not None:
            return ref
        # empty / all-null block: still return it (so we don't invent a price from db.prices)
        # but allow a bus.brain fallback only for fields that are None
        primary = ref
    else:
        primary = None

    a = conn.execute("SELECT id, ts, payload FROM bus WHERE topic='bus.brain' AND sender='analyst' AND payload LIKE ? "
                     "AND id<? ORDER BY id DESC LIMIT 1", ('%' + mint + '%', before_bus_id)).fetchone()
    if a:
        try:
            p = json.loads(a["payload"])
        except ValueError:
            p = {}
        ref = _parse_analyst_dict(p, f"Analyst msg #{a['id']} @ {a['ts']}")
        ref["analyst_bus_id"] = a["id"]
        if primary:
            # fill only keys still None in the Brain block
            for k, v in ref.items():
                if primary.get(k) is None and v is not None:
                    primary[k] = v
            return primary
        if ref["analyst_price"] is not None or "price_usd" in p:
            return ref
        # old Analyst message with no price_usd: last-resort db.prices within 5 min of the message
        px, note = None, ref["analyst_price_note"]
        try:
            lo = iso(db.iso_to_dt(a["ts"]) - timedelta(minutes=5))
            r = conn.execute("SELECT price_usd, ts FROM prices WHERE mint=? AND ts<=? AND ts>=? AND price_usd IS NOT NULL "
                             "ORDER BY ts DESC LIMIT 1", (mint, a["ts"], lo)).fetchone()
            if r:
                px = float(r["price_usd"])
                note = f"db.prices @ {r['ts']} (Analyst msg #{a['id']} @ {a['ts']} has no price)"
        except (TypeError, ValueError):
            pass
        ref["analyst_price"] = px
        ref["analyst_price_note"] = note
        return ref
    if primary:
        return primary
    return {"analyst_price": None, "analyst_price_note": "no Analyst message or Brain analyst block found",
            "creator_at_analyst": None, "creator_at_analyst_ts": None, "warnings": None, "scanner_liq": None,
            "analyst_liq_usd": None, "analyst_bus_id": None, "coin_url": None}


def scanner_liq(conn, mint, pool):
    r = conn.execute("SELECT scanner_liq_usd FROM candidates WHERE mint=? AND (pool=? OR ? IS NULL) "
                     "ORDER BY id DESC LIMIT 1", (mint, pool, pool)).fetchone()
    return fnum(r["scanner_liq_usd"]) if r else None


def lane_busy(conn, mint=None):
    """Another click in flight / Risk sell queued -> wait (never click over it)."""
    r = conn.execute("SELECT id, kind, mint, status FROM click_queue WHERE status='in_progress' "
                     "OR (status='queued' AND kind='risk_sell') ORDER BY priority DESC, id LIMIT 1").fetchone()
    return dict(r) if r else None


def no_buys_tonight(conn):
    try:
        import brain
        start, _ = brain.night_window(reset_hour=db.get_setting(conn, "night_reset_hour", int, 12),
                                      tz_name=db.get_setting(conn, "night_timezone", str, "UTC") or "UTC")
        return brain.no_buys_tonight_active(conn, brain.iso_utc(start))
    except Exception as e:  # noqa: BLE001
        log.warning("no_buys_tonight check unavailable: %s", e)
        return False


# ---------------------------------------------------------------- outputs
def pair_url(pool, mint):
    return f"https://dexscreener.com/solana/{pool or mint}"


DESK_BASE_URL = "https://fomo-desk.netlify.app"
_PLACEHOLDER_MARKERS = ("TODO-fomo-base-url.invalid",)


def coin_url_is_placeholder(url):
    """True when coin_url is missing or still the TODO placeholder.

    A URL on the desk base (https://fomo-desk.netlify.app) is never a placeholder.
    """
    if not url or not isinstance(url, str):
        return True
    u = url.strip()
    if not u:
        return True
    low = u.lower()
    if low.startswith(DESK_BASE_URL.lower() + "/") or low == DESK_BASE_URL.lower():
        return False
    if any(m.lower() in low for m in _PLACEHOLDER_MARKERS):
        return True
    if ".invalid" in low:
        return True
    if not (low.startswith("http://") or low.startswith("https://")):
        return True
    return False


def usable_coin_url(url):
    if coin_url_is_placeholder(url):
        return None
    return url.strip()


def order_coin_url(o):
    try:
        block = load_analyst_block(o)
    except Exception:
        block = None
    if isinstance(block, dict):
        return block.get("coin_url")
    return None


def emit(conn, out, bus_id=None):
    conn.execute("INSERT INTO executor_events(ts,bus_id,mint,side,status,reason,payload) VALUES(?,?,?,?,?,?,?)",
                 (db.now_iso(), bus_id, out.get("mint"), out.get("side"), out.get("status"), out.get("reason"),
                  db.jdump(out)))
    log.info("OUTPUT %s", json.dumps(out, default=str))


def build_output(o, side, status, reason, checks, pct=None, usd=None, extra=None):
    import desk_schema as S
    raw_url = order_coin_url(o)
    coin_link = usable_coin_url(raw_url)
    out = {"bot": "executor", "order": f"exec-{o['bus_id']}", "bus_id": o["bus_id"], "mint": o["mint"],
           "symbol": o["symbol"], "side": side, "usd": usd if usd is not None else o["size_usd"], "pct": pct,
           "status": status, "reason": reason, "checks": checks, "mode": "paper",
           "link": coin_link or S.DESK_URL, "coin_url": raw_url,
           "coin_url_placeholder": coin_link is None,
           "pair_url": pair_url(o["pool"], o["mint"]), "ts": db.now_iso()}
    if extra:
        out.update(extra)
    return out


def finish_order(conn, o, status, reason, out):
    """Terminal state, then ack (ack only after filled/skipped)."""
    import desk_schema as S
    now = db.now_iso()
    conn.execute("UPDATE executor_orders SET status=?, reason=?, decided_at=COALESCE(decided_at,?), output=?, updated_at=? "
                 "WHERE bus_id=?", (status, reason, now, db.jdump(out), now, o["bus_id"]))
    if status == "skipped":
        conn.execute("UPDATE dip_entry_waits SET status='skipped' WHERE mint=? AND status='waiting'", (o["mint"],))
        S.add_activity(conn, "Executor", "skip", f"Skipped {o['symbol']} / Executor • {S.ct_label()} / {reason}",
                       symbol=o["symbol"], mint=o["mint"], reason=reason, usd=o["size_usd"], payload=out)
    emit(conn, out, o["bus_id"])
    ack(conn, o)


def ack(conn, o):
    bus.ack(o["bus_id"], CONSUMER, conn=conn)
    conn.execute("UPDATE executor_orders SET acked_at=? WHERE bus_id=? AND acked_at IS NULL", (db.now_iso(), o["bus_id"]))


# ---------------------------------------------------------------- intake
def intake(conn, c, now):
    """New bus.executor messages -> executor_orders (INSERT OR IGNORE by bus id => restart-safe)."""
    n = 0
    for m in bus.consume(TOPIC_IN, consumer=CONSUMER, conn=conn, limit=100):
        p = m["payload"] or {}
        have = conn.execute("SELECT * FROM executor_orders WHERE bus_id=?", (m["id"],)).fetchone()
        if have:
            if have["status"] in TERMINAL:  # decided but crashed before ack
                ack(conn, have)
            continue
        mint, size = p.get("mint"), fnum(p.get("sizeUsd"))
        deadline = iso(now + timedelta(minutes=c["dip_wait_min"]))
        analyst = p.get("analyst") if isinstance(p.get("analyst"), dict) else None
        conn.execute("INSERT OR IGNORE INTO executor_orders(bus_id,mint,symbol,pool,size_usd,received_at,deadline,status,updated_at,analyst)"
                     " VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (m["id"], mint or "", p.get("symbol"), p.get("pool"), size or 0.0, iso(now), deadline, "waiting", iso(now),
                      db.jdump(analyst) if analyst is not None else None))
        o = conn.execute("SELECT * FROM executor_orders WHERE bus_id=?", (m["id"],)).fetchone()
        n += 1
        log.info("RECEIVED bus#%s %s mint=%s sizeUsd=%s pool=%s deadline=%s analyst_block=%s",
                 m["id"], p.get("symbol"), mint, size, p.get("pool"), deadline, bool(analyst))
        reason = None
        if not mint:
            reason = "bad order: no mint"
        elif not size or size <= 0:
            reason = f"Brain did not size it (sizeUsd={size}, {p.get('reason')})"
        elif conn.execute("SELECT 1 FROM executor_orders WHERE mint=? AND bus_id<>? AND status IN ('waiting','filling','filled')",
                          (mint, m["id"])).fetchone():
            reason = "duplicate order for a mint already ordered (never a 2nd buy)"
        elif conn.execute("SELECT 1 FROM positions WHERE mint=? AND status='open'", (mint,)).fetchone():
            reason = "already holding (never a 2nd buy)"
        if reason:
            out = build_output(o, "buy", "skipped", reason, {"intake": reason})
            if not size or size <= 0:
                # Brain never locked/reserved this one; leave dip_entry_waits alone
                now_s = db.now_iso()
                conn.execute("UPDATE executor_orders SET status='skipped', reason=?, decided_at=?, output=?, updated_at=? WHERE bus_id=?",
                             (reason, now_s, db.jdump(out), now_s, o["bus_id"]))
                emit(conn, out, o["bus_id"])
                ack(conn, o)
            else:
                finish_order(conn, o, "skipped", reason, out)
    return n


# ---------------------------------------------------------------- recovery
def recover_filling(conn):
    """A crash between 'filling' and 'filled': resolve from paper_fills; never re-click an unverified buy."""
    for o in conn.execute("SELECT * FROM executor_orders WHERE status='filling'").fetchall():
        f = conn.execute("SELECT * FROM paper_fills WHERE mint=? AND side='buy' AND sender='executor' AND ts>=? "
                         "ORDER BY id LIMIT 1", (o["mint"], o["received_at"])).fetchone()
        conn.execute("UPDATE click_queue SET status=?, done_at=? WHERE kind='executor_buy' AND mint=? AND status='in_progress'",
                     ("done" if f else "failed", db.now_iso(), o["mint"]))
        if f:
            out = build_output(o, "buy", "filled", "recovered after restart: paper fill found",
                               {"screen": "n/a (no browser; paper)", "api": "paper_fills row found", "chain": "n/a (paper)"},
                               pct=None, usd=f["notional_usd"], extra={"fill": dict(f)})
            finish_order(conn, o, "filled", out["reason"], out)
        else:
            reason = "buy not verified (restart mid-click; nothing filled) - not re-clicking"
            bus.push("executor_unverified", f"Executor: {o['symbol']} buy not verified after restart; skipped, not re-clicked",
                     sender=SENDER, payload={"bus_id": o["bus_id"], "mint": o["mint"]}, conn=conn)
            finish_order(conn, o, "skipped", reason, build_output(o, "buy", "skipped", reason, {}))


def recover_exit_locks(conn):
    """Startup / crash recovery for exit locks that WE (actor='executor') hold. Never touches Risk's or Manual's locks.
    The lock is held by positions.sell_pending = click_queue.id.  A crash can leave it after: (1) lock taken, no fill;
    (2) fill done, lock not yet released / tp_done not set.  Decide from the db, never re-click:
      - position closed, or qty dropped below qty_at_enqueue  -> the sell happened: row done, set tp_done for a 50%, release
      - qty unchanged                                          -> nothing sold: row failed, release (next poll may retry once)
    Returns list of what was done (also logged / pushed)."""
    import desk_schema as S
    done = []
    rows = conn.execute(
        "SELECT p.id pid, p.mint, p.symbol, p.status pstatus, p.qty, p.tp_done, p.sell_pending, "
        "q.id qid, q.kind, q.pct, q.status qstatus, q.qty_at_enqueue, q.actor "
        "FROM positions p JOIN click_queue q ON q.id = p.sell_pending "
        "WHERE p.sell_pending IS NOT NULL AND q.actor='executor' AND q.kind IN ('executor_tp','executor_trail') "
        "AND q.status IN ('queued','in_progress')").fetchall()
    for r in rows:
        before, now_qty = fnum(r["qty_at_enqueue"]), fnum(r["qty"]) or 0.0
        sold = r["pstatus"] == "closed" or (before is not None and now_qty < before * (1 - 1e-9))
        conn.execute("BEGIN IMMEDIATE")
        try:
            # re-read inside the txn: only release if it is still the same lock row
            cur = conn.execute("SELECT sell_pending FROM positions WHERE id=?", (r["pid"],)).fetchone()
            if not cur or cur["sell_pending"] != r["qid"]:
                conn.execute("ROLLBACK")
                continue
            if sold:
                conn.execute("UPDATE click_queue SET status='done', done_at=?, result_json=? WHERE id=?",
                             (db.now_iso(), db.jdump({"recovered": "sell had happened before restart"}), r["qid"]))
                if r["kind"] == "executor_tp" and r["pstatus"] == "open":
                    conn.execute("UPDATE positions SET tp_done=1 WHERE id=?", (r["pid"],))
                verdict = "sell had completed: row done" + (", tp_done set" if r["kind"] == "executor_tp" else "")
            else:
                conn.execute("UPDATE click_queue SET status='failed', done_at=?, result_json=? WHERE id=?",
                             (db.now_iso(), db.jdump({"recovered": "nothing sold before restart"}), r["qid"]))
                verdict = "nothing sold: row failed"
            S.release_exit_lock(conn, r["pid"], r["qid"])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        msg = f"recovered stale Executor exit lock on {r['symbol']} (click_queue #{r['qid']} {r['kind']}): {verdict}"
        log.warning(msg)
        bus.push("executor_lock_recovered", "Executor: " + msg, sender=SENDER,
                 payload={"queue_id": r["qid"], "mint": r["mint"], "sold": sold}, conn=conn)
        done.append({"queue_id": r["qid"], "mint": r["mint"], "kind": r["kind"], "sold": sold})
    return done


# ---------------------------------------------------------------- buy path
def gather_ctx(conn, o, price_row, price_now=None):
    import api
    ref = analyst_reference(conn, o["mint"], o["bus_id"], order=o)
    try:
        bal = api.balances()  # paper: served from paper_wallet, no HTTP
        free_cash = fnum(bal.get("cash")) if isinstance(bal, dict) and bal.get("mode") == "paper" else None
    except Exception as e:  # noqa: BLE001
        log.warning("api.balances() failed: %s", e)
        free_cash = None
    sl = ref.get("scanner_liq")
    if sl is None:
        sl = scanner_liq(conn, o["mint"], o["pool"])
    # liquidity always from DexScreener row; price_now may be a fresh Helius price
    px = price_now if price_now is not None else (fnum(price_row["price_usd"]) if price_row else None)
    return {"size_usd": o["size_usd"], "liq_now": fnum(price_row["liquidity_usd"]) if price_row else None,
            "scanner_liq": sl,
            "price_now": px,
            "analyst_price": ref.get("analyst_price"), "analyst_price_note": ref.get("analyst_price_note"),
            "analyst_price_ts": ref.get("analyst_price_ts"),
            "analyst_liq_usd": ref.get("analyst_liq_usd"),
            "free_cash": free_cash, "warnings": ref.get("warnings"),
            "creator_now": None,  # no live RPC at click time (baseline only); logged as unavailable if missing
            "creator_at_analyst": ref.get("creator_at_analyst"),
            "creator_at_analyst_ts": ref.get("creator_at_analyst_ts"),
            "creator": ref.get("creator"), "coin_url": ref.get("coin_url"),
            "already_open": conn.execute("SELECT 1 FROM positions WHERE mint=? AND status='open'", (o["mint"],)).fetchone() is not None}


def do_buy(conn, o, ctx, checks, dip_reason):
    import desk_bridge
    import desk_schema as S
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute("UPDATE executor_orders SET status='filling', updated_at=? WHERE bus_id=? AND status='waiting'",
                           (db.now_iso(), o["bus_id"]))
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            return
        qid = conn.execute(
            "INSERT INTO click_queue(ts,priority,kind,mint,symbol,side,usd,reason,status,actor,locked_by,locked_at,heartbeat_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (db.now_iso(), S.PRIO_EXECUTOR_BUY, "executor_buy", o["mint"], o["symbol"], "buy", o["size_usd"], dip_reason,
             "in_progress", "executor", "executor", db.now_iso(), db.now_iso())).lastrowid
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    log.info("Clicking Buy... bus#%s %s $%.2f (paper, in-process desk_bridge.do_buy)", o["bus_id"], o["symbol"], o["size_usd"])
    try:
        res = desk_bridge.do_buy(conn, {"mint": o["mint"], "usd": o["size_usd"], "symbol": o["symbol"]})
    except Exception as e:  # noqa: BLE001  (BridgeError / PaperError: refused before any fill)
        f = conn.execute("SELECT 1 FROM paper_fills WHERE mint=? AND side='buy' AND ts>=?", (o["mint"], o["received_at"])).fetchone()
        conn.execute("UPDATE click_queue SET status='failed', done_at=?, result_json=? WHERE id=?",
                     (db.now_iso(), db.jdump({"error": str(e)}), qid))
        if f:  # filled but post-steps blew up: do not re-click, mark filled-unverified
            bus.push("executor_unverified", f"Executor: {o['symbol']} buy filled but post-check errored: {e}", sender=SENDER, conn=conn)
            finish_order(conn, o, "filled", f"filled, post-check error: {e}",
                         build_output(o, "buy", "filled_unverified", str(e), checks))
        else:
            finish_order(conn, o, "skipped", f"buy refused: {e}", build_output(o, "buy", "skipped", f"buy refused: {e}", checks))
        return
    fill = res.get("fill") or {}
    verified = bool(res.get("verified"))
    conn.execute("UPDATE click_queue SET status=?, done_at=?, result_json=?, position_id=? WHERE id=?",
                 ("done" if verified else "failed", db.now_iso(), db.jdump(fill), fill.get("position_id"), qid))
    cash_before = fill.get("cash_before") or 0
    pct = round(100 * o["size_usd"] / cash_before, 2) if cash_before else None
    chk = dict(checks)
    chk.update({"screen": "n/a: no browser (paper, in-process desk_bridge.do_buy)",
                "api": f"positions row #{fill.get('position_id')} open qty {fill.get('qty')} verified={verified}",
                "chain": "n/a: paper fill (no chain tx)"})
    out = build_output(o, "buy", "Bought • verified" if verified else "Buy not verified", dip_reason, chk, pct=pct,
                       usd=fill.get("notional_usd"), extra={"fill": fill, "activity": res.get("text")})
    if not verified:
        bus.push("executor_unverified", f"Executor: {o['symbol']} buy NOT verified; not re-clicking", sender=SENDER,
                 payload=out, conn=conn)
    finish_order(conn, o, "filled", "Bought • verified" if verified else "buy not verified", out)


def process_waiting(conn, c, now):
    did_click = False
    for o in conn.execute("SELECT * FROM executor_orders WHERE status='waiting' ORDER BY bus_id").fetchall():
        poll = resolve_poll_price(conn, o["mint"], now, c)
        row, raw = poll["dex_row"], poll["raw"]  # DexScreener row: liquidity + txns only
        age, price = poll["age_s"], poll["price"]
        h10, h10_raw, n10 = high10(conn, o["mint"], now, c["high10_min"], c["hold_s"], c["max_gap_s"],
                                   use_helius=bool(c.get("use_helius", 1)))
        tx = (raw.get("txns") or {}).get("m5") or {}
        buys, sells = fnum(tx.get("buys")), fnum(tx.get("sells"))
        dl = db.iso_to_dt(o["deadline"])
        conn.execute("UPDATE executor_orders SET last_price=?, last_high10=?, last_poll_at=? WHERE bus_id=?",
                     (price, h10, iso(now), o["bus_id"]))
        base = {"price": price, "high10": h10, "high10_raw_max": h10_raw, "high10_hold_s": c["hold_s"], "high10_rows": n10,
                "price_ts": poll["ts"], "price_age_s": age, "price_source": poll["source"],
                "helius_age_s": poll.get("helius_age_s"), "dex_age_s": poll.get("dex_age_s"),
                "buys5m": buys, "sells5m": sells, "deadline": o["deadline"],
                "liquidity_usd": fnum(row["liquidity_usd"]) if row else None}
        # Fresh Helius (< helius_max_age_s) is enough to act. Otherwise the DexScreener freshness
        # rule (executor_price_max_age_s) applies, unchanged.
        if now < dl and not (poll["source"] == "helius" and poll["fresh"]) and (
                row is None or poll.get("dex_age_s") is None or poll["dex_age_s"] > c["max_age_s"]):
            log.info("WAIT bus#%s %s stale/no price (source=%s age=%s s); not acting",
                     o["bus_id"], o["symbol"], poll["source"], age)
            continue
        action, why = dip_decision(price, h10, buys, sells, now, dl, c)
        if action == "skip":
            if why == "no dip":
                why = f"no dip (waited {c['dip_wait_min']:.0f} min; last {price} vs high10 {h10})"
            finish_order(conn, o, "skipped", why.split(" (")[0] if why.startswith("no dip") else why,
                         build_output(o, "buy", "skipped", why, {"dip": why, **base}))
            log.info("SKIP bus#%s %s: %s", o["bus_id"], o["symbol"], why)
            continue
        if action == "wait":
            log.info("WAIT bus#%s %s price=%s high10=%s b/s5m=%s/%s left=%.0fs: %s", o["bus_id"], o["symbol"], price, h10,
                     buys, sells, (dl - now).total_seconds(), why)
            continue
        # action == buy : one click per tick, lane must be free
        if did_click:
            continue
        busy = lane_busy(conn)
        if busy:
            log.info("WAIT bus#%s %s dip ok but lane busy with click_queue #%s %s", o["bus_id"], o["symbol"], busy["id"], busy["kind"])
            continue
        if no_buys_tonight(conn):
            finish_order(conn, o, "skipped", "no buys tonight (risk guard)",
                         build_output(o, "buy", "skipped", "no buys tonight (risk guard)", base))
            continue
        ctx = gather_ctx(conn, o, row, price_now=price)
        ctx["dip_buy"] = True  # every normal buy through the dip wait is a dip-entry buy
        skip, checks = recheck(ctx, c)
        checks.update({"dip": why, **base, "analyst_price": ctx["analyst_price"], "analyst_price_note": ctx["analyst_price_note"],
                       "analyst_liq_usd": ctx.get("analyst_liq_usd"),
                       "scanner_liq_usd": ctx["scanner_liq"], "free_cash_usd": ctx["free_cash"]})
        log.info("RECHECK bus#%s %s -> %s %s", o["bus_id"], o["symbol"], skip or "PASS", json.dumps(checks, default=str))
        if skip:
            finish_order(conn, o, "skipped", skip, build_output(o, "buy", "skipped", skip, checks))
            continue
        do_buy(conn, o, ctx, checks, why)
        did_click = True


# ---------------------------------------------------------------- take profit / trail
def process_positions(conn, c, now):
    import desk_bridge
    for p in conn.execute("SELECT * FROM positions WHERE status='open' AND COALESCE(qty,0)>0").fetchall():
        row, _ = latest_price_row(conn, p["mint"])
        if not row or (price_age_s(row, now) or 1e9) > c["max_age_s"]:
            continue
        price, entry = fnum(row["price_usd"]), fnum(p["entry_price"])
        action, new_peak, why = tp_decision(price, entry, fnum(p["peak"]), bool(p["tp_done"]), c)
        if new_peak is not None and (p["peak"] is None or new_peak > float(p["peak"])):
            conn.execute("UPDATE positions SET peak=? WHERE id=? AND (peak IS NULL OR peak<?)", (new_peak, p["id"], new_peak))
        if not action:
            continue
        sym = p["symbol"] or p["mint"][:6]
        if p["sell_pending"]:
            log.info("TP %s %s: exit lock held by click_queue #%s -> do nothing", sym, action, p["sell_pending"])
            continue
        if p["sell_blocked_until"] and p["sell_blocked_until"] > iso(now):
            continue
        busy = lane_busy(conn)
        if busy:
            log.info("TP %s %s: lane busy (#%s %s) -> wait", sym, action, busy["id"], busy["kind"])
            continue
        pct = 50 if action == "tp50" else 100
        body = {"mint": p["mint"], "pct": pct, "actor": "executor", "reason": "take profit" if pct == 50 else "trail"}
        log.info("Clicking Sell %s%% %s... (%s) paper, in-process desk_bridge.do_sell", pct, sym, why)
        o = {"bus_id": None, "mint": p["mint"], "symbol": sym, "pool": p["pool"], "size_usd": None}
        try:
            res = desk_bridge.do_sell(conn, body)
            fill = res.get("fill") or {}
            out = build_output(o, "sell", res.get("status"), why,
                               {"screen": "n/a: no browser (paper)", "api": f"verified={res.get('verified')}",
                                "chain": "n/a: paper"}, pct=pct, usd=fill.get("notional_usd"),
                               extra={"order": f"exec-{action}-{p['id']}", "queue_id": res.get("queue_id"), "fill": fill,
                                      "entry": entry, "price": price, "peak": new_peak})
            emit(conn, out)
            if not res.get("verified"):
                bus.push("executor_unverified", f"Executor: Sell {pct}% {sym} not verified; not re-clicking", sender=SENDER,
                         payload=out, conn=conn)
        except Exception as e:  # noqa: BLE001
            log.error("Sell %s%% %s refused/failed: %s", pct, sym, e)
            emit(conn, build_output(o, "sell", "Sell not verified", f"{why}; error: {e}", {}, pct=pct, usd=None,
                                    extra={"order": f"exec-{action}-{p['id']}"}))
        return  # one click per tick


# ---------------------------------------------------------------- loop
def tick(conn, now=None):
    now = now or utcnow()
    ok, why = paper_guard(conn)
    if not ok:
        raise SystemExit(why)
    c = cfg(conn)
    recover_filling(conn)
    intake(conn, c, now)
    process_waiting(conn, c, now)
    process_positions(conn, c, now)
    return c


def check_paper_or_exit():
    conn = db.connect()
    try:
        ok, why = paper_guard(conn)
    finally:
        conn.close()
    if not ok:
        log.error("REFUSING TO RUN: not paper mode (%s). Executor is paper-only.", why)
        sys.exit(EXIT_NOT_PAPER)


def run_loop(max_ticks=None):
    setup_logging()
    check_paper_or_exit()
    conn = db.connect()
    try:
        init_executor(conn)
    finally:
        conn.close()
    conn = db.connect()
    try:
        recover_exit_locks(conn)  # startup: release a lock we left behind (never Risk's)
    finally:
        conn.close()
    log.info("executor loop starting pid=%s db=%s mode=paper", os.getpid(), db.DB_PATH)
    ticks, last_ok, interval = 0, time.monotonic(), 5.0
    while True:
        conn = db.connect()
        try:
            gap = time.monotonic() - last_ok
            if gap > 30:
                log.info("resuming after %.1fs gap (box sleep or stall); deadlines are wall-clock in executor_orders", gap)
            c = tick(conn)
            interval = c["poll_s"] or 5.0
            last_ok = time.monotonic()
        except SystemExit as e:
            log.error("REFUSING TO CONTINUE: not paper mode (%s); exiting %d", e, EXIT_NOT_PAPER)
            conn.close()
            sys.exit(EXIT_NOT_PAPER)
        except KeyboardInterrupt:
            log.info("stopped")
            return
        except Exception:
            log.exception("executor tick error; retry in %.1fs", interval)
            try:  # crash recovery: an error mid-sell must not leave our lock held
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                recover_exit_locks(conn)
            except Exception:  # noqa: BLE001
                log.exception("recover_exit_locks failed")
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        ticks += 1
        if max_ticks is not None and ticks >= max_ticks:
            return
        time.sleep(interval)


def status():
    conn = db.connect()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT bus_id,symbol,mint,size_usd,status,reason,received_at,deadline,last_price,last_high10,last_poll_at,acked_at "
            "FROM executor_orders ORDER BY bus_id")]
        print(json.dumps(rows, indent=1))
    finally:
        conn.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["init", "once", "run", "status"])
    ap.add_argument("--max-ticks", type=int)
    a = ap.parse_args(argv)
    setup_logging()
    if a.cmd == "status":
        return status()
    check_paper_or_exit()
    conn = db.connect()
    try:
        init_executor(conn)
        if a.cmd == "init":
            print("executor initialised", db.DB_PATH)
            return 0
        if a.cmd == "once":
            tick(conn)
            return 0
    finally:
        conn.close()
    run_loop(max_ticks=a.max_ticks)
    return 0


if __name__ == "__main__":
    sys.exit(main())
