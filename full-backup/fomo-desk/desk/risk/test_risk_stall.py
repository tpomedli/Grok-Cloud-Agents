"""Stall-proofing tests for the Risk guard main loop. COPIES of desk.db only.

  cd /workspace/fomo-desk && python3 -m unittest risk.test_risk_stall -v

Real wall-clock tests: risk_poll_s is scaled to 1s so the suite stays fast; the assertions are about the loop never
waiting on a slow source (hung Rugcheck/RPC/DexScreener call, locked db), not about the absolute 5s value.
"""
import json
import logging
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
DESK = os.path.dirname(HERE)
LIVE = os.path.join(DESK, "desk.db")
TMP = tempfile.mkdtemp(prefix="risk_stall_")
import atexit as _atexit, shutil as _shutil
_atexit.register(_shutil.rmtree, TMP, ignore_errors=True)
os.environ["FOMO_DESK_DB"] = os.path.join(TMP, "never_live.db")
sys.path[:0] = [DESK, HERE]

import db  # noqa: E402
import desk_schema as S  # noqa: E402
import risk_guard as RG  # noqa: E402

MINT = "TESTmint1111111111111111111111111111111111"


def pair(price, liq=10000.0):
    return {"baseToken": {"address": MINT, "symbol": "TST"}, "pairAddress": "TESTpool", "priceUsd": str(price),
            "liquidity": {"usd": liq}, "volume": {"m5": 1.0, "h1": 2.0}, "priceChange": {"h1": 0.0}}


class Base(unittest.TestCase):
    def setUp(self):
        name = self.id().split(".")[-1]
        self.path = os.path.join(TMP, name + ".db")
        src = sqlite3.connect(f"file:{LIVE}?mode=ro", uri=True)
        out = sqlite3.connect(self.path)
        src.backup(out)
        src.close()
        for t in ("positions", "paper_fills", "desk_flags", "click_queue", "risk_events", "activity_log", "pushes",
                  "waiting_mints"):
            try:
                out.execute(f"DELETE FROM {t}")
            except sqlite3.OperationalError:
                pass
        out.commit()
        out.close()
        self.conn = db.connect(self.path)
        S.ensure_schema(self.conn)
        S.ensure_paper_mode(self.conn)
        self.conn.execute("UPDATE paper_account SET session_start_equity=NULL")
        db.set_setting(self.conn, "risk_poll_s", "1")
        db.set_setting(self.conn, "dev_check_interval_s", "1")
        db.set_setting(self.conn, "warnings_check_interval_s", "1")
        self.release = threading.Event()   # set in tearDown so hung fake calls can exit
        RG._abandoned.clear()
        self.px = [1.0]
        self.hb = os.path.join(TMP, name + ".hb.json")
        self.logs = []

    def tearDown(self):
        self.release.set()
        self.conn.close()

    def guard(self, **kw):
        kw.setdefault("fetch", lambda mints: [pair(self.px[0])])
        kw.setdefault("creator_lookup", lambda m: "TESTcreator")
        kw.setdefault("creator_balance", lambda o, m: 1000.0)
        kw.setdefault("warnings", lambda m: None)
        kw.setdefault("background", True)
        kw.setdefault("events_path", os.path.join(TMP, "ev.jsonl"))
        return RG.Guard(self.conn, **kw)

    def open_pos(self):
        opened = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return self.conn.execute(
            "INSERT INTO positions(mint,pool,symbol,status,entry_price,qty,opened_at,source,meta) VALUES(?,?,?,?,?,?,?,?,?)",
            (MINT, "TESTpool", "TST", "open", 1.0, 100, opened, "paper", "{}")).lastrowid

    def run_loop(self, g, seconds, st=None):
        """Drive RG.loop_iteration exactly like run() does; return list of (tick_start_mono, tick_seconds)."""
        st = st or RG.LoopState()
        end, out = time.monotonic() + seconds, []
        while time.monotonic() < end:
            t0 = time.monotonic()
            sleep = RG.loop_iteration(g, self.conn, st, hb_path=self.hb)
            out.append((t0, st.last_tick_s))
            time.sleep(sleep)
        return out, st


