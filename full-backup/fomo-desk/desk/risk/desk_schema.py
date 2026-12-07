"""Additive schema for the Sell path + Risk guard. Safe to run repeatedly.

Only ADDs columns/tables/settings (INSERT OR IGNORE). Never drops, deletes or rewrites rows.
Shared by risk/risk_guard.py and desk_bridge.py.
"""
import os
import sys

DESK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if DESK_DIR not in sys.path:
    sys.path.insert(0, DESK_DIR)
import db  # noqa: E402

DESK_URL = "https://fomo-desk.netlify.app"
BRIDGE_URL = os.environ.get("FOMO_BRIDGE_URL", "http://127.0.0.1:8787")

# Click-lane priorities (higher runs first)
PRIO_RISK_SELL = 100
PRIO_EXECUTOR_TP = 50
PRIO_EXECUTOR_BUY = 10

ADD_COLUMNS = {
    "positions": [
        ("peak", "REAL"),                    # high-water USD/token since entry
        ("stop_line", "REAL"),               # absolute stop price; only ever tightens
        ("tp_done", "INTEGER DEFAULT 0"),
        ("creator", "TEXT"),                 # creator wallet (real lookup only)
        ("creator_balance_at_buy", "REAL"),  # RPC reading at/after verified buy
        ("creator_baseline_ts", "TEXT"),
        ("no_price_streak", "INTEGER DEFAULT 0"),
        ("last_liq_usd", "REAL"),            # liquidity at previous Risk poll
        ("last_price_usd", "REAL"),
        ("last_poll_ts", "TEXT"),
        ("sell_pending", "INTEGER"),         # click_queue id of the in-flight sell (exit lock); NULL = free
        ("exit_lock_at", "TEXT"),
        ("sell_fail_count", "INTEGER DEFAULT 0"),
        ("sell_blocked_until", "TEXT"),      # clicker gave up: guard stops re-queueing until this UTC time
    ],
    "click_queue": [
        ("click_attempts", "INTEGER DEFAULT 0"),
    ],
    "prices": [
        ("volume_m5", "REAL"),
        ("source", "TEXT"),                  # 'scanner' | 'risk'
    ],
}

TABLES = """
CREATE TABLE IF NOT EXISTS click_queue (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  ts           TEXT NOT NULL,
  priority     INTEGER NOT NULL,
  kind         TEXT NOT NULL,          -- risk_sell | executor_tp | executor_buy
  mint         TEXT NOT NULL,
  symbol       TEXT,
  position_id  INTEGER,
  side         TEXT NOT NULL,          -- buy | sell
  pct          REAL,
  usd          REAL,
  reason       TEXT,
  status       TEXT NOT NULL DEFAULT 'queued',  -- queued | in_progress | done | failed | cancelled
  actor        TEXT NOT NULL,
  qty_at_enqueue REAL,
  locked_by    TEXT,
  locked_at    TEXT,
  heartbeat_at TEXT,
  done_at      TEXT,
  result_json  TEXT
);
CREATE INDEX IF NOT EXISTS ix_click_queue_status ON click_queue(status, priority DESC, id);

CREATE TABLE IF NOT EXISTS activity_log (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  ts        TEXT NOT NULL,
  ts_ct     TEXT,
  actor     TEXT NOT NULL,
  side      TEXT NOT NULL,             -- buy | sell | skip | guard | warn | flag
  symbol    TEXT,
  mint      TEXT,
  text      TEXT NOT NULL,
  reason    TEXT,
  usd       REAL,
  qty       REAL,
  pct       REAL,
  payload   TEXT
);
CREATE INDEX IF NOT EXISTS ix_activity_ts ON activity_log(ts);

CREATE TABLE IF NOT EXISTS desk_flags (  -- e.g. key='no_buys_tonight' (read by Brain)
  key        TEXT PRIMARY KEY,
  value      TEXT,
  night_key  TEXT,
  reason     TEXT,
  set_by     TEXT,
  set_at     TEXT,
  payload    TEXT
);

CREATE TABLE IF NOT EXISTS risk_events (    -- every Risk JSON output
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  ts       TEXT NOT NULL,
  mint     TEXT,
  reason   TEXT,
  payload  TEXT NOT NULL
);
"""

