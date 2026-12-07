#!/usr/bin/env python3
"""Merge live desk.db candidates/positions/balances/activity into fomo-desk-src/data.json.

Read-only against desk.db (SELECT only). Preserves an existing `brain` object.
Does not touch secrets/.
"""
import json
import os
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

DESK_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DESK_DIR)
sys.path.insert(0, os.path.join(DESK_DIR, "risk"))

import db  # noqa: E402
import desk_schema as S  # noqa: E402
from desk_bridge import high10, latest_pair  # noqa: E402

OUT = os.environ.get("FOMO_SITE_DATA", "/workspace/fomo-desk-src/data.json")
CT = ZoneInfo("America/Chicago")


def _f(x):
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None


def _coin(conn, mint, symbol=None, pool=None, size_usd=None, scanner_liq=None, score=None, reason=None, cash=0):
    pr, raw = latest_pair(conn, mint)
    cand = conn.execute(
        "SELECT * FROM candidates WHERE mint=? ORDER BY id DESC LIMIT 1", (mint,)
    ).fetchone()
    em = conn.execute("SELECT * FROM brain_emissions WHERE mint=?", (mint,)).fetchone()
    txm5 = (raw.get("txns") or {}).get("m5") or {}
    if cand:
        symbol = symbol or cand["symbol"]
        pool = pool or cand["pool"]
        if scanner_liq is None:
            scanner_liq = cand["scanner_liq_usd"]
    if em and score is None:
        score = em["score"]
    price = pr["price_usd"] if pr else (cand["price_usd"] if cand else None)
    liq = pr["liquidity_usd"] if pr else (cand["liquidity_usd"] if cand else None)
    pct = (100.0 * size_usd / cash) if (size_usd and cash) else None
    return {
        "symbol": symbol or (mint[:6] if mint else "—"),
        "mint": mint,
        "pool": pool,
        "price_usd": _f(price),
        "liquidity_usd": _f(liq),
        "scanner_liq_usd": _f(scanner_liq),
        "analyst_price_usd": None,
        "score": score,
        "sizeUsd": _f(size_usd),
        "pctOfCash": pct,
        "high10": _f(high10(conn, mint)),
        "uniqueBuys5m": txm5.get("buys"),
        "uniqueSells5m": txm5.get("sells"),
        "tokenWarnings": None,
        "creator_balance": None,
        "analyst_creator_balance": None,
        "dip_wait_min": db.get_setting(conn, "dip_wait_min", int, 30),
        "reason": reason,
    }


def build(conn):
    snap = db.paper_snapshot(conn)
    reserved = conn.execute(
        "SELECT COALESCE(SUM(size_usd),0) s FROM dip_entry_waits WHERE status='waiting'"
    ).fetchone()["s"]
    cash = snap["cash_usd"] or 0
    coins = []
    seen = set()

    def add(row):
        mint = row.get("mint")
        if not mint or mint in seen:
            return
        seen.add(mint)
        coins.append(row)

    # Waits (any status) first — these are the desk's real traded/skipped mints.
    for w in conn.execute("SELECT * FROM dip_entry_waits ORDER BY reserved_at DESC"):
        add(_coin(conn, w["mint"], w["symbol"], w["pool"], w["size_usd"],
                  reason="Brain locked size" if w["status"] == "waiting" else w["status"],
                  cash=cash))

    # Open positions not already covered.
    for p in conn.execute("SELECT * FROM positions ORDER BY opened_at DESC"):
        add(_coin(conn, p["mint"], p["symbol"], p["pool"], cash=cash, reason=p["status"]))

    # Forwarded candidates (and any with a price) so more real mints resolve.
    for c in conn.execute(
        "SELECT * FROM candidates WHERE status='forwarded' OR price_usd IS NOT NULL "
        "ORDER BY ts DESC LIMIT 80"
    ):
        add(_coin(conn, c["mint"], c["symbol"], c["pool"], scanner_liq=c["scanner_liq_usd"],
                  reason=c["status"], cash=cash))

    positions = []
    for p in conn.execute(
        "SELECT * FROM positions WHERE status='open' AND COALESCE(qty,0)>0 ORDER BY opened_at"
    ):
        pr, _ = latest_pair(conn, p["mint"])
        price = pr["price_usd"] if pr else p["last_price_usd"]
        entry = _f(p["entry_price"])
        positions.append({
            "id": p["id"], "symbol": p["symbol"] or p["mint"][:6], "mint": p["mint"],
            "pool": p["pool"], "qty": p["qty"], "entry": entry, "price": _f(price),
            "high10": _f(high10(conn, p["mint"])),
            "peak": p["peak"] if p["peak"] is not None else entry,
            "tp_done": bool(p["tp_done"]), "stop_line": p["stop_line"],
            "opened_at": p["opened_at"],
            "pnl_pct": ((price / entry - 1) * 100) if (price and entry) else None,
        })

    activity = []
    for a in conn.execute("SELECT * FROM activity_log ORDER BY id DESC LIMIT 60"):
        side = a["side"] if a["side"] in ("buy", "sell", "skip") else "skip"
        activity.append({
            "id": a["id"], "side": side, "symbol": a["symbol"], "mint": a["mint"],
            "text": a["text"], "reason": a["reason"], "usd": a["usd"],
            "ts": a["ts"], "ts_ct": a["ts_ct"], "actor": a["actor"],
        })

    now = datetime.now(timezone.utc)
    now_ct = now.astimezone(CT)
    # Linux strftime: %-d / %-I
    generated_at_ct = now_ct.strftime("%b %-d, %-I:%M %p CT")
    return {
        "mode": "paper",
        "source": "desk.db",
        "label": "Paper mode — desk.db",
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at_ct": generated_at_ct,
        "balances": {
            "cash": cash, "cash_usd": cash,
            "free_cash": max(0.0, cash - (reserved or 0)),
            "equity_usd": snap["equity_usd"],
            "reserved_dip_usd": reserved,
        },
        "coins": coins,
        "positions": positions,
        "activity": activity,
        "settings": {
            "stop_fire_pct": S.fire_stop_pct(conn) * 100,
            "stop_pct": S.hard_stop_pct(conn),
            "trail_pct": db.get_setting(conn, "trail_pct", float, 0.40),
            "tp_multiple": db.get_setting(conn, "tp_multiple", float, 2.0),
        },
    }


def main():
    existing = {}
    if os.path.exists(OUT):
        with open(OUT) as fh:
            existing = json.load(fh)
    conn = db.connect()
    try:
        data = build(conn)
    finally:
        conn.close()
    if isinstance(existing.get("brain"), dict):
        data["brain"] = existing["brain"]
    tmp = OUT + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, OUT)
    print(f"wrote {OUT} coins={len(data['coins'])} positions={len(data['positions'])} "
          f"activity={len(data['activity'])} source={data['source']}")


if __name__ == "__main__":
    main()
