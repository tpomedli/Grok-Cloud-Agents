"""Tests for the 2026-12-22 Brain changes (temp db only, never the live desk.db).

1. sizing_stop_pct=0.65   2. max_exposure_pct=0.15
3. waiting orders from before the night reset count toward max_trades_night
4. night session rolls at the reset without waiting for a message
5. publish + lock + reservation in one transaction
6. non-numeric score is skipped and acked
"""
import os
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import bus
import db
import brain
import brain_sizer as S

LIVE_DB = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "desk.db"))


def analyst_payload(mint, score, *, shill=False, liq=60_000, passed=True, symbol="TEST"):
    return {
        "bot": "analyst", "mint": mint, "pool": "Pool-" + mint, "symbol": symbol,
        "pass": passed, "score": {"score": score, "social_pts": 0},
        "size_multiplier": 0.5 if shill else 1.0,
        "layers": [{"layer": 5, "name": "liquidity", "ok": True,
                     "data": {"liq_now": liq, "liq_at_scan": liq}}],
    }


LIVE_CFG = S.SizerConfig(max_ticket_usd=Decimal("150"), min_pool_liquidity_usd=Decimal("10000"),
                         ticket_tiers="20000:30,50000:60",
                         sizing_stop_pct=Decimal("0.65"), max_exposure_pct=Decimal("0.15"))


class SizingStopTests(unittest.TestCase):
    def size(self, **kw):
        base = dict(mint="M", score=90, free_cash_usd=726.40, liquidity_usd=60_000, cfg=LIVE_CFG)
        base.update(kw)
        return S.size_position(**base)

    def test_full_half_quarter_at_726_40(self):
        full = self.size()
        self.assertEqual(full.sizeUsd, 33.53)  # 726.40 * 0.03 / 0.65 = 33.526 -> 33.53
        self.assertEqual(full.reason, "full")
        half = self.size(score=70)
        self.assertEqual(half.sizeUsd, 16.76)
        quarter = self.size(score=70, shill_ring=True)
        self.assertEqual(quarter.sizeUsd, 8.38)

    def test_uses_stop_pct_when_larger(self):
        cfg = replace(LIVE_CFG, stop_pct=Decimal("0.80"))
        self.assertEqual(self.size(cfg=cfg).sizeUsd, 27.24)  # 726.40*0.03/0.80

    def test_zero_disables(self):
        cfg = replace(LIVE_CFG, sizing_stop_pct=Decimal("0"))
        self.assertEqual(self.size(cfg=cfg).sizeUsd, 99.05)  # old formula

    def test_tier_cap_still_applies(self):
        d = self.size(liquidity_usd=15_000)
        self.assertEqual(d.sizeUsd, 30.00)
        self.assertEqual(d.capHit, "pool_tier")

    def test_defaults(self):
        self.assertEqual(S.SizerConfig().sizing_stop_pct, Decimal("0.65"))
        self.assertEqual(S.SizerConfig().max_exposure_pct, Decimal("0.15"))


class ExposurePureTests(unittest.TestCase):
    def size(self, **kw):
        base = dict(mint="M", score=90, free_cash_usd=726.40, liquidity_usd=60_000, cfg=LIVE_CFG,
                    exposure_usd=0, equity_now=726.40)
        base.update(kw)
        return S.size_position(**base)

    def test_no_trim_when_room(self):
        d = self.size()
        self.assertEqual(d.sizeUsd, 33.53)
        self.assertIsNone(d.capHit)

    def test_trim_to_room(self):
        d = self.size(exposure_usd=90)  # room 108.96 - 90 = 18.96
        self.assertEqual(d.sizeUsd, 18.96)
        self.assertEqual(d.capHit, "exposure")
        self.assertIn("exposure cap", d.reason)
        self.assertEqual(d.card["cap"], "exposure cap")
        self.assertTrue(d.lock)

    def test_skip_when_room_under_2(self):
        d = self.size(exposure_usd=107.5)  # room 1.46
        self.assertTrue(d.skipped)
        self.assertEqual(d.sizeUsd, 0.0)
        self.assertEqual(d.capHit, "exposure")
        self.assertIn("exposure cap", d.reason)
        self.assertFalse(d.lock)

    def test_skip_when_over_cap(self):
        d = self.size(exposure_usd=150)
        self.assertTrue(d.skipped)
        self.assertIn("$0.00", d.reason)

    def test_off_when_zero(self):
        d = self.size(exposure_usd=150, cfg=replace(LIVE_CFG, max_exposure_pct=Decimal("0")))
        self.assertEqual(d.sizeUsd, 33.53)


