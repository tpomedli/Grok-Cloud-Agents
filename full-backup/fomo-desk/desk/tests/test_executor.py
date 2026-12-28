"""Executor tests (PAPER, temp db, no network, no browser).

Run: python3 -m unittest tests.test_executor -v
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "risk"))

import db  # noqa: E402
import bus  # noqa: E402
import brain  # noqa: E402
import executor as X  # noqa: E402

C = {"dip_wait_min": 30.0, "dip_pct": 0.15, "crash_pct": 0.35, "ratio": 1.5, "high10_min": 10.0,
     "hold_s": 120.0, "max_gap_s": 30.0, "liq_drop": 0.20, "price_run": 0.15,
     "price_down": 0.15, "liq_down_analyst": 0.10, "price_down_on_dip": 0,
     "poll_s": 5.0, "max_age_s": 90.0, "use_helius": 1, "helius_max_age_s": 10.0,
     "tp_multiple": 2.0, "trail_pct": 0.40}
NOW = datetime(2026, 11, 26, 13, 0, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(minutes=10)


class DipLogic(unittest.TestCase):
    def test_wait_when_no_dip(self):
        a, r = X.dip_decision(0.95, 1.0, 10, 10, NOW, LATER, C)
        self.assertEqual(a, "wait")

    def test_buy_on_dip_with_ok_flow(self):
        a, r = X.dip_decision(0.80, 1.0, 10, 15, NOW, LATER, C)
        self.assertEqual(a, "buy", r)

    def test_exactly_15pct_is_not_a_dip(self):
        self.assertEqual(X.dip_decision(0.85, 1.0, 10, 1, NOW, LATER, C)[0], "wait")

    def test_wait_when_sells_dominate(self):
        a, r = X.dip_decision(0.80, 1.0, 10, 16, NOW, LATER, C)
        self.assertEqual(a, "wait")
        self.assertIn("sells5m", r)

    def test_crash_skip(self):
        a, r = X.dip_decision(0.60, 1.0, 10, 1, NOW, LATER, C)
        self.assertEqual((a, r), ("skip", "crash -40%"))

    def test_35pct_exactly_is_not_crash(self):
        self.assertEqual(X.dip_decision(0.65, 1.0, 10, 1, NOW, LATER, C)[0], "buy")

    def test_timeout_no_dip(self):
        self.assertEqual(X.dip_decision(0.80, 1.0, 10, 1, LATER, LATER, C), ("skip", "no dip"))


def T(sec):
    return NOW + timedelta(seconds=sec)


def series(spec, step=5):
    """spec = [(from_s, to_s, price)] -> rows every `step` s"""
    out = []
    for a, b, p in spec:
        t = a
        while t <= b:
            out.append((T(t), p))
            t += step
    return out


class SpikeFilter(unittest.TestCase):
    def test_short_spike_ignored(self):
        rows = series([(0, 300, 1.0), (305, 330, 1.2), (335, 400, 1.0)])
        self.assertEqual(X.sustained_high(rows, 120, 30), 1.0)
        self.assertEqual(X.sustained_high(rows, 0, 30), 1.2)

    def test_sustained_high_counts(self):
        rows = series([(0, 200, 1.0), (205, 400, 1.2), (405, 420, 1.1)])
        self.assertEqual(X.sustained_high(rows, 120, 30), 1.2)

    def test_not_enough_history_is_none(self):
        self.assertIsNone(X.sustained_high(series([(0, 60, 1.0)]), 120, 30))

    def test_gap_breaks_window(self):  # box sleep: no rows for 3 min -> never assume price held
        rows = series([(0, 60, 1.5)]) + series([(240, 300, 1.0)])
        self.assertIsNone(X.sustained_high(rows, 120, 30))

    def test_spike_then_drop_is_not_a_dip(self):
        rows = series([(0, 400, 1.0), (405, 430, 1.25), (435, 440, 0.90)])
        h = X.sustained_high(rows, 120, 30)
        self.assertEqual(X.dip_decision(0.90, h, 10, 5, T(440), T(2000), C)[0], "wait")
        self.assertEqual(X.dip_decision(0.90, 1.25, 10, 5, T(440), T(2000), C)[0], "buy")  # what the raw max did

    def test_real_elonmas_and_riku(self):
        base = os.path.join(os.path.dirname(__file__), "fixtures")
        for name, raw_would_buy in (("elonmas_prices", True), ("riku_prices", True)):
            with open(os.path.join(base, name + ".json")) as fh:
                rows = [(db.iso_to_dt(t), p) for t, p in json.load(fh)]
            last = rows[-1][1]
            raw = X.sustained_high(rows, 0, 30)
            filt = X.sustained_high(rows, 120, 30)
            self.assertEqual(X.dip_decision(last, raw, 10, 5, rows[-1][0], rows[-1][0] + timedelta(hours=1), C)[0], "buy")
            self.assertEqual(X.dip_decision(last, filt, 10, 5, rows[-1][0], rows[-1][0] + timedelta(hours=1), C)[0], "wait", name)


class Recheck(unittest.TestCase):
    def base(self, **kw):
        ctx = {"size_usd": 100.0, "liq_now": 50_000, "scanner_liq": 50_000, "price_now": 1.0, "analyst_price": 1.0,
               "free_cash": 1000.0, "warnings": None, "creator_now": None, "creator_at_analyst": None, "already_open": False}
        ctx.update(kw)
        return X.recheck(ctx, C)

    def test_pass_with_unavailable_logged(self):
        skip, checks = self.base()
        self.assertIsNone(skip)
        self.assertTrue(checks["token_warnings"].startswith("unavailable"))
        self.assertTrue(checks["creator"].startswith("unavailable"))

    def test_liquidity_dropping(self):
        self.assertEqual(self.base(liq_now=39_000)[0], "liquidity dropping")
        self.assertIsNone(self.base(liq_now=40_000)[0])

    def test_ran_before_click(self):
        self.assertEqual(self.base(price_now=1.16)[0], "ran before the click")
        self.assertIsNone(self.base(price_now=1.15)[0])

    def test_price_unavailable_does_not_skip(self):
        skip, checks = self.base(analyst_price=None)
        self.assertIsNone(skip)
        self.assertTrue(checks["price_run"].startswith("unavailable"))

    def test_no_free_cash(self):
        self.assertEqual(self.base(free_cash=99.99)[0], "no free cash")
        self.assertEqual(self.base(free_cash=None)[0], "no free cash")

    def test_selling_off(self):
        self.assertEqual(self.base(warnings={"buying": True, "selling": False})[0], "FOMO: selling off")
        self.assertEqual(self.base(warnings={"buying": False, "selling": True})[0], "FOMO: selling off")

    def test_dev_sold(self):
        self.assertEqual(self.base(creator_now=90, creator_at_analyst=100)[0], "dev sold while we waited")

    def test_zero_creator_balance_is_real_not_missing(self):
        skip, checks = self.base(creator_now=0.0, creator_at_analyst=0.0, creator_at_analyst_ts="2026-11-26T14:00:00Z")
        self.assertIsNone(skip)
        self.assertTrue(checks["creator"].startswith("ok:"), checks["creator"])
        skip, checks = self.base(creator_now=0.0, creator_at_analyst=10.0, creator_at_analyst_ts="2026-11-26T14:00:00Z")
        self.assertEqual(skip, "dev sold while we waited")
        skip, checks = self.base(creator_now=None, creator_at_analyst=0.0, creator_at_analyst_ts="2026-11-26T14:00:00Z")
        self.assertIsNone(skip)
        self.assertIn("0.0", checks["creator"])
        self.assertTrue(checks["creator"].startswith("unavailable"))

    def test_warnings_null_booleans_are_unavailable_not_ok(self):
        w = {"buying": None, "selling": None, "disableSelling": None, "source": "rugcheck_risks",
             "risks": [{"name": "Rug", "level": "warn"}]}
        skip, checks = self.base(warnings=w)
        self.assertIsNone(skip)
        self.assertTrue(checks["token_warnings"].startswith("unavailable"), checks["token_warnings"])
        self.assertIn("rugcheck", checks["token_warnings"])

    def test_disable_selling_or_buying_off(self):
        self.assertEqual(self.base(warnings={"buying": True, "selling": True, "disableSelling": True, "source": "fomo_coin"})[0],
                         "FOMO: selling off")
        self.assertIsNone(self.base(warnings={"buying": True, "selling": True, "disableSelling": False, "source": "fomo_coin"})[0])

    def test_already_open(self):
        self.assertIn("2nd buy", self.base(already_open=True)[0])

    def test_fell_before_click_air_non_dip_still_skips(self):
        # Non-dip path: Air prices must still trip price_down
        skip, checks = self.base(price_now=3.968e-05, analyst_price=5.465e-05)
        self.assertEqual(skip, "fell before the click -27%")
        self.assertTrue(checks["price_down"].startswith("FAIL"), checks["price_down"])

    def test_air_like_dip_buy_skips_on_liq_not_price(self):
        # Air: price -27.4% vs Analyst, liquidity -13.5% vs Analyst.
        # Option A: dip buy must not skip on price_down, but still skips on liq vs Analyst.
        skip, checks = self.base(
            price_now=3.968e-05, analyst_price=5.465e-05,
            liq_now=13666.05, analyst_liq_usd=15790.1, scanner_liq=14268.17,
            dip_buy=True,
        )
        self.assertEqual(skip, "liquidity dropping")
        self.assertEqual(checks["price_down"], "skipped: dip buy (Trevor 11/28 4:54 AM CT option A)")
        self.assertTrue(checks["liquidity_vs_analyst"].startswith("FAIL"), checks["liquidity_vs_analyst"])
        self.assertIn("-13.5%", checks["liquidity_vs_analyst"])

    def test_dip_buy_price_down_does_not_block_when_liq_holds(self):
        skip, checks = self.base(price_now=0.80, analyst_price=1.0, dip_buy=True,
                                 liq_now=50_000, analyst_liq_usd=50_000)
        self.assertIsNone(skip)
        self.assertEqual(checks["price_down"], "skipped: dip buy (Trevor 11/28 4:54 AM CT option A)")
        self.assertTrue(checks["liquidity_vs_analyst"].startswith("ok"), checks["liquidity_vs_analyst"])

    def test_price_down_on_dip_toggle_reapplies_check(self):
        c = dict(C, price_down_on_dip=1)
        ctx = {"size_usd": 100.0, "liq_now": 50_000, "scanner_liq": 50_000, "price_now": 0.80,
               "analyst_price": 1.0, "free_cash": 1000.0, "warnings": None, "creator_now": None,
               "creator_at_analyst": None, "already_open": False, "dip_buy": True}
        skip, checks = X.recheck(ctx, c)
        self.assertEqual(skip, "fell before the click -20%")
        self.assertTrue(checks["price_down"].startswith("FAIL"), checks["price_down"])

    def test_price_down_at_threshold_skips(self):
        # non-dip: down >= 15% skips; just under does not
        self.assertEqual(self.base(price_now=0.85, analyst_price=1.0)[0], "fell before the click -15%")
        self.assertIsNone(self.base(price_now=0.851, analyst_price=1.0)[0])

    def test_price_down_unavailable_does_not_skip(self):
        skip, checks = self.base(analyst_price=None)
        self.assertIsNone(skip)
        self.assertTrue(checks["price_down"].startswith("unavailable"), checks["price_down"])
        skip, checks = self.base(price_now=None, analyst_price=1.0)
        self.assertIsNone(skip)
        self.assertTrue(checks["price_down"].startswith("unavailable"), checks["price_down"])

    def test_liq_down_vs_analyst_at_threshold_skips(self):
        # down >= 10% vs Analyst liquidity skips; just under does not
        skip, checks = self.base(liq_now=45_000, analyst_liq_usd=50_000)
        self.assertEqual(skip, "liquidity dropping")
        self.assertTrue(checks["liquidity_vs_analyst"].startswith("FAIL"), checks["liquidity_vs_analyst"])
        self.assertIn("vs Analyst", checks["liquidity_vs_analyst"])
        skip, checks = self.base(liq_now=45_001, analyst_liq_usd=50_000)
        self.assertIsNone(skip)
        self.assertTrue(checks["liquidity_vs_analyst"].startswith("ok"), checks["liquidity_vs_analyst"])

    def test_liq_down_vs_analyst_unavailable_does_not_skip(self):
        skip, checks = self.base(liq_now=40_000, analyst_liq_usd=None)
        self.assertIsNone(skip)  # 40k is exactly -20% vs Scanner 50k, which does not skip (strict <)
        self.assertTrue(checks["liquidity_vs_analyst"].startswith("unavailable"), checks["liquidity_vs_analyst"])

    def test_zero_analyst_baselines_are_unavailable_not_div0(self):
        skip, checks = self.base(price_now=1.0, analyst_price=0.0, liq_now=50_000, analyst_liq_usd=0.0)
        self.assertIsNone(skip)
        self.assertTrue(checks["price_down"].startswith("unavailable"), checks["price_down"])
        self.assertTrue(checks["liquidity_vs_analyst"].startswith("unavailable"), checks["liquidity_vs_analyst"])


class TakeProfit(unittest.TestCase):
    def test_tp_at_2x(self):
        self.assertEqual(X.tp_decision(2.0, 1.0, 1.5, False, C)[0], "tp50")
        self.assertIsNone(X.tp_decision(1.99, 1.0, 1.5, False, C)[0])

    def test_trail_only_after_tp(self):
        self.assertIsNone(X.tp_decision(0.9, 1.0, 1.6, False, C)[0])
        a, peak, _ = X.tp_decision(1.79, 1.0, 3.0, True, C)
        self.assertEqual((a, peak), ("trail100", 3.0))
        self.assertIsNone(X.tp_decision(1.81, 1.0, 3.0, True, C)[0])

    def test_peak_tracks(self):
        self.assertEqual(X.tp_decision(4.0, 1.0, 3.0, True, C)[1], 4.0)


class Integration(unittest.TestCase):
    """Temp desk.db: intake, deadline survives restart, buy once, never twice, ack after decision."""

    def setUp(self):
        os.environ.pop("FOMO_MODE", None)
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "desk.db")
        self._old = db.DB_PATH
        db.DB_PATH = self.path
        db.init_db(self.path)
        c = db.connect()
        brain.init_brain(c)
        X.init_executor(c)
        db.set_setting(c, "mode", "paper")
        db.set_setting(c, "high10_hold_s", "0")  # legacy integration tests use sparse ticks; spike filter tested separately
        self.mint = "MINTxyz"
        c.execute("INSERT INTO candidates(mint,pool,symbol,liquidity_usd,scanner_liq_usd,price_usd,status,ts) "
                  "VALUES(?,?,?,?,?,?,?,?)", (self.mint, "POOL1", "TST", 50000, 50000, 1.0, "forwarded", db.now_iso()))
        self.bid = bus.publish("bus.executor", {"mint": self.mint, "sizeUsd": 100.0, "pool": "POOL1", "symbol": "TST"},
                               "brain", conn=c)
        c.execute("INSERT INTO dip_entry_waits(mint,size_usd,reserved_at,status,pool,symbol,bus_id) VALUES(?,?,?,?,?,?,?)",
                  (self.mint, 100.0, db.now_iso(), "waiting", "POOL1", "TST", self.bid))
        c.close()

    def tearDown(self):
        db.DB_PATH = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def price(self, c, px, ts, buys=10, sells=5, liq=50000):
        c.execute("INSERT INTO prices(mint,pool,price_usd,liquidity_usd,ts,raw) VALUES(?,?,?,?,?,?)",
                  (self.mint, "POOL1", px, liq, X.iso(ts), json.dumps({"txns": {"m5": {"buys": buys, "sells": sells}}})))

    def test_wait_then_restart_keeps_deadline_then_buy_once(self):
        c = db.connect()
        t0 = datetime.now(timezone.utc)
        self.price(c, 1.0, t0 - timedelta(minutes=2))
        self.price(c, 0.98, t0)
        X.tick(c, now=t0)
        o = c.execute("SELECT * FROM executor_orders WHERE bus_id=?", (self.bid,)).fetchone()
        self.assertEqual(o["status"], "waiting")
        deadline = o["deadline"]
        self.assertEqual(bus.consume("bus.executor", "executor", conn=c)[0]["id"], self.bid)  # not acked yet
        c.close()
        # "restart": new connection, later tick, same order row & deadline
        c = db.connect()
        t1 = t0 + timedelta(minutes=3)
        self.price(c, 0.80, t1)
        X.tick(c, now=t1)
        o = c.execute("SELECT * FROM executor_orders WHERE bus_id=?", (self.bid,)).fetchone()
        self.assertEqual(o["deadline"], deadline)
        self.assertEqual(o["status"], "filled", o["output"])
        self.assertEqual(bus.consume("bus.executor", "executor", conn=c), [])  # acked
        self.assertEqual(c.execute("SELECT status FROM dip_entry_waits WHERE mint=?", (self.mint,)).fetchone()[0], "filled")
        # idempotent: replayed message + more ticks never double-fill
        c.execute("UPDATE bus SET acked_by='[]' WHERE id=?", (self.bid,))
        self.price(c, 0.70, t1 + timedelta(seconds=5))
        X.tick(c, now=t1 + timedelta(seconds=5))
        n = c.execute("SELECT COUNT(*) FROM paper_fills WHERE mint=? AND side='buy'", (self.mint,)).fetchone()[0]
        self.assertEqual(n, 1)
        c.close()

    def test_no_dip_timeout_skips_and_acks(self):
        c = db.connect()
        t0 = datetime.now(timezone.utc)
        self.price(c, 1.0, t0)
        X.tick(c, now=t0)
        t1 = t0 + timedelta(minutes=31)
        X.tick(c, now=t1)
        o = c.execute("SELECT * FROM executor_orders WHERE bus_id=?", (self.bid,)).fetchone()
        self.assertEqual((o["status"], o["reason"]), ("skipped", "no dip"))
        self.assertEqual(c.execute("SELECT status FROM dip_entry_waits WHERE mint=?", (self.mint,)).fetchone()[0], "skipped")
        self.assertEqual(bus.consume("bus.executor", "executor", conn=c), [])
        c.close()

    def test_spike_filter_end_to_end_no_buy(self):
        c = db.connect()
        db.set_setting(c, "high10_hold_s", "120")
        t0 = datetime.now(timezone.utc)
        for ts, px in [(t0 - timedelta(seconds=s), 1.0) for s in range(300, 40, -5)] + \
                      [(t0 - timedelta(seconds=s), 1.25) for s in range(40, 15, -5)] + \
                      [(t0 - timedelta(seconds=s), 0.90) for s in range(15, -1, -5)]:
            self.price(c, px, ts)
        X.tick(c, now=t0)
        o = c.execute("SELECT * FROM executor_orders WHERE bus_id=?", (self.bid,)).fetchone()
        self.assertEqual(o["status"], "waiting")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM paper_fills").fetchone()[0], 0)
        self.assertAlmostEqual(o["last_high10"], 1.0)
        c.close()

    def _lock(self, c, kind, actor, pct, qty_enq, qty_now, status="in_progress"):
        pid = c.execute("INSERT INTO positions(mint,symbol,status,entry_price,qty,opened_at,source) VALUES(?,?,?,?,?,?,?)",
                        ("LOCKMINT", "LK", "open", 1.0, qty_now, db.now_iso(), "paper")).lastrowid
        qid = c.execute("INSERT INTO click_queue(ts,priority,kind,mint,symbol,position_id,side,pct,reason,status,actor,qty_at_enqueue)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (db.now_iso(), 50, kind, "LOCKMINT", "LK", pid, "sell", pct, "x", status, actor, qty_enq)).lastrowid
        c.execute("UPDATE positions SET sell_pending=?, exit_lock_at=? WHERE id=?", (qid, db.now_iso(), pid))
        return pid, qid

    def test_recover_lock_nothing_sold(self):
        c = db.connect()
        pid, qid = self._lock(c, "executor_tp", "executor", 50, 100, 100)
        X.recover_exit_locks(c)
        p = c.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        self.assertIsNone(p["sell_pending"])
        self.assertFalse(p["tp_done"])
        self.assertEqual(c.execute("SELECT status FROM click_queue WHERE id=?", (qid,)).fetchone()[0], "failed")
        c.close()

    def test_recover_lock_tp_sold_before_crash(self):
        c = db.connect()
        pid, qid = self._lock(c, "executor_tp", "executor", 50, 100, 50)
        X.recover_exit_locks(c)
        p = c.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        self.assertIsNone(p["sell_pending"])
        self.assertEqual(p["tp_done"], 1)
        self.assertEqual(c.execute("SELECT status FROM click_queue WHERE id=?", (qid,)).fetchone()[0], "done")
        c.close()

    def test_recover_never_touches_risk_or_manual_locks(self):
        c = db.connect()
        pid, qid = self._lock(c, "risk_sell", "risk", 100, 100, 100, status="in_progress")
        X.recover_exit_locks(c)
        self.assertEqual(c.execute("SELECT sell_pending FROM positions WHERE id=?", (pid,)).fetchone()[0], qid)
        self.assertEqual(c.execute("SELECT status FROM click_queue WHERE id=?", (qid,)).fetchone()[0], "in_progress")
        c.close()

    def _analyst_block(self, **kw):
        b = {"price_usd": 1.0, "price_ts": "2026-11-26T14:00:00Z", "liquidity_usd": 50000.0,
             "scanner_liq_usd": 50000.0, "creator": "Creator111", "creator_balance": 100.0,
             "creator_balance_ts": "2026-11-26T14:00:00Z",
             "token_warnings": {"buying": None, "selling": None, "disableSelling": None,
                                "source": "rugcheck_risks", "risks": []},
             "coin_url": "https://TODO-fomo-base-url.invalid/coin/MINTxyz", "bus_id": 1}
        b.update(kw)
        return b

    def test_analyst_block_zero_balance_preserved_and_price_run_uses_block(self):
        c = db.connect()
        t0 = datetime.now(timezone.utc)
        # new order with Brain analyst block (0.0 creator balance is real; price 0.70 so a 0.84 fill is +20%)
        block = self._analyst_block(price_usd=0.70, creator_balance=0.0)
        bid = bus.publish("bus.executor", {"mint": "MINT2", "sizeUsd": 50.0, "pool": "POOL2", "symbol": "TST2",
                                           "analyst": block}, "brain", conn=c)
        c.execute("INSERT INTO dip_entry_waits(mint,size_usd,reserved_at,status,pool,symbol,bus_id) VALUES(?,?,?,?,?,?,?)",
                  ("MINT2", 50.0, db.now_iso(), "waiting", "POOL2", "TST2", bid))
        c.execute("INSERT INTO candidates(mint,pool,symbol,liquidity_usd,scanner_liq_usd,price_usd,status,ts) "
                  "VALUES(?,?,?,?,?,?,?,?)", ("MINT2", "POOL2", "TST2", 50000, 50000, 0.70, "forwarded", db.now_iso()))
        for ts, px in [(t0 - timedelta(minutes=2), 1.0), (t0, 0.84)]:
            c.execute("INSERT INTO prices(mint,pool,price_usd,liquidity_usd,ts,raw) VALUES(?,?,?,?,?,?)",
                      ("MINT2", "POOL2", px, 50000, X.iso(ts), json.dumps({"txns": {"m5": {"buys": 10, "sells": 5}}})))
        X.tick(c, now=t0)
        o = c.execute("SELECT * FROM executor_orders WHERE bus_id=?", (bid,)).fetchone()
        stored = json.loads(o["analyst"])
        self.assertEqual(stored["creator_balance"], 0.0)  # not dropped / not turned into null
        self.assertEqual(o["status"], "skipped", o["output"])
        self.assertEqual(o["reason"], "ran before the click")
        out = json.loads(o["output"])
        self.assertIn("0.7", out["checks"]["price_run"])
        self.assertTrue(out["checks"]["creator"].startswith("unavailable"))
        self.assertIn("0.0", out["checks"]["creator"])
        self.assertTrue(out["checks"]["token_warnings"].startswith("unavailable"))
        acked = json.loads(c.execute("SELECT acked_by FROM bus WHERE id=?", (bid,)).fetchone()[0])
        self.assertIn("executor", acked)
        c.close()

    def test_analyst_brain_fallback_when_no_block(self):
        """Old executor order with no analyst column: use new top-level fields on bus.brain."""
        c = db.connect()
        t0 = datetime.now(timezone.utc)
        mint = "MINT3"
        a_id = bus.publish("bus.brain", {"bot": "analyst", "mint": mint, "symbol": "TST3", "pass": True,
                                         "price_usd": 0.80, "price_ts": "2026-11-26T14:00:00Z",
                                         "scanner_liq_usd": 50000.0, "creator_balance": 0.0,
                                         "creator_balance_ts": "2026-11-26T14:00:00Z",
                                         "token_warnings": {"buying": True, "selling": False, "disableSelling": False,
                                                            "source": "fomo_coin"}},
                            "analyst", conn=c)
        bid = bus.publish("bus.executor", {"mint": mint, "sizeUsd": 50.0, "pool": "POOL3", "symbol": "TST3"},
                          "brain", conn=c)
        self.assertGreater(bid, a_id)
        c.execute("INSERT INTO dip_entry_waits(mint,size_usd,reserved_at,status,pool,symbol,bus_id) VALUES(?,?,?,?,?,?,?)",
                  (mint, 50.0, db.now_iso(), "waiting", "POOL3", "TST3", bid))
        c.execute("INSERT INTO candidates(mint,pool,symbol,liquidity_usd,scanner_liq_usd,price_usd,status,ts) "
                  "VALUES(?,?,?,?,?,?,?,?)", (mint, "POOL3", "TST3", 50000, 50000, 0.80, "forwarded", db.now_iso()))
        for ts, px in [(t0 - timedelta(minutes=2), 1.0), (t0, 0.80)]:
            c.execute("INSERT INTO prices(mint,pool,price_usd,liquidity_usd,ts,raw) VALUES(?,?,?,?,?,?)",
                      (mint, "POOL3", px, 50000, X.iso(ts), json.dumps({"txns": {"m5": {"buys": 10, "sells": 5}}})))
        X.tick(c, now=t0)
        o = c.execute("SELECT * FROM executor_orders WHERE bus_id=?", (bid,)).fetchone()
        self.assertEqual((o["status"], o["reason"]), ("skipped", "FOMO: selling off"), o["output"])
        c.close()

    def test_refuses_when_not_paper(self):
        c = db.connect()
        db.set_setting(c, "mode", "live")
        self.assertFalse(X.paper_guard(c)[0])
        with self.assertRaises(SystemExit):
            X.tick(c)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM paper_fills").fetchone()[0], 0)
        c.close()

    def test_tp_then_trail(self):
        c = db.connect()
        t0 = datetime.now(timezone.utc)
        self.price(c, 1.0, t0 - timedelta(minutes=1))
        self.price(c, 0.8, t0)
        X.tick(c, now=t0)  # buys at 0.8
        self.price(c, 1.7, t0 + timedelta(seconds=5))
        X.tick(c, now=t0 + timedelta(seconds=5))
        p = c.execute("SELECT * FROM positions WHERE mint=?", (self.mint,)).fetchone()
        self.assertEqual(p["tp_done"], 1)
        self.assertAlmostEqual(p["qty"], 62.5)
        self.price(c, 1.0, t0 + timedelta(seconds=10))  # 1.0 <= 1.7*0.6=1.02
        X.tick(c, now=t0 + timedelta(seconds=10))
        p = c.execute("SELECT * FROM positions WHERE mint=?", (self.mint,)).fetchone()
        self.assertEqual(p["status"], "closed")
        c.close()

    def test_dip_buy_with_price_down_vs_analyst_still_fills(self):
        """Dip entry at -20% vs Analyst / high10; liquidity holds. Option A: must buy."""
        c = db.connect()
        t0 = datetime.now(timezone.utc)
        block = self._analyst_block(price_usd=1.0, liquidity_usd=50000.0, scanner_liq_usd=50000.0)
        bid = bus.publish("bus.executor", {"mint": "MINTDIP", "sizeUsd": 50.0, "pool": "POOLDIP",
                                           "symbol": "DIP", "analyst": block}, "brain", conn=c)
        c.execute("INSERT INTO dip_entry_waits(mint,size_usd,reserved_at,status,pool,symbol,bus_id) VALUES(?,?,?,?,?,?,?)",
                  ("MINTDIP", 50.0, db.now_iso(), "waiting", "POOLDIP", "DIP", bid))
        c.execute("INSERT INTO candidates(mint,pool,symbol,liquidity_usd,scanner_liq_usd,price_usd,status,ts) "
                  "VALUES(?,?,?,?,?,?,?,?)", ("MINTDIP", "POOLDIP", "DIP", 50000, 50000, 1.0, "forwarded", db.now_iso()))
        for ts, px in [(t0 - timedelta(minutes=2), 1.0), (t0, 0.80)]:
            c.execute("INSERT INTO prices(mint,pool,price_usd,liquidity_usd,ts,raw) VALUES(?,?,?,?,?,?)",
                      ("MINTDIP", "POOLDIP", px, 50000, X.iso(ts),
                       json.dumps({"txns": {"m5": {"buys": 10, "sells": 5}}})))
        X.tick(c, now=t0)
        o = c.execute("SELECT * FROM executor_orders WHERE bus_id=?", (bid,)).fetchone()
        self.assertEqual(o["status"], "filled", o["output"])
        out = json.loads(o["output"])
        self.assertEqual(out["checks"]["price_down"], "skipped: dip buy (Trevor 11/28 4:54 AM CT option A)")
        self.assertTrue(out["checks"]["liquidity_vs_analyst"].startswith("ok"), out["checks"]["liquidity_vs_analyst"])
        self.assertEqual(c.execute("SELECT COUNT(*) FROM paper_fills WHERE mint=? AND side='buy'",
                                   ("MINTDIP",)).fetchone()[0], 1)
        c.close()

    def _ensure_helius(self, c):
        c.executescript(
            "CREATE TABLE IF NOT EXISTS helius_prices ("
            "mint TEXT NOT NULL, price_usd REAL NOT NULL, source TEXT, slot INTEGER, "
            "ts TEXT NOT NULL, liq_usd REAL);"
            "CREATE INDEX IF NOT EXISTS idx_helius_prices_mint_ts ON helius_prices(mint, ts);"
        )

    def test_fresh_helius_price_drives_dip_buy(self):
        """Dex last tick is 0.95 (no dip vs high10 1.0); fresh Helius is 0.80 (dip). Must buy on Helius."""
        c = db.connect()
        self._ensure_helius(c)
        t0 = datetime.now(timezone.utc)
        mint, pool, sym = "MINTHEL", "POOLHEL", "HEL"
        bid = bus.publish("bus.executor", {"mint": mint, "sizeUsd": 50.0, "pool": pool, "symbol": sym},
                          "brain", conn=c)
        c.execute("INSERT INTO dip_entry_waits(mint,size_usd,reserved_at,status,pool,symbol,bus_id) VALUES(?,?,?,?,?,?,?)",
                  (mint, 50.0, db.now_iso(), "waiting", pool, sym, bid))
        c.execute("INSERT INTO candidates(mint,pool,symbol,liquidity_usd,scanner_liq_usd,price_usd,status,ts) "
                  "VALUES(?,?,?,?,?,?,?,?)", (mint, pool, sym, 50000, 50000, 1.0, "forwarded", db.now_iso()))
        for ts, px in [(t0 - timedelta(minutes=2), 1.0), (t0, 0.95)]:
            c.execute("INSERT INTO prices(mint,pool,price_usd,liquidity_usd,ts,raw) VALUES(?,?,?,?,?,?)",
                      (mint, pool, px, 50000, X.iso(ts), json.dumps({"txns": {"m5": {"buys": 10, "sells": 5}}})))
        c.execute("INSERT INTO helius_prices(mint,price_usd,source,slot,ts,liq_usd) VALUES(?,?,?,?,?,?)",
                  (mint, 0.80, "helius:test", 1, X.iso(t0), 48000.0))
        X.tick(c, now=t0)
        o = c.execute("SELECT * FROM executor_orders WHERE bus_id=?", (bid,)).fetchone()
        self.assertEqual(o["status"], "filled", o["output"])
        out = json.loads(o["output"])
        self.assertEqual(out["checks"]["price_source"], "helius")
        self.assertLess(out["checks"]["price_age_s"], 10)
        self.assertAlmostEqual(out["checks"]["price"], 0.80)
        self.assertAlmostEqual(out["checks"]["liquidity_usd"], 50000)  # Dex liquidity, not Helius 48000
        self.assertEqual(c.execute("SELECT COUNT(*) FROM paper_fills WHERE mint=? AND side='buy'", (mint,)).fetchone()[0], 1)
        c.close()

    def test_stale_helius_falls_back_and_does_not_buy_without_dex_dip(self):
        """Helius 0.80 is 11s old; Dex 0.95 is fresh (no dip). Must wait, not buy."""
        c = db.connect()
        self._ensure_helius(c)
        t0 = datetime.now(timezone.utc)
        mint, pool, sym = "MINTSTALE", "POOLSTALE", "STL"
        bid = bus.publish("bus.executor", {"mint": mint, "sizeUsd": 50.0, "pool": pool, "symbol": sym},
                          "brain", conn=c)
        c.execute("INSERT INTO dip_entry_waits(mint,size_usd,reserved_at,status,pool,symbol,bus_id) VALUES(?,?,?,?,?,?,?)",
                  (mint, 50.0, db.now_iso(), "waiting", pool, sym, bid))
        c.execute("INSERT INTO candidates(mint,pool,symbol,liquidity_usd,scanner_liq_usd,price_usd,status,ts) "
                  "VALUES(?,?,?,?,?,?,?,?)", (mint, pool, sym, 50000, 50000, 1.0, "forwarded", db.now_iso()))
        for ts, px in [(t0 - timedelta(minutes=2), 1.0), (t0, 0.95)]:
            c.execute("INSERT INTO prices(mint,pool,price_usd,liquidity_usd,ts,raw) VALUES(?,?,?,?,?,?)",
                      (mint, pool, px, 50000, X.iso(ts), json.dumps({"txns": {"m5": {"buys": 10, "sells": 5}}})))
        c.execute("INSERT INTO helius_prices(mint,price_usd,source,slot,ts,liq_usd) VALUES(?,?,?,?,?,?)",
                  (mint, 0.80, "helius:test", 1, X.iso(t0 - timedelta(seconds=11)), None))
        X.tick(c, now=t0)
        o = c.execute("SELECT * FROM executor_orders WHERE bus_id=?", (bid,)).fetchone()
        self.assertEqual(o["status"], "waiting", o["output"] if o["output"] else o["reason"])
        self.assertEqual(c.execute("SELECT COUNT(*) FROM paper_fills WHERE mint=?", (mint,)).fetchone()[0], 0)
        c.close()



if __name__ == "__main__":
    unittest.main()


class DownsideRecheckSettings(unittest.TestCase):
    def test_init_seeds_downside_settings(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "desk.db")
        old = db.DB_PATH
        db.DB_PATH = path
        try:
            db.init_db(path)
            c = db.connect()
            X.init_executor(c)
            self.assertEqual(db.get_setting(c, "recheck_price_down_pct", float, None), 0.15)
            self.assertEqual(db.get_setting(c, "recheck_liq_down_vs_analyst_pct", float, None), 0.10)
            self.assertEqual(db.get_setting(c, "recheck_price_down_on_dip", float, None), 0.0)
            cfg = X.cfg(c)
            self.assertEqual(cfg["price_down"], 0.15)
            self.assertEqual(cfg["liq_down_analyst"], 0.10)
            self.assertEqual(cfg["price_down_on_dip"], 0.0)
            desc = c.execute("SELECT description FROM settings WHERE key='recheck_price_down_pct'").fetchone()[0]
            self.assertIn("4:18 AM CT", desc)
            self.assertIn("11/28", desc)
            desc2 = c.execute("SELECT description FROM settings WHERE key='recheck_liq_down_vs_analyst_pct'").fetchone()[0]
            self.assertIn("4:18 AM CT", desc2)
            self.assertIn("Trevor", desc2)
            desc3 = c.execute("SELECT description FROM settings WHERE key='recheck_price_down_on_dip'").fetchone()[0]
            self.assertIn("4:54 AM CT", desc3)
            self.assertIn("option A", desc3)
            self.assertEqual(db.get_setting(c, "executor_use_helius_prices", float, None), 1.0)
            self.assertEqual(db.get_setting(c, "helius_max_age_s", float, None), 10.0)
            self.assertEqual(cfg["use_helius"], 1.0)
            self.assertEqual(cfg["helius_max_age_s"], 10.0)
            desc4 = c.execute("SELECT description FROM settings WHERE key='executor_use_helius_prices'").fetchone()[0]
            self.assertIn("5:16 AM CT", desc4)
            self.assertIn("helius", desc4.lower())
            desc5 = c.execute("SELECT description FROM settings WHERE key='helius_max_age_s'").fetchone()[0]
            self.assertIn("5:16 AM CT", desc5)
            c.close()
        finally:
            db.DB_PATH = old
            shutil.rmtree(tmp, ignore_errors=True)


class HeliusPriceSource(unittest.TestCase):
    """Fresh Helius preferred, stale/missing fall back, high10 merged series. No API, no key."""

    def setUp(self):
        os.environ.pop("FOMO_MODE", None)
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "desk.db")
        self._old = db.DB_PATH
        db.DB_PATH = self.path
        db.init_db(self.path)
        self.conn = db.connect()
        X.init_executor(self.conn)
        db.set_setting(self.conn, "mode", "paper")
        self.mint = "HELIUSMINT"
        self.cfg = dict(C)

    def tearDown(self):
        self.conn.close()
        db.DB_PATH = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ensure_helius(self):
        self.conn.executescript(
            "CREATE TABLE IF NOT EXISTS helius_prices ("
            "mint TEXT NOT NULL, price_usd REAL NOT NULL, source TEXT, slot INTEGER, "
            "ts TEXT NOT NULL, liq_usd REAL);"
            "CREATE INDEX IF NOT EXISTS idx_helius_prices_mint_ts ON helius_prices(mint, ts);"
        )

    def add_dex(self, px, ts, liq=50000):
        self.conn.execute(
            "INSERT INTO prices(mint,pool,price_usd,liquidity_usd,ts,raw) VALUES(?,?,?,?,?,?)",
            (self.mint, "P", px, liq, X.iso(ts), json.dumps({"txns": {"m5": {"buys": 10, "sells": 5}}})))

    def add_hel(self, px, ts, liq=None):
        self.ensure_helius()
        self.conn.execute(
            "INSERT INTO helius_prices(mint,price_usd,source,slot,ts,liq_usd) VALUES(?,?,?,?,?,?)",
            (self.mint, px, "helius:test", 1, X.iso(ts), liq))

    def test_merge_prefers_helius_near_same_timestamp(self):
        dex = [(NOW, 2.0), (NOW + timedelta(seconds=5), 2.0)]
        hel = [(NOW + timedelta(seconds=0.5), 1.0), (NOW + timedelta(seconds=5.2), 1.1)]
        merged = X.merge_price_series(dex, hel, prefer_window_s=2.0)
        self.assertEqual([p for _, p in merged], [1.0, 1.1])

    def test_merge_keeps_dex_when_no_helius(self):
        dex = [(NOW, 1.0), (NOW + timedelta(seconds=5), 1.1)]
        self.assertEqual(X.merge_price_series(dex, []), dex)

    def test_merge_source_switch_does_not_open_a_gap(self):
        # Dex every 5s for 80s, then Helius starts 1s after the last Dex tick
        dex = [(NOW + timedelta(seconds=s), 1.0) for s in range(0, 85, 5)]
        hel = [(NOW + timedelta(seconds=s), 1.2) for s in range(81, 200, 2)]
        merged = X.merge_price_series(dex, hel, prefer_window_s=2.0)
        gaps = [(merged[i + 1][0] - merged[i][0]).total_seconds() for i in range(len(merged) - 1)]
        self.assertTrue(gaps and max(gaps) < 30.0, max(gaps) if gaps else None)  # under the 30s spike-filter gap
        raw = max(p for _, p in merged)
        self.assertEqual(X.sustained_high(merged, 120, 30), 1.2)
        self.assertEqual(raw, 1.2)

    def test_fresh_helius_preferred(self):
        t0 = NOW
        self.add_dex(1.0, t0, liq=50000)
        self.add_hel(0.80, t0 - timedelta(seconds=1), liq=40000)
        poll = X.resolve_poll_price(self.conn, self.mint, t0, self.cfg)
        self.assertEqual(poll["source"], "helius")
        self.assertAlmostEqual(poll["price"], 0.80)
        self.assertLess(poll["age_s"], 10)
        self.assertTrue(poll["fresh"])
        self.assertAlmostEqual(poll["dex_price"], 1.0)
        self.assertAlmostEqual(poll["dex_row"]["liquidity_usd"], 50000)

    def test_stale_helius_falls_back_to_dex(self):
        t0 = NOW
        self.add_dex(1.0, t0 - timedelta(seconds=3), liq=50000)
        self.add_hel(0.80, t0 - timedelta(seconds=10), liq=40000)  # age 10 == not under 10s
        poll = X.resolve_poll_price(self.conn, self.mint, t0, self.cfg)
        self.assertEqual(poll["source"], "dexscreener")
        self.assertAlmostEqual(poll["price"], 1.0)
        self.assertTrue(poll["fresh"])
        self.assertGreaterEqual(poll["helius_age_s"], 10)

    def test_missing_table_falls_back(self):
        t0 = NOW
        self.add_dex(1.0, t0 - timedelta(seconds=2))
        poll = X.resolve_poll_price(self.conn, self.mint, t0, self.cfg)
        self.assertEqual(poll["source"], "dexscreener")
        self.assertAlmostEqual(poll["price"], 1.0)
        h10, raw, n = X.high10(self.conn, self.mint, t0, 10, hold_s=0)
        self.assertAlmostEqual(h10, 1.0)
        self.assertEqual(n, 1)

    def test_missing_rows_falls_back(self):
        t0 = NOW
        self.ensure_helius()
        self.add_hel(9.0, t0, liq=1)
        self.conn.execute("UPDATE helius_prices SET mint=?", ("OTHERMINT",))
        self.add_dex(1.05, t0 - timedelta(seconds=1))
        poll = X.resolve_poll_price(self.conn, self.mint, t0, self.cfg)
        self.assertEqual(poll["source"], "dexscreener")
        self.assertAlmostEqual(poll["price"], 1.05)

    def test_toggle_off_ignores_fresh_helius(self):
        t0 = NOW
        self.add_dex(1.0, t0)
        self.add_hel(0.80, t0)
        poll = X.resolve_poll_price(self.conn, self.mint, t0, dict(self.cfg, use_helius=0))
        self.assertEqual(poll["source"], "dexscreener")
        self.assertAlmostEqual(poll["price"], 1.0)

    def test_high10_mixed_sources_prefers_helius_and_holds(self):
        t0 = NOW + timedelta(seconds=400)
        for s in range(0, 205, 5):
            self.add_dex(2.0 if s == 200 else 1.0, NOW + timedelta(seconds=s))
        for s in range(200, 400, 2):
            self.add_hel(1.0 if s < 250 else 1.2, NOW + timedelta(seconds=s))
        h10, raw, n = X.high10(self.conn, self.mint, t0, 10, hold_s=120, max_gap_s=30, use_helius=True)
        self.assertAlmostEqual(h10, 1.2)
        self.assertLess(raw, 2.0)  # Dex-only spike at t=200 was dropped in favor of Helius 1.0
        _h, raw_dex, _n = X.high10(self.conn, self.mint, t0, 10, hold_s=0, max_gap_s=30, use_helius=False)
        self.assertAlmostEqual(raw_dex, 2.0)


class CoinUrlPlaceholder(unittest.TestCase):
    def test_todo_placeholder_is_placeholder(self):
        self.assertTrue(X.coin_url_is_placeholder("https://TODO-fomo-base-url.invalid/coin/MINTxyz"))
        self.assertTrue(X.coin_url_is_placeholder(None))
        self.assertTrue(X.coin_url_is_placeholder(""))

    def test_desk_base_is_not_a_placeholder(self):
        url = "https://fomo-desk.netlify.app/coin/6B5X3keXJ4J8LLvswa2mbqMhrRDbt85Jo88sbB6apump"
        self.assertFalse(X.coin_url_is_placeholder(url))
        self.assertEqual(X.usable_coin_url(url), url)

    def test_build_output_uses_desk_coin_url_as_link(self):
        url = "https://fomo-desk.netlify.app/coin/MINTxyz"
        o = {"bus_id": 99, "mint": "MINTxyz", "symbol": "TST", "pool": "POOL", "size_usd": 50,
             "analyst": json.dumps({"coin_url": url, "price_usd": 1.0})}
        out = X.build_output(o, "buy", "skipped", "no dip", {"dip": "no dip"})
        self.assertEqual(out["link"], url)
        self.assertEqual(out["coin_url"], url)
        self.assertFalse(out["coin_url_placeholder"])

    def test_build_output_keeps_desk_home_when_placeholder(self):
        o = {"bus_id": 100, "mint": "MINTxyz", "symbol": "TST", "pool": "POOL", "size_usd": 50,
             "analyst": json.dumps({"coin_url": "https://TODO-fomo-base-url.invalid/coin/MINTxyz"})}
        out = X.build_output(o, "buy", "skipped", "no dip", {"dip": "no dip"})
        self.assertEqual(out["link"], "https://fomo-desk.netlify.app")
        self.assertTrue(out["coin_url_placeholder"])
