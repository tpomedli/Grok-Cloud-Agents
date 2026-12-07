"""Stale-price ALERT tests (alert only, never a sell). COPIES of desk.db only.

  cd /workspace/fomo-desk && python3 -m unittest risk.test_risk_stale -v
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DESK = os.path.dirname(HERE)
LIVE = os.path.join(DESK, "desk.db")
TMP = tempfile.mkdtemp(prefix="risk_stale_")
import atexit as _atexit, shutil as _shutil
_atexit.register(_shutil.rmtree, TMP, ignore_errors=True)
os.environ["FOMO_DESK_DB"] = os.path.join(TMP, "never_live.db")
sys.path[:0] = [DESK, HERE]

import db  # noqa: E402
import desk_schema as S  # noqa: E402
import risk_guard as RG  # noqa: E402

MINT = "TESTmint1111111111111111111111111111111111"
T0 = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)


def pair(price):
    return {"baseToken": {"address": MINT, "symbol": "TST"}, "pairAddress": "TESTpool",
            "priceUsd": None if price is None else str(price), "liquidity": {"usd": 10000.0},
            "volume": {"m5": 1.0, "h1": 2.0}, "priceChange": {"h1": 0.0}}


class Clk:
    """Fake wall clock + fake monotonic clock that can advance separately (to model a VM freeze)."""
    def __init__(self):
        self.wall, self.m = T0, 1000.0

    def now(self):
        return self.wall

    def mono(self):
        return self.m

    def adv(self, s):
        self.wall += timedelta(seconds=s)
        self.m += s


class T(unittest.TestCase):
    def setUp(self):
        name = self.id().split(".")[-1]
        path = os.path.join(TMP, name + ".db")
        src = sqlite3.connect(f"file:{LIVE}?mode=ro", uri=True)
        out = sqlite3.connect(path)
        src.backup(out)
        src.close()
        out.close()
        self.conn = db.connect(path)
        S.ensure_schema(self.conn)
        S.ensure_paper_mode(self.conn)
        for t in ("positions", "paper_fills", "desk_flags", "click_queue", "risk_events", "activity_log", "pushes",
                  "waiting_mints"):
            self.conn.execute(f"DELETE FROM {t}")
        self.conn.execute("UPDATE paper_account SET session_start_equity=NULL")
        self.conn.execute("DROP TABLE IF EXISTS helius_prices")  # the copy may carry the live (optional) table
        self.clk = Clk()
        self.px = [pair(1.0)]
        self.fail = False
        self.ev = os.path.join(TMP, name + ".jsonl")

        def fetch(mints):
            if self.fail:
                raise RuntimeError("dexscreener down")
            return self.px
        self.g = RG.Guard(self.conn, fetch=fetch, creator_lookup=lambda m: "TESTcreator",
                          creator_balance=lambda o, m: 1000.0, warnings=lambda m: None, clock=self.clk.now,
                          events_path=self.ev, mono=self.clk.mono)
        opened = (T0 - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.pid = self.conn.execute(
            "INSERT INTO positions(mint,pool,symbol,status,entry_price,qty,opened_at,source,meta) VALUES(?,?,?,?,?,?,?,?,?)",
            (MINT, "TESTpool", "TST", "open", 1.0, 100, opened, "paper", "{}")).lastrowid

    def tearDown(self):
        self.conn.close()

    def tick(self, adv=5):
        self.clk.adv(adv)
        return self.g.tick()

    def alerts(self):
        """Stale ALERT events only (the separate 'no price' sell rule writes its own JSON line to the same file)."""
        return [r for r in self.all_events() if r.get("stage") == "alert"]

    def all_events(self):
        if not os.path.exists(self.ev):
            return []
        with open(self.ev) as f:
            return [json.loads(l) for l in f]

    def n_alert_rows(self):
        return self.conn.execute("SELECT COUNT(*) FROM risk_events WHERE reason='stale price'").fetchone()[0]

    def sells(self):
        return self.conn.execute("SELECT COUNT(*) FROM click_queue").fetchone()[0]

    def helius(self, price, ts=None, slot=1):
        self.conn.execute("CREATE TABLE IF NOT EXISTS helius_prices(mint TEXT, price_usd REAL, source TEXT, slot INTEGER, ts TEXT)")
        ts = ts or self.clk.wall.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.conn.execute("INSERT INTO helius_prices VALUES(?,?,?,?,?)", (MINT, price, "test", slot, ts))


class TestStale(T):
    def test_1_healthy_feed_never_alerts(self):
        for _ in range(20):
            self.tick()
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.n_alert_rows(), 0)

    def test_2_alert_after_30s_once_and_never_sells(self):
        self.tick()
        self.fail = True
        fired = []
        for i in range(30):  # 150s of failed fetches
            s = self.tick()
            if s["stale"]["alerts"]:
                fired.append(i)
        # last good price at tick 0 (t=5 s); first alert when age > 30s, i.e. 7th failed tick (35s) - exactly once
        self.assertEqual(fired, [6])
        ev = self.alerts()
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["reason"], ev[0]["stage"], ev[0]["bot"]), ("stale price", "alert", "risk"))
        self.assertFalse(ev[0]["sell_queued"])
        self.assertGreater(ev[0]["stale_s"], 30)
        self.assertEqual(self.n_alert_rows(), 1)
        push = self.conn.execute("SELECT kind,message,sender FROM pushes WHERE kind='risk_stale_price'").fetchall()
        self.assertEqual(len(push), 1)
        self.assertIn("STALE PRICE", push[0]["message"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM activity_log WHERE reason='stale price'").fetchone()[0], 1)
        # alert only: nothing queued by the stale rule (the 12-poll 'no price' sell is a separate rule and fires later)
        n = self.conn.execute("SELECT COUNT(*) FROM click_queue WHERE reason='stale price'").fetchone()[0]
        self.assertEqual(n, 0)

    def test_3_no_price_sell_rule_unchanged_and_not_triggered_by_stale(self):
        self.tick()
        self.fail = True
        for _ in range(7):  # stale alert has fired (35s) but only 7 failed polls (< 12)
            self.tick()
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.sells(), 0)
        for _ in range(5):  # polls 8..12 -> the existing rule fires on the 12th, reason "no price"
            self.tick()
        q = self.conn.execute("SELECT reason FROM click_queue").fetchall()
        self.assertEqual([r["reason"] for r in q], ["no price"])
        self.assertEqual(len(self.all_events()), 2)  # alert + the sell's own JSON
        self.assertEqual(len(self.alerts()), 1)      # the stale rule did not alert again
        self.assertEqual(self.n_alert_rows(), 1)

    def test_4_rearms_only_after_a_fresh_price(self):
        self.tick()
        self.fail = True
        for _ in range(10):
            self.tick()
        self.assertEqual(self.n_alert_rows(), 1)
        for _ in range(10):
            self.tick()
        self.assertEqual(self.n_alert_rows(), 1)  # still the same episode
        self.fail = False
        self.tick()  # fresh again
        self.fail = True
        for _ in range(10):
            self.tick()
        self.assertEqual(self.n_alert_rows(), 2)  # second episode alerts again (before no-price sell at 12 polls)

    def test_5_vm_freeze_does_not_raise_false_alert(self):
        """Wall clock leaps 10 min while monotonic barely moves: no alert, and the first tick after resume is not stale."""
        self.tick()
        self.clk.wall += timedelta(minutes=10)  # frozen: wall advances, monotonic does not
        self.clk.m += 0.5
        self.tick(adv=0)
        self.assertEqual(self.alerts(), [])

    def test_6_clock_jump_resets_measure_to_resume(self):
        self.tick()
        self.fail = True
        for _ in range(5):  # 25s without a price: close, but not stale
            self.tick()
        self.assertEqual(self.alerts(), [])
        self.g.reset_stale_clock()  # loop_iteration calls this when it logs CLOCK JUMP
        for _ in range(5):  # 25s since resume
            self.tick()
        self.assertEqual(self.alerts(), [])
        self.tick()
        self.tick()  # >30s since resume
        self.assertEqual(len(self.alerts()), 1)

    def test_7_loop_iteration_calls_reset_on_clock_jump(self):
        calls = []
        self.g.reset_stale_clock = lambda: calls.append(1)
        st = RG.LoopState()
        hb = os.path.join(TMP, "hb7.json")
        RG.loop_iteration(self.g, self.conn, st, hb_path=hb)
        st.last_wall -= 600  # pretend the previous tick was 10 minutes ago on the wall clock only
        RG.loop_iteration(self.g, self.conn, st, hb_path=hb)
        self.assertEqual(calls, [1])

    def test_8_fresh_helius_row_keeps_position_fresh(self):
        self.tick()
        self.fail = True  # dexscreener down the whole time
        for i in range(30):
            self.tick()
            self.helius(1.0, slot=i)  # new row each tick, < 10s old
        self.assertEqual(self.alerts(), [])

    def test_9_old_or_repeated_helius_row_does_not_count(self):
        self.tick()
        self.fail = True
        old = (self.clk.wall - timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.helius(1.0, ts=old)
        for _ in range(10):
            self.tick()
        self.assertEqual(len(self.alerts()), 1)  # the 60s-old row never counted

    def test_10_same_helius_row_is_not_new_evidence(self):
        self.tick()
        self.fail = True
        self.helius(1.0, slot=7)
        for _ in range(10):
            self.tick()  # same (ts,slot) row forever: counts once, then goes stale
        self.assertEqual(len(self.alerts()), 1)

    def test_11_missing_helius_table_is_fine(self):
        self.assertIsNone(self.conn.execute("SELECT name FROM sqlite_master WHERE name='helius_prices'").fetchone())
        for _ in range(3):
            self.tick()
        self.assertEqual(self.alerts(), [])

    def test_12_closed_position_prunes_state_and_no_alert(self):
        self.tick()
        self.conn.execute("UPDATE positions SET status='closed', qty=0 WHERE id=?", (self.pid,))
        self.fail = True
        for _ in range(10):
            self.tick()
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.g.fresh_dex, {})

    def test_13_new_guard_gets_grace_from_first_sight(self):
        """A restarted guard has no history: it must not alert before 30s of its own watching."""
        self.fail = True
        for _ in range(7):  # first sight at t+5, so 30s of watching ends at the 7th tick
            self.tick()
        self.assertEqual(self.alerts(), [])
        self.tick()
        self.assertEqual(len(self.alerts()), 1)

    def test_14_alert_survives_locked_db_and_retries(self):
        self.tick()
        self.fail = True
        orig = self.g._stale_alert.__func__
        boom = {"n": 0}

        def flaky(slf, *a):
            boom["n"] += 1
            if boom["n"] == 1:
                return False  # as if the db was busy: not marked alerted
            return orig(slf, *a)
        self.g._stale_alert = flaky.__get__(self.g)
        for _ in range(9):
            self.tick()
        self.assertEqual(boom["n"] >= 2, True)
        self.assertEqual(len(self.alerts()), 1)

    def test_15_stale_setting_can_disable(self):
        db.set_setting(self.conn, "stale_price_s", "0")
        self.tick()
        self.fail = True
        for _ in range(10):
            self.tick()
        self.assertEqual(self.alerts(), [])


if __name__ == "__main__":
    unittest.main()