class TestHangingSources(Base):
    def test_1_hanging_rpc_and_rugcheck_never_delay_ticks(self):
        """The 60s creator-balance RPC and the Rugcheck lookup hang for 'forever'; ticks keep firing on time."""
        self.open_pos()
        calls = {"lookup": 0, "rpc": 0}

        def hung_lookup(m):
            calls["lookup"] += 1
            self.release.wait(60)

        def hung_rpc(o, m):
            calls["rpc"] += 1
            self.release.wait(60)
        g = self.guard(creator_lookup=hung_lookup, creator_balance=hung_rpc, slow_deadline_s=2.0)
        ticks, st = self.run_loop(g, 6.5)
        starts = [t for t, _ in ticks]
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        self.assertGreaterEqual(len(ticks), 5, ticks)
        self.assertLess(max(d for _, d in ticks), 0.5, f"a tick blocked: {ticks}")
        self.assertLess(max(gaps), 1.5, f"tick gap too large: {gaps}")  # poll is 1s here (5s live)
        self.assertGreaterEqual(calls["lookup"], 1)  # the hung worker really ran
        res = g.last_checks[next(iter(g.last_checks))]["dev"]
        self.assertIn("unavailable", str(res))
        self.assertIn("timed out", str(res))  # abandoned after the hard deadline, never waited on
        hb = json.load(open(self.hb))
        self.assertTrue(hb["last_poll_ok"])

    def test_2_stop_still_fires_while_dev_check_is_hung(self):
        self.open_pos()
        g = self.guard(creator_lookup=lambda m: self.release.wait(60), slow_deadline_s=30)
        st = RG.LoopState()
        RG.loop_iteration(g, self.conn, st, hb_path=self.hb)  # starts the (hanging) dev worker
        self.assertTrue(any(k[1] == "dev" for k in g.jobs))
        self.px[0] = 0.5  # rug / stop line crossed
        t0 = time.monotonic()
        s = g.tick()
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual([t["reason"] for t in s["triggers"]], ["stop"])
        q = self.conn.execute("SELECT priority,kind FROM click_queue WHERE mint=?", (MINT,)).fetchall()
        self.assertEqual(len(q), 1)

    def test_3_background_dev_dump_still_detected(self):
        self.open_pos()
        bal = [1000.0]
        g = self.guard(creator_balance=lambda o, m: bal[0])
        st = RG.LoopState()
        for _ in range(3):  # baseline recorded from the first finished worker
            RG.loop_iteration(g, self.conn, st, hb_path=self.hb)
            time.sleep(0.4)
        base = self.conn.execute("SELECT creator_balance_at_buy FROM positions WHERE mint=?", (MINT,)).fetchone()[0]
        self.assertEqual(base, 1000.0)
        bal[0] = 100.0  # creator dumps 90%
        reasons, end = [], time.monotonic() + 6
        while time.monotonic() < end and not reasons:
            RG.loop_iteration(g, self.conn, st, hb_path=self.hb)
            reasons = [r[0] for r in self.conn.execute("SELECT reason FROM click_queue WHERE mint=?", (MINT,))]
            time.sleep(0.4)
        self.assertEqual(reasons, ["dev dumping"])

    def test_4_hung_dexscreener_has_hard_total_deadline(self):
        self.open_pos()
        g = self.guard(fetch=lambda mints: self.release.wait(60), dex_deadline_s=0.8)
        t0 = time.monotonic()
        s = g.tick()
        el = time.monotonic() - t0
        self.assertLess(el, 1.6)
        self.assertTrue(s["fetch"].startswith("error"), s)
        self.assertIn("no answer within", s["fetch"])
        streak = self.conn.execute("SELECT no_price_streak FROM positions WHERE mint=?", (MINT,)).fetchone()[0]
        self.assertEqual(streak, 1)  # counts as 'no price', never an invented price
        for _ in range(RG.MAX_ABANDONED + 1):  # keep hanging: after the cap, ticks fail fast instead of piling up threads
            g.tick()
        t0 = time.monotonic()
        s = g.tick()
        self.assertLess(time.monotonic() - t0, 0.3)
        self.assertIn("still hung", s["fetch"])
        self.assertLessEqual(RG.abandoned_alive("dex"), RG.MAX_ABANDONED)


class TestDbLocks(Base):
    def test_5_locked_db_costs_one_tick_then_retries_next_tick(self):
        self.open_pos()
        self.conn.execute("PRAGMA busy_timeout=300")
        g = self.guard(background=False)
        g.tick()  # healthy tick first (also sets stop line)
        other = sqlite3.connect(self.path, isolation_level=None, timeout=0.1)
        other.execute("BEGIN IMMEDIATE")  # another writer holds the lock (scanner/brain/bridge)
        self.px[0] = 0.5  # stop line crossed while the db is locked
        t0 = time.monotonic()
        s = g.tick()  # must not raise and must not wait 30s
        self.assertLess(time.monotonic() - t0, 4.0)
        self.assertGreaterEqual(s["db_locked"], 1)
        self.assertEqual(s["triggers"], [])  # could not write the sell this tick
        other.execute("ROLLBACK")
        other.close()
        s = g.tick()  # next tick: same rule fires again from the same price
        self.assertEqual([t["reason"] for t in s["triggers"]], ["stop"])
        self.assertEqual(s["db_locked"], 0)


