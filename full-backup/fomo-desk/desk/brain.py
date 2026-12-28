#!/usr/bin/env python3
"""Brain — bot 3 of 5 on the FOMO Overnight Desk.

Sizes passed Analyst candidates. Never picks a coin. Never changes a size after
it has been emitted to bus.executor (Executor 'took' it).

CLI:  python3 brain.py {init|once|run|size}  [options]
  init   seed Brain settings (INSERT OR IGNORE) and Brain-owned tables
  once   consume pending bus.brain messages and exit (PAPER by default)
  run    loop, polling bus.brain
  size   what-if (PAPER, no bus): --mint --score --cash --liquidity [--shill]

PAPER uses the simulated paper_account in desk.db. LIVE reads the 'cash' key of
/balances via fields.py and never runs unless FOMO_MODE/mode=LIVE. Tests and the
default mode are PAPER; this module does not place trades or click the desk.
"""
import argparse
import json
import logging
import logging.handlers
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import api
import bus
import db
import fields
from dataclasses import replace

from brain_sizer import (
    D, SizerConfig, cents, extract_liquidity_usd, extract_score, first_lesson_hit,
    free_cash, is_passed, is_shill_ring, normalize_market_mode, size_position,
    usd_str,
)

SENDER = "brain"
TOPIC_IN = "bus.brain"
TOPIC_OUT = "bus.executor"
LOG_PATH = os.environ.get("FOMO_BRAIN_LOG", os.path.join(db.DESK_DIR, "logs", "brain.log"))
log = logging.getLogger("brain")

# Settings Brain seeds with INSERT OR IGNORE (never overwrites a value already in the table).
# SPECIFIED = from the Brain brief. DEFAULT = not present in existing desk config.
BRAIN_SETTINGS = {
    "mode": ("PAPER", "DEFAULT: PAPER|LIVE. LIVE uses /balances 'cash' via fields.py; PAPER uses paper_account. Not found on desk."),
    "risk_per_trade_pct": ("0.03", "SPECIFIED [3%]: risk_size = free_cash * this / stop_pct"),
    "stop_pct": ("0.22", "SPECIFIED [22%]: stop distance used to convert risk into ticket size (0.22 in settings units). Trevor set 22% for Brain sizing (was 0.25)."),
    "full_size_score": ("80", "SPECIFIED [80]: score at or above this gets full risk_size"),
    "below_full_pct": ("0.50", "SPECIFIED [50%]: fraction of risk_size when score is below full_size_score"),
    "liquidity_cap_pct": ("0.02", "SPECIFIED [2%]: cap ticket at this fraction of pool liquidity.usd"),
    "min_ticket_usd": ("2.00", "SPECIFIED: FOMO minimum; skip with reason 'under $2' if final size is below this"),
    "max_ticket_usd": ("100.00", "DEFAULT — not found in existing desk config. Hard cap on sizeUsd."),
    "max_trades_night": ("8", "DEFAULT — not found in existing desk config. Skip new buys once this many trades are committed tonight."),
    "night_loss_stop_pct": ("0.10", "DEFAULT — not found in existing desk config. No more buys when night loss >= this fraction of session-start equity."),
    "night_reset_hour": ("12", "From Analyst config.NIGHT_RESET_HOUR default [12]: a night runs from this hour (in night_timezone) to the same hour next day."),
    "night_timezone": ("UTC", "DEFAULT — Analyst said 'local TZ' but did not name one; the box clock is UTC. Set to e.g. America/Los_Angeles if needed."),
    "paper_starting_cash": ("1000.00", "DEFAULT — not found. Initial PAPER simulated wallet cash (used only if paper_account is empty)."),
    "cash_includes_positions": ("0", "DEFAULT 0: /balances 'cash' and paper_account.cash are wallet cash (open positions already excluded). Set 1 if cash is equity that still includes open position cost."),
    "brain_poll_s": ("1", "DEFAULT: seconds between bus.brain polls in `run`."),
    "min_pool_liquidity_usd": ("25000", "pre-buy liquidity floor; skip candidates below it; number pending Trevor, proposed default 10000. 0 = disabled. Trevor set 25000 (enabled)."),
    "sizing_stop_pct": ("0.65", "Trevor approved 2026-12-22: risk_size = free_cash * risk_per_trade_pct / max(stop_pct, sizing_stop_pct). Sizing only; Risk/Executor stops unchanged. 0 = use stop_pct only."),
    "max_exposure_pct": ("0.15", "Trevor approved 2026-12-22: open-position cost + waiting (sized, unfilled) orders <= this share of current equity. New size trimmed to remaining room; room under min_ticket_usd -> skip 'exposure cap'. 0 = off."),
    "ticket_tiers": ("20000:30,50000:60", "Trevor approved 2026-11-28 4:18 AM CT: liquidity-tiered ticket cap. Comma list of below_liq:max_usd; pool liquidity.usd under below_liq caps sizeUsd at max_usd. Above every tier max_ticket_usd applies. Empty = off."),
    "red_size_mult": ("0.5", "SPECIFIED [0.5]: in RED market, multiply ticket by this after score/shill and before caps. Reason/card: 'red mode half'."),
    "red_max_positions": ("1", "SPECIFIED [1]: in RED market, skip new buys with reason 'red mode' when open positions + dip-entry waits already reach this count."),
    "quiet_max_positions": ("1", "SPECIFIED [1]: in QUIET market, skip new buys with reason 'quiet market' when open positions + dip-entry waits already reach this count."),
}

