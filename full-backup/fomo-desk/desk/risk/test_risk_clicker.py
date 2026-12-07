"""End-to-end tests for risk_clicker.py on a COPY of desk.db with a THROWAWAY bridge + headless Chrome.

  cd /workspace/fomo-desk && venv-risk/bin/python -m unittest risk.test_risk_clicker -v
Never touches the live desk.db (asserted), the live bridge (:8787) or the live clicker Chrome (:9334).
"""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DESK = os.path.dirname(HERE)
LIVE = os.path.join(DESK, "desk.db")
TMP = tempfile.mkdtemp(prefix="clicker_test_")
import atexit as _atexit, shutil as _shutil
_atexit.register(_shutil.rmtree, TMP, ignore_errors=True)
CDP_PORT = 9335
os.environ["FOMO_DESK_DB"] = os.path.join(TMP, "never_live.db")
os.environ["RISK_CHROME_DIR"] = os.path.join(TMP, "chrome")
os.environ["RISK_CDP_PORT"] = str(CDP_PORT)
sys.path[:0] = [DESK, HERE]

import db  # noqa: E402
import desk_schema as S  # noqa: E402
import risk_guard as RG  # noqa: E402
import risk_clicker as RC  # noqa: E402
RC.LOG_PATH = os.path.join(TMP, "clicker_test.log")  # never write test lines into the live log

MINT = "TESTmintC111111111111111111111111111111111"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def pair(price, liq=10000.0):
    return {"baseToken": {"address": MINT, "symbol": "CLK"}, "pairAddress": "TESTpool", "priceUsd": str(price),
            "liquidity": {"usd": liq}, "volume": {"m5": 50.0, "h1": 500.0}, "priceChange": {"h1": 0.0}}


def tearDownModule():
    subprocess.run(["pkill", "-f", f"remote-debugging-port={CDP_PORT}"])