class TestWatchdogAndHeartbeat(Base):
    def main_loop_thread(self, block, stall_warn_s, iterations=1, st=None):
        """Run RG.loop_iteration in its own thread (own sqlite conn: connections can't cross threads), like run()."""
        box = {"ready": threading.Event()}

        def target():
            conn = db.connect(self.path)
            g = RG.Guard(conn, fetch=lambda mints: (time.sleep(1.5) if block.is_set() else None, [pair(1.0)])[1],
                         creator_lookup=lambda m: "c", creator_balance=lambda o, m: 1.0, warnings=lambda m: None,
                         dex_deadline_s=10, stall_warn_s=stall_warn_s, background=False,
                         events_path=os.path.join(TMP, "ev.jsonl"))
            box["g"], box["st"] = g, st or RG.LoopState()
            box["ready"].set()
            for _ in range(iterations):
                RG.loop_iteration(g, conn, box["st"], hb_path=self.hb)
            conn.close()
        th = threading.Thread(target=target)
        box["th"] = th
        return box

    def test_6_watchdog_warns_with_blocked_phase(self):
        self.open_pos()
        block = threading.Event()
        block.set()  # the dex fetch blocks 1.5s inside the tick
        box = self.main_loop_thread(block, stall_warn_s=0.5)
        records = []

        class H(logging.Handler):
            def emit(self, r):
                records.append(r)
        h = H()
        RG.log.addHandler(h)
        old_level = RG.log.level
        RG.log.setLevel(logging.INFO)
        try:
            box["th"].start()
            self.assertTrue(box["ready"].wait(5))
            wd = RG.start_watchdog(box["g"], period=0.1)
            box["th"].join(6)
            wd.stop_evt.set()
        finally:
            RG.log.removeHandler(h)
            RG.log.setLevel(old_level)
        msgs = [r.getMessage() for r in records if r.levelno == logging.WARNING and "STALL" in r.getMessage()]
        self.assertTrue(msgs, "watchdog logged nothing")
        self.assertIn("phase=dex_fetch", msgs[0])
        self.assertIn("(> 0.5s)", msgs[0])
        slow = [r.getMessage() for r in records if "SLOW TICK" in r.getMessage()]
        self.assertTrue(slow and "slowest phase: dex_fetch" in slow[0], slow)

    def test_7_heartbeat_comes_only_from_main_loop(self):
        """While the main loop is blocked mid-tick the heartbeat must NOT advance, even though the watchdog is alive."""
        self.open_pos()
        block = threading.Event()
        st = RG.LoopState()
        first = self.main_loop_thread(block, stall_warn_s=0.3, st=st)  # healthy iteration writes a heartbeat
        first["th"].start()
        first["th"].join(5)
        before = json.load(open(self.hb))
        block.set()
        box = self.main_loop_thread(block, stall_warn_s=0.3, st=st)
        box["th"].start()
        self.assertTrue(box["ready"].wait(5))
        wd = RG.start_watchdog(box["g"], period=0.1)
        try:
            time.sleep(1.0)  # main loop is inside the blocked fetch; the watchdog has been warning
            mid = json.load(open(self.hb))
            self.assertEqual(mid["ts"], before["ts"], "heartbeat advanced while the loop was blocked")
            self.assertEqual(mid["tick_no"], before["tick_no"])
            box["th"].join(5)
        finally:
            wd.stop_evt.set()
        after = json.load(open(self.hb))
        self.assertGreater(after["tick_s"], 1.0)  # the slow tick is visible in the heartbeat once the loop returns
        self.assertGreaterEqual(after["tick_no"], 1)

    def test_8_clock_jump_is_logged_as_box_pause_not_guard_stall(self):
        self.open_pos()
        g = self.guard(background=False)
        st = RG.LoopState()
        RG.loop_iteration(g, self.conn, st, hb_path=self.hb)
        st.last_wall -= 120.0  # wall clock moved 120s while monotonic barely moved = VM was frozen
        with self.assertLogs("risk", level="WARNING") as cm:
            RG.loop_iteration(g, self.conn, st, hb_path=self.hb)
        self.assertTrue(any("CLOCK JUMP" in m and "paused or frozen" in m for m in cm.output), cm.output)

    def test_9_per_minute_tick_stats_line(self):
        self.open_pos()
        g = self.guard(background=False)
        st = RG.LoopState()
        with self.assertLogs("risk", level="INFO") as cm:
            for _ in range(3):
                RG.loop_iteration(g, self.conn, st, hb_path=self.hb, log_every_s=0.0)
        stats = [m for m in cm.output if "tick-stats" in m]
        self.assertTrue(stats)
        self.assertIn("max_gap=", stats[-1])


if __name__ == "__main__":
    unittest.main()