class ScoreParsingTests(unittest.TestCase):
    def test_non_numeric_score(self):
        self.assertEqual(S.extract_score({"score": {"score": "n/a", "social_pts": 2}}), (None, 2.0))
        self.assertEqual(S.extract_score({"score": "n/a"}), (None, 0.0))
        self.assertEqual(S.extract_score({"score": {"score": 88, "social_pts": "x"}}), (88.0, 0.0))
        self.assertEqual(S.extract_score({"score": float("nan")}), (None, 0.0))
        self.assertEqual(S.extract_score({"score": {"score": 91}}), (91.0, 0.0))


class BrainDbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="brain20261222_")
        self.path = os.path.join(self.tmp, "t.db")
        self.assertNotEqual(os.path.realpath(self.path), LIVE_DB)
        self.log = os.path.join(self.tmp, "brain.log")
        os.environ["FOMO_BRAIN_LOG"] = self.log
        os.environ["FOMO_MODE"] = "PAPER"
        self._old_db = db.DB_PATH
        db.DB_PATH = self.path
        db.init_db(self.path)
        self.conn = db.connect(self.path)
        brain.init_brain(self.conn)
        brain.set_paper_cash(self.conn, 726.40, session_key=None, session_start_equity=726.40)
        for h in list(brain.log.handlers):
            brain.log.removeHandler(h)
        brain.LOG_PATH = self.log
        brain.setup_logging()
        brain.reset_source_missing_logs()

    def tearDown(self):
        for h in list(brain.log.handlers):
            h.close()
            brain.log.removeHandler(h)
        self.conn.close()
        db.DB_PATH = self._old_db
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("FOMO_BRAIN_LOG", None)
        os.environ.pop("FOMO_MODE", None)

    def publish(self, payload):
        return bus.publish("bus.brain", payload, "analyst", conn=self.conn)

    def run_brain(self, **kw):
        return brain.process_pending(self.conn, mode="PAPER", **kw)

    def executor_msgs(self):
        return self.conn.execute("SELECT * FROM bus WHERE topic='bus.executor' ORDER BY id").fetchall()

    def add_open(self, mint, cost, mark=None):
        self.conn.execute(
            "INSERT INTO positions(mint,status,entry_price,qty,opened_at,source,meta) VALUES(?,?,?,?,?,?,?)",
            (mint, "open", 1.0, cost, db.now_iso(), "executor", '{"size_usd": %s}' % cost),
        )
        if mark is not None:
            self.conn.execute("INSERT INTO prices(mint,price_usd,ts) VALUES(?,?,?)", (mint, mark, db.now_iso()))


class SettingsSeedTests(BrainDbCase):
    def test_seeded(self):
        self.assertEqual(db.get_setting(self.conn, "sizing_stop_pct", str, None), "0.65")
        self.assertEqual(db.get_setting(self.conn, "max_exposure_pct", str, None), "0.15")
        cfg = brain.load_config(self.conn)
        self.assertEqual(cfg.sizing_stop_pct, Decimal("0.65"))
        self.assertEqual(cfg.max_exposure_pct, Decimal("0.15"))

    def test_live_settings_unchanged_stops(self):
        self.assertEqual(db.get_setting(self.conn, "stop_pct", str, None), "0.22")


