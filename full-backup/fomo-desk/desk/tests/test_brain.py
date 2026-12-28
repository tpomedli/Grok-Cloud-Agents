"""PAPER-mode Brain tests (temp db, no network, no live funds).

Run:  python3 -m unittest tests.test_brain -v
  or: python3 -m unittest discover -s tests -v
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
import fields
import brain
import brain_sizer as S


def analyst_payload(mint, score, *, social_pts=0, shill=False, liq=40_000,
                    passed=True, pool="Pool1", symbol="TEST"):
    """Shape published by analyst.analyst on bus.brain."""
    return {
        "bot": "analyst",
        "mint": mint,
        "pool": pool,
        "symbol": symbol,
        "pass": passed,
        "all_green": passed,
        "score": {"score": score, "social_pts": social_pts},
        "size_multiplier": 0.5 if shill else 1.0,
        "layers": [
            {"layer": 5, "name": "liquidity", "ok": True, "detail": "100% burned",
             "data": {"liq_now": liq, "liq_at_scan": liq}},
        ],
    }


class SizerTests(unittest.TestCase):
    """Pure sizing rules — no db."""

    def _size(self, cash=500, score=72, shill=False, liq=40_000, **kw):
        # Legacy expectations use the 22% stop; the 2026-12-22 sizing_stop_pct=0.65 is tested separately.
        cfg = kw.pop("cfg", None) or S.SizerConfig()
        if cfg.sizing_stop_pct != cfg.stop_pct:
            cfg = replace(cfg, sizing_stop_pct=cfg.stop_pct)
        kw["cfg"] = cfg
        return S.size_position(
            mint=kw.pop("mint", "MINT"),
            score=score,
            social_pts=kw.pop("social_pts", 0),
            shill_ring=shill,
            free_cash_usd=cash,
            liquidity_usd=liq,
            **kw,
        )

    def _nofloor(self, **kw):
        """Cap/under-$2 cases that use thin pools must disable the $25k floor."""
        base = kw.pop("cfg", S.SizerConfig())
        cfg = replace(base, min_pool_liquidity_usd=Decimal("0"))
        return self._size(cfg=cfg, **kw)

    def test_full_vs_below_full(self):
        # $500 * 3% / 22% = $68.1818... -> $68.18
        full = self._size(score=80, shill=False)
        self.assertFalse(full.skipped)
        self.assertEqual(full.sizeUsd, 68.18)
        self.assertEqual(full.pctOfCash, 13.64)
        self.assertIsNone(full.capHit)
        self.assertEqual(full.reason, "full")
        below = self._size(score=79, shill=False)
        self.assertEqual(below.sizeUsd, 34.09)
        self.assertEqual(below.pctOfCash, 6.82)
        self.assertEqual(below.reason, "below full")
        # score 80 is the boundary for full
        self.assertEqual(self._size(score=80, shill=False).sizeUsd, 68.18)

    def test_shill_half(self):
        d = self._size(score=80, shill=True)
        self.assertEqual(d.sizeUsd, 34.09)  # 68.18 * 0.5, rounded
        self.assertIn("shill ring half", d.reason)
        d2 = self._size(score=72, shill=True)
        self.assertEqual(d2.sizeUsd, 17.05)  # 68.1818... * 0.5 * 0.5 -> 17.05

    def test_worked_example_500_score72_shill_40k_liq(self):
        """The brief's worked example."""
        d = self._size(cash=500, score=72, shill=True, liq=40_000, social_pts=4)
        self.assertEqual(d.raw_size, 68.18)
        self.assertEqual(d.after_score, 34.09)
        self.assertEqual(d.after_shill, 17.05)
        self.assertEqual(d.cap_liquidity, 800.00)  # 2% of 40k
        self.assertEqual(d.cap_ticket, 100.00)
        self.assertEqual(d.sizeUsd, 17.05)
        self.assertEqual(d.pctOfCash, 3.41)
        self.assertIsNone(d.capHit)
        self.assertEqual(d.reason, "below full; shill ring half")
        self.assertEqual(d.card["title"], "Sizing")
        self.assertEqual(d.card["line"], "$17.05 • 3.41% of cash")
        self.assertIsNone(d.card["cap"])
        self.assertTrue(d.publish)
        self.assertTrue(d.lock)

    def test_liquidity_cap(self):
        # 2% of $1,000 = $20, which is tighter than risk_size $68.18 (floor off so thin pool can be tested)
        d = self._nofloor(score=90, shill=False, liq=1_000)
        self.assertEqual(d.sizeUsd, 20.00)
        self.assertEqual(d.capHit, "liquidity")
        self.assertIn("liquidity cap", d.reason)
        self.assertEqual(d.card["cap"], "liquidity cap")

    def test_pool_tier_under_20k(self):
        # Air-like: $818.17 cash, score 89, $15.8k pool -> raw $111.57, tier cap $30
        cfg = S.SizerConfig(max_ticket_usd=Decimal("150"), min_pool_liquidity_usd=Decimal("10000"), ticket_tiers="20000:30,50000:60")
        d = self._size(cash=818.17, score=89, shill=False, liq=15_790, cfg=cfg)
        self.assertEqual(d.sizeUsd, 30.00)
        self.assertEqual(d.capHit, "pool_tier")
        self.assertIn("small-pool ticket cap", d.reason)
        self.assertEqual(d.card["cap"], "small-pool ticket cap")

    def test_pool_tier_20k_to_50k(self):
        cfg = S.SizerConfig(max_ticket_usd=Decimal("150"), min_pool_liquidity_usd=Decimal("10000"), ticket_tiers="20000:30,50000:60")
        d = self._size(cash=818.17, score=89, shill=False, liq=20_000, cfg=cfg)  # boundary: 20k is in the $60 tier
        self.assertEqual(d.sizeUsd, 60.00)
        self.assertEqual(d.capHit, "pool_tier")
        d = self._size(cash=818.17, score=89, shill=False, liq=49_999, cfg=cfg)
        self.assertEqual(d.sizeUsd, 60.00)

    def test_pool_tier_above_50k_uses_max_ticket(self):
        cfg = S.SizerConfig(max_ticket_usd=Decimal("150"), min_pool_liquidity_usd=Decimal("10000"), ticket_tiers="20000:30,50000:60")
        d = self._size(cash=818.17, score=89, shill=False, liq=50_000, cfg=cfg)
        self.assertEqual(d.sizeUsd, 111.57)
        self.assertIsNone(d.capHit)
        d = self._size(cash=2000, score=89, shill=False, liq=500_000, cfg=cfg)
        self.assertEqual(d.sizeUsd, 150.00)
        self.assertEqual(d.capHit, "max_ticket")

    def test_pool_tier_not_binding_when_smaller(self):
        # half size (score < 80) on small cash stays under the $30 tier
        cfg = S.SizerConfig(max_ticket_usd=Decimal("150"), min_pool_liquidity_usd=Decimal("10000"), ticket_tiers="20000:30,50000:60")
        d = self._size(cash=200, score=70, shill=False, liq=15_000, cfg=cfg)  # 200*.03/.22*.5 = 13.64
        self.assertEqual(d.sizeUsd, 13.64)
        self.assertIsNone(d.capHit)

    def test_pool_tier_load_config_default(self):
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT, description TEXT, updated_at TEXT)")
        import brain
        self.assertEqual(brain.load_config(conn).ticket_tiers, "20000:30,50000:60")

    def test_ticket_cap(self):
        cfg = S.SizerConfig(max_ticket_usd=Decimal("10.00"))
        d = self._size(score=90, shill=False, liq=40_000, cfg=cfg)  # 40k is above the $25k floor
        self.assertEqual(d.sizeUsd, 10.00)
        self.assertEqual(d.capHit, "max_ticket")
        self.assertIn("max ticket cap", d.reason)

    def test_ticket_cap_tighter_than_liquidity(self):
        cfg = S.SizerConfig(max_ticket_usd=Decimal("10.00"))
        d = self._nofloor(score=90, shill=False, liq=1_000, cfg=cfg)  # liq cap $20, ticket $10; floor off
        self.assertEqual(d.sizeUsd, 10.00)
        self.assertEqual(d.capHit, "max_ticket")

    def test_under_2_skip(self):
        # $10 * 3% / 22% = $1.36 < $2
        d = self._size(cash=10, score=90, shill=False, liq=40_000)
        self.assertTrue(d.skipped)
        self.assertEqual(d.sizeUsd, 0.0)
        self.assertEqual(d.reason, "under $2")
        self.assertFalse(d.lock)
        self.assertFalse(d.publish)

    def test_liquidity_cap_causes_under_2(self):
        # liq cap 2% of $50 = $1.00 -> under $2, capHit still liquidity
        d = self._nofloor(cash=500, score=90, shill=False, liq=50)
        self.assertEqual(d.reason, "under $2")
        self.assertEqual(d.capHit, "liquidity")
        self.assertEqual(d.sizeUsd, 0.0)

    def test_night_trade_limit(self):
        cfg = S.SizerConfig(max_trades_night=3)
        d = self._size(score=90, trades_tonight=3, cfg=cfg)
        self.assertEqual(d.reason, "max_trades_night")
        self.assertEqual(d.sizeUsd, 0.0)
        self.assertTrue(d.skipped)
        ok = self._size(score=90, trades_tonight=2, cfg=cfg)
        self.assertEqual(ok.sizeUsd, 68.18)

    def test_night_loss_stop(self):
        cfg = S.SizerConfig(night_loss_stop_pct=Decimal("0.10"))
        # 10% of $1,000 session equity = $100
        d = self._size(cash=500, score=90, night_loss_usd=100, session_start_equity=1000, cfg=cfg)
        self.assertEqual(d.reason, "night loss stop")
        self.assertEqual(d.sizeUsd, 0.0)
        ok = self._size(cash=500, score=90, night_loss_usd=99.99, session_start_equity=1000, cfg=cfg)
        self.assertEqual(ok.sizeUsd, 68.18)

    def test_dip_wait_money_excluded(self):
        # $500 wallet, $200 reserved for a dip-wait -> free $300; full risk_size = 300*0.03/0.22
        free = S.free_cash(500, dip_wait_usd=200, open_position_usd=100)
        self.assertEqual(free, Decimal("300"))  # positions not subtracted (wallet cash)
        d = S.size_position(mint="NEW", score=90, free_cash_usd=free, liquidity_usd=40_000,
                            cfg=replace(S.SizerConfig(), sizing_stop_pct=Decimal("0.22")))
        self.assertEqual(d.sizeUsd, 40.91)
        self.assertEqual(d.pctOfCash, 13.64)
        # If cash were equity including the $100 position, subtract it too:
        free2 = S.free_cash(500, dip_wait_usd=200, open_position_usd=100, cash_includes_positions=True)
        self.assertEqual(free2, Decimal("200"))

    def test_already_emitted_and_not_passed(self):
        a = self._size(score=90, already_emitted=True)
        self.assertEqual(a.reason, "already sized")
        self.assertFalse(a.publish)
        self.assertFalse(a.lock)
        b = self._size(score=90, passed=False)
        self.assertEqual(b.reason, "not passed")
        self.assertFalse(b.publish)
        blocked = self._size(score=90, no_buys_tonight=True)
        self.assertEqual(blocked.reason, "no buys tonight (risk guard)")
        self.assertEqual(blocked.sizeUsd, 0.0)
        self.assertFalse(blocked.publish)
        self.assertFalse(blocked.lock)

    def test_round_to_cents(self):
        # 333.33 * 0.03 / 0.22 = 45.45409... -> 45.45 after caps (no cap binds)
        d = self._size(cash=333.33, score=90, shill=False, liq=1_000_000)
        self.assertEqual(d.sizeUsd, 45.45)

    def test_extract_analyst_shape(self):
        p = analyst_payload("M", 72, social_pts=4, shill=True, liq=40_000)
        self.assertTrue(S.is_passed(p))
        self.assertTrue(S.is_shill_ring(p))
        self.assertEqual(S.extract_score(p), (72.0, 4.0))
        self.assertEqual(S.extract_liquidity_usd(p), Decimal("40000"))
        p2 = analyst_payload("M", 80, shill=False, passed=False)
        self.assertFalse(S.is_passed(p2))
        self.assertFalse(S.is_shill_ring(p2))


    def test_liquidity_below_floor_skip(self):
        cfg = S.SizerConfig(min_pool_liquidity_usd=Decimal("25000"))
        d = self._size(score=90, shill=False, liq=24_999.99, cfg=cfg)
        self.assertTrue(d.skipped)
        self.assertEqual(d.sizeUsd, 0.0)
        self.assertEqual(d.reason, "liquidity below floor")
        self.assertEqual(d.capHit, "min_pool_liquidity")
        self.assertEqual(d.card["cap"], "min pool liquidity")
        self.assertFalse(d.publish)
        self.assertFalse(d.lock)

    def test_liquidity_at_and_above_floor_passes(self):
        cfg = S.SizerConfig(min_pool_liquidity_usd=Decimal("25000"))
        at = self._size(score=90, shill=False, liq=25_000, cfg=cfg)
        self.assertFalse(at.skipped)
        self.assertEqual(at.sizeUsd, 68.18)
        self.assertIsNone(at.capHit)
        above = self._size(score=90, shill=False, liq=40_000, cfg=cfg)
        self.assertFalse(above.skipped)
        self.assertEqual(above.sizeUsd, 68.18)

    def test_liquidity_floor_zero_disabled(self):
        cfg = S.SizerConfig(min_pool_liquidity_usd=Decimal("0"))
        # $1,000 pool would fail a $25k floor, but floor 0 is disabled; 2% cap applies.
        d = self._size(score=90, shill=False, liq=1_000, cfg=cfg)
        self.assertFalse(d.skipped)
        self.assertEqual(d.sizeUsd, 20.00)
        self.assertEqual(d.capHit, "liquidity")

    def test_liquidity_unknown_with_floor(self):
        cfg = S.SizerConfig(min_pool_liquidity_usd=Decimal("25000"))
        d = self._size(score=90, shill=False, liq=None, cfg=cfg)
        self.assertTrue(d.skipped)
        self.assertEqual(d.sizeUsd, 0.0)
        self.assertEqual(d.reason, "liquidity unknown")
        self.assertIsNone(d.capHit)
        # Floor disabled: missing liquidity still fails closed, but with the old reason.
        d0 = self._size(score=90, shill=False, liq=None, cfg=S.SizerConfig(min_pool_liquidity_usd=Decimal("0")))
        self.assertEqual(d0.reason, "no liquidity")



    def test_red_mode_halves_size(self):
        d = self._size(score=80, shill=False, market_mode="RED", open_or_waiting=0)
        self.assertFalse(d.skipped)
        self.assertEqual(d.sizeUsd, 34.09)  # 68.18 * 0.5
        self.assertEqual(d.pctOfCash, 6.82)
        self.assertIn("red mode half", d.reason)
        self.assertIn("red mode half", d.card["line"])
        self.assertEqual(d.card["line"], "$34.09 • 6.82% of cash • red mode half")
        self.assertTrue(d.publish)
        self.assertTrue(d.lock)
        # shill + red: both halves apply (68.18 * 0.5 * 0.5)
        both = self._size(score=80, shill=True, market_mode="RED", open_or_waiting=0)
        self.assertEqual(both.sizeUsd, 17.05)
        self.assertIn("shill ring half", both.reason)
        self.assertIn("red mode half", both.reason)

    def test_red_mode_max_positions_skip(self):
        d = self._size(score=80, market_mode="RED", open_or_waiting=1)
        self.assertTrue(d.skipped)
        self.assertEqual(d.sizeUsd, 0.0)
        self.assertEqual(d.reason, "red mode")
        self.assertFalse(d.publish)
        self.assertFalse(d.lock)
        # still room when under the cap
        ok = self._size(score=80, market_mode="RED", open_or_waiting=0)
        self.assertEqual(ok.sizeUsd, 34.09)
        self.assertIn("red mode half", ok.reason)

    def test_quiet_market_skip(self):
        d = self._size(score=80, market_mode="QUIET", open_or_waiting=1)
        self.assertTrue(d.skipped)
        self.assertEqual(d.sizeUsd, 0.0)
        self.assertEqual(d.reason, "quiet market")
        self.assertFalse(d.publish)
        # no open-or-waiting: quiet allows the ticket at full size
        ok = self._size(score=80, market_mode="QUIET", open_or_waiting=0)
        self.assertFalse(ok.skipped)
        self.assertEqual(ok.sizeUsd, 68.18)
        self.assertEqual(ok.reason, "full")
        self.assertNotIn("red mode", ok.reason)

    def test_lesson_hit_skip(self):
        d = self._size(score=80, lesson_tag="dev-dumped")
        self.assertTrue(d.skipped)
        self.assertEqual(d.sizeUsd, 0.0)
        self.assertEqual(d.reason, "lesson: dev-dumped")
        self.assertFalse(d.publish)
        self.assertFalse(d.lock)

    def test_unknown_market_mode_is_green(self):
        # Never guess RED/QUIET from an unrecognised label.
        d = self._size(score=80, market_mode="BANANA", open_or_waiting=5)
        self.assertFalse(d.skipped)
        self.assertEqual(d.sizeUsd, 68.18)
        self.assertEqual(d.reason, "full")

    def test_lesson_match_helpers(self):
        payload = analyst_payload("M", 90, symbol="DOGE")
        self.assertTrue(S.lesson_matches(payload, "symbol", "eq", "doge"))
        self.assertFalse(S.lesson_matches(payload, "symbol", "eq", "PEPE"))
        self.assertTrue(S.lesson_matches(payload, "score", ">=", 80))
        self.assertFalse(S.lesson_matches(payload, "score", "<", 80))
        # loosening operators never skip
        self.assertFalse(S.lesson_matches(payload, "symbol", "allow", "DOGE"))
        self.assertFalse(S.lesson_matches(payload, "symbol", "force", "DOGE"))
        self.assertEqual(
            S.first_lesson_hit(payload, [
                {"tag": "skip-doge", "field": "symbol", "operator": "eq", "value": "DOGE"},
            ]),
            "skip-doge",
        )
        self.assertIsNone(S.first_lesson_hit(payload, [
            {"tag": "loosen", "field": "symbol", "operator": "allow", "value": "DOGE"},
        ]))


