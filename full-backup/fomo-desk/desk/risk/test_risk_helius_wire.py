"""Helius wiring tests: source preference, fallback, age cutoff, fast stop-only loop, no double sells, clock jump.

Uses a small SCHEMA-ONLY temp db (built once from schema.sql, ~100 KB), never a copy of the live desk.db.

  cd /workspace/fomo-desk && python3 -m unittest risk.test_risk_helius_wire -v
"""
import atexit as _atexit
import json
import os
import shutil as _shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DESK = os.path.dirname(HERE)
TMP = tempfile.mkdtemp(prefix="risk_wire_")
_atexit.register(_shutil.rmtree, TMP, ignore_errors=True)
TEMPLATE = os.path.join(TMP, "template.db")
os.environ["FOMO_DESK_DB"] = TEMPLATE
sys.path[:0] = [DESK, HERE]

import db  # noqa: E402
import desk_schema as S  # noqa: E402
import risk_guard as RG  # noqa: E402

db.init_db(TEMPLATE)
_c = db.connect(TEMPLATE)
S.ensure_schema(_c)
S.ensure_paper_mode(_c)
_c.execute("CREATE TABLE helius_prices (mint TEXT NOT NULL, price_usd REAL NOT NULL, source TEXT, slot INTEGER, ts TEXT NOT NULL,"
           " liq_usd REAL)")
_c.execute("CREATE INDEX idx_hp ON helius_prices(mint, ts)")
_c.close()

MINT = "TESTmint1111111111111111111111111111111111"
T0 = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)


def pair(price, liq=10000.0):
    return {"baseToken": {"address": MINT, "symbol": "TST"}, "pairAddress": "TESTpool",
            "priceUsd": None if price is None else str(price), "liquidity": {"usd": liq},
            "volume": {"m5": 1.0, "h1": 2.0}, "priceChange": {"h1": 0.0}}


class Clk:
    def __init__(self):
        self.wall, self.m = T0, 1000.0

    def now(self):
        return self.wall

    def mono(self):
        return self.m

    def adv(self, s):
        self.wall += timedelta(seconds=s)
        self.m += s

    def time(self):  # float wall seconds for FastStop's own jump detector
        return self.wall.timestamp()


