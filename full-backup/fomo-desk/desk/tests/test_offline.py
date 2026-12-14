"""Offline tests (temp db, fake FOMO client, no network).  Run: python3 -m unittest discover -s tests"""
import os, sys, tempfile, unittest, shutil
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import api, bus, db, scanner, filters


class Fake:
    NotConfigured = api.NotConfigured
    def __init__(self, raw=None, exc=None): self.raw, self.exc = raw, exc
    def balances(self):
        if self.exc: raise self.exc
        return self.raw
    parse_balances = staticmethod(api.parse_balances)
    def is_configured(self): return True


class T(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "t.db")
        self._prev_db = db.DB_PATH
        db.DB_PATH = self.path
        db.init_db(self.path)
        self.conn = db.connect(self.path)

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:
            pass
        db.DB_PATH = getattr(self, "_prev_db", db.DB_PATH)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_bus(self):
        i = bus.publish("bus.brain", {"a": 1}, "x", conn=self.conn)
        self.assertEqual(len(bus.consume("bus.brain", "brain", conn=self.conn)), 1)
        bus.ack(i, "brain", conn=self.conn)
        self.assertEqual(bus.consume("bus.brain", "brain", conn=self.conn), [])
        self.assertEqual(len(bus.consume("bus.brain", "risk", conn=self.conn)), 1)  # other consumer unaffected

    def test_reconcile_adopt_and_close(self):
        self.conn.execute("INSERT INTO positions(mint,status,opened_at,source) VALUES('GONE','open',?,'executor')", (db.now_iso(),))
        fake = Fake({"balances": [{"mint": "HELD", "qty": 5, "entry_price": 0.01},
                                  {"mint": "So11111111111111111111111111111111111111112", "qty": 3}]})
        r = scanner.reconcile(self.conn, fake)
        self.assertEqual(r["adopted"], ["HELD"]); self.assertEqual(r["closed"], ["GONE"])
        p = self.conn.execute("SELECT * FROM positions WHERE mint='HELD'").fetchone()
        self.assertEqual((p["source"], p["qty"], p["entry_price"], p["status"]), ("adopted", 5, 0.01, "open"))
        g = self.conn.execute("SELECT * FROM positions WHERE mint='GONE'").fetchone()
        self.assertEqual((g["status"], g["close_reason"]), ("closed", "not found on FOMO"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM pushes").fetchone()[0], 2)
        self.assertEqual(len(bus.consume("bus.push", "me", conn=self.conn)), 2)
        r2 = scanner.reconcile(self.conn, fake)  # idempotent
        self.assertEqual((r2["adopted"], r2["closed"]), ([], []))

    def test_reconcile_never_mutates_on_error(self):
        self.conn.execute("INSERT INTO positions(mint,status,opened_at,source) VALUES('X','open',?,'executor')", (db.now_iso(),))
        for f in (Fake(exc=api.ApiError("boom")), Fake(exc=api.NotConfigured("no")), Fake({"weird": 1})):
            r = scanner.reconcile(self.conn, f)
            self.assertTrue(r["skipped"])
        self.assertEqual(self.conn.execute("SELECT status FROM positions WHERE mint='X'").fetchone()[0], "open")

    def test_pre_buy(self):
        self.assertFalse(scanner.pre_buy_check("HELD", Fake([{"mint": "HELD", "qty": 1}])))
        self.assertTrue(scanner.pre_buy_check("NEW", Fake([])))
        with self.assertRaises(api.ApiError): scanner.pre_buy_check("NEW", Fake(exc=api.ApiError("x")))

    def test_api_unconfigured_live(self):
        os.environ.pop("FOMO_API_BASE", None); os.environ.pop("FOMO_API_KEY", None)
        os.environ.pop("FOMO_MODE", None)
        db.set_setting(self.conn, "mode", "live")
        with self.assertRaises(api.NotConfigured): api.balances()
        self.assertFalse(api.is_configured())
        self.assertFalse(scanner.api_poll_once(self.conn))

    def test_paper_wallet_and_fill(self):
        os.environ.pop("FOMO_API_BASE", None); os.environ.pop("FOMO_API_KEY", None)
        os.environ.pop("FOMO_MODE", None)
        db.set_setting(self.conn, "mode", "paper")
        self.assertTrue(db.is_paper_mode(self.conn))
        self.assertTrue(api.is_configured())
        self.assertAlmostEqual(db.get_paper_cash(self.conn), 1000)
        snap0 = api.account()
        self.assertEqual(snap0["cash_usd"], 1000)
        self.assertEqual(api.balances()["balances"], [])
        self.assertTrue(scanner.pre_buy_check("MINT"))
        # no price yet
        with self.assertRaises(db.PaperError):
            db.paper_fill("MINT", "buy", 10, conn=self.conn)
        self.conn.execute("INSERT INTO prices(mint,price_usd,ts) VALUES('MINT',2.5,?)", (db.now_iso(),))
        fill = db.paper_fill("MINT", "buy", 10, pool="POOL", symbol="TST", sender="test", conn=self.conn)
        self.assertAlmostEqual(fill["cash_after"], 1000 - 25)
        self.assertEqual(fill["status"], "open")
        # Brain's paper_account stays in sync
        pa = self.conn.execute("SELECT cash FROM paper_account WHERE id=1").fetchone()
        self.assertAlmostEqual(pa["cash"], 975)
        raw = api.balances()
        self.assertEqual(raw["cash"], 975)
        held = api.parse_balances(raw)
        self.assertEqual(len(held), 1)
        self.assertEqual((held[0]["mint"], held[0]["qty"], held[0]["entry_price"]), ("MINT", 10, 2.5))
        self.assertFalse(scanner.pre_buy_check("MINT"))  # already held
        self.assertTrue(scanner.pre_buy_check("OTHER"))
        rec = scanner.reconcile(self.conn)  # holdings == open positions; no-op
        self.assertEqual((rec["adopted"], rec["closed"], rec["skipped"]), ([], [], None))
        # add to position at a different price -> avg entry
        self.conn.execute("INSERT INTO prices(mint,price_usd,ts) VALUES('MINT',1.5,?)", (db.now_iso(),))
        db.paper_fill("MINT", "buy", 10, conn=self.conn)  # spend 15, avg entry = (25+15)/20 = 2.0
        pos = self.conn.execute("SELECT qty,entry_price FROM positions WHERE mint='MINT' AND status='open'").fetchone()
        self.assertAlmostEqual(pos["qty"], 20)
        self.assertAlmostEqual(pos["entry_price"], 2.0)
        # oversell / overbuy
        with self.assertRaises(db.PaperError):
            db.paper_fill("MINT", "sell", 99, price=2, conn=self.conn)
        with self.assertRaises(db.PaperError):
            db.paper_fill("MINT", "buy", 1_000_000, price=2, conn=self.conn)
        sell = db.paper_fill("MINT", "sell", 20, price=3, sender="test", conn=self.conn)
        self.assertEqual(sell["status"], "closed")
        self.assertAlmostEqual(sell["cash_after"], 975 - 15 + 60)  # 1020
        self.assertEqual(api.parse_balances(api.balances()), [])
        self.assertTrue(scanner.pre_buy_check("MINT"))
        # api.push stays local
        out = api.push({"message": "hello paper"})
        self.assertTrue(out["ok"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM pushes WHERE kind='api_push'").fetchone()[0], 1)
        self.assertTrue(scanner.api_poll_once(self.conn))
        self.assertTrue(self.conn.execute("SELECT ok FROM api_snapshots WHERE endpoint='balances'").fetchone()[0])

    # ---- layers
    def cand(self, **kw):
        pair = {"chainId": "solana", "quoteToken": {"address": "So11111111111111111111111111111111111111112"},
                "liquidity": {"usd": 20000}, "fdv": 1_000_000, "txns": {"m5": {"buys": 8, "sells": 6}},
                "volume": {"h1": 5000}}
        pair.update(kw.pop("pair", {}))
        c = {"mint": "M1", "pool": "P1", "age_min": 30, "raw": pair}
        c.update(kw)
        return c

    def mint_info(self, **info):
        base = {"mintAuthority": None, "freezeAuthority": None}
        base.update(info)
        return {"owner": filters.SPL_TOKEN, "data": {"program": "spl-token", "parsed": {"type": "mint", "info": base}}}

    def run_l(self, c, mintval):
        filters._mint_cache.clear()
        filters._mint_cache[c["mint"]] = mintval
        return filters.run_layers(c, db.all_settings(self.conn), self.conn)

    def test_layers_pass(self):
        layers, overall, why = self.run_l(self.cand(), self.mint_info())
        self.assertEqual((overall, why), ("pass", None))
        self.assertTrue(all(v["status"] == "pass" for v in layers.values()))

    def test_layer1_reds(self):
        for info in ({"mintAuthority": "x"}, {"freezeAuthority": "y"},
                     {"extensions": [{"extension": "transferFeeConfig"}]},
                     {"extensions": [{"extension": "permanentDelegate"}]},
                     {"extensions": [{"extension": "transferHook"}]}):
            _, overall, why = self.run_l(self.cand(), self.mint_info(**info))
            self.assertEqual(overall, "fail", info); self.assertTrue(why.startswith("layer1"))
        _, overall, _ = self.run_l(self.cand(), self.mint_info(extensions=[{"extension": "metadataPointer"}]))
        self.assertEqual(overall, "pass")

    def test_layer2_reds_and_wait(self):
        cases = [({"pair": {"liquidity": {"usd": 9999}}}, "fail"), ({"pair": {"fdv": 5_000_001}}, "fail"),
                 ({"pair": {"quoteToken": {"address": "OTHER"}}}, "fail"), ({"pair": {"chainId": "bsc"}}, "fail"),
                 ({"age_min": 9.9}, "wait"), ({"age_min": 24 * 60 + 1}, "fail"), ({"pair": {"liquidity": {}}}, "wait")]
        for kw, exp in cases:
            _, overall, _ = self.run_l(self.cand(**kw), self.mint_info())
            self.assertEqual(overall, exp, kw)

    def test_layer3_reds(self):
        _, o, _ = self.run_l(self.cand(pair={"txns": {"m5": {"buys": 4, "sells": 5}}}), self.mint_info()); self.assertEqual(o, "fail")
        _, o, _ = self.run_l(self.cand(pair={"volume": {"h1": 1999}}), self.mint_info()); self.assertEqual(o, "fail")
        db.set_setting(self.conn, "blocklist_mints", "M1")
        _, o, w = self.run_l(self.cand(), self.mint_info()); self.assertEqual(o, "fail"); self.assertIn("blocklist", w)
        db.set_setting(self.conn, "blocklist_mints", "")
        self.conn.execute("INSERT INTO positions(mint,status,opened_at,source) VALUES('M1','open',?,'x')", (db.now_iso(),))
        _, o, w = self.run_l(self.cand(), self.mint_info()); self.assertIn("held", w)
        self.conn.execute("DELETE FROM positions")
        self.conn.execute("INSERT INTO candidates(mint,pool,status,ts) VALUES('M1','OTHERPOOL','rejected',?)", (db.now_iso(),))
        _, o, w = self.run_l(self.cand(), self.mint_info()); self.assertIn("seen tonight", w)

    def test_layer3_max_h1_price_change(self):
        # above cap -> fail
        _, o, w = self.run_l(self.cand(pair={"priceChange": {"h1": 150}}), self.mint_info())
        self.assertEqual(o, "fail")
        self.assertIn("h1 price change +150% > 100%", w)
        # exactly at cap -> pass
        _, o, _ = self.run_l(self.cand(pair={"priceChange": {"h1": 100}}), self.mint_info())
        self.assertEqual(o, "pass")
        # below cap -> pass
        _, o, _ = self.run_l(self.cand(pair={"priceChange": {"h1": 99}}), self.mint_info())
        self.assertEqual(o, "pass")
        # missing priceChange -> pass
        _, o, _ = self.run_l(self.cand(), self.mint_info())
        self.assertEqual(o, "pass")
        # priceChange present but no h1 -> pass
        _, o, _ = self.run_l(self.cand(pair={"priceChange": {"m5": 200}}), self.mint_info())
        self.assertEqual(o, "pass")

    def test_too_young_not_stored(self):
        import time
        now_ms = int(time.time() * 1000)
        pair = {"chainId": "solana", "pairAddress": "PYOUNG", "baseToken": {"address": "YOUNG", "symbol": "Y"},
                "quoteToken": {"address": "So11111111111111111111111111111111111111112"},
                "liquidity": {"usd": 20000}, "fdv": 1e6, "txns": {"m5": {"buys": 9, "sells": 9}}, "volume": {"h1": 9000}}
        class Src(scanner.PoolSource):
            name = "fake"
            def fetch(self, conn):
                return [{"mint": "YOUNG", "pool": "PYOUNG", "dex": "x", "symbol": "Y", "liquidity_usd": 20000,
                         "price_usd": 1.0, "pool_created_ms": now_ms - 5 * 60000, "raw": pair}]
        filters._mint_cache.clear(); filters._mint_cache["YOUNG"] = self.mint_info()
        out = scanner.scan_pools(self.conn, Src())
        self.assertEqual(out, [])
        self.assertIsNone(self.conn.execute("SELECT 1 FROM candidates WHERE mint='YOUNG'").fetchone())

    def test_l1_rpc_error_is_error_not_reject(self):
        filters._mint_cache.clear()
        old = filters._get_mint_info
        filters._get_mint_info = lambda m, c: (_ for _ in ()).throw(RuntimeError("429"))
        try:
            _, o, _ = filters.run_layers(self.cand(), db.all_settings(self.conn), self.conn)
        finally:
            filters._get_mint_info = old
        self.assertEqual(o, "error")

    def test_scan_publish_and_reject(self):
        import time
        now_ms = int(time.time() * 1000)
        def pool(mint, liq):
            pair = {"chainId": "solana", "pairAddress": "P" + mint, "baseToken": {"address": mint, "symbol": "S"},
                    "quoteToken": {"address": "So11111111111111111111111111111111111111112"},
                    "liquidity": {"usd": liq}, "fdv": 1e6, "txns": {"m5": {"buys": 9, "sells": 9}}, "volume": {"h1": 9000}}
            return {"mint": mint, "pool": "P" + mint, "dex": "x", "symbol": "S", "liquidity_usd": liq, "price_usd": 1.0,
                    "pool_created_ms": now_ms - 30 * 60000, "raw": pair}
        class Src(scanner.PoolSource):
            name = "fake"
            def fetch(self, conn): return [pool("GOOD", 12345.5), pool("POOR", 100)]
        filters._mint_cache.clear(); filters._mint_cache.update({"GOOD": self.mint_info(), "POOR": self.mint_info()})
        out = scanner.scan_pools(self.conn, Src())
        self.assertEqual({(m, s) for m, s, _ in out}, {("GOOD", "forwarded"), ("POOR", "rejected")})
        msgs = bus.consume("bus.analyst", "analyst", conn=self.conn)
        self.assertEqual(len(msgs), 1); self.assertEqual(msgs[0]["payload"]["scanner_liq_usd"], 12345.5)
        self.assertIn("liquidity", self.conn.execute("SELECT reject_reason FROM candidates WHERE mint='POOR'").fetchone()[0])
        self.assertEqual(scanner.scan_pools(self.conn, Src()), [])  # dedupe

    def test_paper_fill_freezes_cost_basis(self):
        os.environ.pop("FOMO_API_BASE", None); os.environ.pop("FOMO_API_KEY", None)
        os.environ.pop("FOMO_MODE", None)
        db.set_setting(self.conn, "mode", "paper")
        b1 = db.paper_fill("MINT", "buy", 100, price=1.0, symbol="TST", sender="test", conn=self.conn)
        self.assertAlmostEqual(b1["cost_basis_usd"], 1.0)
        self.assertIsNone(b1["realized_pnl_usd"])
        s1 = db.paper_fill("MINT", "sell", 40, price=0.80, sender="test", conn=self.conn)
        self.assertAlmostEqual(s1["cost_basis_usd"], 1.0)
        self.assertAlmostEqual(s1["realized_pnl_usd"], -8.0)  # (0.80-1.00)*40
        # Average up: 60 @ 1 + 60 @ 2 = avg 1.50. Earlier sell must stay at -$8.
        b2 = db.paper_fill("MINT", "buy", 60, price=2.0, sender="test", conn=self.conn)
        self.assertAlmostEqual(b2["cost_basis_usd"], 1.50)
        sell_row = self.conn.execute("SELECT * FROM paper_fills WHERE side='sell' AND mint='MINT' ORDER BY id").fetchone()
        self.assertAlmostEqual(sell_row["cost_basis_usd"], 1.0)
        self.assertAlmostEqual(sell_row["realized_pnl_usd"], -8.0)
        self.assertEqual(sell_row["cost_basis_source"], "recorded")
        s2 = db.paper_fill("MINT", "sell", 60, price=1.50, sender="test", conn=self.conn)
        self.assertAlmostEqual(s2["cost_basis_usd"], 1.50)
        self.assertAlmostEqual(s2["realized_pnl_usd"], 0.0)

    def test_backfill_fill_cost_basis_replays_history_without_inventing(self):
        os.environ.pop("FOMO_API_BASE", None); os.environ.pop("FOMO_API_KEY", None)
        db.set_setting(self.conn, "mode", "paper")
        # Known history: buy 100 @ 1, sell 50 @ 0.80, buy 50 @ 3 (avg after = 2.0).
        db.paper_fill("MINT", "buy", 100, price=1.0, symbol="TST", sender="test", conn=self.conn)
        db.paper_fill("MINT", "sell", 50, price=0.80, sender="test", conn=self.conn)
        db.paper_fill("MINT", "buy", 50, price=3.0, sender="test", conn=self.conn)
        recorded = list(self.conn.execute("SELECT id, side, cost_basis_usd, realized_pnl_usd FROM paper_fills ORDER BY id"))
        # Simulate legacy rows: wipe the frozen columns, then replay.
        self.conn.execute("UPDATE paper_fills SET cost_basis_usd=NULL, realized_pnl_usd=NULL, cost_basis_source=NULL")
        n = db.backfill_fill_cost_basis(self.conn)
        self.assertEqual(n, 3)
        rows = list(self.conn.execute("SELECT side, qty, price, cost_basis_usd, realized_pnl_usd, cost_basis_source FROM paper_fills ORDER BY id"))
        self.assertEqual(rows[0]["side"], "buy")
        self.assertAlmostEqual(rows[0]["cost_basis_usd"], 1.0)
        self.assertIsNone(rows[0]["realized_pnl_usd"])
        self.assertAlmostEqual(rows[1]["cost_basis_usd"], 1.0)
        self.assertAlmostEqual(rows[1]["realized_pnl_usd"], -10.0)
        self.assertAlmostEqual(rows[2]["cost_basis_usd"], 2.0)  # (50*1 + 50*3)/100
        self.assertEqual({r["cost_basis_source"] for r in rows}, {"backfill_replay"})
        # Idempotent: already-filled rows are not overwritten (source stays backfill_replay, values unchanged).
        self.assertEqual(db.backfill_fill_cost_basis(self.conn), 0)
        # Adopted position: a sell with no earlier buy fill stays NULL (do not invent from positions.entry_price).
        self.conn.execute(
            "INSERT INTO positions(mint,symbol,status,entry_price,qty,opened_at,source) VALUES(?,?,?,?,?,?,?)",
            ("ADOPT","ADP","open", 5.0, 10, db.now_iso(), "adopted"))
        pid = self.conn.execute("SELECT id FROM positions WHERE mint='ADOPT'").fetchone()[0]
        self.conn.execute(
            "INSERT INTO paper_fills(ts,mint,side,qty,price,notional_usd,position_id,sender) VALUES(?,?,?,?,?,?,?,?)",
            (db.now_iso(), "ADOPT", "sell", 4, 4.0, 16.0, pid, "test"))
        self.assertEqual(db.backfill_fill_cost_basis(self.conn), 0)
        orphan = self.conn.execute("SELECT cost_basis_usd, realized_pnl_usd FROM paper_fills WHERE mint='ADOPT'").fetchone()
        self.assertIsNone(orphan["cost_basis_usd"])
        self.assertIsNone(orphan["realized_pnl_usd"])


# ---- Scanner price loop: prefer fresh helius_prices, else DexScreener ----
HELIUS_PRICES_DDL = """
CREATE TABLE IF NOT EXISTS helius_prices (
  mint TEXT NOT NULL,
  price_usd REAL NOT NULL,
  source TEXT,
  slot INTEGER,
  ts TEXT NOT NULL,
  liq_usd REAL,
  tracked_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_helius_prices_mint_ts ON helius_prices(mint, ts);
"""

WSOL = "So11111111111111111111111111111111111111112"


def _helius_ts(age_s):
    from datetime import datetime, timezone, timedelta
    return (datetime.now(timezone.utc) - timedelta(seconds=age_s)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _dex_pairs(mints, price="9.99"):
    return [{
        "chainId": "solana",
        "pairAddress": "P" + m,
        "baseToken": {"address": m, "symbol": "T"},
        "priceUsd": price,
        "liquidity": {"usd": 50000},
        "volume": {"h1": 1000, "m5": 100},
        "priceChange": {"h1": 1},
    } for m in mints]


class TestPriceLoopHelius(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "t.db")
        self._prev_db = db.DB_PATH
        db.DB_PATH = self.path
        db.init_db(self.path)
        self.conn = db.connect(self.path)
        scanner._helius_prices_missing_logged = False
        self.conn.execute(
            "INSERT INTO waiting_mints(mint,pool,added_at,state) VALUES(?,?,?,?)",
            ("MINTA", "POOLA", db.now_iso(), "waiting"),
        )
        self.fetched = []

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:
            pass
        db.DB_PATH = self._prev_db
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _create_helius(self):
        self.conn.executescript(HELIUS_PRICES_DDL)

    def _insert_helius(self, mint, price, age_s, source="helius:pumpswap|sol=raydium"):
        self.conn.execute(
            "INSERT INTO helius_prices(mint,price_usd,source,slot,ts,liq_usd,tracked_reason) "
            "VALUES(?,?,?,?,?,?,?)",
            (mint, price, source, 123, _helius_ts(age_s), 11111.0, "waiting"),
        )

    def _fetch(self, mints, batch=30, **kw):
        self.fetched.append(list(mints))
        return _dex_pairs(mints)

    def _latest(self, mint="MINTA"):
        return self.conn.execute(
            "SELECT * FROM prices WHERE mint=? ORDER BY id DESC LIMIT 1", (mint,)
        ).fetchone()

    def test_helius_price_max_age_s_default(self):
        self.assertEqual(db.get_setting(self.conn, "helius_price_max_age_s", float, None), 10.0)

    def test_fresh_helius_row_is_used(self):
        self._create_helius()
        self._insert_helius("MINTA", 0.1234, age_s=3)
        n = scanner.price_loop_once(self.conn, fetch=self._fetch)
        self.assertEqual(n, 1)
        self.assertEqual(self.fetched, [])  # DexScreener must not be called
        row = self._latest()
        self.assertAlmostEqual(row["price_usd"], 0.1234)
        self.assertEqual(row["source"], "helius")
        self.assertIsNone(row["liquidity_usd"])  # liquidity stays on DexScreener
        self.assertIn("helius", row["raw"])

    def test_stale_helius_row_falls_back(self):
        self._create_helius()
        self._insert_helius("MINTA", 0.1234, age_s=11)
        n = scanner.price_loop_once(self.conn, fetch=self._fetch)
        self.assertEqual(n, 1)
        self.assertEqual(self.fetched, [["MINTA"]])
        row = self._latest()
        self.assertAlmostEqual(float(row["price_usd"]), 9.99)
        self.assertEqual(row["source"], "dexscreener")

    def test_exactly_max_age_is_stale(self):
        """Age >= helius_price_max_age_s is not fresh (under 10s means age < 10)."""
        self._create_helius()
        self._insert_helius("MINTA", 0.1234, age_s=10.0)
        n = scanner.price_loop_once(self.conn, fetch=self._fetch)
        self.assertEqual(n, 1)
        self.assertEqual(self.fetched, [["MINTA"]])
        self.assertEqual(self._latest()["source"], "dexscreener")

    def test_missing_table_falls_back(self):
        n = scanner.price_loop_once(self.conn, fetch=self._fetch)
        self.assertEqual(n, 1)
        self.assertEqual(self.fetched, [["MINTA"]])
        row = self._latest()
        self.assertAlmostEqual(float(row["price_usd"]), 9.99)
        self.assertEqual(row["source"], "dexscreener")

    def test_empty_table_falls_back(self):
        self._create_helius()
        n = scanner.price_loop_once(self.conn, fetch=self._fetch)
        self.assertEqual(n, 1)
        self.assertEqual(self.fetched, [["MINTA"]])
        self.assertEqual(self._latest()["source"], "dexscreener")

    def test_wsol_never_uses_helius(self):
        self._create_helius()
        self.conn.execute(
            "INSERT INTO waiting_mints(mint,pool,added_at,state) VALUES(?,?,?,?)",
            (WSOL, "PSOL", db.now_iso(), "waiting"),
        )
        self._insert_helius(WSOL, 199.0, age_s=1)
        n = scanner.price_loop_once(self.conn, fetch=self._fetch)
        self.assertEqual(n, 2)
        wsol = self._latest(WSOL)
        self.assertAlmostEqual(float(wsol["price_usd"]), 9.99)
        self.assertEqual(wsol["source"], "dexscreener")
        self.assertIn(WSOL, self.fetched[0])



if __name__ == "__main__":
    unittest.main()
