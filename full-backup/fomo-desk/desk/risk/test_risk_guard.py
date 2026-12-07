"""Risk guard tests. Run ONLY against COPIES of desk.db (never the live file).

  cd /workspace/fomo-desk && python3 -m unittest risk.test_risk_guard -v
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
TMP = tempfile.mkdtemp(prefix="risk_test_")
import atexit as _atexit, shutil as _shutil
_atexit.register(_shutil.rmtree, TMP, ignore_errors=True)
os.environ["FOMO_DESK_DB"] = os.path.join(TMP, "never_live.db")  # safety: default path is NOT live
sys.path[:0] = [DESK, HERE]

import db  # noqa: E402
import desk_schema as S  # noqa: E402
import risk_guard as RG  # noqa: E402
import desk_bridge as BR  # noqa: E402

MINT = "TESTmint1111111111111111111111111111111111"
T0 = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)


def copy_db(name):
    dst = os.path.join(TMP, name + ".db")
    src = sqlite3.connect(f"file:{LIVE}?mode=ro", uri=True)
    out = sqlite3.connect(dst)
    src.backup(out)
    src.close()
    out.close()
    assert os.path.abspath(dst) != os.path.abspath(LIVE)
    return dst


def pair(price, liq=10000.0, m5=123.0, mint=MINT):
    return {"baseToken": {"address": mint, "symbol": "TST"}, "pairAddress": "TESTpool",
            "priceUsd": None if price is None else str(price), "liquidity": {"usd": liq},
            "volume": {"m5": m5, "h1": 999.0}, "priceChange": {"h1": 1.0}, "url": "https://dexscreener.com/solana/testpool"}


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def adv(self, s):
        self.t += timedelta(seconds=s)


class Base(unittest.TestCase):
    def setUp(self):
        self.path = copy_db(self.id().split(".")[-1])
        self.conn = db.connect(self.path)
        S.ensure_schema(self.conn)
        S.ensure_paper_mode(self.conn)
        # Hermetic: the copy of the live db carries real positions/fills/flags from tonight; start each test clean
        # (this is the COPY; the live db is never touched).
        for t in ("positions", "paper_fills", "desk_flags", "click_queue", "risk_events", "activity_log", "pushes"):
            self.conn.execute(f"DELETE FROM {t}")
        self.conn.execute("UPDATE paper_account SET session_start_equity=NULL")
        self.clock = Clock()
        self.next = [pair(1.0)]
        self.creator_bal = [1000.0]
        self.warn = None
        self.g = RG.Guard(self.conn, fetch=lambda mints: self.next if not callable(self.next) else self.next(mints),
                          creator_lookup=lambda m: "TESTcreator",
                          creator_balance=lambda o, m: self.creator_bal[0],
                          warnings=lambda m: self.warn, clock=self.clock,
                          events_path=os.path.join(TMP, "events.jsonl"))

    def tearDown(self):
        self.conn.close()

    def open_pos(self, entry=1.0, qty=100.0, age_h=0.0, symbol="TST"):
        opened = (T0 - timedelta(hours=age_h)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = self.conn.execute(
            "INSERT INTO positions(mint,pool,symbol,status,entry_price,qty,opened_at,source,meta) VALUES(?,?,?,?,?,?,?,?,?)",
            (MINT, "TESTpool", symbol, "open", entry, qty, opened, "paper", "{}"))
        return cur.lastrowid

    def queue(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM click_queue WHERE mint=? ORDER BY id", (MINT,))]

    def tick(self, price=None, liq=10000.0, adv=5):
        if price is not False:
            self.next = [pair(price, liq)] if price is not None else []
        self.clock.adv(adv)
        return self.g.tick()


class TestRules(Base):
    def test_1_stop_fires_at_minus_22_and_only_tightens(self):
        pid = self.open_pos(entry=1.0)
        s = self.tick(0.79)
        self.assertEqual(s["triggers"], [])
        line = self.conn.execute("SELECT stop_line FROM positions WHERE id=?", (pid,)).fetchone()[0]
        self.assertAlmostEqual(line, 0.78)
        # loosening the setting must NOT move the stop down
        db.set_setting(self.conn, "stop_fire_pct", "25")
        self.tick(0.785)
        self.assertAlmostEqual(self.conn.execute("SELECT stop_line FROM positions WHERE id=?", (pid,)).fetchone()[0], 0.78)
        db.set_setting(self.conn, "stop_fire_pct", "22")
        s = self.tick(0.775)
        self.assertEqual(s["triggers"][0]["reason"], "stop")
        q = self.queue()
        self.assertEqual((q[0]["priority"], q[0]["pct"], q[0]["reason"]), (100, 100, "stop"))
        push = self.conn.execute("SELECT message, payload FROM pushes WHERE kind='risk_stop' ORDER BY id DESC").fetchone()
        self.assertEqual(push["message"], "Stopped TST • -22% • -$22.50")
        self.assertEqual(json.loads(push["payload"])["button"]["label"], "FOMO")
        out = json.loads(self.conn.execute("SELECT payload FROM risk_events ORDER BY id DESC").fetchone()[0])
        for k in ("reason", "prices", "pnl", "checks", "link"):
            self.assertIn(k, out)
        self.assertTrue(self.conn.execute("SELECT 1 FROM activity_log WHERE reason='stop' AND actor='Risk'").fetchone())
        self.assertTrue(self.conn.execute("SELECT 1 FROM prices WHERE mint=? AND source='risk' AND volume_m5=123", (MINT,)).fetchone())

    def test_2_dead_money(self):
        self.open_pos(entry=1.0, age_h=2.99)
        self.assertEqual(self.tick(1.04, adv=0)["triggers"], [])  # 2.99h: not yet
        self.clock.adv(60)
        self.assertEqual(self.tick(1.06)["triggers"], [])  # >3h but +6%
        self.assertEqual(self.tick(1.04)["triggers"][0]["reason"], "dead money")

    def test_3_pulled_drop_and_zero(self):
        self.open_pos()
        self.tick(1.0, liq=10000)
        self.assertEqual(self.tick(1.0, liq=2500)["triggers"], [])  # -75%: not >80%
        self.assertEqual(self.tick(1.0, liq=400)["triggers"][0]["reason"], "pulled")  # -84%

    def test_3b_pulled_zero(self):
        self.open_pos()
        self.assertEqual(self.tick(1.0, liq=0)["triggers"][0]["reason"], "pulled")

    def test_4_dev_dumping_every_60s(self):
        pid = self.open_pos()
        self.tick(1.0)  # baseline 1000
        self.assertEqual(self.conn.execute("SELECT creator_balance_at_buy FROM positions WHERE id=?", (pid,)).fetchone()[0], 1000)
        self.creator_bal[0] = 400.0
        self.assertEqual(self.tick(1.0, adv=5)["triggers"], [])  # not due yet (60s)
        s = self.tick(1.0, adv=60)
        self.assertEqual(s["triggers"][0]["reason"], "dev dumping")
        self.assertEqual(s["triggers"][0]["checks"]["dev"]["drop_pct"], 60.0)

    def test_4b_dev_unavailable_never_faked(self):
        self.open_pos()

        def boom(o, m):
            raise RuntimeError("rpc down")
        self.g.creator_balance = boom
        s = self.tick(1.0)
        self.assertEqual(s["triggers"], [])
        pos = self.conn.execute("SELECT creator_balance_at_buy FROM positions").fetchone()
        self.assertIsNone(pos[0])
        self.assertIn("unavailable", self.g.last_checks[next(iter(self.g.last_checks))]["dev"])

    def test_5_fomo_warns_push_then_sell(self):
        self.open_pos()
        self.assertEqual(self.tick(1.0)["triggers"], [])  # warnings source unavailable -> no fire
        self.warn = {"selling_disabled": True, "raw": {"disableSelling": True}}
        s = self.tick(1.0, adv=61)
        self.assertEqual(s["triggers"][0]["reason"], "FOMO warns")
        rows = [r[0] for r in self.conn.execute("SELECT kind FROM pushes WHERE kind IN ('fomo_selling_off','risk_stop') ORDER BY id DESC LIMIT 2")]
        self.assertEqual(rows, ["risk_stop", "fomo_selling_off"])  # warning pushed first
        self.assertTrue(self.conn.execute("SELECT 1 FROM pushes WHERE message='FOMO turned selling off for TST'").fetchone())

    def test_6_no_price_12_polls(self):
        self.open_pos()
        for i in range(11):
            self.assertEqual(self.tick(None)["triggers"], [], f"poll {i+1}")
        s = self.tick(None)
        self.assertEqual(s["triggers"][0]["reason"], "no price")
        self.assertEqual(self.conn.execute("SELECT message FROM pushes WHERE kind='risk_stop' ORDER BY id DESC").fetchone()[0],
                         "Stopped TST • P/L unknown • no price")

    def test_6b_fetch_error_counts_as_no_price(self):
        self.open_pos()

        def err(m):
            raise RuntimeError("HTTP 500")
        self.next = err
        for _ in range(12):
            self.clock.adv(5)
            s = self.g.tick()
        self.assertEqual(s["triggers"][0]["reason"], "no price")
        self.assertFalse(self.conn.execute("SELECT 1 FROM prices WHERE mint=? AND source='risk'", (MINT,)).fetchone())

    def test_7_night_loss_flag_for_brain(self):
        self.conn.execute("UPDATE paper_account SET session_start_equity=1000")
        # 0.875 and 0.9375 are exact binary fractions so loss == limit is not lost to float noise.
        # price stays above the fire line (entry * 0.78) so this is a night-loss flag, not a stop.
        self.open_pos(entry=1.0, qty=800)
        self.assertEqual(self.tick(0.9375)["triggers"], [])  # -50 < 10% of 1000
        self.assertIsNone(self.conn.execute("SELECT 1 FROM desk_flags WHERE key='no_buys_tonight'").fetchone())
        self.tick(0.875)  # -100 == 10% of 1000: flag at equality (aligned with Brain's >=)
        f = self.conn.execute("SELECT * FROM desk_flags WHERE key='no_buys_tonight'").fetchone()
        self.assertEqual(f["value"], "1")
        self.assertTrue(self.conn.execute("SELECT 1 FROM bus WHERE topic='bus.brain' AND payload LIKE '%risk_no_buys_tonight%'").fetchone())
        self.assertEqual(self.queue(), [])  # night loss is a flag, not a sell

    # ---- night_loss_reset (Trevor-approved paper test session): fresh loss budget inside the same night
    def _reset(self, since, equity=726.40, night_key=None):
        start, end, mid = self._night_mid()
        pl = {"since_ts": since, "session_start_equity": equity}
        self.conn.execute(
            "INSERT OR REPLACE INTO desk_flags(key,value,night_key,reason,set_by,set_at,payload) VALUES(?,?,?,?,?,?,?)",
            ("night_loss_reset", "1", night_key or RG.iso(start), "test", "risk", since, json.dumps(pl)))

    def _sell_fill(self, ts, pnl):
        self.conn.execute(
            "INSERT INTO paper_fills(ts,mint,side,qty,price,notional_usd,position_id,cost_basis_usd,realized_pnl_usd) "
            "VALUES(?,?,?,?,?,?,?,?,?)", (ts, "OLD", "sell", 1, 1.0, 1.0, None, 1.0, pnl))

    def test_7r_reset_ignores_losses_before_since_ts(self):
        """-$91.77 already booked tonight (limit would be $81.82) must not re-trip once the reset row exists."""
        self.conn.execute("UPDATE paper_account SET session_start_equity=818.17")
        start, end, mid = self._night_mid()
        self._sell_fill(mid, -91.77)
        r = self.g.check_night_loss(self.clock.t)
        self.assertTrue(r.get("hit"), r)  # sanity: without the reset this night is over the limit
        self.conn.execute("DELETE FROM desk_flags WHERE key='no_buys_tonight'")
        self._reset(RG.iso(self.clock.t + timedelta(minutes=1)))
        self.clock.adv(120)
        r = self.g.check_night_loss(self.clock.t)
        self.assertFalse(r.get("hit"), r)
        self.assertAlmostEqual(r["limit"], 72.64, places=2)  # 10% of the NEW equity, not 818.17
        self.assertAlmostEqual(r["realized"], 0.0)
        for _ in range(5):
            self.assertFalse(self.g.check_night_loss(self.clock.t).get("hit"))
        self.assertIsNone(self.conn.execute("SELECT 1 FROM desk_flags WHERE key='no_buys_tonight'").fetchone())

    def test_7s_reset_retrips_after_new_loss_of_10pct_of_new_equity(self):
        self.conn.execute("UPDATE paper_account SET session_start_equity=818.17")
        start, end, mid = self._night_mid()
        self._sell_fill(mid, -91.77)                         # before the reset: ignored
        since = RG.iso(self.clock.t)
        self._reset(since)
        self._sell_fill(RG.iso(self.clock.t + timedelta(seconds=30)), -60.0)   # after: counts
        self.clock.adv(60)
        r = self.g.check_night_loss(self.clock.t)
        self.assertFalse(r.get("hit"), r)                    # 60 < 72.64
        self.assertAlmostEqual(r["realized"], -60.0)
        self._sell_fill(RG.iso(self.clock.t), -12.64)        # total 72.64 == limit -> flag at equality
        r = self.g.check_night_loss(self.clock.t)
        self.assertTrue(r.get("hit"), r)
        f = self.conn.execute("SELECT * FROM desk_flags WHERE key='no_buys_tonight'").fetchone()
        self.assertEqual(f["value"], "1")
        pl = json.loads(f["payload"])
        self.assertEqual(pl["night_loss_reset_since_ts"], since)
        self.assertAlmostEqual(pl["limit_usd"], 72.64, places=2)
        self.assertAlmostEqual(pl["session_start_equity"], 726.40, places=2)

    def test_7t_reset_unrealized_only_for_positions_opened_since(self):
        self.conn.execute("UPDATE paper_account SET session_start_equity=818.17")
        self._reset(RG.iso(self.clock.t))
        self.open_pos(entry=1.0, qty=800, age_h=2)           # opened BEFORE the reset: excluded
        self.assertFalse(self.g.check_night_loss(self.clock.t).get("hit"))
        r = None
        self.conn.execute("INSERT INTO prices(mint,pool,price_usd,ts,source) VALUES(?,?,?,?,?)",
                          (MINT, "TESTpool", 0.5, RG.iso(self.clock.t), "risk"))
        r = self.g.check_night_loss(self.clock.t)
        self.assertFalse(r.get("hit"), r)
        self.assertAlmostEqual(r["unrealized"], 0.0)
        self.conn.execute("UPDATE positions SET opened_at=? WHERE mint=?", (RG.iso(self.clock.t), MINT))  # since reset
        r = self.g.check_night_loss(self.clock.t)
        self.assertTrue(r.get("hit"), r)                     # (0.5-1.0)*800 = -400 >= 72.64
        self.assertAlmostEqual(r["unrealized"], -400.0)

    def test_7u_reset_for_another_night_or_malformed_is_ignored(self):
        self.conn.execute("UPDATE paper_account SET session_start_equity=1000")
        start, end, mid = self._night_mid()
        self._sell_fill(mid, -150.0)
        self._reset(RG.iso(self.clock.t), night_key="2000-01-01T18:00:00Z")   # stale reset from another night
        self.assertTrue(self.g.check_night_loss(self.clock.t).get("hit"))
        self.conn.execute("DELETE FROM desk_flags WHERE key='no_buys_tonight'")
        self.conn.execute("UPDATE desk_flags SET night_key=?, payload='{bad' WHERE key='night_loss_reset'", (RG.iso(start),))
        self.assertTrue(self.g.check_night_loss(self.clock.t).get("hit"))

    def test_7b_night_loss_uses_frozen_fill_cost_not_current_entry(self):
        """Averaging up later must not rewrite earlier realized P/L (the bug Brain found)."""
        self.conn.execute("UPDATE paper_account SET session_start_equity=1000")
        db.set_setting(self.conn, "mode", "paper")
        # Buy 200 @ $1, sell 100 @ $0.80 -> realized -$20 (under the $100 limit).
        buy = db.paper_fill("AVGUP", "buy", 200, price=1.0, symbol="AVG", sender="test", conn=self.conn)
        sell = db.paper_fill("AVGUP", "sell", 100, price=0.80, sender="test", conn=self.conn)
        self.assertAlmostEqual(sell["realized_pnl_usd"], -20.0)
        self.assertAlmostEqual(sell["cost_basis_usd"], 1.0)
        # Average up the remainder: 100 @ $1 + 200 @ $3 = avg $2.333...
        # Old formula (join current entry): (0.80 - 2.333)*100 = -$153.33, which WOULD flag.
        db.paper_fill("AVGUP", "buy", 200, price=3.0, sender="test", conn=self.conn)
        pos = self.conn.execute("SELECT entry_price, qty FROM positions WHERE id=?", (buy["position_id"],)).fetchone()
        self.assertAlmostEqual(pos["entry_price"], (100*1.0 + 200*3.0)/300)
        # Pin fill timestamps into the test night window (paper_fill uses wall-clock now).
        start, end = RG.night_window(self.clock.t, 12, self.g.setting("night_timezone", str, "UTC"))
        mid = RG.iso(start + (end - start)/2)
        self.conn.execute("UPDATE paper_fills SET ts=? WHERE position_id=?", (mid, buy["position_id"]))
        # Wrong formula would flag; frozen per-fill P/L must not.
        r = self.g.check_night_loss(self.clock.t)
        self.assertFalse(r.get("hit"), r)
        self.assertAlmostEqual(r["realized"], -20.0)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM desk_flags WHERE key='no_buys_tonight'").fetchone())

    def _night_mid(self):
        start, end = RG.night_window(self.clock.t, 12, self.g.setting("night_timezone", str, "UTC"))
        return start, end, RG.iso(start + (end - start) / 2)

    def test_7c_night_loss_falls_back_to_cost_basis_when_pnl_null(self):
        """realized_pnl_usd NULL + cost_basis_usd set -> (price - cost_basis) * qty; both NULL stay unknown."""
        self.conn.execute("UPDATE paper_account SET session_start_equity=1000")
        db.set_setting(self.conn, "mode", "paper")
        db.ensure_fill_cost_columns(self.conn)
        start, end, mid = self._night_mid()
        # Current entry is $3 so joining positions.entry_price would invent -$220 on the fallback row.
        cur = self.conn.execute(
            "INSERT INTO positions(mint,pool,symbol,status,entry_price,qty,opened_at,source) VALUES(?,?,?,?,?,?,?,?)",
            ("FB", "P", "FB", "open", 3.0, 100, mid, "paper"))
        pid = cur.lastrowid
        self.conn.execute(
            "INSERT INTO paper_fills(ts,mint,side,qty,price,notional_usd,position_id,cost_basis_usd,realized_pnl_usd,cost_basis_source) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (mid, "FB", "sell", 100, 0.80, 80.0, pid, 1.0, None, "backfill_replay"))
        # Both NULL: must be counted unknown, never (0.50 - 3.0) * 400 = -$1000.
        self.conn.execute(
            "INSERT INTO paper_fills(ts,mint,side,qty,price,notional_usd,position_id,cost_basis_usd,realized_pnl_usd,cost_basis_source) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (mid, "FB", "sell", 400, 0.50, 200.0, pid, None, None, None))
        r = self.g.check_night_loss(self.clock.t)
        self.assertFalse(r.get("hit"), r)
        self.assertAlmostEqual(r["realized"], (0.80 - 1.0) * 100)  # -20
        self.assertEqual(r["realized_unknown"], 1)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM desk_flags WHERE key='no_buys_tonight'").fetchone())

    def test_7d_night_loss_parity_with_brain_on_fallback_row(self):
        """Guard.check_night_loss matches brain.night_pnl on a fixture with a cost-basis fallback row."""
        import brain
        self.conn.execute("UPDATE paper_account SET session_start_equity=10000")
        db.set_setting(self.conn, "mode", "paper")
        db.ensure_fill_cost_columns(self.conn)
        start, end, mid = self._night_mid()
        # Recorded sell: realized -$60 stored.
        self.conn.execute(
            "INSERT INTO paper_fills(ts,mint,side,qty,price,notional_usd,cost_basis_usd,realized_pnl_usd,cost_basis_source) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (mid, "REC", "sell", 100, 0.40, 40.0, 1.0, -60.0, "recorded"))
        # Fallback row: pnl NULL, cost basis $1, sold 50 @ $0.80 -> -$10.
        self.conn.execute(
            "INSERT INTO paper_fills(ts,mint,side,qty,price,notional_usd,cost_basis_usd,realized_pnl_usd,cost_basis_source) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (mid, "FB", "sell", 50, 0.80, 40.0, 1.0, None, "backfill_replay"))
        # Both NULL: ignored by both bots (never use a later entry_price).
        self.conn.execute(
            "INSERT INTO paper_fills(ts,mint,side,qty,price,notional_usd,position_id,cost_basis_usd,realized_pnl_usd) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (mid, "UNK", "sell", 999, 0.10, 99.9, None, None, None))
        # Open marked-down position: 50 @ $2, mark $1.50 -> unrealized -$25.
        self.conn.execute(
            "INSERT INTO positions(mint,pool,symbol,status,entry_price,qty,opened_at,source) VALUES(?,?,?,?,?,?,?,?)",
            ("OPENED", "Popen", "OPN", "open", 2.0, 50, mid, "paper"))
        self.conn.execute("INSERT INTO prices(mint,pool,price_usd,ts,source) VALUES(?,?,?,?,?)",
                          ("OPENED", "Popen", 1.50, mid, "test"))
        br, bu, bl = brain.night_pnl(self.conn, start, end)
        r = self.g.check_night_loss(self.clock.t)
        self.assertFalse(r.get("hit"), r)
        self.assertAlmostEqual(r["realized"], -70.0)          # -60 + -10; unknown skipped
        self.assertAlmostEqual(r["unrealized"], -25.0)
        self.assertAlmostEqual(r["loss"], 95.0)
        self.assertEqual(r["realized_unknown"], 1)
        self.assertAlmostEqual(r["realized"], float(br), places=6)
        self.assertAlmostEqual(r["unrealized"], float(bu), places=6)
        self.assertAlmostEqual(r["loss"], float(bl), places=6)

    def test_8_exit_lock_no_double_sell_and_bridge_sell(self):
        pid = self.open_pos(entry=1.0, qty=100)
        self.conn.execute("INSERT INTO prices(mint,pool,price_usd,ts,source) VALUES(?,?,?,?,?)",
                          (MINT, "TESTpool", 0.7, db.now_iso(), "test"))
        self.tick(0.7)
        self.tick(0.6)  # still below stop: must NOT queue again
        self.tick(0.5, liq=0)  # pulled too: lock still holds
        q = self.queue()
        self.assertEqual(len(q), 1)
        lock = self.conn.execute("SELECT sell_pending FROM positions WHERE id=?", (pid,)).fetchone()[0]
        self.assertEqual(lock, q[0]["id"])
        with self.assertRaises(BR.BridgeError):  # Executor TP blocked by the exit lock
            BR.do_sell(self.conn, {"mint": MINT, "pct": 50, "actor": "executor"})
        self.conn.execute("INSERT INTO prices(mint,pool,price_usd,ts,source) VALUES(?,?,?,?,?)",
                          (MINT, "TESTpool", 0.5, db.now_iso(), "test"))
        cash0 = db.get_paper_cash(self.conn)
        r = BR.do_sell(self.conn, {"mint": MINT, "pct": 100, "actor": "risk"})
        self.assertTrue(r["verified"])
        self.assertEqual(r["status"], "Sold • verified")
        p = self.conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        self.assertEqual((p["status"], p["close_reason"], p["sell_pending"]), ("closed", "stop", None))
        self.assertEqual(self.queue()[0]["status"], "done")
        self.assertAlmostEqual(db.get_paper_cash(self.conn) - cash0, 50.0)
        with self.assertRaises(BR.BridgeError):  # nothing left to sell twice
            BR.do_sell(self.conn, {"mint": MINT, "pct": 100})

    def test_9_bridge_buy_tp_then_risk(self):
        self.conn.execute("INSERT INTO prices(mint,pool,price_usd,ts,source) VALUES(?,?,?,?,?)",
                          (MINT, "TESTpool", 0.01, db.now_iso(), "test"))
        r = BR.do_buy(self.conn, {"mint": MINT, "usd": 20, "symbol": "TST"})
        self.assertTrue(r["verified"])
        p = self.conn.execute("SELECT * FROM positions WHERE mint=? AND status='open'", (MINT,)).fetchone()
        self.assertAlmostEqual(p["stop_line"], 0.0078)
        with self.assertRaises(BR.BridgeError):  # never a second buy on an open position
            BR.do_buy(self.conn, {"mint": MINT, "usd": 20})
        self.conn.execute("INSERT INTO prices(mint,pool,price_usd,ts,source) VALUES(?,?,?,?,?)",
                          (MINT, "TESTpool", 0.02, db.now_iso(), "test"))
        r = BR.do_sell(self.conn, {"mint": MINT, "pct": 50, "actor": "executor"})
        self.assertTrue(r["verified"])
        p = self.conn.execute("SELECT * FROM positions WHERE id=?", (p["id"],)).fetchone()
        self.assertEqual((p["tp_done"], p["sell_pending"]), (1, None))
        st = BR.state(self.conn)
        self.assertEqual(st["positions"][0]["symbol"], "TST")

    def test_10_failed_sell_releases_lock(self):
        pid = self.open_pos()
        self.tick(0.5)  # stop -> queued; there is a risk price row now
        self.conn.execute("UPDATE settings SET value='live' WHERE key='mode'")
        with self.assertRaises(BR.BridgeError):  # paper only
            BR.do_sell(self.conn, {"mint": MINT, "pct": 100})
        self.conn.execute("UPDATE settings SET value='paper' WHERE key='mode'")
        self.conn.execute("DELETE FROM prices WHERE mint=?", (MINT,))  # test copy only: no price -> fill fails
        with self.assertRaises(BR.BridgeError):
            BR.do_sell(self.conn, {"mint": MINT, "pct": 100})
        q = self.queue()[0]
        self.assertEqual(q["status"], "failed")
        self.assertIsNone(self.conn.execute("SELECT sell_pending FROM positions WHERE id=?", (pid,)).fetchone()[0])
        self.assertEqual(self.conn.execute("SELECT status FROM positions WHERE id=?", (pid,)).fetchone()[0], "open")

    def test_11_heartbeat(self):
        hb = os.path.join(TMP, "hb.json")
        RG.write_heartbeat(True, {"open": 0, "fetch": "ok", "triggers": []}, None, self.conn, path=hb)
        d = json.load(open(hb))
        self.assertTrue(d["last_poll_ok"])
        self.assertEqual(d["mode"], "paper")


class TestLiveDexScreener(unittest.TestCase):
    def test_real_one_call_writes_price_and_m5(self):
        path = copy_db("live_dex")
        conn = db.connect(path)
        S.ensure_schema(conn)
        bonk = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
        conn.execute("INSERT INTO positions(mint,symbol,status,entry_price,qty,opened_at,source) VALUES(?,?,?,?,?,?,?)",
                     (bonk, "Bonk", "open", 0.000001, 1000, db.now_iso(), "test"))
        calls = []

        def counted(m):
            calls.append(list(m))
            return RG.dex_fetch(m)
        g = RG.Guard(conn, fetch=counted, creator_lookup=lambda m: None, warnings=lambda m: None,
                     events_path=os.path.join(TMP, "e.jsonl"))
        s = g.tick()
        self.assertEqual(len(calls), 1)
        r = conn.execute("SELECT price_usd, volume_m5 FROM prices WHERE mint=? AND source='risk'", (bonk,)).fetchone()
        self.assertIsNotNone(r, s)
        self.assertGreater(r["price_usd"], 0)
        self.assertIsNotNone(r["volume_m5"])
        print("\n  live DexScreener:", s["fetch"], "price", r["price_usd"], "m5", r["volume_m5"])
        conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