class T(unittest.TestCase):
    def setUp(self):
        name = self.id().split(".")[-1]
        self.path = os.path.join(TMP, name + ".db")
        _shutil.copy(TEMPLATE, self.path)
        self.conn = db.connect(self.path)
        self.clk = Clk()
        self.dex = [pair(1.0)]
        self.dex_fail = False
        self.ev = os.path.join(TMP, name + ".jsonl")

        def fetch(mints):
            if self.dex_fail:
                raise RuntimeError("dexscreener down")
            return self.dex
        self.g = RG.Guard(self.conn, fetch=fetch, creator_lookup=lambda m: "TESTcreator", creator_balance=lambda o, m: 1.0,
                          warnings=lambda m: None, clock=self.clk.now, events_path=self.ev, mono=self.clk.mono)
        self.fast_conn = db.connect(self.path)  # the fast loop's own connection, like the live thread
        self.fs = RG.FastStop(self.fast_conn, events_path=self.ev, clock=self.clk.now, mono=self.clk.mono, wall=self.clk.time)
        opened = (T0 - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.pid = self.conn.execute(
            "INSERT INTO positions(mint,pool,symbol,status,entry_price,qty,opened_at,source,meta) VALUES(?,?,?,?,?,?,?,?,?)",
            (MINT, "TESTpool", "TST", "open", 1.0, 100, opened, "paper", "{}")).lastrowid

    def tearDown(self):
        self.conn.close()
        self.fast_conn.close()

    def helius(self, price, liq=None, age=0.0, slot=1):
        ts = (self.clk.wall - timedelta(seconds=age)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        self.conn.execute("INSERT INTO helius_prices(mint,price_usd,source,slot,ts,liq_usd) VALUES(?,?,?,?,?,?)",
                          (MINT, price, "helius:test|sol=raydium", slot, ts, liq))

    def tick(self, adv=5):
        self.clk.adv(adv)
        return self.g.tick()

    def queue(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM click_queue ORDER BY id")]

    def events(self):
        if not os.path.exists(self.ev):
            return []
        with open(self.ev) as f:
            return [json.loads(x) for x in f]


class TestPreference(T):
    def test_1_fresh_helius_price_drives_the_stop_and_is_recorded(self):
        self.dex = [pair(1.0)]            # DexScreener still shows $1.00 (it lags)
        self.helius(0.70, liq=9000.0)     # on-chain: already -30%
        self.clk.adv(2)
        s = self.g.tick()
        self.assertEqual([t["reason"] for t in s["triggers"]], ["stop"])
        t = s["triggers"][0]
        self.assertEqual(t["prices"]["source"], "helius")
        self.assertAlmostEqual(t["prices"]["price"], 0.70)
        self.assertAlmostEqual(t["prices"]["age_s"], 2.0, places=1)
        self.assertAlmostEqual(t["prices"]["dex_price"], 1.0)
        ps = t["checks"]["price_source"]
        self.assertEqual((ps["source"], ps["helius_price"], ps["dex_price"]), ("helius", 0.70, 1.0))
        self.assertEqual(s["price_src"], {"TST": "helius"})
        ev = [e for e in self.events() if e.get("reason") == "stop"]
        self.assertEqual(ev[0]["prices"]["source"], "helius")

    def test_2_no_helius_row_falls_back_to_dexscreener(self):
        self.dex = [pair(0.70)]
        s = self.tick()
        t = s["triggers"][0]
        self.assertEqual(t["prices"]["source"], "dexscreener")
        self.assertEqual(s["price_src"], {"TST": "dexscreener"})
        self.assertIsNone(t["checks"]["price_source"]["helius_price"])

    def test_3_missing_helius_table_is_fine(self):
        self.conn.execute("DROP TABLE helius_prices")
        s = self.tick()
        self.assertEqual(s["price_src"], {"TST": "dexscreener"})
        self.assertEqual(s["triggers"], [])

    def test_4_age_cutoff_is_10s(self):
        self.helius(0.70)
        self.clk.adv(9.0)
        s = self.g.tick()  # row is 9.0s old: used -> stop on the helius price
        self.assertEqual(s["triggers"][0]["prices"]["source"], "helius")

    def test_5_row_exactly_10s_old_is_not_used(self):
        self.helius(0.70)                  # would be a stop
        self.clk.adv(10.0)
        s = self.g.tick()
        self.assertEqual(s["price_src"], {"TST": "dexscreener"})
        self.assertEqual(s["triggers"], [])  # dex says $1.00

    def test_6_old_row_at_first_sight_is_not_used(self):
        self.helius(0.70, age=30.0)
        s = self.tick(0)
        self.assertEqual(s["price_src"], {"TST": "dexscreener"})

    def test_7_helius_price_also_drives_peak_last_price_and_pnl(self):
        self.helius(1.15)
        self.tick(1)
        r = self.conn.execute("SELECT peak,last_price_usd FROM positions WHERE id=?", (self.pid,)).fetchone()
        self.assertAlmostEqual(r["peak"], 1.15)
        self.assertAlmostEqual(r["last_price_usd"], 1.15)

    def test_8_setting_can_switch_helius_off(self):
        db.set_setting(self.conn, "price_prefer_helius", "0")
        self.helius(0.70)
        s = self.tick(1)
        self.assertEqual(s["price_src"], {"TST": "dexscreener"})
        self.assertEqual(s["triggers"], [])
        self.assertEqual(self.fs.step(), [])  # fast loop off too

    def test_9_dead_money_uses_helius_price(self):
        self.conn.execute("UPDATE positions SET opened_at=? WHERE id=?",
                          ((T0 - timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ"), self.pid))
        self.dex = [pair(1.50)]            # dex says +50% (no dead money)
        self.helius(1.02)                  # chain says +2% (< +5% after 3h)
        s = self.tick(1)
        self.assertEqual([t["reason"] for t in s["triggers"]], ["dead money"])
        self.assertEqual(s["triggers"][0]["prices"]["source"], "helius")


class TestNoPriceAndLiquidity(T):
    def test_1_streak_counts_a_tick_as_priced_if_either_source_is_fresh(self):
        self.dex_fail = True
        for i in range(15):
            self.helius(1.0, slot=i)
            self.tick(1)
        n = self.conn.execute("SELECT no_price_streak FROM positions WHERE id=?", (self.pid,)).fetchone()[0]
        self.assertEqual(n, 0)
        self.assertEqual(self.queue(), [])  # no "no price" sell while helius is fresh

    def test_2_no_price_rule_unchanged_when_both_sources_are_missing(self):
        self.dex_fail = True
        for _ in range(12):
            self.tick(5)
        self.assertEqual([q["reason"] for q in self.queue()], ["no price"])

    def test_3_liquidity_compare_is_logged_but_pulled_still_uses_dexscreener(self):
        self.dex = [pair(1.0, liq=10000.0)]
        self.helius(1.0, liq=50.0)         # helius reserves say the pool is nearly empty: comparison only
        s = self.tick(1)
        self.assertEqual(s["triggers"], [])  # not acted on
        cur = self.conn.execute("SELECT last_liq_usd FROM positions WHERE id=?", (self.pid,)).fetchone()[0]
        self.assertAlmostEqual(cur, 10000.0)
        self.dex = [pair(1.0, liq=0.0)]    # DexScreener says pulled -> the pulled rule still fires on it
        s = self.tick(1)
        self.assertEqual([t["reason"] for t in s["triggers"]], ["pulled"])
        lc = s["triggers"][0]["checks"].get("liquidity_compare") or {}
        self.assertEqual(lc.get("acted_on"), "dexscreener")
        self.assertAlmostEqual(lc["helius_usd"], 50.0)


class TestFastStop(T):
    def test_1_fast_loop_fires_the_same_stop_sell(self):
        self.helius(0.70, liq=5000.0)
        out = self.fs.step()
        self.assertEqual(len(out), 1)
        q = self.queue()
        self.assertEqual(len(q), 1)
        self.assertEqual((q[0]["reason"], q[0]["side"], q[0]["pct"], q[0]["priority"]), ("stop", "sell", 100, S.PRIO_RISK_SELL))
        self.assertEqual(out[0]["prices"]["source"], "helius")
        self.assertTrue(out[0]["checks"]["fast_stop"])
        self.assertAlmostEqual(out[0]["prices"]["stop_line"], 0.78)  # entry 1.0 * (1 - 22%)
        pos = self.conn.execute("SELECT sell_pending FROM positions WHERE id=?", (self.pid,)).fetchone()
        self.assertEqual(pos["sell_pending"], q[0]["id"])
        self.assertEqual(len([e for e in self.events() if e.get("reason") == "stop"]), 1)  # same event writer
        self.assertTrue(self.conn.execute("SELECT 1 FROM pushes WHERE kind='risk_stop'").fetchone())

    def test_2_no_fire_above_the_line_or_on_stale_rows(self):
        self.helius(0.79)                  # above 0.78
        self.assertEqual(self.fs.step(), [])
        self.clk.adv(11)                   # that row is now too old; a new low one is old at first sight too
        self.helius(0.5, age=30.0, slot=2)
        self.assertEqual(self.fs.step(), [])
        self.assertEqual(self.queue(), [])

    def test_3_boundary_price_equal_to_line_fires(self):
        self.helius(0.78)
        self.assertEqual(len(self.fs.step()), 1)

    def test_4_stop_only_tightens_uses_stored_higher_line(self):
        self.conn.execute("UPDATE positions SET stop_line=? WHERE id=?", (0.95, self.pid))  # trail-style raise
        self.helius(0.94)
        self.assertEqual(len(self.fs.step()), 1)

    def test_5_no_double_sell_fast_then_main(self):
        self.helius(0.70)
        self.assertEqual(len(self.fs.step()), 1)
        s = self.tick(1)                    # main loop sees the same breach with a stale snapshot
        self.assertEqual(s["triggers"], [])
        self.assertEqual(len(self.queue()), 1)
        self.assertEqual(self.fs.step(), [])  # and the fast loop does not repeat it
        self.assertEqual(len(self.queue()), 1)

    def test_6_no_double_sell_main_then_fast(self):
        self.helius(0.70)
        s = self.tick(1)
        self.assertEqual(len(s["triggers"]), 1)
        self.assertEqual(self.fs.step(), [])
        self.assertEqual(len(self.queue()), 1)

    def test_7_stale_snapshot_after_the_fast_sell_completed_never_queues_a_second(self):
        """Main loop loaded the position (open) -> fast loop sells and the clicker finishes -> main loop reaches trigger."""
        pos = dict(self.conn.execute("SELECT * FROM positions WHERE id=?", (self.pid,)).fetchone())
        self.helius(0.70)
        self.assertEqual(len(self.fs.step()), 1)
        qid = self.queue()[0]["id"]
        self.conn.execute("UPDATE positions SET status='closed', qty=0, sell_pending=NULL, exit_lock_at=NULL WHERE id=?", (self.pid,))
        self.conn.execute("UPDATE click_queue SET status='done' WHERE id=?", (qid,))
        r = self.g.trigger(pos, "stop", 0.70, None, None, None, 0.78, 1.0, {}, None, self.clk.now())
        self.assertIsNone(r)
        self.assertEqual(len(self.queue()), 1)

    def test_8_two_threads_racing_queue_exactly_one_sell(self):
        """Each thread has its own connection + Guard, exactly like the live fast thread and the main loop."""
        self.helius(0.70)
        errs, outs = [], []
        go = threading.Barrier(2)

        def fast():
            c = db.connect(self.path)
            try:
                fs = RG.FastStop(c, events_path=self.ev, clock=self.clk.now, mono=self.clk.mono, wall=self.clk.time)
                go.wait(5)
                outs.append(len(fs.step()))
            except Exception as e:  # pragma: no cover
                errs.append(e)
            finally:
                c.close()

        def main():
            c = db.connect(self.path)
            try:
                g = RG.Guard(c, fetch=lambda m: self.dex, creator_lookup=lambda m: "x", creator_balance=lambda o, m: 1.0,
                             warnings=lambda m: None, clock=self.clk.now, events_path=self.ev, mono=self.clk.mono)
                go.wait(5)
                outs.append(len(g.tick()["triggers"]))
            except Exception as e:  # pragma: no cover
                errs.append(e)
            finally:
                c.close()
        th = [threading.Thread(target=fast), threading.Thread(target=main)]
        for x in th:
            x.start()
        for x in th:
            x.join(15)
        self.assertEqual(errs, [])
        self.assertEqual(len(self.queue()), 1)
        self.assertEqual(sum(outs), 1)

    def test_9_blocked_sells_are_skipped_quietly(self):
        self.conn.execute("UPDATE positions SET sell_blocked_until=? WHERE id=?", ("2099-01-01T00:00:00Z", self.pid))
        self.helius(0.70)
        self.assertEqual(self.fs.step(), [])

    def test_10_live_thread_fires_within_a_couple_of_seconds_and_never_touches_the_main_loop(self):
        stop = threading.Event()
        os.environ["FOMO_DESK_DB"] = self.path
        db.DB_PATH = self.path
        try:
            th = RG.start_fast_stop(stop, events_path=self.ev)
            # real wall clock here: write a genuinely fresh row
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            self.conn.execute("UPDATE positions SET opened_at=? WHERE id=?", (ts[:19] + "Z", self.pid))
            self.conn.execute("INSERT INTO helius_prices(mint,price_usd,source,slot,ts) VALUES(?,?,?,?,?)",
                              (MINT, 0.70, "helius:test", 1, ts))
            t0 = time.monotonic()
            while time.monotonic() - t0 < 4 and not self.queue():
                time.sleep(0.1)
            self.assertEqual(len(self.queue()), 1)
            self.assertLess(time.monotonic() - t0, 3.0)
            fs = th.holder["fs"]
            self.assertGreaterEqual(fs.ticks, 1)
            self.assertEqual(fs.fired, 1)
        finally:
            stop.set()
            th.join(3)
            db.DB_PATH = TEMPLATE
            os.environ["FOMO_DESK_DB"] = TEMPLATE


class TestClockJump(T):
    def test_1_frozen_vm_does_not_age_or_refresh_rows_wrongly(self):
        """Wall clock leaps 10 min while monotonic barely moves, the loop calls reset (as on CLOCK JUMP): the pre-freeze
        row is re-measured at 600s and refused; DexScreener is used until a fresh row arrives."""
        self.helius(0.70)
        s = self.g.tick()                    # fresh: stop would fire on helius, but test the freeze path with a calm price
        self.conn.execute("DELETE FROM click_queue")
        self.conn.execute("UPDATE positions SET sell_pending=NULL, exit_lock_at=NULL WHERE id=?", (self.pid,))
        self.clk.wall += timedelta(minutes=10)
        self.clk.m += 0.5
        self.g.reset_stale_clock()           # what loop_iteration does after logging CLOCK JUMP
        s = self.g.tick()
        self.assertEqual(s["price_src"], {"TST": "dexscreener"})
        self.assertEqual(s["triggers"], [])
        self.helius(1.0, slot=2)             # the feed resumed and wrote a fresh row
        s = self.tick(1)
        self.assertEqual(s["price_src"], {"TST": "helius"})

    def test_2_without_a_wall_jump_age_is_monotonic(self):
        """A wall clock that jumps BACKWARD (or any skew) cannot keep a row fresh: age grows with monotonic time."""
        self.helius(1.0)
        self.g.tick()
        self.clk.m += 11.0                   # 11 monotonic seconds pass, wall clock stuck (skew)
        s = self.g.tick()
        self.assertEqual(s["price_src"], {"TST": "dexscreener"})

    def test_3_loop_iteration_resets_helius_ages_on_clock_jump(self):
        calls = []
        orig = self.g.hreader.reset
        self.g.hreader.reset = lambda: (calls.append(1), orig())[1]
        st = RG.LoopState()
        hb = os.path.join(TMP, "hb.json")
        RG.loop_iteration(self.g, self.conn, st, hb_path=hb)
        st.last_wall -= 600
        RG.loop_iteration(self.g, self.conn, st, hb_path=hb)
        self.assertEqual(calls, [1])

    def test_4_fast_loop_detects_its_own_clock_jump(self):
        self.helius(0.70)
        self.conn.execute("UPDATE positions SET sell_blocked_until=? WHERE id=?", ("2099-01-01T00:00:00Z", self.pid))
        self.fs.step()                       # primes the reader with the fresh row
        self.clk.wall += timedelta(minutes=10)  # frozen: wall +600s, monotonic +0
        self.conn.execute("UPDATE positions SET sell_blocked_until=NULL WHERE id=?", (self.pid,))
        self.assertEqual(self.fs.step(), [])  # row re-measured at 600s old -> refused, no sell on a pre-freeze price
        self.assertEqual(self.queue(), [])


class TestStaleStillAlertOnly(T):
    def test_helius_rows_keep_it_fresh_and_alert_never_sells(self):
        self.dex_fail = True
        for i in range(8):                   # 40s with dex down and NO helius rows
            self.tick(5)
        alerts = [e for e in self.events() if e.get("stage") == "alert"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM click_queue WHERE reason='stale price'").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
