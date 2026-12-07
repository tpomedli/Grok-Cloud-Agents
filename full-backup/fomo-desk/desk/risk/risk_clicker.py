#!/usr/bin/env python3
"""Risk clicker — clicks queued Risk sells on the local desk, in a headless Chrome. PAPER ONLY.

For every click_queue row  kind='risk_sell' AND status='queued'  (oldest first, top priority):
  1. open http://127.0.0.1:8787/ (the local bridge), wait for #sell-100-{SYM} for that mint whose
     data-queue-id equals the row id (that is the position's exit lock, positions.sell_pending),
  2. click it ONCE with a real mouse event (Chrome DevTools Protocol),
  3. verify: status bar 'Sold • verified' AND db shows row done + position closed.
Exactly one click per queued sell: a click is only repeated when the db proves the sell did NOT start
(row still 'queued'). A row 'in_progress'/'done' is never clicked. At most `clicker_max_attempts` [3]
attempts per row; failed sells per position within 15 min are bounded the same way. On give-up the lock is
released, the position is blocked from re-queueing for `clicker_giveup_backoff_s` [300], and a push + activity
+ risk_event are written ("position still open / unguarded").
Refuses to run unless settings.mode == paper. Writes risk/clicker_heartbeat.json every loop.

  risk/venv-python risk/risk_clicker.py run
Env: FOMO_BRIDGE_URL (default http://127.0.0.1:8787), RISK_CDP_PORT (9334), FOMO_DESK_DB.
"""
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DESK_DIR = os.path.dirname(HERE)
sys.path.insert(0, DESK_DIR)
sys.path.insert(0, HERE)

import websocket  # noqa: E402  (venv-risk)
import db  # noqa: E402
import bus  # noqa: E402
import desk_schema as S  # noqa: E402