BRAIN_SCHEMA = """
CREATE TABLE IF NOT EXISTS brain_emissions (
  mint       TEXT PRIMARY KEY,
  size_usd   REAL NOT NULL,
  score      REAL,
  payload    TEXT NOT NULL,
  bus_id     INTEGER,
  emitted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dip_entry_waits (
  mint         TEXT PRIMARY KEY,
  size_usd     REAL NOT NULL,
  reserved_at  TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting','filled','skipped')),
  pool         TEXT,
  symbol       TEXT,
  bus_id       INTEGER,
  meta         TEXT
);

CREATE TABLE IF NOT EXISTS paper_account (
  id                    INTEGER PRIMARY KEY CHECK (id=1),
  cash                  REAL NOT NULL,
  session_key           TEXT,
  session_start_equity  REAL,
  updated_at            TEXT NOT NULL
);

-- Same shape as risk/desk_schema.py desk_flags (CREATE IF NOT EXISTS; we do not edit Risk files).
CREATE TABLE IF NOT EXISTS desk_flags (
  key        TEXT PRIMARY KEY,
  value      TEXT,
  night_key  TEXT,
  reason     TEXT,
  set_by     TEXT,
  set_at     TEXT,
  payload    TEXT
);
"""


def setup_logging():
    os.makedirs(os.path.dirname(LOG_PATH) or ".", exist_ok=True)
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=5_000_000, backupCount=3)
    fh.setFormatter(fmt)
    log.addHandler(fh)
    # When supervise_brain.sh redirects stdout to the same log, skip StreamHandler
    # so lines are not doubled. Still print when run in a terminal.
    if sys.stdout.isatty():
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        log.addHandler(sh)


def init_brain(conn=None):
    """Create Brain-owned tables and seed settings. Idempotent. Does not overwrite existing settings."""
    own = conn is None
    conn = conn or db.connect()
    try:
        conn.executescript(BRAIN_SCHEMA)
        for k, (v, d) in BRAIN_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key,value,description,updated_at) VALUES(?,?,?,?)",
                (k, v, d, db.now_iso()),
            )
        start = db.get_setting(conn, "paper_starting_cash", str, "1000.00")
        conn.execute(
            "INSERT OR IGNORE INTO paper_account(id,cash,session_key,session_start_equity,updated_at) VALUES(1,?,?,?,?)",
            (float(start), None, None, db.now_iso()),
        )
    finally:
        if own:
            conn.close()


def load_config(conn) -> SizerConfig:
    def dec(key, default):
        v = db.get_setting(conn, key, str, default)
        return D(v)

    return SizerConfig(
        risk_per_trade_pct=dec("risk_per_trade_pct", "0.03"),
        stop_pct=dec("stop_pct", "0.22"),
        full_size_score=dec("full_size_score", "80"),
        below_full_pct=dec("below_full_pct", "0.50"),
        liquidity_cap_pct=dec("liquidity_cap_pct", "0.02"),
        min_ticket_usd=dec("min_ticket_usd", "2.00"),
        max_ticket_usd=dec("max_ticket_usd", "100.00"),
        max_trades_night=int(db.get_setting(conn, "max_trades_night", int, 8)),
        night_loss_stop_pct=dec("night_loss_stop_pct", "0.10"),
        min_pool_liquidity_usd=dec("min_pool_liquidity_usd", "25000"),
        red_size_mult=dec("red_size_mult", "0.5"),
        red_max_positions=int(db.get_setting(conn, "red_max_positions", int, 1)),
        quiet_max_positions=int(db.get_setting(conn, "quiet_max_positions", int, 1)),
        ticket_tiers=db.get_setting(conn, "ticket_tiers", str, "20000:30,50000:60") or "",
        sizing_stop_pct=dec("sizing_stop_pct", "0.65"),
        max_exposure_pct=dec("max_exposure_pct", "0.15"),
    )


def get_mode(conn) -> str:
    env = os.environ.get("FOMO_MODE")
    if env:
        return env.strip().upper()
    return (db.get_setting(conn, "mode", str, "PAPER") or "PAPER").strip().upper()


