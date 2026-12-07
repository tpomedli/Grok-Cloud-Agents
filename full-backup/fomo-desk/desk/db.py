"""Shared SQLite access for the FOMO Overnight Desk.

DB file: /workspace/fomo-desk/desk.db (override with env FOMO_DESK_DB), WAL mode.
Every bot opens its own short-lived connection via connect(); never share one across threads.
"""
import json
import os
import sqlite3
from datetime import datetime, timezone

DESK_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("FOMO_DESK_DB", os.path.join(DESK_DIR, "desk.db"))
SCHEMA_PATH = os.path.join(DESK_DIR, "schema.sql")

# Settings seeded on init (INSERT OR IGNORE: never overwrites values someone already set).
# The ONLY [bracketed] number given so far is [60]. Everything else is a Scanner-chosen
# placeholder default, flagged "PLACEHOLDER" - replace when the real value is known.
DEFAULT_SETTINGS = {
    "mode": ("paper", "Trading mode: paper (default, simulated wallet) or live (real FOMO API). Case-insensitive; Brain uses PAPER/LIVE and FOMO_MODE env. Already-set values are never overwritten."),
    "paper_start_cash_usd": ("1000", "[1000] Initial paper wallet cash USD, used only when paper_wallet is first created. Alias of Brain's paper_starting_cash."),
    "price_loop_interval_s": ("60", "[60] Scanner DexScreener price loop interval, seconds"),
    "helius_price_max_age_s": ("10", "[10] Scanner: use a helius_prices row (written by Risk's feed) as the current price only while younger than this many seconds. Older or missing rows fall back to DexScreener. Scanner never calls the Helius API or opens a websocket. wSOL is never read from helius_prices."),
    "api_poll_interval_s": ("60", "[60] Scanner FOMO api.py poll interval, seconds"),
    "dexscreener_batch_size": ("30", "Max mints per DexScreener tokens call (API limit is 30)"),
    "pool_scan_interval_s": ("45", "[45] new-pool source poll interval, seconds"),
    "pool_sources": ("dexscreener,geckoterminal", "Comma list of new-pool mint sources (see scanner.POOL_SOURCES); 'fomo' is a TODO stub"),
    "forward_pending": ("0", "TESTING ONLY: 1 = forward candidates to bus.analyst even if a layer returned 'pending' (rules unimplemented)"),
    # ---- Scanner-drafted layer 1-3 defaults (Trevor can edit). Numbers in [brackets] per brief. ----
    "rpc_url": ("https://api.mainnet-beta.solana.com", "Solana RPC for L1 (env RPC_URL overrides). Public RPC is rate limited"),
    "l1_require_mint_revoked": ("1", "L1: 1 = mintAuthority must be null"),
    "l1_require_freeze_revoked": ("1", "L1: 1 = freezeAuthority must be null"),
    "l1_red_extensions": ("transferFeeConfig,permanentDelegate,transferHook", "L1: Token-2022 extensions that are RED"),
    "l1_rpc_timeout_s": ("10", "L1: RPC timeout, seconds"),
    "l2_min_liquidity_usd": ("10000", "[10000] L2: min pool liquidity USD"),
    "l2_max_fdv_usd": ("5000000", "[5,000,000] L2: max FDV (falls back to marketCap)"),
    "l2_min_age_min": ("10", "[10] L2: min pool age in minutes (younger = wait, retried next cycle; matches Analyst >=10)"),
    "l2_max_age_h": ("24", "[24] L2: max pool age in hours (older pools are not 'new' and are skipped)"),
    "l2_quote_mints": ("So11111111111111111111111111111111111111112,EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                       "L2: allowed quote token mints (wSOL, USDC)"),
    "l3_min_txns_m5": ("10", "[10] L3: min buys+sells in last 5 min"),
    "l3_min_volume_h1": ("2000", "[2000] L3: min USD volume last hour"),
    "l3_max_price_change_h1_pct": ("100", "[100] L3: reject if DexScreener priceChange.h1 exceeds this percent; missing priceChange passes"),
    "l3_tonight_window_h": ("18", "PLACEHOLDER: 'seen tonight' lookback in hours for L3 dedupe"),
    "blocklist_mints": ("", "L3: comma list of blocked mints"),
    "opened_tonight_window_h": ("24", "PLACEHOLDER: a mint counts as 'opened tonight' for this many hours after opening"),
    "reconcile_on_poll": ("0", "1 = run balances reconcile on every api poll (default: only on start/after crash)"),
    "balances_ignore_mints": (
        "So11111111111111111111111111111111111111112,EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
        "PLACEHOLDER: comma list of mints in /balances that are cash/base assets, never adopted as positions",
    ),
}


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ms_to_iso(ms):
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_to_dt(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def connect(path=None):
    conn = sqlite3.connect(path or DB_PATH, timeout=30, isolation_level=None)  # autocommit; use BEGIN explicitly
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


FILL_COST_COLS = (
    ("cost_basis_usd", "REAL"),      # USD/token cost basis: sells = avg cost at the moment of the fill; buys = avg after it
    ("realized_pnl_usd", "REAL"),    # sells only: (price - cost_basis_usd) * qty, frozen at fill time
    ("cost_basis_source", "TEXT"),   # 'recorded' (written by paper_fill) | 'backfill_replay' | NULL = unknown
)


def ensure_fill_cost_columns(conn):
    """Additive migration: per-fill cost basis on paper_fills. Idempotent."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(paper_fills)")}
    if not have:
        return
    for name, typ in FILL_COST_COLS:
        if name not in have:
            conn.execute(f"ALTER TABLE paper_fills ADD COLUMN {name} {typ}")


def backfill_fill_cost_basis(conn):
    """Fill cost_basis_usd/realized_pnl_usd for old rows from the fills history only (no guessing).

    Replays each position's paper_fills in id order: buys build the running average cost; a sell gets the
    running average if at least one earlier buy fill is known for that position. If no earlier buy fill exists
    (e.g. adopted position), the row stays NULL (unknown). Rows that already have a value are not touched.
    Returns number of rows backfilled."""
    ensure_fill_cost_columns(conn)
    n = 0
    pids = [r[0] for r in conn.execute(
        "SELECT DISTINCT position_id FROM paper_fills WHERE position_id IS NOT NULL")]
    for pid in pids:
        qty = 0.0
        avg = None
        for f in conn.execute("SELECT * FROM paper_fills WHERE position_id=? ORDER BY id", (pid,)).fetchall():
            fq, fp = float(f["qty"]), float(f["price"])
            if f["side"] == "buy":
                avg = fp if (avg is None or qty <= 0) else (qty * avg + fq * fp) / (qty + fq)
                qty += fq
                if f["cost_basis_usd"] is None:
                    conn.execute("UPDATE paper_fills SET cost_basis_usd=?, cost_basis_source='backfill_replay' WHERE id=?",
                                 (avg, f["id"]))
                    n += 1
            else:
                if f["cost_basis_usd"] is None and avg is not None:
                    conn.execute("UPDATE paper_fills SET cost_basis_usd=?, realized_pnl_usd=?, cost_basis_source='backfill_replay' "
                                 "WHERE id=?", (avg, (fp - avg) * fq, f["id"]))
                    n += 1
                qty = max(0.0, qty - fq)
                if qty <= 1e-12:
                    avg = None
    return n


def init_db(path=None):
    """Create tables + seed default settings. Idempotent."""
    conn = connect(path)
    with open(SCHEMA_PATH) as f:
        conn.executescript(f.read())
    for k, (v, d) in DEFAULT_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO settings(key,value,description,updated_at) VALUES(?,?,?,?)",
                     (k, v, d, now_iso()))
    conn.execute("DELETE FROM settings WHERE key IN ('pool_source','new_pool_max_age_min')")  # obsolete
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(candidates)")]
    if "reject_reason" not in cols:  # migration for dbs created before layer rules existed
        conn.execute("ALTER TABLE candidates ADD COLUMN reject_reason TEXT")
    # Alias Brain's paper_starting_cash <-> paper_start_cash_usd if only one is set
    a = conn.execute("SELECT value FROM settings WHERE key='paper_start_cash_usd'").fetchone()
    b = conn.execute("SELECT value FROM settings WHERE key='paper_starting_cash'").fetchone()
    if a and not b:
        conn.execute("INSERT OR IGNORE INTO settings(key,value,description,updated_at) VALUES(?,?,?,?)",
                     ("paper_starting_cash", a["value"], "Alias of paper_start_cash_usd (Brain)", now_iso()))
    elif b and not a:
        conn.execute("INSERT OR IGNORE INTO settings(key,value,description,updated_at) VALUES(?,?,?,?)",
                     ("paper_start_cash_usd", b["value"], "[1000] Initial paper wallet cash USD", now_iso()))
    ensure_fill_cost_columns(conn)
    backfill_fill_cost_basis(conn)
    ensure_paper_wallet(conn)
    conn.close()


def get_setting(conn, key, cast=str, default=None):
    r = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if r is None or r["value"] is None:
        return default
    try:
        return cast(r["value"])
    except (ValueError, TypeError):
        return default


def set_setting(conn, key, value, description=None):
    conn.execute(
        "INSERT INTO settings(key,value,description,updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at, "
        "description=COALESCE(?, settings.description)",
        (key, str(value), description, now_iso(), description))


def all_settings(conn):
    return {r["key"]: r["value"] for r in conn.execute("SELECT key,value FROM settings")}


def jdump(obj):
    return json.dumps(obj, separators=(",", ":"), default=str)




class PaperError(RuntimeError):
    """Invalid paper fill (insufficient cash/qty, missing price, or not in paper mode)."""


def is_paper_mode(conn=None):
    """True when settings.mode (or env FOMO_MODE) is paper/PAPER. Default is paper."""
    env = os.environ.get("FOMO_MODE")
    own = conn is None
    conn = conn or connect()
    try:
        m = (env or get_setting(conn, "mode", str, "paper") or "paper").strip().lower()
        return m == "paper"
    finally:
        if own:
            conn.close()


def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _starting_cash(conn):
    v = get_setting(conn, "paper_start_cash_usd", str, None)
    if v is None:
        v = get_setting(conn, "paper_starting_cash", str, "1000")
    try:
        return float(v)
    except (TypeError, ValueError):
        return 1000.0


def ensure_paper_wallet(conn):
    """Create the paper_wallet (and paper_account) singleton if missing. Returns cash_usd.
    If Brain already funded paper_account, that cash is adopted rather than resetting to 1000."""
    row = conn.execute("SELECT cash_usd FROM paper_wallet WHERE id=1").fetchone()
    if row is None:
        cash = None
        if _has_table(conn, "paper_account"):
            pa = conn.execute("SELECT cash FROM paper_account WHERE id=1").fetchone()
            if pa is not None:
                cash = float(pa["cash"])
        if cash is None:
            cash = _starting_cash(conn)
        now = now_iso()
        conn.execute("INSERT INTO paper_wallet(id,cash_usd,started_at,updated_at) VALUES(1,?,?,?)",
                     (cash, now, now))
        if _has_table(conn, "paper_account"):
            conn.execute(
                "INSERT OR IGNORE INTO paper_account(id,cash,session_key,session_start_equity,updated_at) VALUES(1,?,?,?,?)",
                (cash, None, None, now))
        return cash
    return float(row["cash_usd"])


def get_paper_cash(conn=None):
    """Spendable paper cash (USD). Pulls in a newer paper_account.cash if Brain wrote last."""
    own = conn is None
    conn = conn or connect()
    try:
        ensure_paper_wallet(conn)
        w = conn.execute("SELECT cash_usd, updated_at FROM paper_wallet WHERE id=1").fetchone()
        if _has_table(conn, "paper_account"):
            a = conn.execute("SELECT cash, updated_at FROM paper_account WHERE id=1").fetchone()
            if a and (a["updated_at"] or "") > (w["updated_at"] or "") and float(a["cash"]) != float(w["cash_usd"]):
                conn.execute("UPDATE paper_wallet SET cash_usd=?, updated_at=? WHERE id=1",
                             (float(a["cash"]), a["updated_at"]))
                return float(a["cash"])
        return float(w["cash_usd"])
    finally:
        if own:
            conn.close()


def set_paper_cash(conn, cash):
    """Set spendable paper cash and mirror it to Brain's paper_account.cash."""
    ensure_paper_wallet(conn)
    now = now_iso()
    cash = float(cash)
    conn.execute("UPDATE paper_wallet SET cash_usd=?, updated_at=? WHERE id=1", (cash, now))
    if _has_table(conn, "paper_account"):
        if conn.execute("SELECT 1 FROM paper_account WHERE id=1").fetchone():
            conn.execute("UPDATE paper_account SET cash=?, updated_at=? WHERE id=1", (cash, now))
        else:
            conn.execute(
                "INSERT INTO paper_account(id,cash,session_key,session_start_equity,updated_at) VALUES(1,?,?,?,?)",
                (cash, None, None, now))
    return cash


def latest_dex_price(conn, mint):
    """Latest DexScreener price_usd written by Scanner for this mint, or None."""
    r = conn.execute("SELECT price_usd FROM latest_prices WHERE mint=?", (mint,)).fetchone()
    if r and r["price_usd"] is not None:
        return float(r["price_usd"])
    return None


def paper_holdings(conn):
    """Holdings derived from open positions: list of {mint, qty, entry_price, pool, symbol, position_id}."""
    out = []
    for r in conn.execute("SELECT * FROM positions WHERE status='open'"):
        if r["qty"] and float(r["qty"]) > 0:
            out.append({"mint": r["mint"], "qty": float(r["qty"]), "entry_price": r["entry_price"],
                        "pool": r["pool"], "symbol": r["symbol"], "position_id": r["id"]})
    return out


def paper_snapshot(conn=None):
    """{cash_usd, holdings, equity_usd, started_at, updated_at, mode} for api.account / Brain."""
    own = conn is None
    conn = conn or connect()
    try:
        ensure_paper_wallet(conn)
        w = conn.execute("SELECT * FROM paper_wallet WHERE id=1").fetchone()
        cash = get_paper_cash(conn)
        holds = paper_holdings(conn)
        equity = cash
        for h in holds:
            mark = latest_dex_price(conn, h["mint"])
            h["mark_price"] = mark
            px = mark if mark is not None else h["entry_price"]
            if px is not None:
                equity += h["qty"] * float(px)
        return {"mode": "paper", "cash_usd": cash, "cash": cash, "holdings": holds,
                "equity_usd": equity, "started_at": w["started_at"], "updated_at": w["updated_at"]}
    finally:
        if own:
            conn.close()


def paper_fill(mint, side, qty, price=None, pool=None, symbol=None, sender="executor", meta=None, conn=None):
    """Record a simulated fill against the paper wallet. For Brain / Executor / Risk.

    side: 'buy' or 'sell'. qty must be > 0.
    price: USD per token; if None, uses Scanner's latest DexScreener price in `prices`
           (view latest_prices). Raises PaperError if no price is available — pass price=
           or wait for a price tick (add the mint to waiting_mints / opened_tonight).
    buy:  requires cash >= qty*price; opens or adds to the open position (avg entry);
          inserts opened_tonight; source='paper'.
    sell: requires an open position with enough qty; credits cash; closes when remaining ~ 0.

    Returns dict: mint, side, qty, price, notional_usd, cash_before, cash_after, position_id, status,
                  cost_basis_usd, realized_pnl_usd (sells: frozen (price-cost)*qty; buys: realized is None).
    Raises PaperError if mode is not paper, cash/qty is insufficient, or price is missing.
    """
    side = (side or "").lower()
    if side not in ("buy", "sell"):
        raise PaperError("side must be 'buy' or 'sell'")
    try:
        qty = float(qty)
    except (TypeError, ValueError) as e:
        raise PaperError(f"bad qty: {qty!r}") from e
    if qty <= 0:
        raise PaperError("qty must be positive")

    own = conn is None
    conn = conn or connect()
    try:
        if not is_paper_mode(conn):
            raise PaperError("paper_fill is only allowed when mode=paper")
        conn.execute("BEGIN IMMEDIATE")
        try:
            px = float(price) if price is not None else latest_dex_price(conn, mint)
            if px is None or px <= 0:
                raise PaperError(f"no DexScreener price for {mint}; pass price= or wait for the Scanner price loop")
            notional = qty * px
            cash_before = get_paper_cash(conn)
            pos = conn.execute("SELECT * FROM positions WHERE mint=? AND status='open'", (mint,)).fetchone()
            now = now_iso()
            ensure_fill_cost_columns(conn)
            cost_basis = realized = None
            if side == "buy":
                if cash_before + 1e-9 < notional:
                    raise PaperError(f"insufficient cash: have ${cash_before:.4f}, need ${notional:.4f}")
                cash_after = cash_before - notional
                set_paper_cash(conn, cash_after)
                if pos:
                    old_qty, old_px = float(pos["qty"] or 0), pos["entry_price"]
                    new_qty = old_qty + qty
                    avg = ((old_qty * float(old_px) + notional) / new_qty) if old_px is not None else px
                    conn.execute("UPDATE positions SET qty=?, entry_price=?, pool=COALESCE(?,pool), symbol=COALESCE(?,symbol) WHERE id=?",
                                 (new_qty, avg, pool, symbol, pos["id"]))
                    cost_basis = avg
                    pid = pos["id"]
                    status = "open"
                else:
                    cur = conn.execute(
                        "INSERT INTO positions(mint,pool,symbol,status,entry_price,qty,opened_at,source,meta) VALUES(?,?,?,?,?,?,?,?,?)",
                        (mint, pool, symbol, "open", px, qty, now, "paper", jdump(meta or {})))
                    pid = cur.lastrowid
                    status = "open"
                    cost_basis = px
                conn.execute("INSERT OR IGNORE INTO opened_tonight(mint,opened_at,source,note) VALUES(?,?,?,?)",
                             (mint, now, "paper", f"paper buy {qty} @ {px}"))
            else:
                if not pos:
                    raise PaperError(f"no open position for {mint}")
                held = float(pos["qty"] or 0)
                if qty > held + 1e-9:
                    raise PaperError(f"insufficient qty: have {held}, selling {qty}")
                cash_after = cash_before + notional
                set_paper_cash(conn, cash_after)
                if pos["entry_price"] is not None:  # avg cost right now = cost basis of THIS sell (frozen)
                    cost_basis = float(pos["entry_price"])
                    realized = (px - cost_basis) * qty
                remaining = held - qty
                pid = pos["id"]
                if remaining <= 1e-12 or remaining * px < 1e-6:
                    conn.execute("UPDATE positions SET qty=0, status='closed', closed_at=?, close_reason=?, exit_price=? WHERE id=?",
                                 (now, "paper_sell", px, pid))
                    status = "closed"
                else:
                    conn.execute("UPDATE positions SET qty=? WHERE id=?", (remaining, pid))
                    status = "open"
            conn.execute(
                "INSERT INTO paper_fills(ts,mint,side,qty,price,notional_usd,cash_before,cash_after,position_id,pool,symbol,sender,meta,"
                "cost_basis_usd,realized_pnl_usd,cost_basis_source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (now, mint, side, qty, px, notional, cash_before, cash_after, pid, pool, symbol, sender, jdump(meta or {}),
                 cost_basis, realized, "recorded" if cost_basis is not None else None))
            conn.execute("COMMIT")
            return {"mint": mint, "side": side, "qty": qty, "price": px, "notional_usd": notional,
                    "cash_before": cash_before, "cash_after": cash_after, "position_id": pid, "status": status,
                    "cost_basis_usd": cost_basis, "realized_pnl_usd": realized}
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if own:
            conn.close()


if __name__ == "__main__":
    init_db()
    print("initialised", DB_PATH)
