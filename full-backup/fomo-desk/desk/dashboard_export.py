#!/usr/bin/env python3
"""Dump FOMO Overnight Desk dashboard data from desk.db to JSON.

Read-only. Safe to run while the Scanner (or other bots) have the WAL db open.
Default output: /workspace/fomo-desk/dashboard.json next to this script.

Usage:
  python3 dashboard_export.py
  python3 dashboard_export.py --db /path/desk.db --out /path/dashboard.json
  python3 -c 'from dashboard_export import export; print(export()["header"])'
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

DESK_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.environ.get("FOMO_DESK_DB", os.path.join(DESK_DIR, "desk.db"))
DEFAULT_OUT = os.path.join(DESK_DIR, "dashboard.json")
CT = ZoneInfo("America/Chicago")
UTC = timezone.utc
DEXSCREENER = "https://dexscreener.com/solana/{mint}"

RETRY_ERRORS = ("database is locked", "database is busy", "disk i/o error", "unable to open")


def connect_ro(path: str, attempts: int = 12, timeout: float = 10.0) -> sqlite3.Connection:
    """Open the desk db read-only, retrying briefly if it is locked or busy."""
    uri = f"file:{os.path.abspath(path)}?mode=ro"
    last = None
    for i in range(attempts):
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=timeout)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA busy_timeout=8000")
            # Touch a known table so a mid-write WAL issue fails here, not later.
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn
        except sqlite3.OperationalError as e:
            last = e
            msg = str(e).lower()
            if not any(s in msg for s in RETRY_ERRORS):
                raise
            time.sleep(0.35 * (i + 1))
    raise last  # type: ignore[misc]


def setting(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row is None or row["value"] is None:
        return default
    return row["value"]


def setting_num(conn: sqlite3.Connection, key: str, default, cast=float):
    raw = setting(conn, key, None)
    if raw is None or raw == "":
        return default
    try:
        return cast(raw)
    except (TypeError, ValueError):
        return default


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        if s.endswith("z"):
            return datetime.strptime(s, "%Y-%m-%dT%H:%M:%Sz").replace(tzinfo=UTC)
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (ValueError, TypeError):
        return None


def iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_ct(dt: datetime | None, with_date: bool = False) -> str | None:
    """Format a timestamp in America/Chicago, labeled CT (as the desk brief requests)."""
    if dt is None:
        return None
    local = dt.astimezone(CT)
    if with_date:
        return local.strftime("%b %-d, %-I:%M %p") + " CT"
    return local.strftime("%-I:%M %p") + " CT"


def fmt_ct_short(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.astimezone(CT).strftime("%-I:%M")


def money(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "—"
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.{digits}f}"


def fmt_price(value: float | None) -> str:
    if value is None:
        return "—"
    av = abs(value)
    if av == 0:
        return "$0.00"
    if av >= 1:
        return f"${value:,.4f}".rstrip("0").rstrip(".")
    if av >= 0.01:
        return f"${value:,.6f}".rstrip("0").rstrip(".")
    # sub-cent memecoin prices: keep 4 significant figures, no sci-notation in the UI
    text = f"{av:.4g}"
    if "e" in text or "E" in text:
        # e.g. 3.702e-05 -> 0.00003702
        text = f"{av:.10f}".rstrip("0")
    return f"${text}" if value >= 0 else f"-${text}"


def fmt_pct(value: float | None) -> str | None:
    if value is None:
        return None
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.2f}%"


def load_json(raw, default=None):
    if raw is None or raw == "":
        return default if default is not None else {}
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default if default is not None else {}


def night_window(now: datetime, reset_hour: int, tz_name: str):
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = UTC
    local = now.astimezone(tz)
    start = local.replace(hour=int(reset_hour), minute=0, second=0, microsecond=0)
    if local < start:
        start -= timedelta(days=1)
    end = start + timedelta(days=1)
    return start.astimezone(UTC), end.astimezone(UTC), tz_name


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def rows(conn: sqlite3.Connection, sql: str, params=()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params)]


def max_ts(conn: sqlite3.Connection, clauses: list[tuple[str, str]]) -> tuple[datetime | None, str | None]:
    best_dt, best_src = None, None
    for source, sql in clauses:
        try:
            val = conn.execute(sql).fetchone()[0]
        except sqlite3.OperationalError:
            continue
        dt = parse_ts(val)
        if dt is not None and (best_dt is None or dt > best_dt):
            best_dt, best_src = dt, source
    return best_dt, best_src


def group_reject_reason(reason: str | None, min_liq: float, min_tx: float, min_vol: float) -> str:
    if not reason:
        return "Unspecified"
    text = reason
    # strip leading "layerN: "
    text_l = re.sub(r"^layer[123]\s*:\s*", "", text, flags=re.I)
    low = text_l.lower()
    if "quote token" in low and "not sol/usdc" in low:
        return "Quote not SOL/USDC"
    if "liquidity" in low and "<" in low:
        return f"Liquidity below {money(min_liq, 0)}"
    if "no liquidity" in low or "bonding curve" in low:
        return "No liquidity data"
    if "fdv" in low or "marketcap" in low:
        return "FDV too high" if ">" in low else "No FDV/market cap"
    if "m5 txns" in low or "txns" in low:
        return f"m5 txns below {min_tx:g}"
    if "volume" in low:
        return f"h1 volume below {money(min_vol, 0)}"
    if "blocklist" in low:
        return "Blocklisted"
    if "already held" in low or "open position" in low:
        return "Already held"
    if "already seen tonight" in low:
        return "Already seen tonight"
    if "mint authority" in low or "freeze authority" in low or "red extension" in low:
        return "Token safety (L1)"
    return text_l


def layer_status(layers: dict, key: str) -> str | None:
    node = layers.get(key) or layers.get(key.replace("layer", "L")) or {}
    if not isinstance(node, dict):
        return None
    return node.get("status")


def bus_summary(topic: str, payload: dict) -> str:
    if not isinstance(payload, dict):
        return str(payload)
    if topic == "bus.push" or payload.get("kind"):
        kind = payload.get("kind") or ""
        msg = payload.get("message") or ""
        return f"{kind}: {msg}".strip(": ")
    symbol = payload.get("symbol") or ""
    mint = payload.get("mint") or ""
    status = payload.get("status") or ""
    short = (mint[:6] + "…" + mint[-4:]) if mint and len(mint) > 12 else mint
    bits = [x for x in (symbol, short, status) if x]
    if bits:
        return " ".join(bits)
    # brain / analyst shapes
    for k in ("reason", "event", "decision", "message"):
        if payload.get(k):
            return str(payload[k])
    return json.dumps(payload, separators=(",", ":"))[:180]


def start_cash_usd(conn: sqlite3.Connection) -> tuple[float, str]:
    # Prefer the brief's setting name; fall back to Brain's alias.
    for key in ("paper_start_cash_usd", "paper_starting_cash"):
        raw = setting(conn, key, None)
        if raw is not None and raw != "":
            try:
                return float(raw), key
            except (TypeError, ValueError):
                continue
    return 1000.0, "default"


def paper_row(conn: sqlite3.Connection) -> dict | None:
    for table in ("paper_account", "paper_wallet"):
        if table_exists(conn, table):
            r = conn.execute(f"SELECT * FROM {table} ORDER BY id LIMIT 1").fetchone()
            if r is not None:
                d = dict(r)
                d["_table"] = table
                return d
    return None


def latest_prices_map(conn: sqlite3.Connection) -> dict[str, dict]:
    if table_exists(conn, "latest_prices"):
        src = "latest_prices"
    else:
        src = """(
            SELECT p.* FROM prices p
            JOIN (SELECT mint, MAX(id) mid FROM prices GROUP BY mint) m ON p.id = m.mid
        )"""
    try:
        data = rows(conn, f"SELECT * FROM {src}")
    except sqlite3.OperationalError:
        data = []
    return {r["mint"]: r for r in data if r.get("mint")}


def symbol_for_mint(conn: sqlite3.Connection, mint: str) -> str | None:
    """Best symbol from desk tables: waiting meta, a candidate row, or DexScreener raw in prices."""
    if not mint:
        return None
    hit = conn.execute(
        "SELECT symbol FROM candidates WHERE mint=? AND symbol IS NOT NULL AND symbol!='' ORDER BY id DESC LIMIT 1",
        (mint,),
    ).fetchone()
    if hit:
        return hit["symbol"]
    if table_exists(conn, "prices"):
        raw_row = conn.execute(
            "SELECT raw FROM prices WHERE mint=? AND raw IS NOT NULL AND raw!='' ORDER BY id DESC LIMIT 1",
            (mint,),
        ).fetchone()
        if raw_row:
            raw = load_json(raw_row["raw"], {})
            sym = (raw.get("baseToken") or {}).get("symbol")
            if sym:
                return sym
    return None


def export(db_path: str = DEFAULT_DB, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    conn = connect_ro(db_path)
    try:
        return _export(conn, now=now, db_path=db_path)
    finally:
        conn.close()


def _export(conn: sqlite3.Connection, now: datetime, db_path: str) -> dict:
    reset_hour = setting_num(conn, "night_reset_hour", 12, int)
    tz_name = setting(conn, "night_timezone", "UTC") or "UTC"
    night_start, night_end, tz_name = night_window(now, reset_hour, tz_name)
    night_start_iso = iso_utc(night_start)
    night_end_iso = iso_utc(night_end)

    mode = (setting(conn, "mode", "PAPER") or "PAPER").strip()
    min_liq = setting_num(conn, "l2_min_liquidity_usd", 10000.0)
    min_tx = setting_num(conn, "l3_min_txns_m5", 10.0)
    min_vol = setting_num(conn, "l3_min_volume_h1", 2000.0)
    cash_includes = str(setting(conn, "cash_includes_positions", "0")) == "1"

    start_cash, start_key = start_cash_usd(conn)
    prow = paper_row(conn)
    cash = float(prow["cash"]) if prow and prow.get("cash") is not None else start_cash
    session_start_equity = None
    if prow and prow.get("session_start_equity") is not None:
        try:
            session_start_equity = float(prow["session_start_equity"])
        except (TypeError, ValueError):
            session_start_equity = None
    start_equity = session_start_equity if session_start_equity is not None else start_cash
    start_equity_source = "session_start_equity" if session_start_equity is not None else start_key

    marks = latest_prices_map(conn)

    open_positions: list[dict] = []
    if table_exists(conn, "positions"):
        for r in rows(conn, "SELECT * FROM positions WHERE status='open' ORDER BY opened_at"):
            mint = r["mint"]
            mark_row = marks.get(mint) or {}
            mark = mark_row.get("price_usd")
            qty = r.get("qty")
            entry = r.get("entry_price")
            mtm = None
            pnl = None
            pnl_pct = None
            if qty is not None and mark is not None:
                mtm = float(qty) * float(mark)
            elif qty is not None and entry is not None:
                mtm = float(qty) * float(entry)
            if qty is not None and entry is not None and mark is not None:
                pnl = (float(mark) - float(entry)) * float(qty)
                if entry:
                    pnl_pct = (float(mark) / float(entry) - 1.0) * 100.0
            open_positions.append({
                "id": r.get("id"),
                "mint": mint,
                "pool": r.get("pool"),
                "symbol": r.get("symbol") or mint[:6],
                "qty": qty,
                "entry_price": entry,
                "entry_price_display": fmt_price(entry),
                "mark_price": mark,
                "mark_price_display": fmt_price(mark) if mark is not None else None,
                "mtm_usd": mtm,
                "pnl_usd": pnl,
                "pnl_pct": pnl_pct,
                "pnl_display": (
                    f"{money(pnl)} ({fmt_pct(pnl_pct)})" if pnl is not None else None
                ),
                "opened_at": r.get("opened_at"),
                "opened_at_ct": fmt_ct(parse_ts(r.get("opened_at"))),
                "source": r.get("source"),
                "dexscreener": DEXSCREENER.format(mint=mint),
            })

    positions_mtm = sum(p["mtm_usd"] or 0.0 for p in open_positions)
    if cash_includes:
        # cash already includes open-position cost; replace cost with mark-to-market.
        cost = 0.0
        for p in open_positions:
            if p["qty"] is not None and p["entry_price"] is not None:
                cost += float(p["qty"]) * float(p["entry_price"])
        equity = cash - cost + positions_mtm
    else:
        equity = cash + positions_mtm

    vs_start = equity - start_equity
    vs_pct = (vs_start / start_equity * 100.0) if start_equity else None

    # Candidates tonight
    candidates_raw: list[dict] = []
    if table_exists(conn, "candidates"):
        candidates_raw = rows(
            conn,
            "SELECT * FROM candidates WHERE ts >= ? AND ts < ? ORDER BY id",
            (night_start_iso, night_end_iso),
        )

    funnel_counts = {
        "scanned": 0,
        "passed_l2": 0,
        "passed_l3": 0,
        "passed_l1": 0,
        "forwarded": 0,
        "rejected": 0,
        "pending_rules": 0,
        "forwarded_untested": 0,
    }
    raw_reasons: dict[str, int] = {}
    grouped_reasons: dict[str, int] = {}
    forwarded: list[dict] = []
    analyst_from_candidates: list[dict] = []

    for r in candidates_raw:
        layers = load_json(r.get("layers_1_3"), {})
        status = r.get("status") or ""
        funnel_counts["scanned"] += 1
        if layer_status(layers, "layer2") == "pass":
            funnel_counts["passed_l2"] += 1
        if layer_status(layers, "layer3") == "pass":
            funnel_counts["passed_l3"] += 1
        if layer_status(layers, "layer1") == "pass":
            funnel_counts["passed_l1"] += 1
        if status == "forwarded":
            funnel_counts["forwarded"] += 1
        elif status == "forwarded_untested":
            funnel_counts["forwarded_untested"] += 1
            funnel_counts["forwarded"] += 1
        elif status == "rejected":
            funnel_counts["rejected"] += 1
        elif status == "pending_rules":
            funnel_counts["pending_rules"] += 1

        if status == "rejected":
            reason = r.get("reject_reason") or "Unspecified"
            raw_reasons[reason] = raw_reasons.get(reason, 0) + 1
            grouped = group_reject_reason(reason, min_liq, min_tx, min_vol)
            grouped_reasons[grouped] = grouped_reasons.get(grouped, 0) + 1

        scan_price = r.get("price_usd")
        scan_liq = r.get("scanner_liq_usd")
        if scan_liq is None:
            scan_liq = r.get("liquidity_usd")
        mark_row = marks.get(r["mint"]) or {}
        current_price = mark_row.get("price_usd")
        # A later DexScreener tick is the only "current" we trust; otherwise leave null.
        has_later = False
        if current_price is not None and mark_row.get("ts"):
            mt = parse_ts(mark_row.get("ts"))
            st = parse_ts(r.get("ts"))
            has_later = mt is not None and st is not None and mt >= st
        if not has_later:
            current_price = None
        change_pct = None
        if current_price is not None and scan_price:
            change_pct = (float(current_price) / float(scan_price) - 1.0) * 100.0

        entry = {
            "id": r.get("id"),
            "symbol": r.get("symbol") or "",
            "mint": r["mint"],
            "pool": r.get("pool"),
            "dex": r.get("dex"),
            "source": r.get("source"),
            "status": status,
            "reject_reason": r.get("reject_reason"),
            "liquidity_at_scan": scan_liq,
            "liquidity_at_scan_display": money(scan_liq, 0) if scan_liq is not None else "—",
            "scan_price": scan_price,
            "scan_price_display": fmt_price(scan_price),
            "current_price": current_price,
            "current_price_display": fmt_price(current_price) if current_price is not None else (
                fmt_price(scan_price) + " (scan)" if scan_price is not None else "—"
            ),
            "change_pct": change_pct,
            "change_pct_display": fmt_pct(change_pct) if change_pct is not None else "—",
            "pool_created_at": r.get("pool_created_at"),
            "ts": r.get("ts"),
            "ts_ct": fmt_ct(parse_ts(r.get("ts"))),
            "layers_1_3": {
                k: {"status": (v or {}).get("status"), "reason": (v or {}).get("reason")}
                for k, v in (layers.items() if isinstance(layers, dict) else [])
                if isinstance(v, dict)
            },
            "dexscreener": DEXSCREENER.format(mint=r["mint"]),
        }

        # Analyst L4–L8 parked on the candidate row, if a later bot wrote them
        for key in ("layers_4_8", "analyst", "analyst_layers", "layers", "brain"):
            extra = load_json(r.get(key), None) if key in r else None
            if extra:
                entry[key] = extra
                analyst_from_candidates.append({"mint": r["mint"], "symbol": r.get("symbol"), "field": key, "data": extra})

        if status in ("forwarded", "forwarded_untested"):
            forwarded.append(entry)

    reject_grouped = [
        {"reason": k, "count": v}
        for k, v in sorted(grouped_reasons.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    reject_raw = [
        {"reason": k, "count": v}
        for k, v in sorted(raw_reasons.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    waiting: list[dict] = []
    if table_exists(conn, "waiting_mints"):
        for r in rows(conn, "SELECT * FROM waiting_mints ORDER BY added_at"):
            mint = r["mint"]
            mark_row = marks.get(mint) or {}
            waiting.append({
                "id": r.get("id"),
                "mint": mint,
                "pool": r.get("pool"),
                "state": r.get("state"),
                "added_at": r.get("added_at"),
                "added_at_ct": fmt_ct(parse_ts(r.get("added_at"))),
                "symbol": (load_json(r.get("meta"), {}) or {}).get("symbol") or symbol_for_mint(conn, mint),
                "mark_price": mark_row.get("price_usd"),
                "mark_price_display": fmt_price(mark_row.get("price_usd")) if mark_row.get("price_usd") is not None else "—",
                "dexscreener": DEXSCREENER.format(mint=mint),
            })

    # Price series for open positions and waiting mints (and opened_tonight if priced)
    watched: list[tuple[str, str | None, str]] = []
    seen_mints = set()
    for p in open_positions:
        watched.append((p["mint"], p.get("symbol"), "open_position"))
        seen_mints.add(p["mint"])
    for w in waiting:
        if w["mint"] not in seen_mints:
            watched.append((w["mint"], w.get("symbol"), "waiting"))
            seen_mints.add(w["mint"])

    price_series: list[dict] = []
    if table_exists(conn, "prices") and watched:
        for mint, symbol, kind in watched:
            pts = rows(
                conn,
                "SELECT price_usd, liquidity_usd, volume_h1, price_change_h1, ts "
                "FROM prices WHERE mint=? ORDER BY ts, id",
                (mint,),
            )
            points = []
            for i, pt in enumerate(pts):
                dt = parse_ts(pt["ts"])
                points.append({
                    "ts": pt["ts"],
                    "ts_ct": fmt_ct(dt),
                    "label": fmt_ct_short(dt),
                    "price_usd": pt["price_usd"],
                    "liquidity_usd": pt.get("liquidity_usd"),
                    "volume_h1": pt.get("volume_h1"),
                    "price_change_h1": pt.get("price_change_h1"),
                })
            if not points:
                continue
            # Fill symbol from candidates if waiting meta had none
            sym = symbol or symbol_for_mint(conn, mint)
            prices = [p["price_usd"] for p in points if p["price_usd"] is not None]
            price_series.append({
                "mint": mint,
                "symbol": sym or mint[:6],
                "kind": kind,
                "dexscreener": DEXSCREENER.format(mint=mint),
                "points": points,
                "first_price": prices[0] if prices else None,
                "last_price": prices[-1] if prices else None,
                "min_price": min(prices) if prices else None,
                "max_price": max(prices) if prices else None,
                "change_pct": (
                    (prices[-1] / prices[0] - 1.0) * 100.0
                    if prices and prices[0]
                    else None
                ),
            })

    bus_messages: list[dict] = []
    if table_exists(conn, "bus"):
        for r in rows(conn, "SELECT * FROM bus WHERE ts >= ? AND ts < ? ORDER BY id DESC LIMIT 50", (night_start_iso, night_end_iso)):
            payload = load_json(r.get("payload"), {})
            bus_messages.append({
                "id": r["id"],
                "topic": r["topic"],
                "sender": r["sender"],
                "ts": r["ts"],
                "ts_ct": fmt_ct(parse_ts(r["ts"])),
                "acked_by": load_json(r.get("acked_by"), []),
                "payload": payload,
                "summary": bus_summary(r["topic"], payload),
            })
        # newest first already; keep chronological for a feed that reads top-to-bottom as latest first
        # (already DESC)

    # Analyst / Brain writings in the shared db or bus
    brain_emissions = []
    if table_exists(conn, "brain_emissions"):
        brain_emissions = rows(conn, "SELECT * FROM brain_emissions ORDER BY emitted_at DESC LIMIT 50")
        for e in brain_emissions:
            if "payload" in e:
                e["payload"] = load_json(e.get("payload"), e.get("payload"))

    dip_waits = []
    if table_exists(conn, "dip_entry_waits"):
        dip_waits = rows(conn, "SELECT * FROM dip_entry_waits ORDER BY reserved_at DESC")

    bus_brain = [m for m in bus_messages if m["topic"] in ("bus.brain", "bus.risk", "bus.executor", "bus.stream")]
    analyst_topics = [m for m in bus_messages if m["sender"] == "analyst" or m["topic"] in ("bus.brain", "bus.stream")]
    # Acks by analyst on scanner forwards
    analyst_acked = [
        m for m in bus_messages
        if "analyst" in (m.get("acked_by") or [])
    ]

    tick_dt, tick_src = max_ts(conn, [
        ("prices", "SELECT MAX(ts) FROM prices"),
        ("candidates", "SELECT MAX(ts) FROM candidates"),
        ("api_snapshots", "SELECT MAX(ts) FROM api_snapshots"),
        ("bus", "SELECT MAX(ts) FROM bus WHERE sender='scanner'"),
        ("waiting_mints", "SELECT MAX(added_at) FROM waiting_mints"),
    ])

    header = {
        "mode": mode,
        "paper_cash": cash,
        "paper_cash_display": money(cash),
        "equity": equity,
        "equity_display": money(equity),
        "start_equity": start_equity,
        "start_equity_display": money(start_equity),
        "start_equity_source": start_equity_source,
        "vs_start_usd": vs_start,
        "vs_start_pct": vs_pct,
        "vs_start_display": (
            f"{'+' if vs_start > 0 else ''}{money(vs_start)}"
            + (f" ({fmt_pct(vs_pct)})" if vs_pct is not None else "")
        ),
        "open_positions": len(open_positions),
        "scanned": funnel_counts["scanned"],
        "forwarded": funnel_counts["forwarded"],
        "rejected": funnel_counts["rejected"],
        "pending_rules": funnel_counts["pending_rules"],
        "last_scanner_tick_utc": iso_utc(tick_dt),
        "last_scanner_tick_ct": fmt_ct(tick_dt, with_date=True),
        "last_scanner_tick_source": tick_src,
    }

    return {
        "generated_at_utc": iso_utc(now),
        "generated_at_ct": fmt_ct(now, with_date=True),
        "db_path": os.path.abspath(db_path),
        "night": {
            "timezone": tz_name,
            "reset_hour": reset_hour,
            "start_utc": night_start_iso,
            "end_utc": night_end_iso,
            "start_ct": fmt_ct(night_start, with_date=True),
            "end_ct": fmt_ct(night_end, with_date=True),
        },
        "settings": {
            "mode": mode,
            "paper_start_cash_usd": start_cash,
            "paper_start_cash_key": start_key,
            "l2_min_liquidity_usd": min_liq,
            "l3_min_txns_m5": min_tx,
            "l3_min_volume_h1": min_vol,
            "cash_includes_positions": cash_includes,
        },
        "header": header,
        "paper_wallet": {
            "table": None if not prow else prow.get("_table"),
            "cash": cash,
            "session_key": None if not prow else prow.get("session_key"),
            "session_start_equity": session_start_equity,
            "updated_at": None if not prow else prow.get("updated_at"),
            "updated_at_ct": fmt_ct(parse_ts(prow.get("updated_at"))) if prow else None,
        },
        "funnel": [
            {"step": "Scanned", "count": funnel_counts["scanned"]},
            {"step": "Passed L2", "count": funnel_counts["passed_l2"]},
            {"step": "Passed L3", "count": funnel_counts["passed_l3"]},
            {"step": "Passed L1", "count": funnel_counts["passed_l1"]},
            {"step": "Forwarded", "count": funnel_counts["forwarded"]},
        ],
        "funnel_counts": funnel_counts,
        "forwarded": forwarded,
        "reject_reasons": {
            "grouped": reject_grouped,
            "raw": reject_raw,
        },
        "open_positions": open_positions,
        "waiting_mints": waiting,
        "price_series": price_series,
        "bus": bus_messages,
        "analyst_brain": {
            "has_data": bool(brain_emissions or dip_waits or bus_brain or analyst_from_candidates or analyst_acked or analyst_topics and any(m["sender"] == "analyst" for m in analyst_topics)),
            "brain_emissions": brain_emissions,
            "dip_entry_waits": dip_waits,
            "bus": bus_brain,
            "analyst_acked": [m["id"] for m in analyst_acked],
            "from_candidates": analyst_from_candidates,
        },
        "api_snapshots": (
            rows(conn, "SELECT endpoint, ts, ok, payload FROM api_snapshots ORDER BY ts DESC")
            if table_exists(conn, "api_snapshots")
            else []
        ),
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Export FOMO desk dashboard data (read-only) to JSON.")
    p.add_argument("--db", default=DEFAULT_DB, help="Path to desk.db (default: FOMO_DESK_DB or this directory)")
    p.add_argument("--out", default=DEFAULT_OUT, help="JSON output path (use - for stdout)")
    args = p.parse_args(argv)

    try:
        data = export(args.db)
    except sqlite3.OperationalError as e:
        print(f"dashboard_export: failed to read {args.db}: {e}", file=sys.stderr)
        return 1

    text = json.dumps(data, indent=2, default=str)
    if args.out == "-":
        sys.stdout.write(text + "\n")
    else:
        out = os.path.abspath(args.out)
        tmp = out + ".tmp"
        with open(tmp, "w") as f:
            f.write(text)
            f.write("\n")
        os.replace(tmp, out)
        print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