def iso_utc(dt):
    """UTC ISO-8601 used by Risk (`iso()`) and by desk_flags.night_key."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def night_window(now=None, reset_hour=12, tz_name="UTC"):

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    tz = ZoneInfo(tz_name)
    local = now.astimezone(tz)
    start = local.replace(hour=int(reset_hour), minute=0, second=0, microsecond=0)
    if local < start:
        start -= timedelta(days=1)
    end = start + timedelta(days=1)
    return start, end


def _in_window(iso, start, end):
    if not iso:
        return False
    try:
        dt = db.iso_to_dt(iso)
    except (ValueError, TypeError):
        return False
    return start <= dt < end


def _meta(row):
    raw = row["meta"] if "meta" in row.keys() else None
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return {}


def position_cost_usd(row) -> Decimal:
    meta = _meta(row)
    for k in ("cost_usd", "size_usd", "sizeUsd"):
        if meta.get(k) is not None:
            return D(meta[k])
    qty, entry = row["qty"], row["entry_price"]
    if qty is not None and entry is not None:
        return D(qty) * D(entry)
    return Decimal("0")


def position_pnl(row, mark=None) -> Decimal:
    qty = row["qty"]
    entry = row["entry_price"]
    if qty is None or entry is None:
        meta = _meta(row)
        if meta.get("pnl") is not None:
            return D(meta["pnl"])
        return Decimal("0")
    if row["status"] == "closed":
        exitp = row["exit_price"]
        if exitp is None:
            return Decimal("0")
        return (D(exitp) - D(entry)) * D(qty)
    if mark is None:
        return Decimal("0")
    return (D(mark) - D(entry)) * D(qty)


def latest_mark(conn, mint):
    r = conn.execute("SELECT price_usd FROM latest_prices WHERE mint=?", (mint,)).fetchone()
    if r and r["price_usd"] is not None:
        return D(r["price_usd"])
    return None


def latest_liquidity(conn, mint, pool=None):
    if pool:
        r = conn.execute(
            "SELECT liquidity_usd FROM prices WHERE mint=? AND pool=? ORDER BY id DESC LIMIT 1",
            (mint, pool),
        ).fetchone()
        if r and r["liquidity_usd"] is not None:
            return D(r["liquidity_usd"])
    r = conn.execute("SELECT liquidity_usd FROM latest_prices WHERE mint=?", (mint,)).fetchone()
    if r and r["liquidity_usd"] is not None:
        return D(r["liquidity_usd"])
    r = conn.execute(
        "SELECT liquidity_usd FROM candidates WHERE mint=? ORDER BY id DESC LIMIT 1", (mint,)
    ).fetchone()
    if r and r["liquidity_usd"] is not None:
        return D(r["liquidity_usd"])
    return None


def dip_wait_reserved(conn) -> Decimal:
    r = conn.execute(
        "SELECT COALESCE(SUM(size_usd),0) s FROM dip_entry_waits WHERE status='waiting'"
    ).fetchone()
    return D(r["s"] if r else 0)


def open_position_cost(conn) -> Decimal:
    total = Decimal("0")
    for row in conn.execute("SELECT * FROM positions WHERE status='open'"):
        total += position_cost_usd(row)
    return total


def paper_cash(conn) -> Decimal:
    r = conn.execute("SELECT cash FROM paper_account WHERE id=1").fetchone()
    if r is None:
        return D(db.get_setting(conn, "paper_starting_cash", str, "1000.00"))
    return D(r["cash"])


def set_paper_cash(conn, cash, session_key=None, session_start_equity=None):
    now = db.now_iso()
    row = conn.execute("SELECT * FROM paper_account WHERE id=1").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO paper_account(id,cash,session_key,session_start_equity,updated_at) VALUES(1,?,?,?,?)",
            (float(cash), session_key, None if session_start_equity is None else float(session_start_equity), now),
        )
        return
    sk = session_key if session_key is not None else row["session_key"]
    eq = row["session_start_equity"] if session_start_equity is None else float(session_start_equity)
    conn.execute(
        "UPDATE paper_account SET cash=?, session_key=?, session_start_equity=?, updated_at=? WHERE id=1",
        (float(cash), sk, eq, now),
    )


def live_cash(balances_raw=None, client=None):
    """LIVE only: cash key of /balances via fields.py. Never called in PAPER."""
    raw = balances_raw
    if raw is None:
        client = client or api
        raw = client.balances()
    return D(fields.cash(raw))


def wallet_cash(conn, mode, balances_raw=None, client=None, paper_cash_override=None) -> Decimal:
    if mode == "LIVE":
        return cents(live_cash(balances_raw=balances_raw, client=client))
    if paper_cash_override is not None:
        return cents(paper_cash_override)
    return cents(paper_cash(conn))


def exposure_usd(conn) -> Decimal:
    """Cost of open positions + size of waiting (sized, unfilled) dip-entry orders.

    A filled order has dip_entry_waits.status='filled' and is counted as its open position;
    a waiting row whose mint is already open is not counted twice. Skipped waits and closed
    positions drop out on their own."""
    total = Decimal("0")
    open_mints = set()
    if db._has_table(conn, "positions"):
        for row in conn.execute("SELECT * FROM positions WHERE status='open'"):
            total += position_cost_usd(row)
            if row["mint"]:
                open_mints.add(row["mint"])
    if db._has_table(conn, "dip_entry_waits"):
        for r in conn.execute("SELECT mint, size_usd FROM dip_entry_waits WHERE status='waiting'"):
            if r["mint"] in open_mints:
                continue
            total += D(r["size_usd"] or 0)
    return total


def current_equity(conn, mode, balances_raw=None, client=None, paper_cash_override=None) -> Decimal:
    """Current equity: wallet cash + open positions at their latest mark (entry price if no mark).
    Waiting dip-entry orders are still cash, so they are not added."""
    eq = wallet_cash(conn, mode, balances_raw=balances_raw, client=client,
                     paper_cash_override=paper_cash_override)
    if db._has_table(conn, "positions"):
        for row in conn.execute("SELECT * FROM positions WHERE status='open'"):
            qty, entry = row["qty"], row["entry_price"]
            mark = latest_mark(conn, row["mint"]) if row["mint"] else None
            px = mark if mark is not None else (D(entry) if entry is not None else None)
            if qty is not None and px is not None:
                eq += D(qty) * D(px)
            else:
                eq += position_cost_usd(row)
    return eq


def compute_free_cash(conn, mode, balances_raw=None, client=None, paper_cash_override=None) -> Decimal:
    cash = wallet_cash(conn, mode, balances_raw=balances_raw, client=client,
                       paper_cash_override=paper_cash_override)
    include = db.get_setting(conn, "cash_includes_positions", str, "0") == "1"
    return free_cash(cash, dip_wait_reserved(conn), open_position_cost(conn),
                     cash_includes_positions=include)


def session_state(conn, now=None):
    reset = db.get_setting(conn, "night_reset_hour", int, 12)
    tz_name = db.get_setting(conn, "night_timezone", str, "UTC")
    start, end = night_window(now, reset, tz_name)
    key = start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return key, start, end


def ensure_session(conn, mode, now=None, paper_cash_override=None):
    key, start, end = session_state(conn, now)
    row = conn.execute("SELECT * FROM paper_account WHERE id=1").fetchone()
    if row is None or row["session_key"] != key:
        # Equity at session start: wallet cash + open position cost (dip-wait is still in wallet).
        cash = wallet_cash(conn, mode, paper_cash_override=paper_cash_override)
        equity = cash + open_position_cost(conn)
        if mode == "PAPER":
            current = paper_cash(conn) if paper_cash_override is None else D(paper_cash_override)
            set_paper_cash(conn, current, session_key=key, session_start_equity=float(equity))
        else:
            # Persist the session snapshot even in LIVE so night-loss has a baseline.
            if row is None:
                set_paper_cash(conn, cash, session_key=key, session_start_equity=float(equity))
            else:
                conn.execute(
                    "UPDATE paper_account SET session_key=?, session_start_equity=?, updated_at=? WHERE id=1",
                    (key, float(equity), db.now_iso()),
                )
    row = conn.execute("SELECT * FROM paper_account WHERE id=1").fetchone()
    equity = D(row["session_start_equity"] or 0) if row else Decimal("0")
    return key, start, end, equity


def trades_tonight(conn, start, end) -> int:
    n_pos = 0
    opened = set()
    for r in conn.execute("SELECT mint, opened_at FROM positions"):
        if _in_window(r["opened_at"], start, end):
            n_pos += 1
            opened.add(r["mint"])
    n_wait = 0
    # Every still-waiting order counts toward tonight's cap, even if it was reserved before the
    # night reset (Trevor approved 2026-12-22). Once filled it is a position and counted there.
    for r in conn.execute("SELECT mint, reserved_at FROM dip_entry_waits WHERE status='waiting'"):
        if r["mint"] not in opened:
            n_wait += 1
    return n_pos + n_wait


def no_buys_tonight_active(conn, night_key) -> bool:
    """True when Risk's desk_flags.no_buys_tonight is set for *this* night window.

    Risk writes key='no_buys_tonight', value='1', night_key=iso(window start).
    It does not delete the row at reset: a new night has a different night_key, so
    a stale flag is ignored and Brain resumes. A cleared flag (row deleted, or
    value in {0, '', false, no}) also resumes.
    """
    if not db._has_table(conn, "desk_flags"):
        return False
    row = conn.execute(
        "SELECT value, night_key FROM desk_flags WHERE key='no_buys_tonight'"
    ).fetchone()
    if row is None:
        return False
    val = (row["value"] or "").strip().lower()
    if val in ("", "0", "false", "no", "off"):
        return False
    # Must belong to the current night window (Risk's reset mechanism).
    if not row["night_key"] or row["night_key"] != night_key:
        return False
    return True


def night_loss_reset(conn, night_key):
    """Risk's paper-test reset (Trevor approved 2026-11-28 4:51 AM CT).

    desk_flags row key='night_loss_reset', night_key=current night,
    payload={"since_ts": iso, "session_start_equity": num}. While its night_key matches,
    night loss counts only sells with ts >= since_ts and open positions opened at/after
    since_ts, against the payload equity. Returns (since_dt, equity) or None.
    """
    if not db._has_table(conn, "desk_flags"):
        return None
    row = conn.execute(
        "SELECT night_key, payload FROM desk_flags WHERE key='night_loss_reset'"
    ).fetchone()
    if row is None or not row["night_key"] or row["night_key"] != night_key:
        return None
    try:
        data = json.loads(row["payload"] or "{}")
        since = datetime.fromisoformat(str(data["since_ts"]).replace("Z", "+00:00"))
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        equity = D(data["session_start_equity"])
    except Exception as e:
        log.warning("night_loss_reset row unreadable, ignoring: %s", e)
        return None
    return since, equity


def night_pnl(conn, start, end, opened_since=None):
    """Realized + unrealized night P&L, aligned with Risk Guard.check_night_loss.

    Calls db.ensure_fill_cost_columns so older DBs have the per-fill cost columns.
    Realized: sum of paper_fills.realized_pnl_usd for sells in [start, end), skipping
              NULLs; if realized_pnl_usd is NULL but cost_basis_usd is set, use
              (price - cost_basis_usd) * qty. Never re-derives from the current
              positions.entry_price (which can change after an average-up).
    Unrealized: open positions with qty>0, (db.latest_dex_price - entry) * qty.
    Unpriced open positions are skipped (same as Risk: counted in unpriced, not in the sum).
    Returns (realized, unrealized, loss) where loss = max(0, -(realized+unrealized)).
    """
    if not hasattr(db, "ensure_fill_cost_columns"):
        raise RuntimeError("db.ensure_fill_cost_columns is missing")
    db.ensure_fill_cost_columns(conn)
    s, e = iso_utc(start), iso_utc(end)
    realized = Decimal("0")
    if db._has_table(conn, "paper_fills"):
        for r in conn.execute(
            "SELECT qty, price, realized_pnl_usd, cost_basis_usd FROM paper_fills "
            "WHERE side='sell' AND ts>=? AND ts<?",
            (s, e),
        ):
            if r["realized_pnl_usd"] is not None:
                realized += D(r["realized_pnl_usd"])
            elif r["cost_basis_usd"] is not None and r["price"] is not None and r["qty"] is not None:
                realized += (D(r["price"]) - D(r["cost_basis_usd"])) * D(r["qty"])
            # else: no stored per-fill cost basis — skip, never use today's entry_price
    unrealized = Decimal("0")
    since_iso = iso_utc(opened_since) if opened_since is not None else None
    for p in conn.execute("SELECT * FROM positions WHERE status='open' AND COALESCE(qty,0)>0"):
        if since_iso is not None and (p["opened_at"] or "") < since_iso:
            continue
        mark = db.latest_dex_price(conn, p["mint"])
        if mark is None or p["entry_price"] is None:
            continue
        unrealized += (D(mark) - D(p["entry_price"])) * D(p["qty"])
    net = realized + unrealized
    loss = -net if net < 0 else Decimal("0")
    return realized, unrealized, loss


def night_loss(conn, start, end, opened_since=None) -> Decimal:
    _, _, loss = night_pnl(conn, start, end, opened_since=opened_since)
    return loss



# Expected sources written by a future Scanner/Risk (or db.regime / db.lessons).
# Neither exists on the desk today; readers are no-ops (GREEN / no lessons) when missing.
_REGIME_TABLES = ("regime", "market_mode")
_REGIME_MODE_COLS = ("mode", "market_mode", "regime", "value")
_REGIME_TS_COLS = ("ts", "updated_at", "created_at", "set_at")
_LESSONS_TABLES = ("lessons",)
_SOURCE_MISSING_LOGGED = {"regime": False, "lessons": False}


def reset_source_missing_logs():
    """Test helper: allow the one-shot missing-source lines to be emitted again."""
    _SOURCE_MISSING_LOGGED["regime"] = False
    _SOURCE_MISSING_LOGGED["lessons"] = False


def _safe_ident(name) -> str | None:
    if not name or not isinstance(name, str):
        return None
    if not all(c.isalnum() or c == "_" for c in name):
        return None
    return name


def _table_columns(conn, name):
    ident = _safe_ident(name)
    if not ident:
        return []
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({ident})")]


def _col(columns, *candidates):
    lower = {c.lower(): c for c in columns}
    for name in candidates:
        if name.lower() in lower:
            return lower[name.lower()]
    return None


def _log_source_missing_once(kind, message):
    if _SOURCE_MISSING_LOGGED.get(kind):
        return
    _SOURCE_MISSING_LOGGED[kind] = True
    log.warning(message)


def _mode_from_callable(fn, conn):
    try:
        raw = fn(conn)
    except TypeError:
        raw = fn()
    if isinstance(raw, dict):
        for k in ("mode", "market_mode", "regime", "value"):
            if raw.get(k) is not None:
                return raw[k]
        return None
    return raw


def read_market_mode(conn) -> str:
    """Read GREEN/RED/QUIET from the desk regime source. Never infers a mode from prices.

    Expected table `regime` (or `market_mode`) with a mode column (mode / market_mode /
    regime / value). Optional helpers: db.read_regime or db.regime. A settings key
    `market_mode` or `regime` is also accepted if present.

    If no source exists, logs 'regime source missing' once and returns GREEN.
    An existing but empty/unrecognised source also returns GREEN (do not guess RED/QUIET).
    """
    for attr in ("read_regime", "regime"):
        fn = getattr(db, attr, None)
        if callable(fn):
            raw = _mode_from_callable(fn, conn)
            if raw is not None and str(raw).strip() != "":
                return normalize_market_mode(raw)
            return "GREEN"

    found_table = False
    for table in _REGIME_TABLES:
        if not db._has_table(conn, table):
            continue
        found_table = True
        cols = _table_columns(conn, table)
        mode_col = _col(cols, *_REGIME_MODE_COLS)
        if not mode_col:
            continue
        ident = _safe_ident(table)
        mode_ident = _safe_ident(mode_col)
        ts_col = _col(cols, *_REGIME_TS_COLS)
        id_col = _col(cols, "id")
        if ts_col and _safe_ident(ts_col):
            order = f"{_safe_ident(ts_col)} DESC"
        elif id_col and _safe_ident(id_col):
            order = f"{_safe_ident(id_col)} DESC"
        else:
            order = "ROWID DESC"
        row = conn.execute(
            f"SELECT {mode_ident} AS mode FROM {ident} ORDER BY {order} LIMIT 1"
        ).fetchone()
        if row is None or row["mode"] is None or str(row["mode"]).strip() == "":
            return "GREEN"
        return normalize_market_mode(row["mode"])
    if found_table:
        return "GREEN"

    for key in ("market_mode", "regime"):
        # Only treat as a source if the key has been written (do not invent from defaults).
        if not db._has_table(conn, "settings"):
            break
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if row is not None and row["value"] is not None and str(row["value"]).strip() != "":
            return normalize_market_mode(row["value"])

    _log_source_missing_once("regime", "regime source missing")
    return "GREEN"


def _lesson_status_active(status) -> bool:
    if status is None or str(status).strip() == "":
        return True  # no status column / null -> treat as active
    return str(status).strip().lower() in ("active", "on", "1", "true", "yes")


def load_active_lessons(conn) -> list:
    """Load active lessons from db.lessons / db.active_lessons or a `lessons` table.

    Expected columns: tag, field (or check_field / check), operator (or op), value, status.
    Missing source: log 'lessons source missing' once and return [].
    """
    for attr in ("active_lessons", "lessons"):
        fn = getattr(db, attr, None)
        if callable(fn):
            try:
                rows = fn(conn)
            except TypeError:
                rows = fn()
            out = []
            for item in rows or []:
                if isinstance(item, dict):
                    status = item.get("status", item.get("state"))
                    if _lesson_status_active(status):
                        out.append(item)
            return out

    found_table = False
    out = []
    for table in _LESSONS_TABLES:
        if not db._has_table(conn, table):
            continue
        found_table = True
        cols = _table_columns(conn, table)
        tag_col = _col(cols, "tag", "name", "lesson")
        field_col = _col(cols, "field", "check_field", "check", "key")
        op_col = _col(cols, "operator", "op", "cmp")
        val_col = _col(cols, "value", "val", "threshold")
        status_col = _col(cols, "status", "state")
        if not tag_col or not field_col:
            continue
        ident = _safe_ident(table)
        select_cols = [f"{_safe_ident(tag_col)} AS tag", f"{_safe_ident(field_col)} AS field"]
        if op_col:
            select_cols.append(f"{_safe_ident(op_col)} AS operator")
        if val_col:
            select_cols.append(f"{_safe_ident(val_col)} AS value")
        if status_col:
            select_cols.append(f"{_safe_ident(status_col)} AS status")
        for row in conn.execute(f"SELECT {', '.join(select_cols)} FROM {ident}"):
            status = row["status"] if status_col else None
            if not _lesson_status_active(status):
                continue
            out.append({
                "tag": row["tag"],
                "field": row["field"],
                "operator": row["operator"] if op_col else None,
                "value": row["value"] if val_col else None,
            })
        return out
    if found_table:
        return out

    _log_source_missing_once("lessons", "lessons source missing")
    return []


def lesson_hit_for(conn, payload) -> str | None:
    lessons = load_active_lessons(conn)
    if not lessons:
        return None
    tag = first_lesson_hit(payload, lessons)
    if tag:
        log.info("lesson hit tag=%s mint=%s", tag, (payload or {}).get("mint"))
    return tag


def open_or_waiting_count(conn) -> int:
    """Distinct mints that are an open position or a waiting dip-entry reservation."""
    mints = set()
    if db._has_table(conn, "positions"):
        for r in conn.execute("SELECT mint FROM positions WHERE status='open'"):
            if r["mint"]:
                mints.add(r["mint"])
    if db._has_table(conn, "dip_entry_waits"):
        for r in conn.execute("SELECT mint FROM dip_entry_waits WHERE status='waiting'"):
            if r["mint"]:
                mints.add(r["mint"])
    return len(mints)


def already_emitted(conn, mint) -> bool:
    return conn.execute("SELECT 1 FROM brain_emissions WHERE mint=?", (mint,)).fetchone() is not None


def already_held(conn, mint) -> bool:
    if conn.execute("SELECT 1 FROM positions WHERE mint=? AND status='open'", (mint,)).fetchone():
        return True
    if conn.execute("SELECT 1 FROM dip_entry_waits WHERE mint=? AND status='waiting'", (mint,)).fetchone():
        return True
    return False


ANALYST_BLOCK_KEYS = (
    "price_usd", "price_ts", "liquidity_usd", "scanner_liq_usd",
    "creator", "creator_balance", "creator_balance_ts", "token_warnings",
    "coin_url",
)


def _layer_data(payload, *, name=None, layer=None) -> dict:
    for item in payload.get("layers") or []:
        if not isinstance(item, dict):
            continue
        if name and item.get("name") == name:
            return item.get("data") or {}
        if layer is not None and item.get("layer") == layer:
            return item.get("data") or {}
    return {}


def _copy_number(val):
    """Copy a numeric field; unparseable or missing -> None (never invented)."""
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _copy_text(val):
    if val is None or val == "":
        return None
    return val


def analyst_block(payload, bus_id=None) -> dict:
    """Pass-through of Analyst fields Executor needs for re-checks.

    Prefers top-level keys on the Analyst bus.brain payload (the shape in
    notes/executor_fix_proposal.md). If those are missing, maps the fields
    that actually appear on recent Analyst messages: coin_url, and layer 5
    data.liq_now / data.liq_at_scan. Anything not present is null; nothing
    is invented (desk prices, guesses, or the Analyst decision `ts` are not
    used as price_ts).
    """
    payload = payload or {}
    liq = _layer_data(payload, name="liquidity") or _layer_data(payload, layer=5)
    candidate = payload.get("candidate") if isinstance(payload.get("candidate"), dict) else {}

    def first_number(*vals):
        for v in vals:
            n = _copy_number(v)
            if n is not None:
                return n
        return None

    warnings = payload["token_warnings"] if "token_warnings" in payload else None
    block = {
        "price_usd": first_number(payload.get("price_usd")),
        "price_ts": _copy_text(payload.get("price_ts")),
        "liquidity_usd": first_number(payload.get("liquidity_usd"), (liq or {}).get("liq_now")),
        "scanner_liq_usd": first_number(
            payload.get("scanner_liq_usd"),
            (liq or {}).get("liq_at_scan"),
            candidate.get("scanner_liq_usd"),
        ),
        "creator": _copy_text(payload.get("creator")),
        "creator_balance": first_number(payload.get("creator_balance")),
        "creator_balance_ts": _copy_text(payload.get("creator_balance_ts")),
        "token_warnings": warnings,
        "coin_url": _copy_text(payload.get("coin_url")),
        "bus_id": bus_id,
    }
    return block


def liquidity_for(payload, conn) -> Decimal | None:
    liq = extract_liquidity_usd(payload)
    if liq is not None:
        return liq
    return latest_liquidity(conn, payload.get("mint"), payload.get("pool"))


def log_decision(decision, mode, market_mode="GREEN"):
    d = decision
    log.info(
        "mint=%s score=%s social_pts=%s cash=%s raw_size=%s after_score=%s after_shill=%s "
        "after_red=%s cap_liquidity=%s cap_ticket=%s final_size=%s capHit=%s reason=%r "
        "pctOfCash=%s mode=%s market_mode=%s",
        d.mint, d.score, d.social_pts, usd_str(d.cash),
        usd_str(d.raw_size) if d.raw_size is not None else "n/a",
        usd_str(d.after_score) if d.after_score is not None else "n/a",
        usd_str(d.after_shill) if d.after_shill is not None else "n/a",
        usd_str(d.after_red) if getattr(d, "after_red", None) is not None else "n/a",
        usd_str(d.cap_liquidity) if d.cap_liquidity is not None else "n/a",
        usd_str(d.cap_ticket) if d.cap_ticket is not None else "n/a",
        usd_str(d.sizeUsd), d.capHit or "none", d.reason, d.pctOfCash, mode, market_mode,
    )


def reserve_and_emit(conn, decision, payload, mode, analyst_bus_id=None):
    """Publish a sized order to bus.executor with an Analyst pass-through block.

    $0 skips are not published (Executor only needs sized orders). They are
    still logged via log_decision. If this is a real size, lock the mint and
    reserve dip-wait cash.
    """
    body = decision.bus_payload()
    body["mode"] = mode
    if payload.get("pool"):
        body["pool"] = payload["pool"]
    if payload.get("symbol"):
        body["symbol"] = payload["symbol"]
    body["analyst"] = analyst_block(payload, bus_id=analyst_bus_id)
    if decision.skipped or not decision.lock or decision.sizeUsd <= 0:
        return None
    # One transaction: publish + lock + reservation + waiting_mints commit together or not at all,
    # so a crash cannot leave a published order without its brain_emissions lock (which would let
    # the same mint be sized and published twice). Trevor approved 2026-12-22.
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        if decision.lock and conn.execute(
                "SELECT 1 FROM brain_emissions WHERE mint=?", (decision.mint,)).fetchone():
            if own_tx:
                conn.execute("ROLLBACK")
            log.warning("mint=%s already locked in brain_emissions; not publishing again", decision.mint)
            return None
        bus_id = bus.publish(TOPIC_OUT, body, SENDER, conn=conn)
        if decision.lock:
            now = db.now_iso()
            conn.execute(
                "INSERT INTO brain_emissions(mint,size_usd,score,payload,bus_id,emitted_at) VALUES(?,?,?,?,?,?)",
                (decision.mint, decision.sizeUsd, decision.score, db.jdump(body), bus_id, now),
            )
            conn.execute(
                "INSERT OR REPLACE INTO dip_entry_waits(mint,size_usd,reserved_at,status,pool,symbol,bus_id,meta) "
                "VALUES(?,?,?,'waiting',?,?,?,?)",
                (decision.mint, decision.sizeUsd, now, payload.get("pool"), payload.get("symbol"),
                 bus_id, db.jdump({"source": "brain", "reason": decision.reason})),
            )
            # So Scanner prices the waiting dip-entry mint (state='waiting').
            pool = payload.get("pool") or ""
            conn.execute(
                "INSERT OR IGNORE INTO waiting_mints(mint,pool,added_at,state,meta) VALUES(?,?,?,?,?)",
                (decision.mint, pool, now, "waiting",
                 db.jdump({"role": "dip_entry", "size_usd": decision.sizeUsd, "source": "brain"})),
            )
        if own_tx:
            conn.execute("COMMIT")
    except Exception:
        if own_tx and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return bus_id


def handle_payload(conn, payload, mode, now=None, balances_raw=None, client=None,
                   paper_cash_override=None, analyst_bus_id=None):
    """Size one Analyst (or test) payload. Returns the Decision (or None if ignored)."""
    if payload.get("type") == "risk_no_buys_tonight":
        log.info("acked Risk no_buys_tonight notice (night_key=%s); flag is read from desk_flags",
                 payload.get("night_key"))
        return None
    mint = payload.get("mint")
    if not mint:
        log.warning("bus.brain message missing mint; ignoring")
        return None
    cfg = load_config(conn)
    score, social_pts = extract_score(payload)
    passed = is_passed(payload)
    shill = is_shill_ring(payload)
    night_key, start, end, session_equity = ensure_session(
        conn, mode, now=now, paper_cash_override=paper_cash_override
    )
    blocked = no_buys_tonight_active(conn, night_key)
    nl_start, nl_since = start, None
    reset = night_loss_reset(conn, night_key)
    if reset is not None:
        nl_since, session_equity = reset
        nl_start = max(start, nl_since)
    market = read_market_mode(conn)
    lesson_tag = lesson_hit_for(conn, payload)
    slots = open_or_waiting_count(conn)
    try:
        cash = compute_free_cash(
            conn, mode, balances_raw=balances_raw, client=client,
            paper_cash_override=paper_cash_override,
        )
    except (fields.FieldsError, api.NotConfigured, api.ApiError) as e:
        log.error("cannot read cash (mode=%s): %s", mode, e)
        decision = size_position(
            mint=mint, score=score, social_pts=social_pts, shill_ring=shill,
            free_cash_usd=0, liquidity_usd=None, passed=passed,
            already_emitted=already_emitted(conn, mint),
            already_held=already_held(conn, mint),
            no_buys_tonight=blocked, market_mode=market,
            open_or_waiting=slots, lesson_tag=lesson_tag, cfg=cfg,
        )
        # Override reason if the failure was cash, unless a higher-priority skip already applied.
        if passed and decision.reason not in ("not passed", "already sized", "already held",
                                              "no buys tonight (risk guard)"):
            decision = size_position(
                mint=mint, score=score, social_pts=social_pts, shill_ring=shill,
                free_cash_usd=0, liquidity_usd=extract_liquidity_usd(payload),
                passed=True, already_emitted=False, already_held=False,
                no_buys_tonight=blocked, market_mode=market,
                open_or_waiting=slots, lesson_tag=lesson_tag, cfg=cfg,
            )
            # size_position with 0 cash -> "no free cash"; keep that.
        log_decision(decision, mode, market_mode=market)
        if decision.lock and not decision.skipped and decision.sizeUsd > 0:
            reserve_and_emit(conn, decision, payload, mode, analyst_bus_id=analyst_bus_id)
        return decision

    liq = liquidity_for(payload, conn)
    exposure = exposure_usd(conn)
    equity_now = current_equity(
        conn, mode, balances_raw=balances_raw, client=client,
        paper_cash_override=paper_cash_override,
    )
    decision = size_position(
        mint=mint,
        score=score,
        social_pts=social_pts,
        shill_ring=shill,
        free_cash_usd=cash,
        liquidity_usd=liq,
        exposure_usd=exposure,
        equity_now=equity_now,
        trades_tonight=trades_tonight(conn, start, end),
        night_loss_usd=night_loss(conn, nl_start, end, opened_since=nl_since),
        session_start_equity=session_equity,
        already_emitted=already_emitted(conn, mint),
        already_held=already_held(conn, mint),
        no_buys_tonight=blocked,
        market_mode=market,
        open_or_waiting=slots,
        lesson_tag=lesson_tag,
        passed=passed,
        cfg=cfg,
    )
    log_decision(decision, mode, market_mode=market)
    if decision.lock and not decision.skipped and decision.sizeUsd > 0:
        reserve_and_emit(conn, decision, payload, mode, analyst_bus_id=analyst_bus_id)
    return decision


def process_pending(conn=None, mode=None, now=None, balances_raw=None, client=None,
                    paper_cash_override=None, limit=100):
    """Consume unacked bus.brain messages. Returns list of Decisions.

    Always uses bus.consume('bus.brain', consumer='brain') and bus.ack(id, 'brain').
    pass:false candidates are acked and returned (reason 'not passed') but not
    published to bus.executor. Other $0 skips are also logged and acked, never
    published to bus.executor.
    """
    own = conn is None
    conn = conn or db.connect()
    out = []
    try:
        init_brain(conn)
        mode = (mode or get_mode(conn)).upper()
        if mode not in ("PAPER", "LIVE"):
            raise ValueError(f"unknown mode {mode!r}; want PAPER or LIVE")
        # Roll the night session as soon as the night changes, not on the first Analyst message.
        ensure_session(conn, mode, now=now, paper_cash_override=paper_cash_override)
        for msg in bus.consume("bus.brain", consumer="brain", limit=limit, conn=conn):
            decision = handle_payload(
                conn, msg["payload"], mode, now=now, balances_raw=balances_raw,
                client=client, paper_cash_override=paper_cash_override,
                analyst_bus_id=msg["id"],
            )
            bus.ack(msg["id"], "brain", conn=conn)
            if decision is not None:
                out.append(decision)
        return out
    finally:
        if own:
            conn.close()


def drain_pending(conn=None, mode=None, limit=100, **kw):
    """Ack the whole unacked backlog, even if it is larger than one consume batch."""
    own = conn is None
    conn = conn or db.connect()
    out, acked = [], 0
    try:
        while True:
            pending = bus.consume("bus.brain", consumer="brain", limit=limit, conn=conn)
            if not pending:
                break
            out.extend(process_pending(conn, mode=mode, limit=limit, **kw))
            acked += len(pending)
            if len(pending) < limit:
                break
        return out, acked
    finally:
        if own:
            conn.close()


def run_loop(max_ticks=None, poll_s=None):
    """Poll bus.brain forever. A short-lived DB connection per tick survives box sleep;
    if the process itself is killed while the box sleeps, supervise_brain.sh relaunches it.
    After a long idle gap, we log a resume and drain any backlog immediately."""
    setup_logging()
    db.init_db()
    ticks = 0
    interval = 1.0 if poll_s is None else float(poll_s)
    last_ok = time.monotonic()
    log.info("brain loop starting db=%s mode will be read each tick", db.DB_PATH)
    while True:
        conn = db.connect()
        try:
            init_brain(conn)
            mode = get_mode(conn)
            # Roll session_start_equity at the night reset (8 PM CT) on every tick, even with no messages.
            ensure_session(conn, mode)
            if mode == "LIVE":
                log.warning("LIVE mode is configured; Brain will read /balances cash but will not click or send orders itself")
            if poll_s is None:
                interval = db.get_setting(conn, "brain_poll_s", float, 1.0) or 1.0
            gap = time.monotonic() - last_ok
            if gap > 30:
                log.info("resuming after %.1fs idle gap (box sleep or stall); draining bus.brain mode=%s",
                         gap, mode)
            decisions, acked = drain_pending(conn, mode=mode)
            if acked:
                sized = sum(1 for d in decisions if d.lock)
                skipped = acked - sized
                log.info("drained acked=%d sized=%d skipped_or_noticed=%d mode=%s",
                         acked, sized, skipped, mode)
            last_ok = time.monotonic()
        except KeyboardInterrupt:
            log.info("stopped")
            return
        except Exception:
            log.exception("brain loop error; will retry after %.1fs", interval)
        finally:
            conn.close()
        ticks += 1
        if max_ticks is not None and ticks >= max_ticks:
            return
        time.sleep(interval)


def what_if(args):
    """PAPER what-if sizing with no bus side effects (pure sizer + printed JSON)."""
    cfg = SizerConfig()
    if args.max_ticket is not None:
        cfg = replace(cfg, max_ticket_usd=D(args.max_ticket))
    d = size_position(
        mint=args.mint, score=args.score, social_pts=args.social_pts or 0,
        shill_ring=bool(args.shill), free_cash_usd=args.cash, liquidity_usd=args.liquidity,
        trades_tonight=args.trades_tonight or 0, night_loss_usd=args.night_loss or 0,
        session_start_equity=args.session_equity, cfg=cfg,
    )
    print(json.dumps(d.bus_payload(), indent=2))
    print(f"card: {d.card['title']} | {d.card['line']}"
          + (f" | {d.card['cap']}" if d.card.get("cap") else " | no cap"))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["init", "once", "run", "size"])
    ap.add_argument("--mode", choices=["PAPER", "LIVE"], help="override settings/FOMO_MODE")
    ap.add_argument("--max-ticks", type=int)
    ap.add_argument("--mint", default="WHATIF")
    ap.add_argument("--score", type=float)
    ap.add_argument("--cash", type=float)
    ap.add_argument("--liquidity", type=float)
    ap.add_argument("--shill", action="store_true")
    ap.add_argument("--social-pts", type=float, dest="social_pts")
    ap.add_argument("--trades-tonight", type=int, dest="trades_tonight")
    ap.add_argument("--night-loss", type=float, dest="night_loss")
    ap.add_argument("--session-equity", type=float, dest="session_equity")
    ap.add_argument("--max-ticket", type=float, dest="max_ticket")
    a = ap.parse_args(argv)
    if a.cmd == "size":
        if a.score is None or a.cash is None or a.liquidity is None:
            ap.error("size requires --score --cash --liquidity")
        return what_if(a)
    setup_logging()
    db.init_db()
    conn = db.connect()
    try:
        init_brain(conn)
        if a.cmd == "init":
            print("brain initialised", db.DB_PATH)
            return 0
        if a.cmd == "once":
            mode = a.mode or get_mode(conn)
            decisions = process_pending(conn, mode=mode)
            print(json.dumps([d.bus_payload() for d in decisions], indent=2))
            return 0
    finally:
        conn.close()
    if a.cmd == "run":
        run_loop(max_ticks=a.max_ticks)
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