class E2E(unittest.TestCase):
    def setUp(self):
        name = self.id().split(".")[-1]
        self.path = os.path.join(TMP, name + ".db")
        src = sqlite3.connect(f"file:{LIVE}?mode=ro", uri=True)
        out = sqlite3.connect(self.path)
        src.backup(out)
        src.close()
        # Hermetic: drop tonight's real rows from the COPY (never the live db) so each test starts clean.
        for t in ("positions", "paper_fills", "desk_flags", "click_queue", "risk_events", "activity_log", "pushes"):
            try:
                out.execute(f"DELETE FROM {t}")
            except sqlite3.OperationalError:
                pass
        out.commit()
        out.close()
        self.port = free_port()
        env = dict(os.environ, FOMO_DESK_DB=self.path, FOMO_BRIDGE_PORT=str(self.port))
        self.bridge = subprocess.Popen([sys.executable, os.path.join(DESK, "desk_bridge.py")], env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.url = f"http://127.0.0.1:{self.port}"
        for _ in range(40):
            try:
                urllib.request.urlopen(self.url + "/api/state", timeout=1)
                break
            except Exception:
                time.sleep(0.15)
        self.conn = db.connect(self.path)
        S.ensure_schema(self.conn)
        S.ensure_paper_mode(self.conn)
        self.events = os.path.join(TMP, name + ".jsonl")
        self.g = RG.Guard(self.conn, fetch=lambda m: [pair(self.px)], creator_lookup=lambda m: None,
                          warnings=lambda m: None, events_path=self.events)
        self.px = 1.0
        self.ck = RC.Clicker(self.conn, bridge_url=self.url, cdp_port=CDP_PORT, events_path=self.events,
                             hb_path=os.path.join(TMP, name + ".hb.json"))
        self.assertNotEqual(os.path.abspath(self.path), os.path.abspath(LIVE))

    def tearDown(self):
        self.bridge.terminate()
        self.bridge.wait(5)
        self.conn.close()

    def open_pos(self, entry=1.0, qty=100.0):
        return self.conn.execute(
            "INSERT INTO positions(mint,pool,symbol,status,entry_price,qty,opened_at,source,meta) VALUES(?,?,?,?,?,?,?,?,?)",
            (MINT, "TESTpool", "CLK", "open", entry, qty, db.now_iso(), "paper", "{}")).lastrowid

    def trigger_stop(self, price=0.7):
        self.px = price
        return self.g.tick()

    def sells(self):
        return self.conn.execute("SELECT COUNT(*) FROM paper_fills WHERE side='sell' AND mint=?", (MINT,)).fetchone()[0]

    def test_1_stop_to_queued_to_clicked_to_verified_no_double_click(self):
        pid = self.open_pos()
        cash0 = db.get_paper_cash(self.conn)
        s = self.trigger_stop(0.7)
        self.assertEqual(s["triggers"][0]["reason"], "stop")
        q = self.conn.execute("SELECT * FROM click_queue").fetchone()
        self.assertEqual((q["status"], q["priority"], q["kind"]), ("queued", 100, "risk_sell"))
        self.assertEqual(self.conn.execute("SELECT sell_pending FROM positions WHERE id=?", (pid,)).fetchone()[0], q["id"])
        res = self.ck.process_once()
        self.assertEqual([r["result"] for r in res], ["verified"], res)
        self.assertEqual(self.ck.clicks, 1)
        p = self.conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        self.assertEqual((p["status"], p["close_reason"], p["sell_pending"]), ("closed", "stop", None))
        self.assertEqual(self.conn.execute("SELECT status FROM click_queue").fetchone()[0], "done")
        self.assertAlmostEqual(db.get_paper_cash(self.conn) - cash0, 70.0)
        self.assertEqual(self.ck.status_text(), "Sold • verified")
        # outputs
        ev = [json.loads(l) for l in open(self.events)]
        out = [e for e in ev if e.get("stage") == "clicked"][0]
        for k in ("reason", "prices", "pnl", "checks", "link"):
            self.assertIn(k, out)
        self.assertEqual((out["reason"], out["pnl"]["usd"], out["checks"]["clicks"]), ("stop", -30.0, 1))
        self.assertTrue(self.conn.execute("SELECT 1 FROM activity_log WHERE text LIKE 'Risk clicker: Sell 100% CLK • Sold • verified%'").fetchone())
        self.assertTrue(self.conn.execute("SELECT 1 FROM risk_events WHERE payload LIKE '%\"stage\":\"clicked\"%'").fetchone())
        # no double click / double sell
        self.assertEqual(self.ck.process_once(), [])
        self.assertEqual(self.ck.process_once(), [])
        self.assertEqual((self.ck.clicks, self.sells()), (1, 1))
        self.g.tick()  # guard sees a closed position: nothing new
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM click_queue").fetchone()[0], 1)
        hb = self.ck.heartbeat()
        self.assertTrue(hb["ok"] and hb["bridge_ok"] and hb["chrome_ok"])

    def test_2_concurrent_double_post_sells_once(self):
        pid = self.open_pos()
        self.trigger_stop(0.7)
        qid = self.conn.execute("SELECT id FROM click_queue").fetchone()[0]
        codes = []

        def post():
            req = urllib.request.Request(self.url + "/api/sell", method="POST",
                                         data=json.dumps({"mint": MINT, "pct": 100, "actor": "risk", "queue_id": qid}).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                codes.append(json.loads(urllib.request.urlopen(req, timeout=15).read())["verified"])
            except urllib.error.HTTPError as e:
                codes.append(("http", e.code))
        ts = [threading.Thread(target=post) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(codes.count(True), 1, codes)
        self.assertEqual(self.sells(), 1)
        self.assertEqual(self.conn.execute("SELECT status FROM click_queue WHERE id=?", (qid,)).fetchone()[0], "done")
        self.assertEqual(self.conn.execute("SELECT status FROM positions WHERE id=?", (pid,)).fetchone()[0], "closed")

    def test_3_failed_sells_are_bounded_then_lock_released_and_pushed(self):
        pid = self.open_pos()
        for i in range(3):
            self.trigger_stop(0.7)  # guard writes a price row and queues (lock free after previous failure)
            self.conn.execute("DELETE FROM prices WHERE mint=?", (MINT,))  # COPY only: bridge can't price -> nothing sells
            res = self.ck.process_once()
            self.assertEqual(len(res), 1, (i, res))
        self.assertEqual(self.ck.clicks, 3)
        self.assertTrue(res[0]["result"].startswith("gave_up"), res)
        p = self.conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        self.assertEqual((p["status"], p["sell_pending"], p["qty"]), ("open", None, 100.0))
        self.assertTrue(p["sell_blocked_until"] > db.now_iso())
        self.assertEqual(self.sells(), 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM click_queue WHERE status='failed'").fetchone()[0], 3)
        self.assertTrue(self.conn.execute("SELECT 1 FROM pushes WHERE kind='risk_sell_failed' AND message LIKE 'Risk sell FAILED for CLK%'").fetchone())
        self.assertTrue(self.conn.execute("SELECT 1 FROM activity_log WHERE reason='sell failed'").fetchone())
        self.assertTrue(any(json.loads(l).get("stage") == "clicker_gave_up" for l in open(self.events)))
        # blocked: the guard does not re-queue (no click spam) and the clicker has nothing to click
        self.trigger_stop(0.6)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM click_queue").fetchone()[0], 3)
        self.assertEqual(self.ck.process_once(), [])
        self.assertEqual(self.ck.clicks, 3)

    def test_4_refuses_when_not_paper(self):
        self.open_pos()
        self.trigger_stop(0.7)
        db.set_setting(self.conn, "mode", "live")
        self.assertEqual(self.ck.process_once(), [])
        self.assertEqual(self.ck.clicks, 0)
        self.assertIn("refused", self.ck.error)
        self.assertFalse(self.ck.heartbeat()["ok"])
        old = db.DB_PATH
        db.DB_PATH = self.path
        try:
            self.assertEqual(RC.run(), 3)  # startup refusal
        finally:
            db.DB_PATH = old
        self.assertEqual(self.sells(), 0)

    def test_5_lane_busy_waits_never_clicks_over_an_in_flight_click(self):
        self.open_pos()
        self.trigger_stop(0.7)
        self.conn.execute("INSERT INTO click_queue(ts,priority,kind,mint,symbol,side,status,actor,heartbeat_at) "
                          "VALUES(?,?,?,?,?,?,?,?,?)", (db.now_iso(), 50, "executor_tp", "OTHER", "OTH", "sell", "in_progress",
                                                       "executor", db.now_iso()))
        self.assertEqual(self.ck.process_once()[0]["result"], "waiting: lane busy")
        self.assertEqual(self.ck.clicks, 0)

    def test_6_position_closed_manually_cancels_queued_sell(self):
        pid = self.open_pos()
        self.trigger_stop(0.7)
        self.conn.execute("UPDATE positions SET status='closed', qty=0 WHERE id=?", (pid,))
        self.assertTrue(self.ck.process_once()[0]["result"].startswith("cancelled"))
        self.assertEqual((self.ck.clicks, self.sells()), (0, 0))
        self.assertIsNone(self.conn.execute("SELECT sell_pending FROM positions WHERE id=?", (pid,)).fetchone()[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