class SizingIntegrationTests(BrainDbCase):
    def test_full_size_at_726_40(self):
        self.publish(analyst_payload("A", 90))
        d = self.run_brain()
        self.assertEqual(d[0].sizeUsd, 33.53)

    def test_exposure_counts_waiting_and_trims(self):
        # three waiting orders of 33.53 = 100.59; room = 108.96 - 100.59 = 8.37 -> trim
        for m in ("W1", "W2", "W3"):
            self.conn.execute(
                "INSERT INTO dip_entry_waits(mint,size_usd,reserved_at,status) VALUES(?,?,?, 'waiting')",
                (m, 33.53, db.now_iso()))
        self.publish(analyst_payload("A", 90))
        d = self.run_brain()
        self.assertEqual(d[0].sizeUsd, 8.37)
        self.assertEqual(d[0].capHit, "exposure")

    def test_exposure_skip_logged(self):
        for m in ("W1", "W2", "W3"):
            self.conn.execute(
                "INSERT INTO dip_entry_waits(mint,size_usd,reserved_at,status) VALUES(?,?,?, 'waiting')",
                (m, 36.0, db.now_iso()))
        self.publish(analyst_payload("A", 90))
        d = self.run_brain()
        self.assertTrue(d[0].skipped)
        self.assertIn("exposure cap", d[0].reason)
        self.assertEqual(len(self.executor_msgs()), 0)
        with open(self.log) as fh:
            self.assertIn("exposure cap", fh.read())
        # skipped -> acked
        self.assertEqual(bus.consume("bus.brain", "brain", conn=self.conn), [])

    def test_filled_not_double_counted_and_closed_released(self):
        self.publish(analyst_payload("A", 90))
        self.run_brain()
        self.assertEqual(brain.exposure_usd(self.conn), Decimal("33.53"))
        # Executor fills A: wait -> filled, position open with the same cost
        self.conn.execute("UPDATE dip_entry_waits SET status='filled' WHERE mint='A'")
        self.add_open("A", 33.53)
        self.assertEqual(brain.exposure_usd(self.conn), Decimal("33.53"))
        # even if the wait row were left 'waiting', an open position for the mint is not double counted
        self.conn.execute("UPDATE dip_entry_waits SET status='waiting' WHERE mint='A'")
        self.assertEqual(brain.exposure_usd(self.conn), Decimal("33.53"))
        self.conn.execute("UPDATE dip_entry_waits SET status='filled' WHERE mint='A'")
        # closed position releases exposure
        self.conn.execute("UPDATE positions SET status='closed' WHERE mint='A'")
        self.assertEqual(brain.exposure_usd(self.conn), Decimal("0"))

    def test_skipped_wait_released(self):
        self.publish(analyst_payload("A", 90))
        self.run_brain()
        self.conn.execute("UPDATE dip_entry_waits SET status='skipped' WHERE mint='A'")
        self.assertEqual(brain.exposure_usd(self.conn), Decimal("0"))

    def test_equity_marks_open_positions(self):
        self.add_open("P", 100, mark=0.5)  # cost 100, worth 50
        eq = brain.current_equity(self.conn, "PAPER")
        self.assertAlmostEqual(float(eq), 776.40, places=2)