BRIDGE_URL = os.environ.get("FOMO_BRIDGE_URL", "http://127.0.0.1:8787").rstrip("/")
CDP_PORT = int(os.environ.get("RISK_CDP_PORT", "9334"))
CHROME_DIR = os.environ.get("RISK_CHROME_DIR", os.path.join(DESK_DIR, "run", "chrome-risk"))
LOG_PATH = os.path.join(HERE, "risk_clicker.log")
HB_PATH = os.path.join(HERE, "clicker_heartbeat.json")
EVENTS_PATH = os.path.join(HERE, "risk_events.jsonl")
log = logging.getLogger("clicker")


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class CDP:
    def __init__(self, ws_url):
        self.ws = websocket.create_connection(ws_url, timeout=15)
        self.i = 0

    def call(self, method, **params):
        self.i += 1
        self.ws.send(json.dumps({"id": self.i, "method": method, "params": params}))
        while True:
            r = json.loads(self.ws.recv())
            if r.get("id") == self.i:
                if "error" in r:
                    raise RuntimeError(f"CDP {method}: {r['error']}")
                return r.get("result")

    def ev(self, js):
        r = self.call("Runtime.evaluate", expression=js, returnByValue=True, awaitPromise=False)
        return (r.get("result") or {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def http_json(url, method="GET", timeout=3):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")


class Clicker:
    def __init__(self, conn, bridge_url=BRIDGE_URL, cdp_port=CDP_PORT, events_path=EVENTS_PATH,
                 hb_path=HB_PATH, launch_chrome=True):
        self.conn = conn
        self.bridge_url = bridge_url
        self.cdp_port = cdp_port
        self.events_path = events_path
        self.hb_path = hb_path
        self.launch_chrome = launch_chrome
        self.cdp = None
        self.chrome = None
        self.clicks = 0            # real mouse clicks performed (for tests / heartbeat)
        self.last_result = None
        self.error = None
        S.ensure_schema(conn)

    # ---------------------------------------------------------------- settings
    def setting(self, key, cast, default):
        return db.get_setting(self.conn, key, cast, default)

    def paper(self):
        return db.is_paper_mode(self.conn)

    # ---------------------------------------------------------------- browser
    def bridge_ok(self):
        try:
            return bool(http_json(self.bridge_url + "/api/state").get("bridge"))
        except Exception:
            return False

    def chrome_ok(self):
        try:
            http_json(f"http://127.0.0.1:{self.cdp_port}/json/version")
            return True
        except Exception:
            return False

    def ensure_chrome(self):
        if self.chrome_ok():
            return
        if not self.launch_chrome:
            raise RuntimeError("chrome not reachable on CDP port %s" % self.cdp_port)
        exe = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
        if not exe:
            raise RuntimeError("no chrome binary found")
        os.makedirs(CHROME_DIR, exist_ok=True)
        self.chrome = subprocess.Popen(
            [exe, "--headless=new", "--no-sandbox", "--disable-gpu", f"--remote-debugging-port={self.cdp_port}",
             f"--user-data-dir={CHROME_DIR}", "--window-size=1500,1000", "about:blank"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(40):
            if self.chrome_ok():
                log.info("started headless chrome pid=%s port=%s", self.chrome.pid, self.cdp_port)
                return
            time.sleep(0.25)
        raise RuntimeError("chrome did not come up")

    def page(self):
        self.ensure_chrome()
        if self.cdp is not None:
            try:
                self.cdp.ev("1")
                return self.cdp
            except Exception:
                self.cdp.close()
                self.cdp = None
        tabs = [t for t in http_json(f"http://127.0.0.1:{self.cdp_port}/json") if t.get("type") == "page"]
        if not tabs:
            tabs = [http_json(f"http://127.0.0.1:{self.cdp_port}/json/new?about:blank", method="PUT")]
        self.cdp = CDP(tabs[0]["webSocketDebuggerUrl"])
        self.cdp.call("Page.enable")
        return self.cdp

    # ---------------------------------------------------------------- db helpers
    def row(self, qid):
        r = self.conn.execute("SELECT * FROM click_queue WHERE id=?", (qid,)).fetchone()
        return dict(r) if r else None

    def position(self, pid):
        r = self.conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        return dict(r) if r else None

    def queued(self):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM click_queue WHERE kind='risk_sell' AND status='queued' ORDER BY priority DESC, id")]

    def other_in_flight(self, qid):
        stale = self.setting("lock_stale_s", float, 30)
        cutoff = iso(utcnow() - timedelta(seconds=stale))
        return self.conn.execute(
            "SELECT id FROM click_queue WHERE status='in_progress' AND id<>? AND COALESCE(heartbeat_at, ts) >= ?",
            (qid, cutoff)).fetchone() is not None

    # ---------------------------------------------------------------- the click
    def find_button(self, page, mint, qid, timeout=12):
        sel = f'[data-testid^="sell-100-"][data-mint="{mint}"]'
        js = ("(function(){var b=document.querySelector(%s); if(!b) return null; b.scrollIntoView({block:'center'});"
              "var r=b.getBoundingClientRect(); return {x:r.left+r.width/2,y:r.top+r.height/2,disabled:b.disabled,"
              "q:b.getAttribute('data-queue-id'),text:b.textContent.trim()};})()" % json.dumps(sel))
        end = time.time() + timeout
        last = None
        while time.time() < end:
            last = page.ev(js)
            if last and not last["disabled"] and str(last.get("q")) == str(qid):
                return last
            time.sleep(0.3)
        raise RuntimeError(f"button for {mint[:8]} queue #{qid} not ready: {last}")

    def click_once(self, mint, qid):
        page = self.page()
        page.call("Page.navigate", url=self.bridge_url + "/")
        time.sleep(0.8)
        btn = self.find_button(page, mint, qid)
        x, y = btn["x"], btn["y"]
        page.call("Input.dispatchMouseEvent", type="mouseMoved", x=x - 20, y=y - 5)
        time.sleep(0.15)
        page.call("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
        page.call("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1)
        page.call("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", clickCount=1)
        self.clicks += 1
        return btn

    def status_text(self):
        try:
            return self.page().ev("document.getElementById('status-bar').textContent.trim()")
        except Exception:
            return None

    def wait_outcome(self, qid, pid, timeout):
        """Poll the db (truth) for the row to leave 'queued'/'in_progress'. Returns (outcome, row, status_bar)."""
        end = time.time() + timeout
        status = None
        while time.time() < end:
            r = self.row(qid)
            status = self.status_text() or status
            if r["status"] == "done":
                p = self.position(pid)
                if p and p["status"] == "closed":
                    return "verified", r, status
                return "done_but_position_open", r, status
            if r["status"] in ("failed", "cancelled"):
                return r["status"], r, status
            time.sleep(0.25)
        r = self.row(qid)
        return ("in_progress" if r["status"] == "in_progress" else "no_effect"), r, status

    # ---------------------------------------------------------------- process one queued sell
    def handle(self, q):
        qid, pid, mint = q["id"], q["position_id"], q["mint"]
        sym = q.get("symbol") or mint[:6]
        pos = self.position(pid)
        if not pos or pos["status"] != "open" or not (pos["qty"] or 0) > 0:
            self.conn.execute("UPDATE click_queue SET status='cancelled', done_at=?, result_json=? WHERE id=? AND status='queued'",
                              (db.now_iso(), db.jdump({"cancelled_by": "clicker", "why": "position not open"}), qid))
            S.release_exit_lock(self.conn, pid, qid)
            log.warning("#%s %s: position not open, cancelled", qid, sym)
            return {"queue_id": qid, "result": "cancelled: position not open"}
        if pos["sell_pending"] != qid:
            log.warning("#%s %s: exit lock is %s, not this row; not clicking", qid, sym, pos["sell_pending"])
            return {"queue_id": qid, "result": "skipped: lock mismatch"}
        if self.other_in_flight(qid):  # one click in flight on the lane at a time (never interrupt it)
            log.info("#%s %s: another click in flight, waiting", qid, sym)
            return {"queue_id": qid, "result": "waiting: lane busy"}
        max_att = self.setting("clicker_max_attempts", int, 3)
        timeout = self.setting("clicker_verify_timeout_s", float, 20)
        attempts = int(q.get("click_attempts") or 0)
        if attempts >= max_att:
            return self.give_up(q, pos, f"no effect after {attempts} click attempts", None)
        self.conn.execute("UPDATE click_queue SET click_attempts=COALESCE(click_attempts,0)+1, heartbeat_at=? WHERE id=?",
                          (db.now_iso(), qid))
        t0 = time.time()
        try:
            self.click_once(mint, qid)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:300]
            log.warning("#%s %s click attempt %s failed before click: %s", qid, sym, attempts + 1, err)
            self.error = err
            if attempts + 1 >= max_att:
                return self.give_up(self.row(qid), pos, "could not click: " + err, None)
            return {"queue_id": qid, "result": "retry: " + err}
        outcome, r, status = self.wait_outcome(qid, pid, timeout)
        log.info("#%s %s clicked (attempt %s) -> %s status_bar=%r in %.1fs", qid, sym, attempts + 1, outcome, status, time.time() - t0)
        if outcome == "verified":
            self.error = None
            return self.finish_ok(q, pos, r, status)
        if outcome == "in_progress":  # the sell started but did not finish: never click again
            return {"queue_id": qid, "result": "in_progress: waiting, no second click"}
        if outcome == "no_effect":
            if attempts + 1 >= max_att:
                return self.give_up(self.row(qid), pos, "click had no effect (row still queued)", status)
            return {"queue_id": qid, "result": "retry: click had no effect"}
        # failed / cancelled / done_but_position_open: the bridge did not sell. Bound failures per position.
        return self.after_failed(q, pos, outcome, r, status)

    def after_failed(self, q, pos, outcome, r, status):
        pid = q["position_id"]
        res = {}
        try:
            res = json.loads(r.get("result_json") or "{}")
        except ValueError:
            pass
        since = iso(utcnow() - timedelta(minutes=15))
        n = self.conn.execute("SELECT COUNT(*) c FROM click_queue WHERE position_id=? AND kind='risk_sell' "
                              "AND status='failed' AND COALESCE(done_at, ts) >= ?", (pid, since)).fetchone()["c"]
        err = res.get("error") or outcome
        log.warning("#%s %s sell %s (%s/%s failed in 15 min): %s", q["id"], q.get("symbol"), outcome, n,
                    self.setting("clicker_max_attempts", int, 3), err)
        if n >= self.setting("clicker_max_attempts", int, 3):
            return self.give_up(r, pos, f"{n} failed sells in 15 min: {err}", status)
        return {"queue_id": q["id"], "result": f"{outcome}: {err} (guard will re-queue; {n} failure(s) so far)"}

    # ---------------------------------------------------------------- outputs
    def emit(self, out):
        c = self.conn
        c.execute("INSERT INTO risk_events(ts,mint,reason,payload) VALUES(?,?,?,?)",
                  (out["ts"], out.get("mint"), out.get("reason"), db.jdump(out)))
        try:
            with open(self.events_path, "a") as f:
                f.write(json.dumps(out, default=str) + "\n")
        except OSError as e:
            log.warning("events file: %s", e)

    def finish_ok(self, q, pos, r, status):
        qid, mint = q["id"], q["mint"]
        sym = q.get("symbol") or mint[:6]
        try:
            fill = (json.loads(r.get("result_json") or "{}") or {})
        except ValueError:
            fill = {}
        entry, qty = pos.get("entry_price"), q.get("qty_at_enqueue") or pos.get("qty")
        price, usd = fill.get("price"), fill.get("notional_usd")
        pnl_usd = (price - entry) * qty if (price is not None and entry is not None and qty) else None
        pnl_pct = (price / entry - 1) * 100 if (price is not None and entry) else None
        now = iso(utcnow())
        out = {"bot": "risk", "stage": "clicked", "order": f"risk-sell-{qid}", "queue_id": qid, "position_id": q["position_id"],
               "mint": mint, "symbol": sym, "side": "sell", "pct": 100, "status": "Sold • verified",
               "reason": q.get("reason"),
               "prices": {"entry": entry, "fill_price": price, "proceeds_usd": usd, "stop_line": pos.get("stop_line"),
                          "peak": pos.get("peak")},
               "pnl": {"pct": None if pnl_pct is None else round(pnl_pct, 2),
                       "usd": None if pnl_usd is None else round(pnl_usd, 2)},
               "checks": {"status_bar": status, "db_queue": "done", "db_position": "closed", "clicks": 1,
                          "mode": "paper"},
               "link": S.DESK_URL, "ts": now}
        self.emit(out)
        S.add_activity(self.conn, "Risk", "sell",
                       f"Risk clicker: Sell 100% {sym} • Sold • verified / Risk • {S.ct_label(now)} / {q.get('reason')}"
                       + (f" / ${usd:,.2f}" if usd is not None else ""),
                       symbol=sym, mint=mint, reason=q.get("reason"), usd=usd, pct=100, payload={"queue_id": qid}, ts=now)
        self.last_result = {"queue_id": qid, "symbol": sym, "result": "verified", "ts": now}
        return {"queue_id": qid, "result": "verified", "json": out}

    def give_up(self, r, pos, why, status):
        qid, pid = r["id"], r["position_id"]
        sym = r.get("symbol") or pos["mint"][:6]
        c = self.conn
        c.execute("UPDATE click_queue SET status='failed', done_at=?, result_json=? WHERE id=? AND status IN ('queued','failed')",
                  (db.now_iso(), db.jdump({"error": why, "gave_up_by": "clicker"}), qid))
        S.release_exit_lock(c, pid, qid)
        backoff = self.setting("clicker_giveup_backoff_s", float, 300)
        until = iso(utcnow() + timedelta(seconds=backoff))
        c.execute("UPDATE positions SET sell_blocked_until=?, sell_fail_count=COALESCE(sell_fail_count,0)+1 WHERE id=?", (until, pid))
        now = iso(utcnow())
        p = self.position(pid)
        out = {"bot": "risk", "stage": "clicker_gave_up", "order": f"risk-sell-{qid}", "queue_id": qid, "position_id": pid,
               "mint": r["mint"], "symbol": sym, "side": "sell", "pct": 100, "status": "FAILED",
               "reason": r.get("reason"), "prices": {"entry": p.get("entry_price"), "stop_line": p.get("stop_line")},
               "pnl": None, "checks": {"error": why, "status_bar": status, "lock_released": True,
                                       "blocked_until": until, "mode": "paper"},
               "link": S.DESK_URL, "ts": now}
        self.emit(out)
        msg = f"Risk sell FAILED for {sym} ({r.get('reason')}) — {why}. Position still OPEN and unguarded for {int(backoff)}s"
        bus.push("risk_sell_failed", msg, sender="risk", payload={**out, "button": {"label": "FOMO", "url": S.DESK_URL}}, conn=c)
        S.add_activity(c, "Risk", "warn", f"{msg} / Risk • {S.ct_label(now)}", symbol=sym, mint=r["mint"],
                       reason="sell failed", payload=out, ts=now)
        self.last_result = {"queue_id": qid, "symbol": sym, "result": "gave_up", "why": why, "ts": now}
        log.error("GAVE UP #%s %s: %s", qid, sym, why)
        return {"queue_id": qid, "result": "gave_up: " + why, "json": out}

    # ---------------------------------------------------------------- loop body
    def process_once(self):
        if not self.paper():
            self.error = "refused: settings.mode is not paper"
            return []
        out = []
        try:  # keep headless Chrome warm so a queued sell is clicked immediately
            self.ensure_chrome()
        except Exception as e:
            self.error = f"chrome: {e}"[:200]
            log.warning(self.error)
        qs = self.queued()
        if qs and not self.bridge_ok():
            self.error = "bridge not reachable at %s" % self.bridge_url
            log.warning(self.error)
            starter = os.path.join(DESK_DIR, "start_bridge.sh")
            if os.path.exists(starter) and self.bridge_url == "http://127.0.0.1:8787":
                subprocess.run([starter], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            return [{"result": "bridge down"}]
        for q in qs:  # top priority first; one at a time
            out.append(self.handle(q))
        return out

    def heartbeat(self, ok=True):
        hb = {"ts": iso(utcnow()), "pid": os.getpid(), "ok": bool(ok) and self.paper() and not (self.error or "").startswith("refused"),
              "mode": db.get_setting(self.conn, "mode", str), "bridge_ok": self.bridge_ok(), "chrome_ok": self.chrome_ok(),
              "queued": len(self.queued()), "clicks": self.clicks, "last_result": self.last_result, "error": self.error}
        tmp = self.hb_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(hb, f)
        os.replace(tmp, self.hb_path)
        return hb


STOP = False


def _on_term(signum, _frame):
    global STOP
    STOP = True


def run():
    logging.Formatter.converter = time.gmtime
    log.setLevel(logging.INFO)
    h = logging.FileHandler(LOG_PATH)
    h.setFormatter(logging.Formatter("%(asctime)sZ %(levelname)s %(message)s", "%Y-%m-%dT%H:%M:%S"))
    log.addHandler(h)
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    conn = db.connect()
    if not db.is_paper_mode(conn):
        log.error("REFUSING to run: settings.mode is not paper")
        print("refusing: mode != paper", file=sys.stderr)
        return 3
    c = Clicker(conn)
    log.info("risk clicker start pid=%s db=%s bridge=%s cdp=%s", os.getpid(), db.DB_PATH, c.bridge_url, c.cdp_port)
    while not STOP:
        t0 = time.monotonic()
        ok = True
        try:
            res = c.process_once()
            if res:
                log.info("handled: %s", [r.get("result") for r in res])
            if not any((r.get("result") or "").startswith(("retry", "bridge down")) for r in res):
                c.error = c.error if (c.error or "").startswith("refused") else None
        except Exception as e:
            ok = False
            c.error = f"{type(e).__name__}: {e}"[:300]
            log.exception("loop failed (continuing)")
        try:
            c.heartbeat(ok)
        except Exception:
            log.exception("heartbeat failed")
        time.sleep(max(0.2, db.get_setting(conn, "clicker_poll_s", float, 1) - (time.monotonic() - t0)))
    log.info("risk clicker exit")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "run":
        sys.exit(run())
    print(__doc__)
    sys.exit(2)
