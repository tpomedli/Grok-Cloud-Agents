#!/usr/bin/env python3
"""Export Brain sizing rules, live settings, and recent decisions for the FOMO Desk site.

Read-only against desk.db. Never publishes fomo.family (or any) coin/profile/signup links; coins are symbol + short mint only.
Merges a `brain` object into
/workspace/fomo-desk-src/data.json without wiping coins, positions, activity,
or any other bot-owned keys. Does not modify dashboard_export.py.

Usage:
  python3 /workspace/fomo-desk/brain_export.py
  python3 /workspace/fomo-desk/brain_export.py --db /path/desk.db --out /path/data.json
  python3 /workspace/fomo-desk/brain_export.py --stdout
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone

# Reuse the dashboard exporter's read-only helpers so both stay in sync.
import dashboard_export as dash

DESK_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.environ.get("FOMO_DESK_DB", os.path.join(DESK_DIR, "desk.db"))
DEFAULT_LOG = os.path.join(DESK_DIR, "logs", "brain.log")
DEFAULT_SITE = os.path.join(os.path.dirname(DESK_DIR), "fomo-desk-src", "data.json")
UTC = timezone.utc

# Public Brain sizing keys only. Never export rpc, API, token, wallet, or xAI keys.
BRAIN_SETTING_KEYS = [
    "mode",
    "risk_per_trade_pct",
    "stop_pct",
    "full_size_score",
    "below_full_pct",
    "liquidity_cap_pct",
    "min_ticket_usd",
    "max_ticket_usd",
    "min_pool_liquidity_usd",
    "max_trades_night",
    "night_loss_stop_pct",
    "night_reset_hour",
    "night_timezone",
    "paper_starting_cash",
    "paper_start_cash_usd",
    "cash_includes_positions",
    "brain_poll_s",
    "red_size_mult",
    "red_max_positions",
    "quiet_max_positions",
    "sizing_stop_pct",
    "max_exposure_pct",
    "ticket_tiers",
]

# Extra gate keys (lesson_* etc.) if present. Red/quiet keys are in BRAIN_SETTING_KEYS.
OPTIONAL_GATE_KEY_RE = re.compile(
    r"^(red_market|quiet_market|market_mode|loss_lesson|lesson_skip|lesson_gate|"
    r"skip_lesson|lesson_|red_market_size|quiet_market_limit|red_size_mult|"
    r"red_max_positions|quiet_max_positions).*$",
    re.I,
)

SECRET_KEY_RE = re.compile(
    r"(secret|token|password|passwd|api[_-]?key|private[_-]?key|mnemonic|"
    r"wallet|referral|auth|credential|xai|rpc_url)",
    re.I,
)

LOG_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})(?:[.,]\d+)?Z?"
    r".*\bmint=(?P<mint>\S+)\s+score=(?P<score>\S+)"
    r".*\bfinal_size=(?P<size>\S+)\s+capHit=(?P<cap>\S+)\s+"
    r"reason='(?P<reason>[^']*)'\s+pctOfCash=(?P<pct>\S+)"
)

DECISIONS_LIMIT = 25


def _num(raw, default=None):
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _pct_label(raw, default_text=""):
    v = _num(raw)
    if v is None:
        return default_text
    if 0 < abs(v) <= 1:
        return f"{v * 100:.0f}%"
    return f"{v:.0f}%"


def _usd_label(raw, default_text=""):
    v = _num(raw)
    if v is None:
        return default_text
    if abs(v - round(v)) < 1e-9:
        return f"${v:,.0f}"
    return f"${v:,.2f}"


def short_mint(mint: str | None) -> str:
    if not mint:
        return "—"
    if len(mint) < 12:
        return mint
    return mint[:6] + "…" + mint[-4:]


def parse_log_ts(value: str) -> datetime | None:
    s = (value or "").strip().replace(" ", "T")
    if not s.endswith("Z") and "+" not in s:
        s += "Z"
    return dash.parse_ts(s)


def load_settings_rows(conn: sqlite3.Connection) -> list[dict]:
    if not dash.table_exists(conn, "settings"):
        return []
    return dash.rows(conn, "SELECT key, value, description FROM settings ORDER BY key")


def pick_brain_settings(all_rows: list[dict]) -> list[dict]:
    by_key = {r["key"]: r for r in all_rows if r.get("key")}
    out = []
    seen = set()
    for key in BRAIN_SETTING_KEYS:
        row = by_key.get(key)
        if not row:
            continue
        if SECRET_KEY_RE.search(key) or SECRET_KEY_RE.search(str(row.get("value") or "")):
            continue
        out.append({
            "key": key,
            "value": row.get("value"),
            "description": row.get("description") or "",
        })
        seen.add(key)
    for row in all_rows:
        key = row.get("key") or ""
        if key in seen:
            continue
        if not OPTIONAL_GATE_KEY_RE.match(key):
            continue
        if SECRET_KEY_RE.search(key) or SECRET_KEY_RE.search(str(row.get("value") or "")):
            continue
        out.append({
            "key": key,
            "value": row.get("value"),
            "description": row.get("description") or "",
            "optional_gate": True,
        })
        seen.add(key)
    return out


def build_rules(settings: list[dict]) -> list[str]:
    m = {s["key"]: s.get("value") for s in settings}
    risk = _pct_label(m.get("risk_per_trade_pct"), "3%")
    stop = _pct_label(m.get("stop_pct"), "22%")
    full = m.get("full_size_score") or "80"
    below = _pct_label(m.get("below_full_pct"), "50%")
    liq_cap = _pct_label(m.get("liquidity_cap_pct"), "2%")
    max_ticket = _usd_label(m.get("max_ticket_usd"), "$150")
    min_ticket = _usd_label(m.get("min_ticket_usd"), "$2")
    floor = _usd_label(m.get("min_pool_liquidity_usd"), "$10,000")
    max_trades = m.get("max_trades_night") or "8"
    night_loss = _pct_label(m.get("night_loss_stop_pct"), "10%")
    sizing_stop = m.get("sizing_stop_pct", "0.65")
    try:
        use_sizing_stop = float(sizing_stop) > float(m.get("stop_pct") or 0.22)
    except (TypeError, ValueError):
        use_sizing_stop = False
    sizing_stop_label = _pct_label(sizing_stop, "65%")
    exposure = m.get("max_exposure_pct", "0.15")
    try:
        exposure_on = float(exposure) > 0
    except (TypeError, ValueError):
        exposure_on = False
    exposure_label = _pct_label(exposure, "15%")

    rules = [
        (f"Risk size is free cash × {risk} ÷ {sizing_stop_label} (the larger of the {stop} stop and the {sizing_stop_label} assumed worst-case stop)."
         if use_sizing_stop else
         f"Risk size is free cash × {risk} ÷ the {stop} stop, so a full stop costs at most {risk} of cash."),
        f"A score of {full} or higher gets the full risk size; below that, {below} of it.",
        "A social shill ring cuts the size in half again.",
        f"Each ticket is capped at {liq_cap} of the pool’s liquidity, so an exit does not move a thin pool.",
        f"Each ticket is also capped at the max ticket ({max_ticket}).",
        *([f"Open positions plus waiting orders plus a new ticket stay within {exposure_label} of current equity; a new size is trimmed to the room left, or skipped if under {min_ticket}."] if exposure_on else []),
        f"A final size under {min_ticket} is skipped as under $2.",
        f"Pools under the {floor} liquidity floor, or with unknown liquidity, are skipped.",
        f"New buys stop once the night hits {max_trades} trades.",
        f"New buys also stop once the night’s loss reaches {night_loss} of the equity the session started with (≥ the limit), and while Risk has set the no_buys_tonight flag for this night.",
        "Money already in open positions or waiting for a dip is never treated as free cash.",
    ]

    # Red/quiet + lesson gates: settings may already exist, but they stay
    # inactive until a market-regime source and a lessons source exist.
    red_mult = m.get("red_size_mult") or "0.5"
    red_max = m.get("red_max_positions") or "1"
    quiet_max = m.get("quiet_max_positions") or "1"
    red_half = _pct_label(red_mult, "50%")
    rules.append(
        f"Red-market and quiet-market gates exist (red_size_mult {red_mult}, "
        f"red_max_positions {red_max}, quiet_max_positions {quiet_max}) but are inactive "
        f"until a market regime source exists. When they are on: a red market multiplies "
        f"the ticket by {red_mult} ({red_half}) and allows only {red_max} open position or "
        f"dip-wait; a quiet market allows only {quiet_max} open position or dip-wait."
    )
    rules.append(
        "A loss-lesson gate also exists: a coin that an earlier loss lesson flags would be skipped. "
        "It is inactive until a lessons source exists."
    )
    return rules


def symbol_map(conn: sqlite3.Connection) -> dict[str, str]:
    mapping: dict[str, str] = {}

    def add(mint, symbol):
        if mint and symbol and str(symbol).strip():
            mapping[mint] = str(symbol).strip()

    if dash.table_exists(conn, "candidates"):
        for r in dash.rows(conn, "SELECT mint, symbol FROM candidates WHERE symbol IS NOT NULL AND symbol != ''"):
            add(r["mint"], r["symbol"])
    if dash.table_exists(conn, "positions"):
        for r in dash.rows(conn, "SELECT mint, symbol FROM positions WHERE symbol IS NOT NULL AND symbol != ''"):
            add(r["mint"], r["symbol"])
    if dash.table_exists(conn, "dip_entry_waits"):
        for r in dash.rows(conn, "SELECT mint, symbol FROM dip_entry_waits WHERE symbol IS NOT NULL AND symbol != ''"):
            add(r["mint"], r["symbol"])
    if dash.table_exists(conn, "brain_emissions"):
        for r in dash.rows(conn, "SELECT mint, payload FROM brain_emissions"):
            payload = dash.load_json(r.get("payload"), {})
            add(r["mint"], payload.get("symbol") if isinstance(payload, dict) else None)
    if dash.table_exists(conn, "bus"):
        for r in dash.rows(
            conn,
            "SELECT payload FROM bus WHERE topic IN ('bus.brain','bus.executor') ORDER BY id",
        ):
            payload = dash.load_json(r.get("payload"), {})
            if isinstance(payload, dict):
                add(payload.get("mint"), payload.get("symbol"))
    return mapping


def _cap_value(raw) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if text.lower() in ("", "none", "null", "—"):
        return None
    return text


def _to_float(raw, default=None):
    try:
        if raw is None or raw == "" or str(raw).lower() in ("n/a", "none"):
            return default
        return float(raw)
    except (TypeError, ValueError):
        return default


def decision_row(ts_dt: datetime | None, mint, score, size, pct, cap, reason, symbols) -> dict:
    size_v = _to_float(size, 0.0) or 0.0
    skipped = size_v <= 0
    return {
        "ts": dash.iso_utc(ts_dt) if ts_dt else None,
        "ts_ct": dash.fmt_ct(ts_dt, with_date=True) if ts_dt else None,
        "symbol": symbols.get(mint) or None,
        "mint": mint,
        "mint_short": short_mint(mint),
        "score": _to_float(score),
        "sizeUsd": round(size_v, 2),
        "pctOfCash": _to_float(pct, 0.0),
        "capHit": _cap_value(cap),
        "reason": reason or ("skipped" if skipped else None),
        "skipped": skipped,
    }


def decisions_from_log(path: str, symbols: dict[str, str]) -> list[dict]:
    if not path or not os.path.isfile(path):
        return []
    seen = set()
    out = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = LOG_RE.search(line)
                if not m:
                    continue
                ts_dt = parse_log_ts(m.group("ts"))
                mint = m.group("mint")
                key = (
                    dash.iso_utc(ts_dt) if ts_dt else m.group("ts"),
                    mint,
                    m.group("size"),
                    m.group("reason"),
                )
                if key in seen:
                    continue
                seen.add(key)
                out.append(
                    decision_row(
                        ts_dt, mint, m.group("score"), m.group("size"),
                        m.group("pct"), m.group("cap"), m.group("reason"), symbols,
                    )
                )
    except OSError:
        return out
    return out


def decisions_from_bus_and_emissions(conn: sqlite3.Connection, symbols: dict[str, str]) -> list[dict]:
    out = []
    if dash.table_exists(conn, "bus"):
        for r in dash.rows(
            conn,
            "SELECT id, ts, payload FROM bus WHERE topic='bus.executor' AND sender='brain' ORDER BY id",
        ):
            payload = dash.load_json(r.get("payload"), {})
            if not isinstance(payload, dict):
                continue
            mint = payload.get("mint")
            if not mint:
                continue
            # After the $0-skip change, Brain should not publish skips; still record any that exist.
            out.append(
                decision_row(
                    dash.parse_ts(r.get("ts")),
                    mint,
                    payload.get("score"),
                    payload.get("sizeUsd"),
                    payload.get("pctOfCash"),
                    payload.get("capHit") or (payload.get("card") or {}).get("cap"),
                    payload.get("reason"),
                    symbols,
                )
            )
    if dash.table_exists(conn, "brain_emissions"):
        for r in dash.rows(conn, "SELECT mint, size_usd, score, payload, emitted_at FROM brain_emissions"):
            payload = dash.load_json(r.get("payload"), {})
            if not isinstance(payload, dict):
                payload = {}
            out.append(
                decision_row(
                    dash.parse_ts(r.get("emitted_at")),
                    r["mint"],
                    payload.get("score", r.get("score")),
                    payload.get("sizeUsd", r.get("size_usd")),
                    payload.get("pctOfCash"),
                    payload.get("capHit") or (payload.get("card") or {}).get("cap"),
                    payload.get("reason"),
                    symbols,
                )
            )
    return out


def merge_decisions(*groups: list[dict]) -> list[dict]:
    """Keep one row per (ts, mint, size, reason); prefer the richer row (has symbol)."""
    index: dict[tuple, dict] = {}
    for group in groups:
        for row in group:
            key = (row.get("ts"), row.get("mint"), row.get("sizeUsd"), row.get("reason"))
            prev = index.get(key)
            if prev is None:
                index[key] = row
                continue
            if not prev.get("symbol") and row.get("symbol"):
                index[key] = row
    rows = list(index.values())
    rows.sort(key=lambda r: (r.get("ts") or "", r.get("mint") or ""), reverse=True)
    return rows


def in_window(ts_iso: str | None, start_iso: str, end_iso: str) -> bool:
    if not ts_iso:
        return False
    return start_iso <= ts_iso < end_iso


def no_buys_state(conn: sqlite3.Connection, night_key: str) -> dict:
    state = {
        "active": False,
        "value": None,
        "night_key": None,
        "matches_tonight": False,
        "reason": None,
        "set_by": None,
        "set_at": None,
        "set_at_ct": None,
        "stale": False,
    }
    if not dash.table_exists(conn, "desk_flags"):
        return state
    row = conn.execute(
        "SELECT value, night_key, reason, set_by, set_at FROM desk_flags WHERE key='no_buys_tonight'"
    ).fetchone()
    if row is None:
        return state
    row = dict(row)
    val = (row.get("value") or "").strip().lower()
    state["value"] = row.get("value")
    state["night_key"] = row.get("night_key")
    state["reason"] = row.get("reason")
    state["set_by"] = row.get("set_by")
    state["set_at"] = row.get("set_at")
    state["set_at_ct"] = dash.fmt_ct(dash.parse_ts(row.get("set_at")), with_date=True)
    if val in ("", "0", "false", "no", "off"):
        return state
    matches = bool(row.get("night_key") and row.get("night_key") == night_key)
    state["matches_tonight"] = matches
    state["stale"] = not matches
    state["active"] = matches
    return state


def paper_snapshot(conn: sqlite3.Connection) -> tuple[float, float, float]:
    cash = 0.0
    if dash.table_exists(conn, "paper_account"):
        row = conn.execute("SELECT cash FROM paper_account WHERE id=1").fetchone()
        if row and row["cash"] is not None:
            cash = float(row["cash"])
    elif dash.table_exists(conn, "paper_wallet"):
        row = conn.execute("SELECT cash_usd FROM paper_wallet WHERE id=1").fetchone()
        if row and row["cash_usd"] is not None:
            cash = float(row["cash_usd"])
    reserved = 0.0
    if dash.table_exists(conn, "dip_entry_waits"):
        row = conn.execute(
            "SELECT COALESCE(SUM(size_usd),0) s FROM dip_entry_waits WHERE status='waiting'"
        ).fetchone()
        reserved = float(row["s"] if row else 0)
    free = max(0.0, cash - reserved)
    return cash, reserved, free


def export_brain(db_path: str = DEFAULT_DB, log_path: str = DEFAULT_LOG, now: datetime | None = None) -> dict:
    now = now or datetime.now(tz=UTC)
    conn = dash.connect_ro(db_path)
    try:
        all_settings = load_settings_rows(conn)
        brain_settings = pick_brain_settings(all_settings)
        mode_raw = dash.setting(conn, "mode", "PAPER") or "PAPER"
        mode = str(mode_raw).upper()
        reset_hour = dash.setting_num(conn, "night_reset_hour", 12, int)
        tz_name = dash.setting(conn, "night_timezone", "America/Chicago") or "America/Chicago"
        night_start, night_end, tz_name = dash.night_window(now, reset_hour, tz_name)
        night_start_iso = dash.iso_utc(night_start)
        night_end_iso = dash.iso_utc(night_end)
        night_key = night_start_iso

        symbols = symbol_map(conn)
        log_rows = decisions_from_log(log_path, symbols)
        db_rows = decisions_from_bus_and_emissions(conn, symbols)
        # Log is the complete record (includes $0 skips no longer published to the bus).
        # Bus/emissions fill in symbols and any emit that the log missed.
        all_decisions = merge_decisions(log_rows, db_rows)

        tonight = [d for d in all_decisions if in_window(d.get("ts"), night_start_iso, night_end_iso)]
        sized_all = sum(1 for d in all_decisions if not d["skipped"])
        skipped_all = sum(1 for d in all_decisions if d["skipped"])
        sized_tonight = sum(1 for d in tonight if not d["skipped"])
        skipped_tonight = sum(1 for d in tonight if d["skipped"])
        skip_reasons = Counter((d.get("reason") or "unspecified") for d in all_decisions if d["skipped"])
        skip_reasons_tonight = Counter((d.get("reason") or "unspecified") for d in tonight if d["skipped"])

        cash, reserved, free = paper_snapshot(conn)
        flag = no_buys_state(conn, night_key)

        recent = all_decisions[:DECISIONS_LIMIT]

        return {
            "bot": "brain",
            "mode": mode,
            "generated_at": dash.iso_utc(now),
            "generated_at_ct": dash.fmt_ct(now, with_date=True),
            "night": {
                "timezone": tz_name,
                "reset_hour": reset_hour,
                "start_utc": night_start_iso,
                "end_utc": night_end_iso,
                "start_ct": dash.fmt_ct(night_start, with_date=True),
                "end_ct": dash.fmt_ct(night_end, with_date=True),
            },
            "rules": build_rules(brain_settings),
            "gates": {
                "red_quiet": {
                    "active": False,
                    "reason": "inactive until a market regime source exists",
                    "red_size_mult": next((s["value"] for s in brain_settings if s["key"] == "red_size_mult"), "0.5"),
                    "red_max_positions": next((s["value"] for s in brain_settings if s["key"] == "red_max_positions"), "1"),
                    "quiet_max_positions": next((s["value"] for s in brain_settings if s["key"] == "quiet_max_positions"), "1"),
                },
                "lessons": {
                    "active": False,
                    "reason": "inactive until a lessons source exists",
                },
            },
            "settings": brain_settings,
            "cash": {
                "paper_cash": round(cash, 2),
                "paper_cash_display": dash.money(cash),
                "reserved_dip_usd": round(reserved, 2),
                "reserved_dip_display": dash.money(reserved),
                "free_cash": round(free, 2),
                "free_cash_display": dash.money(free),
            },
            "no_buys_tonight": flag,
            "counts": {
                "sized": sized_all,
                "skipped": skipped_all,
                "total": len(all_decisions),
                "tonight_sized": sized_tonight,
                "tonight_skipped": skipped_tonight,
                "tonight_total": len(tonight),
                "top_skip_reasons": [
                    {"reason": k, "count": v}
                    for k, v in skip_reasons.most_common(8)
                ],
                "tonight_skip_reasons": [
                    {"reason": k, "count": v}
                    for k, v in skip_reasons_tonight.most_common(8)
                ],
            },
            "decisions": recent,
        }
    finally:
        conn.close()


def merge_into_site(brain: dict, path: str) -> None:
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    else:
        data = {}
    data["brain"] = brain
    data["generated_at"] = brain["generated_at"]
    data["generated_at_ct"] = brain["generated_at_ct"]
    # Do not wipe coins / positions / activity / balances owned by other bots.
    tmp = path + ".tmp"
    text = json.dumps(data, indent=2, default=str)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.write("\n")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Export Brain data into the FOMO Desk site data.json.")
    p.add_argument("--db", default=DEFAULT_DB, help="Path to desk.db")
    p.add_argument("--log", default=DEFAULT_LOG, help="Path to logs/brain.log")
    p.add_argument("--out", default=DEFAULT_SITE, help="Site data.json to merge into")
    p.add_argument("--stdout", action="store_true", help="Print the brain object to stdout and do not write data.json")
    args = p.parse_args(argv)

    try:
        brain = export_brain(args.db, args.log)
    except sqlite3.OperationalError as e:
        print(f"brain_export: failed to read {args.db}: {e}", file=sys.stderr)
        return 1

    if args.stdout:
        sys.stdout.write(json.dumps(brain, indent=2, default=str) + "\n")
        return 0

    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    merge_into_site(brain, out)
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