class FieldsCashTests(unittest.TestCase):
    def test_cash_key(self):
        self.assertEqual(fields.cash({"cash": 500.5, "tokens": []}), 500.5)
        self.assertEqual(fields.cash({"account": {"cash": "12.00"}}), 12.0)
        with self.assertRaises(fields.FieldsError):
            fields.cash({"balances": [{"mint": "x", "qty": 1}]})
        with self.assertRaises(fields.FieldsError):
            fields.cash([{"mint": "x"}])


class BrainPaperIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "t.db")
        self.log = os.path.join(self.tmp, "brain.log")
        os.environ["FOMO_BRAIN_LOG"] = self.log
        os.environ["FOMO_MODE"] = "PAPER"
        db.DB_PATH = self.path
        db.init_db(self.path)
        self.conn = db.connect(self.path)
        brain.init_brain(self.conn)
        self.assertEqual(db.get_setting(self.conn, "ticket_tiers", str, None), "20000:30,50000:60")
        # Legacy integration tests check other rules at pre-tier sizes; tier tests are in SizerTests.
        db.set_setting(self.conn, "ticket_tiers", "")
        # Legacy integration tests check other rules at pre-2026-12-22 sizes; new sizing tests are separate.
        db.set_setting(self.conn, "sizing_stop_pct", "0.22")
        db.set_setting(self.conn, "max_exposure_pct", "0")
        brain.set_paper_cash(self.conn, 500, session_key=None, session_start_equity=500)
        # Reset handlers so logging uses the temp file.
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
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("FOMO_BRAIN_LOG", None)
        os.environ.pop("FOMO_MODE", None)

    def _publish(self, payload, sender="analyst"):
        return bus.publish("bus.brain", payload, sender, conn=self.conn)

    def _run(self, **kw):
        return brain.process_pending(self.conn, mode="PAPER", **kw)

    def _executor_payloads(self):
        msgs = bus.consume("bus.executor", "executor", conn=self.conn)
        for m in msgs:
            bus.ack(m["id"], "executor", conn=self.conn)
        return [m["payload"] for m in msgs]

    def test_live_balances_never_called_in_paper(self):
        class Boom:
            def balances(self):
                raise AssertionError("LIVE /balances must not be called in PAPER")

        self._publish(analyst_payload("M1", 90, shill=False, liq=40_000))
        decisions = self._run(client=Boom())
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].sizeUsd, 68.18)

    def test_integration_worked_example_and_card(self):
        self._publish(analyst_payload("ExMint", 72, social_pts=4, shill=True, liq=40_000))
        decisions = self._run()
        self.assertEqual(len(decisions), 1)
        d = decisions[0]
        self.assertEqual(d.sizeUsd, 17.05)
        self.assertEqual(d.pctOfCash, 3.41)
        self.assertEqual(d.reason, "below full; shill ring half")
        out = self._executor_payloads()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["bot"], "brain")
        self.assertEqual(out[0]["mint"], "ExMint")
        self.assertEqual(out[0]["sizeUsd"], 17.05)
        self.assertEqual(out[0]["score"], 72.0)
        self.assertEqual(out[0]["pctOfCash"], 3.41)
        self.assertIsNone(out[0]["capHit"])
        self.assertEqual(out[0]["card"]["title"], "Sizing")
        self.assertEqual(out[0]["card"]["line"], "$17.05 • 3.41% of cash")
        # dip-wait reserved
        r = self.conn.execute("SELECT size_usd,status FROM dip_entry_waits WHERE mint='ExMint'").fetchone()
        self.assertEqual((r["size_usd"], r["status"]), (17.05, "waiting"))
        # log line has the required fields
        with open(self.log) as fh:
            text = fh.read()
        self.assertIn("mint=ExMint", text)
        self.assertIn("score=72", text)
        self.assertIn("social_pts=4", text)
        self.assertIn("cash=500.00", text)
        self.assertIn("raw_size=68.18", text)
        self.assertIn("final_size=17.05", text)

    def test_dip_wait_reduces_next_size(self):
        self._publish(analyst_payload("A", 90, shill=False, liq=40_000))
        self._run()
        # $68.18 reserved; free cash now $431.82; next full size = 431.82 * 0.03 / 0.22 = 58.88
        self._publish(analyst_payload("B", 90, shill=False, liq=40_000))
        d2 = self._run()
        self.assertEqual(d2[0].sizeUsd, 58.88)
        self.assertEqual(d2[0].cash, 431.82)

    def test_already_sized_not_reemitted(self):
        self._publish(analyst_payload("A", 90, shill=False, liq=40_000))
        self._run()
        first = self._executor_payloads()
        self.assertEqual(first[0]["sizeUsd"], 68.18)
        # Second Analyst pass with a different score must not alter the size.
        self._publish(analyst_payload("A", 99, shill=True, liq=1_000))
        d = self._run()
        self.assertEqual(d[0].reason, "already sized")
        self.assertEqual(len(self._executor_payloads()), 0)  # first message already consumed; none new

    def test_rejects_not_sized(self):
        self._publish(analyst_payload("Z", 90, passed=False, liq=40_000))
        d = self._run()
        self.assertEqual(d[0].reason, "not passed")
        self.assertEqual(self._executor_payloads(), [])

    def test_night_trade_limit_integration(self):
        db.set_setting(self.conn, "max_trades_night", 2)
        now = datetime.now(timezone.utc)
        # Two positions opened in the current night window
        for i, mint in enumerate(("P1", "P2")):
            self.conn.execute(
                "INSERT INTO positions(mint,status,entry_price,qty,opened_at,source) VALUES(?,?,?,?,?,?)",
                (mint, "open", 1.0, 10, db.now_iso(), "executor"),
            )
        self._publish(analyst_payload("P3", 90, liq=40_000))
        d = self._run(now=now)
        self.assertEqual(d[0].reason, "max_trades_night")
        self.assertEqual(d[0].sizeUsd, 0.0)

    def test_night_loss_stop_integration(self):
        db.set_setting(self.conn, "night_loss_stop_pct", "0.10")
        # Session equity 500; 10% = $50. A closed paper fill of 100 @ 0.40 vs entry 1.00 = -$60.
        # paper_fill zeroes positions.qty on close — P&L must come from paper_fills, not qty.
        key, start, end = brain.session_state(self.conn)
        brain.set_paper_cash(self.conn, 500, session_key=key, session_start_equity=500)
        buy = db.paper_fill("LOSER", "buy", 100, price=1.0, sender="test", conn=self.conn)
        sell = db.paper_fill("LOSER", "sell", 100, price=0.40, sender="test", conn=self.conn)
        closed = self.conn.execute("SELECT qty,status FROM positions WHERE id=?", (buy["position_id"],)).fetchone()
        self.assertEqual((closed["status"], closed["qty"]), ("closed", 0))
        self.assertEqual(sell["status"], "closed")
        _, _, loss = brain.night_pnl(self.conn, start, end)
        self.assertEqual(float(loss), 60.0)
        self._publish(analyst_payload("NEXT", 90, liq=40_000))
        d = self._run()
        self.assertEqual(d[0].reason, "night loss stop")

    def test_open_position_not_added_to_wallet_cash(self):
        # Wallet is $500; an open $100 position must not be treated as extra free cash.
        self.conn.execute(
            "INSERT INTO positions(mint,status,entry_price,qty,opened_at,source) VALUES(?,?,?,?,?,?)",
            ("HELD", "open", 1.0, 100, db.now_iso(), "executor"),
        )
        self._publish(analyst_payload("NEW", 90, liq=40_000))
        d = self._run()
        self.assertEqual(d[0].cash, 500.00)
        self.assertEqual(d[0].sizeUsd, 68.18)


    def test_floor_below_logged(self):
        # init_brain seeds min_pool_liquidity_usd=25000
        self.assertEqual(db.get_setting(self.conn, "min_pool_liquidity_usd", str), "25000")
        self._publish(analyst_payload("THIN", 90, shill=False, liq=10_000))
        d = self._run()
        self.assertEqual(d[0].reason, "liquidity below floor")
        self.assertEqual(d[0].capHit, "min_pool_liquidity")
        self.assertEqual(d[0].sizeUsd, 0.0)
        with open(self.log) as fh:
            text = fh.read()
        self.assertIn("reason='liquidity below floor'", text)
        self.assertIn("capHit=min_pool_liquidity", text)
        self.assertIn("final_size=0.00", text)

    def test_floor_unknown_liquidity_logged(self):
        payload = analyst_payload("UNK", 90, shill=False, liq=40_000)
        payload["layers"] = []  # no liq_now; db has no prices either
        self._publish(payload)
        d = self._run()
        self.assertEqual(d[0].reason, "liquidity unknown")
        self.assertEqual(d[0].sizeUsd, 0.0)
        with open(self.log) as fh:
            text = fh.read()
        self.assertIn("reason='liquidity unknown'", text)

    def test_floor_zero_setting_disabled(self):
        db.set_setting(self.conn, "min_pool_liquidity_usd", "0")
        self._publish(analyst_payload("THIN", 90, shill=False, liq=1_000))
        d = self._run()
        self.assertEqual(d[0].sizeUsd, 20.00)
        self.assertEqual(d[0].capHit, "liquidity")


    def _set_flag(self, night_key, value="1"):
        self.conn.execute(
            "INSERT INTO desk_flags(key,value,night_key,reason,set_by,set_at,payload) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, night_key=excluded.night_key, "
            "reason=excluded.reason, set_by=excluded.set_by, set_at=excluded.set_at, payload=excluded.payload",
            ("no_buys_tonight", value, night_key, "night loss", "risk", db.now_iso(), "{}"),
        )

    def test_risk_flag_blocks_then_clears(self):
        key, start, end = brain.session_state(self.conn)
        self._set_flag(key, "1")
        self._publish(analyst_payload("BLK", 90, liq=40_000))
        d = self._run()
        self.assertEqual(d[0].reason, "no buys tonight (risk guard)")
        self.assertEqual(d[0].sizeUsd, 0.0)
        with open(self.log) as fh:
            text = fh.read()
        self.assertIn("reason='no buys tonight (risk guard)'", text)
        self.assertIn("final_size=0.00", text)

        # Cleared (value=0): Brain resumes.
        self._set_flag(key, "0")
        self._publish(analyst_payload("OK1", 90, liq=40_000))
        d2 = self._run()
        self.assertEqual(d2[0].sizeUsd, 68.18)
        self.assertNotEqual(d2[0].reason, "no buys tonight (risk guard)")

    def test_risk_flag_stale_night_key_resets(self):
        # Risk does not delete the row; a new night has a new night_key, so Brain resumes.
        self._set_flag("1999-01-01T12:00:00Z", "1")
        self._publish(analyst_payload("OK2", 90, liq=40_000))
        d = self._run()
        self.assertEqual(d[0].sizeUsd, 68.18)
        self.assertFalse(brain.no_buys_tonight_active(self.conn, brain.session_state(self.conn)[0]))

    def test_closed_paper_loss_counts_via_fills(self):
        key, start, end = brain.session_state(self.conn)
        brain.set_paper_cash(self.conn, 1000, session_key=key, session_start_equity=1000)
        buy = db.paper_fill("LOSSY", "buy", 100, price=1.0, sender="test", conn=self.conn)
        db.paper_fill("LOSSY", "sell", 100, price=0.40, sender="test", conn=self.conn)
        pos = self.conn.execute("SELECT qty,status,exit_price FROM positions WHERE id=?",
                                (buy["position_id"],)).fetchone()
        self.assertEqual(pos["status"], "closed")
        self.assertEqual(pos["qty"], 0)  # the bug: qty-based P&L would be $0
        realized, unrealized, loss = brain.night_pnl(self.conn, start, end)
        self.assertEqual(float(realized), -60.0)
        self.assertEqual(float(unrealized), 0.0)
        self.assertEqual(float(loss), 60.0)
        # A qty-on-the-row calculation must not be used:
        self.assertEqual((pos["exit_price"] - 1.0) * pos["qty"], 0)

    def test_night_pnl_parity_with_risk_guard(self):
        """Same fixture: one closed losing fill + one open marked-down position."""
        key, start, end = brain.session_state(self.conn)
        brain.set_paper_cash(self.conn, 2000, session_key=key, session_start_equity=10_000)
        # Closed: buy 100 @ 1, sell 100 @ 0.40 -> realized -60. qty ends at 0.
        db.paper_fill("CLOSED", "buy", 100, price=1.0, sender="test", conn=self.conn)
        db.paper_fill("CLOSED", "sell", 100, price=0.40, sender="test", conn=self.conn)
        # Open: buy 50 @ 2.00, marked at 1.50 -> unrealized -25.
        db.paper_fill("OPENED", "buy", 50, price=2.0, pool="Popen", sender="test", conn=self.conn)
        now = db.now_iso()
        self.conn.execute(
            "INSERT INTO prices(mint,pool,price_usd,ts) VALUES(?,?,?,?)",
            ("OPENED", "Popen", 1.50, now),
        )

        realized, unrealized, loss = brain.night_pnl(self.conn, start, end)
        self.assertEqual(float(realized), -60.0)
        self.assertEqual(float(unrealized), -25.0)
        self.assertEqual(float(loss), 85.0)

        # Import Risk's Guard and ask it for the same number (no edits to Risk).
        import risk.risk_guard as RG
        g = RG.Guard(self.conn, fetch=lambda mints: [], creator_lookup=lambda m: None,
                     creator_balance=lambda o, m: None, warnings=lambda m: None,
                     clock=lambda: datetime.now(timezone.utc),
                     events_path=os.path.join(self.tmp, "risk_events.jsonl"))
        got = g.check_night_loss(datetime.now(timezone.utc))
        # Equity is 10000, 10% limit=1000, loss 85 -> not flagged; 'loss' is the raw number.
        self.assertFalse(got["hit"])
        self.assertAlmostEqual(got["loss"], float(loss), places=6)
        self.assertAlmostEqual(got["loss"], 85.0, places=6)

        # Average-up must not rewrite already-realized P&L. Buy 200 @ $1, sell 100 @ $0.80
        # (realized -$20 frozen at fill time), then buy 200 @ $3 (entry avg becomes 7/3).
        # Joining current positions.entry_price would restate the sell as (0.80-7/3)*100.
        db.paper_fill("AVGUP", "buy", 200, price=1.0, sender="test", conn=self.conn)
        sell_avg = db.paper_fill("AVGUP", "sell", 100, price=0.80, sender="test", conn=self.conn)
        db.paper_fill("AVGUP", "buy", 200, price=3.0, sender="test", conn=self.conn)
        self.assertAlmostEqual(sell_avg["realized_pnl_usd"], -20.0)
        pos = self.conn.execute(
            "SELECT qty, entry_price FROM positions WHERE mint='AVGUP'"
        ).fetchone()
        self.assertAlmostEqual(float(pos["qty"]), 300.0)
        self.assertAlmostEqual(float(pos["entry_price"]), 700.0 / 300.0, places=6)

        realized2, unrealized2, loss2 = brain.night_pnl(self.conn, start, end)
        self.assertEqual(float(realized2), -80.0)  # -60 + -20, not restated off the new avg
        self.assertEqual(float(unrealized2), -25.0)  # AVGUP has no mark -> skipped
        self.assertEqual(float(loss2), 105.0)

        got2 = g.check_night_loss(datetime.now(timezone.utc))
        self.assertFalse(got2["hit"])
        self.assertAlmostEqual(got2["realized"], -80.0, places=6)
        self.assertAlmostEqual(got2["loss"], float(loss2), places=6)

    def test_executor_order_includes_copied_analyst_block(self):
        payload = analyst_payload("COPY", 90, shill=False, liq=40_000)
        payload.update({
            "coin_url": "https://example.test/coin/COPY",
            "price_usd": 0.0123,
            "price_ts": "2026-11-26T13:00:00Z",
            "liquidity_usd": 40100.0,  # top-level wins over layers liq_now=40000
            "scanner_liq_usd": 38000.0,
            "creator": "CreatorWallet111",
            "creator_balance": 12.5,
            "creator_balance_ts": "2026-11-26T13:00:01Z",
            "token_warnings": {"buying": False, "selling": True, "disableSelling": False},
        })
        bid = self._publish(payload)
        decisions = self._run()
        self.assertFalse(decisions[0].skipped)
        self.assertEqual(decisions[0].sizeUsd, 68.18)
        out = self._executor_payloads()
        self.assertEqual(len(out), 1)
        body = out[0]
        # existing top-level fields unchanged
        self.assertEqual(body["bot"], "brain")
        self.assertEqual(body["mint"], "COPY")
        self.assertEqual(body["sizeUsd"], 68.18)
        self.assertEqual(body["score"], 90.0)
        self.assertEqual(body["reason"], "full")
        self.assertEqual(body["card"]["title"], "Sizing")
        self.assertEqual(body["mode"], "PAPER")
        self.assertEqual(body["pool"], "Pool1")
        self.assertEqual(body["symbol"], "TEST")
        a = body["analyst"]
        self.assertEqual(a["price_usd"], 0.0123)
        self.assertEqual(a["price_ts"], "2026-11-26T13:00:00Z")
        self.assertEqual(a["liquidity_usd"], 40100.0)
        self.assertEqual(a["scanner_liq_usd"], 38000.0)
        self.assertEqual(a["creator"], "CreatorWallet111")
        self.assertEqual(a["creator_balance"], 12.5)
        self.assertEqual(a["creator_balance_ts"], "2026-11-26T13:00:01Z")
        self.assertEqual(a["token_warnings"], {"buying": False, "selling": True, "disableSelling": False})
        self.assertEqual(a["coin_url"], "https://example.test/coin/COPY")
        self.assertEqual(a["bus_id"], bid)

    def test_analyst_block_missing_fields_are_null(self):
        # Live Analyst shape today: coin_url + layer 5 liq_now / liq_at_scan; no price/creator keys.
        payload = analyst_payload("NEST", 90, shill=False, liq=40_000)
        payload["coin_url"] = "https://TODO-fomo-base-url.invalid/coin/NEST"
        payload["layers"][0]["data"]["liq_at_scan"] = 12345.0
        bid = self._publish(payload)
        self._run()
        body = self._executor_payloads()[0]
        a = body["analyst"]
        self.assertEqual(a["liquidity_usd"], 40000.0)
        self.assertEqual(a["scanner_liq_usd"], 12345.0)
        self.assertEqual(a["coin_url"], "https://TODO-fomo-base-url.invalid/coin/NEST")
        self.assertIsNone(a["price_usd"])
        self.assertIsNone(a["price_ts"])
        self.assertIsNone(a["creator"])
        self.assertIsNone(a["creator_balance"])
        self.assertIsNone(a["creator_balance_ts"])
        self.assertIsNone(a["token_warnings"])
        self.assertEqual(a["bus_id"], bid)
        # no invented keys, and top-level order fields still present
        self.assertEqual(set(a), {
            "price_usd", "price_ts", "liquidity_usd", "scanner_liq_usd",
            "creator", "creator_balance", "creator_balance_ts", "token_warnings",
            "coin_url", "bus_id",
        })
        self.assertEqual(body["bot"], "brain")
        self.assertEqual(body["mint"], "NEST")

    def test_skips_not_published_to_executor(self):
        # Passed candidate below the liquidity floor: logged, not published.
        self._publish(analyst_payload("THIN2", 90, shill=False, liq=1_000))
        d = self._run()
        self.assertEqual(d[0].reason, "liquidity below floor")
        self.assertEqual(d[0].sizeUsd, 0.0)
        self.assertTrue(d[0].skipped)
        self.assertEqual(self._executor_payloads(), [])
        with open(self.log) as fh:
            text = fh.read()
        self.assertIn("reason='liquidity below floor'", text)
        self.assertIn("final_size=0.00", text)
        # Risk flag skip: also logged, not on the bus.
        key, _, _ = brain.session_state(self.conn)
        self._set_flag(key, "1")
        self._publish(analyst_payload("FLG", 90, liq=40_000))
        d2 = self._run()
        self.assertEqual(d2[0].reason, "no buys tonight (risk guard)")
        self.assertEqual(d2[0].sizeUsd, 0.0)
        self.assertEqual(self._executor_payloads(), [])
        with open(self.log) as fh:
            self.assertIn("reason='no buys tonight (risk guard)'", fh.read())



    def _set_regime(self, mode, table="regime"):
        self.conn.execute(
            f"CREATE TABLE IF NOT EXISTS {table}("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, mode TEXT, ts TEXT, source TEXT)"
        )
        self.conn.execute(
            f"INSERT INTO {table}(mode, ts, source) VALUES(?,?,?)",
            (mode, db.now_iso(), "test"),
        )

    def _set_lesson(self, tag, field, operator, value, status="active"):
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS lessons("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, tag TEXT, field TEXT, "
            "operator TEXT, value TEXT, status TEXT)"
        )
        self.conn.execute(
            "INSERT INTO lessons(tag, field, operator, value, status) VALUES(?,?,?,?,?)",
            (tag, field, operator, value, status),
        )

    def _open_slot(self, mint="HELD1"):
        self.conn.execute(
            "INSERT INTO positions(mint,status,entry_price,qty,opened_at,source) VALUES(?,?,?,?,?,?)",
            (mint, "open", 1.0, 10, db.now_iso(), "executor"),
        )

    def test_red_half_from_regime_table(self):
        self._set_regime("RED")
        self._publish(analyst_payload("RED1", 80, shill=False, liq=40_000))
        d = self._run()
        self.assertEqual(d[0].sizeUsd, 34.09)
        self.assertIn("red mode half", d[0].reason)
        self.assertIn("red mode half", d[0].card["line"])
        out = self._executor_payloads()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["sizeUsd"], 34.09)
        self.assertIn("red mode half", out[0]["reason"])
        with open(self.log) as fh:
            text = fh.read()
        self.assertIn("reason='full; red mode half'", text)
        self.assertNotIn("regime source missing", text)

    def test_red_max_positions_not_published(self):
        self._set_regime("RED")
        self._open_slot("OPENRED")
        self._publish(analyst_payload("NEWRED", 80, liq=40_000))
        d = self._run()
        self.assertEqual(d[0].reason, "red mode")
        self.assertEqual(d[0].sizeUsd, 0.0)
        self.assertTrue(d[0].skipped)
        self.assertEqual(self._executor_payloads(), [])
        with open(self.log) as fh:
            text = fh.read()
        self.assertIn("reason='red mode'", text)
        self.assertIn("final_size=0.00", text)

    def test_quiet_market_skip_not_published(self):
        self._set_regime("QUIET")
        self._open_slot("OPENQ")
        self._publish(analyst_payload("NEWQ", 80, liq=40_000))
        d = self._run()
        self.assertEqual(d[0].reason, "quiet market")
        self.assertEqual(d[0].sizeUsd, 0.0)
        self.assertEqual(self._executor_payloads(), [])
        with open(self.log) as fh:
            self.assertIn("reason='quiet market'", fh.read())

    def test_quiet_allows_first_position(self):
        self._set_regime("QUIET")
        self._publish(analyst_payload("FIRSTQ", 80, liq=40_000))
        d = self._run()
        self.assertFalse(d[0].skipped)
        self.assertEqual(d[0].sizeUsd, 68.18)
        self.assertEqual(d[0].reason, "full")
        self.assertEqual(len(self._executor_payloads()), 1)

    def test_lesson_hit_not_published(self):
        self._set_lesson("dev-dumped", "symbol", "eq", "TEST")
        self._publish(analyst_payload("LSN", 80, symbol="TEST", liq=40_000))
        d = self._run()
        self.assertEqual(d[0].reason, "lesson: dev-dumped")
        self.assertEqual(d[0].sizeUsd, 0.0)
        self.assertEqual(self._executor_payloads(), [])
        with open(self.log) as fh:
            text = fh.read()
        self.assertIn("reason='lesson: dev-dumped'", text)
        self.assertIn("lesson hit tag=dev-dumped mint=LSN", text)
        self.assertNotIn("lessons source missing", text)
        # inactive lesson does not skip a later mint
        self.conn.execute("UPDATE lessons SET status='inactive'")
        self._publish(analyst_payload("LSN2", 80, symbol="TEST", liq=40_000))
        d2 = self._run()
        self.assertEqual(d2[0].sizeUsd, 68.18)

    def test_missing_sources_are_noop_green(self):
        # No regime or lessons table (the live desk state). Size as GREEN, log once each.
        self.assertFalse(db._has_table(self.conn, "regime"))
        self.assertFalse(db._has_table(self.conn, "market_mode"))
        self.assertFalse(db._has_table(self.conn, "lessons"))
        self._publish(analyst_payload("MSRC", 80, liq=40_000))
        d = self._run()
        self.assertFalse(d[0].skipped)
        self.assertEqual(d[0].sizeUsd, 68.18)
        self.assertEqual(d[0].reason, "full")
        out = self._executor_payloads()
        self.assertEqual(len(out), 1)
        with open(self.log) as fh:
            text = fh.read()
        self.assertEqual(text.count("regime source missing"), 1)
        self.assertEqual(text.count("lessons source missing"), 1)
        # second candidate: still GREEN, no second missing-source line
        self._publish(analyst_payload("MSRC2", 80, liq=40_000))
        d2 = self._run()
        self.assertEqual(d2[0].sizeUsd, 58.88)  # first ticket reserved
        with open(self.log) as fh:
            text2 = fh.read()
        self.assertEqual(text2.count("regime source missing"), 1)
        self.assertEqual(text2.count("lessons source missing"), 1)


if __name__ == "__main__":
    unittest.main()