RISK_SETTINGS = {
    "risk_hard_stop_pct": ("25", "Risk hard stop, PERCENT (25 = -25%). Risk never reads Brain's stop_pct (a sizing fraction)"),
    "plan_b_stop_pct": ("0.22", "SPECIFIED [22%]: plan B stop for slower clicks"),
    "stop_fire_pct": ("22", "APPROVED by Trevor (t6u): Risk fires the stop at -22% (percent). Hard stop stays stop_pct -25%"),
    "min_pool_liquidity_usd": ("8000", "Pre-buy liquidity floor, USD; Brain enforces (documented in fomo_web.md). Default = l2_min_liquidity_usd"),
    "dead_money_hours": ("3", "SPECIFIED [3h]"),
    "dead_money_min_gain_pct": ("0.05", "SPECIFIED [5%]"),
    "pulled_liq_drop_pct": ("0.80", "SPECIFIED [80%] liquidity drop in one poll"),
    "dev_dump_pct": ("0.50", "SPECIFIED [50%] creator balance drop since buy"),
    "no_price_polls": ("12", "SPECIFIED [12] consecutive polls with no price"),
    "trail_pct": ("0.40", "SPECIFIED [40%] Executor trail"),
    "tp_multiple": ("2.0", "Executor rules: sell 50% at entry*2"),
    "risk_poll_s": ("5", "SPECIFIED [5s] Risk DexScreener poll"),
    "dev_check_interval_s": ("60", "SPECIFIED [60s]"),
    "warnings_check_interval_s": ("60", "SPECIFIED [60s]"),
    "clicker_max_attempts": ("3", "Risk clicker: max clicks/attempts per queued sell (and failed sells per position in 15 min)"),
    "clicker_verify_timeout_s": ("20", "Risk clicker: wait this long for Sold • verified after a click"),
    "clicker_giveup_backoff_s": ("300", "After the clicker gives up, guard will not re-queue that position for this many seconds"),
    "clicker_poll_s": ("1", "Risk clicker loop interval"),
    "lock_stale_s": ("30", "ASSUMED: click lock considered stale after this many seconds"),
}


def ensure_schema(conn):
    conn.executescript(TABLES)
    for table, cols in ADD_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, typ in cols:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
    db.ensure_fill_cost_columns(conn)
    db.backfill_fill_cost_basis(conn)
    for k, (v, d) in RISK_SETTINGS.items():  # INSERT OR IGNORE: never overwrites a value
        conn.execute("INSERT OR IGNORE INTO settings(key,value,description,updated_at) VALUES(?,?,?,?)",
                     (k, v, d, db.now_iso()))


def ct_label(iso=None):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    dt = db.iso_to_dt(iso) if iso else datetime.now(timezone.utc)
    return dt.astimezone(ZoneInfo("America/Chicago")).strftime("%-I:%M %p CT")


def add_activity(conn, actor, side, text, symbol=None, mint=None, reason=None, usd=None, qty=None, pct=None,
                 payload=None, ts=None):
    ts = ts or db.now_iso()
    conn.execute(
        "INSERT INTO activity_log(ts,ts_ct,actor,side,symbol,mint,text,reason,usd,qty,pct,payload) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts, ct_label(ts), actor, side, symbol, mint, text, reason, usd, qty, pct, db.jdump(payload or {})))


def _pct_setting(conn, key, default_pct):
    """Risk percent keys are stored as PERCENT (22 = 22%). A value <= 1 is read as a fraction."""
    v = db.get_setting(conn, key, float, default_pct)
    if v is None or v <= 0:
        v = default_pct
    return v / 100.0 if v > 1 else v


def hard_stop_pct(conn):
    return _pct_setting(conn, "risk_hard_stop_pct", 25.0)


def fire_stop_pct(conn):
    """Fraction below entry where Risk fires: stop_fire_pct [22], never looser than risk_hard_stop_pct [25].
    Brain's stop_pct (sizing fraction) is deliberately NOT read here."""
    return min(_pct_setting(conn, "stop_fire_pct", 22.0), hard_stop_pct(conn))


def tighten_stop(conn, pos_id, entry, current_stop):
    """Stop is set at buy and only ever tightens (never moves down). Returns the stop line."""
    if entry is None:
        return current_stop
    target = float(entry) * (1 - fire_stop_pct(conn))
    new = target if current_stop is None else max(float(current_stop), target)
    if current_stop is None or new > float(current_stop):
        conn.execute("UPDATE positions SET stop_line=? WHERE id=?", (new, pos_id))
    return new


def ensure_paper_mode(conn):
    """Trevor (t6u): paper mode on. Writes mode='paper' (db.is_paper_mode is case-insensitive)."""
    cur = (db.get_setting(conn, "mode", str, "") or "").strip()
    if cur != "paper":  # writes the literal 'paper' (was 'PAPER'; Brain/db read it case-insensitively)
        db.set_setting(conn, "mode", "paper", "paper|live. Trevor t6u: paper mode on; guard + desk sell path use paper fills only")
    return "paper"


def acquire_exit_lock(conn, pos_id, queue_id):
    """Exit lock: only one sell in flight per position. Returns True if this queue row got the lock."""
    cur = conn.execute("UPDATE positions SET sell_pending=?, exit_lock_at=? WHERE id=? AND sell_pending IS NULL",
                       (queue_id, db.now_iso(), pos_id))
    return cur.rowcount == 1


def release_exit_lock(conn, pos_id, queue_id=None):
    if queue_id is None:
        conn.execute("UPDATE positions SET sell_pending=NULL, exit_lock_at=NULL WHERE id=?", (pos_id,))
    else:
        conn.execute("UPDATE positions SET sell_pending=NULL, exit_lock_at=NULL WHERE id=? AND sell_pending=?",
                     (pos_id, queue_id))
