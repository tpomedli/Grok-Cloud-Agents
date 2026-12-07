#!/usr/bin/env python3
"""Local bridge for the FOMO desk UI -> desk.db (paper fills only).

Serves /workspace/fomo-desk-src at http://127.0.0.1:8787/ plus:
  GET  /api/state                     -> {mode, source:'desk.db', balances, coins, positions, activity, queue, risk, settings}
  POST /api/buy   {mint, usd}         -> paper buy at the latest db price; sets peak/stop_line
  POST /api/sell  {mint, pct, actor?, queue_id?}
       pct 100: fulfils the queued Risk sell (exit lock) if one exists, else a manual/executor 100% sell
       pct 50 : Executor TP; refused if the exit lock is held or tp_done is set
Both re-read desk.db after the fill and return {verified:true, ...} only if the db shows the change.
The Netlify copy of the UI has no /api, so it falls back to sample data and saves nothing.
Bind is localhost-only. No wallet, no exchange, no real money. Refuses unless settings.mode == paper.
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

DESK_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DESK_DIR)
sys.path.insert(0, os.path.join(DESK_DIR, "risk"))
import db  # noqa: E402
import bus  # noqa: E402
import desk_schema as S  # noqa: E402

UI_DIR = os.environ.get("FOMO_UI_DIR", "/workspace/fomo-desk-src")
PORT = int(os.environ.get("FOMO_BRIDGE_PORT", "8787"))
HEARTBEAT = os.path.join(DESK_DIR, "risk", "heartbeat.json")


class BridgeError(Exception):
    def __init__(self, msg, code=409):
        super().__init__(msg)
        self.code = code


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def latest_pair(conn, mint):
    r = conn.execute("SELECT * FROM prices WHERE mint=? ORDER BY id DESC LIMIT 1", (mint,)).fetchone()
    if not r:
        return None, {}
    try:
        raw = json.loads(r["raw"] or "{}")
    except ValueError:
        raw = {}
    return r, raw


def high10(conn, mint):
    since = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = conn.execute("SELECT MAX(price_usd) m FROM prices WHERE mint=? AND ts>=?", (mint, since)).fetchone()
    return r["m"] if r else None


def state(conn):
    snap = db.paper_snapshot(conn)
    reserved = conn.execute("SELECT COALESCE(SUM(size_usd),0) s FROM dip_entry_waits WHERE status='waiting'").fetchone()["s"]
    coins = []
    for w in conn.execute("SELECT * FROM dip_entry_waits WHERE status='waiting' ORDER BY reserved_at"):
        pr, raw = latest_pair(conn, w["mint"])
        cand = conn.execute("SELECT * FROM candidates WHERE mint=? ORDER BY id DESC LIMIT 1", (w["mint"],)).fetchone()
        em = conn.execute("SELECT * FROM brain_emissions WHERE mint=?", (w["mint"],)).fetchone()
        txm5 = (raw.get("txns") or {}).get("m5") or {}
        cash = snap["cash_usd"] or 0
        coins.append({
            "symbol": w["symbol"] or (cand["symbol"] if cand else None) or w["mint"][:6],
            "mint": w["mint"], "pool": w["pool"],
            "price_usd": pr["price_usd"] if pr else None,
            "liquidity_usd": pr["liquidity_usd"] if pr else None,
            "scanner_liq_usd": cand["scanner_liq_usd"] if cand else None,
            "analyst_price_usd": None,  # not stored per mint yet
            "score": em["score"] if em else None,
            "sizeUsd": w["size_usd"],
            "pctOfCash": (100.0 * w["size_usd"] / cash) if cash else None,
            "high10": high10(conn, w["mint"]),
            "uniqueBuys5m": txm5.get("buys"),   # DexScreener txn counts (not unique wallets)
            "uniqueSells5m": txm5.get("sells"),
            "tokenWarnings": None,              # no FOMO warnings source configured
            "creator_balance": None, "analyst_creator_balance": None,
            "dip_wait_min": db.get_setting(conn, "dip_wait_min", int, 30),
            "reason": "Brain locked size",
        })
    positions = []
    for p in conn.execute("SELECT * FROM positions WHERE status='open' AND COALESCE(qty,0)>0 ORDER BY opened_at"):
        pr, _ = latest_pair(conn, p["mint"])
        price = pr["price_usd"] if pr else None
        q = None
        if p["sell_pending"]:
            qr = conn.execute("SELECT id,reason,status,kind FROM click_queue WHERE id=?", (p["sell_pending"],)).fetchone()
            q = dict(qr) if qr else None
        entry = f(p["entry_price"])
        positions.append({
            "id": p["id"], "symbol": p["symbol"] or p["mint"][:6], "mint": p["mint"], "pool": p["pool"],
            "qty": p["qty"], "entry": entry, "price": price, "high10": high10(conn, p["mint"]),
            "peak": p["peak"] if p["peak"] is not None else entry, "tp_done": bool(p["tp_done"]),
            "stop_line": p["stop_line"], "opened_at": p["opened_at"], "sell_pending": p["sell_pending"],
            "queued_sell": q,
            "pnl_pct": ((price / entry - 1) * 100) if (price and entry) else None,
            "pnl_usd": ((price - entry) * p["qty"]) if (price and entry) else None,
        })
    activity = []
    for a in conn.execute("SELECT * FROM activity_log ORDER BY id DESC LIMIT 60"):
        side = a["side"] if a["side"] in ("buy", "sell", "skip") else "skip"
        activity.append({"id": a["id"], "side": side, "symbol": a["symbol"], "mint": a["mint"], "text": a["text"],
                         "reason": a["reason"], "usd": a["usd"], "ts": a["ts"], "ts_ct": a["ts_ct"], "actor": a["actor"]})
    queue = [dict(r) for r in conn.execute(
        "SELECT id,ts,priority,kind,mint,symbol,position_id,side,pct,reason,status,actor FROM click_queue "
        "WHERE status IN ('queued','in_progress') ORDER BY priority DESC, id")]
    risk = None
    try:
        with open(HEARTBEAT) as fh:
            risk = json.load(fh)
        risk["age_s"] = round((datetime.now(timezone.utc) - db.iso_to_dt(risk["ts"])).total_seconds(), 1)
    except (OSError, ValueError, KeyError):
        risk = {"error": "no heartbeat"}
    return {
        "mode": (db.get_setting(conn, "mode", str, "") or "").lower(),
        "source": "desk.db", "label": "Paper mode — desk.db (local bridge)",
        "generated_at": db.now_iso(), "bridge": True,
        "balances": {"cash": snap["cash_usd"], "cash_usd": snap["cash_usd"],
                     "free_cash": max(0.0, (snap["cash_usd"] or 0) - (reserved or 0)),
                     "equity_usd": snap["equity_usd"], "reserved_dip_usd": reserved},
        "coins": coins, "positions": positions, "activity": activity, "queue": queue, "risk": risk,
        "settings": {"stop_fire_pct": S.fire_stop_pct(conn) * 100,
                     "stop_pct": S.hard_stop_pct(conn),  # Risk hard stop fraction (risk_hard_stop_pct), not Brain's stop_pct
                     "trail_pct": db.get_setting(conn, "trail_pct", float, 0.40),
                     "tp_multiple": db.get_setting(conn, "tp_multiple", float, 2.0)},
    }


def require_paper(conn):
    if not db.is_paper_mode(conn):
        raise BridgeError("refused: settings.mode is not paper", 403)


def do_buy(conn, body):
    require_paper(conn)
    mint, usd = body.get("mint"), f(body.get("usd"))
    if not mint or not usd or usd <= 0:
        raise BridgeError("mint and usd > 0 required", 400)
    if conn.execute("SELECT 1 FROM positions WHERE mint=? AND status='open'", (mint,)).fetchone():
        raise BridgeError("already open: never a second buy on an open position")
    price = db.latest_dex_price(conn, mint)
    if price is None or price <= 0:
        raise BridgeError("no DexScreener price in desk.db for this mint; not buying (never invent a price)")
    w = conn.execute("SELECT * FROM dip_entry_waits WHERE mint=?", (mint,)).fetchone()
    sym = body.get("symbol") or (w["symbol"] if w else None)
    pool = w["pool"] if w else None
    qty = usd / price
    fill = db.paper_fill(mint, "buy", qty, price=price, pool=pool, symbol=sym, sender="executor",
                         meta={"via": "desk_bridge", "size_usd": usd}, conn=conn)
    pid = fill["position_id"]
    conn.execute("UPDATE positions SET peak=?, tp_done=0 WHERE id=?", (price, pid))
    S.tighten_stop(conn, pid, price, None)
    if w:
        conn.execute("UPDATE dip_entry_waits SET status='filled' WHERE mint=?", (mint,))
    pos = conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
    verified = pos is not None and pos["status"] == "open" and abs(float(pos["qty"]) - qty) < 1e-9 * max(1, qty)
    cash_before = fill["cash_before"]
    pct = 100 * usd / cash_before if cash_before else 0
    text = f"Bought {qty:,.4f} {sym} / Executor • {S.ct_label()} / ${usd:,.2f} ({pct:.1f}% of cash)"
    S.add_activity(conn, "Executor", "buy", text, symbol=sym, mint=mint, usd=usd, qty=qty, payload=fill)
    bus.push("bought", f"Bought {sym} • ${usd:,.2f} • paper", sender="executor", payload=fill, conn=conn)
    return {"verified": verified, "status": "Bought • verified" if verified else "not verified",
            "fill": fill, "position": dict(pos) if pos else None, "text": text}


def do_sell(conn, body):
    require_paper(conn)
    mint = body.get("mint")
    pct = f(body.get("pct"))
    actor = (body.get("actor") or "manual").lower()
    if not mint or pct not in (50.0, 100.0):
        raise BridgeError("mint and pct 50|100 required", 400)
    pos = conn.execute("SELECT * FROM positions WHERE mint=? AND status='open' AND COALESCE(qty,0)>0", (mint,)).fetchone()
    if not pos:
        raise BridgeError("no open position for this mint")
    pid = pos["id"]
    sym = pos["symbol"] or mint[:6]
    # --- exit lock / click lane
    conn.execute("BEGIN IMMEDIATE")
    try:
        pos = conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        lock = pos["sell_pending"]
        if pct == 50.0:
            if lock:
                raise BridgeError(f"exit lock held by click_queue #{lock}: no TP on the same tokens until it is verified or failed")
            if pos["tp_done"]:
                raise BridgeError("tp_done already set")
            qid = conn.execute(
                "INSERT INTO click_queue(ts,priority,kind,mint,symbol,position_id,side,pct,reason,status,actor,qty_at_enqueue)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (db.now_iso(), S.PRIO_EXECUTOR_TP, "executor_tp", mint, sym, pid, "sell", 50, "take profit",
                 "queued", actor, pos["qty"])).lastrowid
            S.acquire_exit_lock(conn, pid, qid)
        else:
            if lock:
                qid = lock
                if body.get("queue_id") and int(body["queue_id"]) != int(lock):
                    raise BridgeError(f"exit lock held by #{lock}, not #{body['queue_id']}")
            else:
                reason = body.get("reason") or ("trail" if actor == "executor" else "manual")
                qid = conn.execute(
                    "INSERT INTO click_queue(ts,priority,kind,mint,symbol,position_id,side,pct,reason,status,actor,qty_at_enqueue)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (db.now_iso(), S.PRIO_RISK_SELL if actor == "risk" else S.PRIO_EXECUTOR_TP,
                     "manual_sell" if actor == "manual" else ("risk_sell" if actor == "risk" else "executor_trail"),
                     mint, sym, pid, "sell", 100, reason, "queued", actor, pos["qty"])).lastrowid
                S.acquire_exit_lock(conn, pid, qid)
        row = conn.execute("SELECT * FROM click_queue WHERE id=?", (qid,)).fetchone()
        if row["status"] != "queued":  # exactly one click per queued sell: a 2nd POST on an in-flight row is refused
            raise BridgeError(f"click_queue #{qid} is {row['status']}: not clicking twice")
        conn.execute("UPDATE click_queue SET status='in_progress', locked_by='desk_bridge', locked_at=?, heartbeat_at=? WHERE id=?",
                     (db.now_iso(), db.now_iso(), qid))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    reason = row["reason"]
    held = float(pos["qty"])
    qty = held if pct == 100.0 else held * 0.5
    try:
        fill = db.paper_fill(mint, "sell", qty, price=None, pool=pos["pool"], symbol=sym, sender=actor,
                             meta={"via": "desk_bridge", "queue_id": qid, "reason": reason}, conn=conn)
    except Exception as e:  # nothing sold -> failed, release the lock (a retry cannot double-sell)
        conn.execute("UPDATE click_queue SET status='failed', done_at=?, result_json=? WHERE id=? AND status='in_progress'",
                     (db.now_iso(), db.jdump({"error": str(e)}), qid))
        S.release_exit_lock(conn, pid, qid)
        S.add_activity(conn, actor.capitalize(), "skip", f"Sell {int(pct)}% {sym} failed / {actor} • {S.ct_label()} / {e}",
                       symbol=sym, mint=mint, reason="sell failed")
        bus.push("sell_failed", f"Sell {int(pct)}% {sym} FAILED: {e}", sender="desk_bridge", conn=conn)
        raise BridgeError(f"sell failed, nothing sold: {e}")
    after = conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
    if pct == 100.0:
        verified = after["status"] == "closed"
        if verified:
            conn.execute("UPDATE positions SET close_reason=? WHERE id=?", (reason, pid))
    else:
        verified = after["status"] == "open" and abs(float(after["qty"]) - (held - qty)) < 1e-9 * max(1, held)
        if verified:
            conn.execute("UPDATE positions SET tp_done=1 WHERE id=?", (pid,))
    conn.execute("UPDATE click_queue SET status=?, done_at=?, result_json=? WHERE id=?",
                 ("done" if verified else "failed", db.now_iso(), db.jdump(fill), qid))
    S.release_exit_lock(conn, pid, qid)
    usd = fill["notional_usd"]
    who = {"risk": "Risk", "executor": "Executor"}.get(actor, "Manual")
    text = f"Sold {int(pct)}% {sym} / {who} • {S.ct_label()} / ${usd:,.2f} ({reason})"
    S.add_activity(conn, who, "sell", text, symbol=sym, mint=mint, reason=reason, usd=usd, qty=qty, pct=pct,
                   payload={"queue_id": qid, "fill": fill})
    bus.push("sold", f"Sold {int(pct)}% {sym} • ${usd:,.2f} • {reason} • paper", sender="desk_bridge",
             payload={"queue_id": qid, "fill": fill, "button": {"label": "FOMO", "url": S.DESK_URL}}, conn=conn)
    return {"verified": verified, "status": "Sold • verified" if verified else "not verified",
            "queue_id": qid, "fill": fill, "position": dict(after), "text": text}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=UI_DIR, **kw)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (db.now_iso(), fmt % args))

    def _json(self, code, obj):
        body = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] == "/api/state":
            conn = db.connect()
            try:
                return self._json(200, state(conn))
            finally:
                conn.close()
        return super().do_GET()

    def do_POST(self):
        route = self.path.split("?")[0]
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._json(400, {"error": "bad json"})
        conn = db.connect()
        try:
            if route == "/api/buy":
                return self._json(200, do_buy(conn, body))
            if route == "/api/sell":
                return self._json(200, do_sell(conn, body))
            return self._json(404, {"error": "not found"})
        except BridgeError as e:
            return self._json(e.code, {"error": str(e), "verified": False})
        except Exception as e:
            return self._json(500, {"error": f"{type(e).__name__}: {e}", "verified": False})
        finally:
            conn.close()


def main():
    conn = db.connect()
    S.ensure_schema(conn)
    conn.close()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"{db.now_iso()} desk bridge on http://127.0.0.1:{PORT}/ ui={UI_DIR} db={db.DB_PATH}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