class TradesTonightTests(BrainDbCase):
    def window(self):
        _, start, end = brain.session_state(self.conn)
        return start, end

    def test_waiting_reserved_before_night_counts(self):
        start, end = self.window()
        before = (start - timedelta(hours=1)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.conn.execute(
            "INSERT INTO dip_entry_waits(mint,size_usd,reserved_at,status) VALUES(?,?,?, 'waiting')",
            ("OLD", 10, before))
        self.assertEqual(brain.trades_tonight(self.conn, start, end), 1)

    def test_waiting_not_double_counted_once_opened(self):
        start, end = self.window()
        self.conn.execute(
            "INSERT INTO dip_entry_waits(mint,size_usd,reserved_at,status) VALUES(?,?,?, 'waiting')",
            ("X", 10, db.now_iso()))
        self.add_open("X", 10)
        self.assertEqual(brain.trades_tonight(self.conn, start, end), 1)

    def test_skipped_waiting_not_counted(self):
        start, end = self.window()
        self.conn.execute(
            "INSERT INTO dip_entry_waits(mint,size_usd,reserved_at,status) VALUES(?,?,?, 'skipped')",
            ("S", 10, db.now_iso()))
        self.assertEqual(brain.trades_tonight(self.conn, start, end), 0)

    def test_cap_blocks_with_old_waits(self):
        db.set_setting(self.conn, "max_trades_night", 2)
        start, end = self.window()
        before = (start - timedelta(hours=2)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for m in ("O1", "O2"):
            self.conn.execute(
                "INSERT INTO dip_entry_waits(mint,size_usd,reserved_at,status) VALUES(?,?,?, 'waiting')",
                (m, 10, before))
        self.publish(analyst_payload("NEW", 90))
        d = self.run_brain()
        self.assertEqual(d[0].reason, "max_trades_night")


class SessionRollTests(BrainDbCase):
    def current_key(self):
        key, _, _ = brain.session_state(self.conn)
        return key

    def test_process_pending_rolls_without_messages(self):
        self.conn.execute("UPDATE paper_account SET session_key='OLD', session_start_equity=818.17")
        self.run_brain()
        row = self.conn.execute("SELECT session_key, session_start_equity FROM paper_account").fetchone()
        self.assertEqual(row["session_key"], self.current_key())
        self.assertAlmostEqual(row["session_start_equity"], 726.40, places=2)

    def test_notice_only_still_rolls(self):
        self.conn.execute("UPDATE paper_account SET session_key='OLD', session_start_equity=818.17")
        self.publish({"type": "risk_no_buys_tonight", "night_key": "x"})
        self.run_brain()
        row = self.conn.execute("SELECT session_key FROM paper_account").fetchone()
        self.assertEqual(row["session_key"], self.current_key())

    def test_run_loop_rolls(self):
        self.conn.execute("UPDATE paper_account SET session_key='OLD', session_start_equity=818.17")
        brain.run_loop(max_ticks=1, poll_s=0)
        c = db.connect(self.path)
        row = c.execute("SELECT session_key, session_start_equity FROM paper_account").fetchone()
        c.close()
        self.assertEqual(row["session_key"], self.current_key())
        self.assertAlmostEqual(row["session_start_equity"], 726.40, places=2)

    def test_same_night_keeps_baseline(self):
        self.run_brain()
        self.conn.execute("UPDATE paper_account SET session_start_equity=999")
        self.run_brain()
        row = self.conn.execute("SELECT session_start_equity FROM paper_account").fetchone()
        self.assertEqual(row["session_start_equity"], 999)


class TransactionTests(BrainDbCase):
    def test_emit_is_atomic_on_failure(self):
        self.publish(analyst_payload("A", 90))
        orig = brain.reserve_and_emit

        # Force a failure after publish by dropping waiting_mints
        self.conn.execute("DROP TABLE waiting_mints")
        with self.assertRaises(Exception):
            self.run_brain()
        self.assertEqual(len(self.executor_msgs()), 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM brain_emissions").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM dip_entry_waits").fetchone()[0], 0)
        self.assertFalse(self.conn.in_transaction)
        # message not acked -> retried later, and then published exactly once
        self.conn.execute("CREATE TABLE waiting_mints (id INTEGER PRIMARY KEY AUTOINCREMENT, mint TEXT NOT NULL, pool TEXT, added_at TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'waiting', meta TEXT, UNIQUE(mint, pool))")
        d = self.run_brain()
        self.assertEqual(len(self.executor_msgs()), 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM brain_emissions").fetchone()[0], 1)
        self.assertEqual(brain.reserve_and_emit, orig)

    def test_success_writes_all(self):
        self.publish(analyst_payload("A", 90))
        self.run_brain()
        self.assertEqual(len(self.executor_msgs()), 1)
        self.assertEqual(self.conn.execute("SELECT status FROM dip_entry_waits WHERE mint='A'").fetchone()[0], "waiting")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM brain_emissions WHERE mint='A'").fetchone()[0], 1)
        self.assertFalse(self.conn.in_transaction)

    def test_already_locked_not_published_again(self):
        self.publish(analyst_payload("A", 90))
        self.run_brain()
        d = S.size_position(mint="A", score=90, free_cash_usd=726.40, liquidity_usd=60_000, cfg=LIVE_CFG)
        self.assertTrue(d.lock)
        self.assertIsNone(brain.reserve_and_emit(self.conn, d, analyst_payload("A", 90), "PAPER"))
        self.assertEqual(len(self.executor_msgs()), 1)


class BadScoreTests(BrainDbCase):
    def test_non_numeric_score_skipped_and_acked(self):
        self.publish(analyst_payload("BAD", "n/a"))
        self.publish(analyst_payload("GOOD", 90))
        d = self.run_brain()
        self.assertEqual(d[0].reason, "no score")
        self.assertEqual(d[1].sizeUsd, 33.53)
        self.assertEqual(bus.consume("bus.brain", "brain", conn=self.conn), [])
        self.assertEqual(len(self.executor_msgs()), 1)


if __name__ == "__main__":
    unittest.main()
