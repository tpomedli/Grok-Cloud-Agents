import unittest
from analyst import executor_fields as XF
from analyst.analyst import analyze
from analyst import layers as L

MINT = "6B5X3keXJ4J8LLvswa2mbqMhrRDbt85Jo88sbB6apump"
CREATOR = "Creator11111111111111111111111111111111111"


def layers(liq_now=10000, liq_at_scan=20000):
    out = []
    for n in range(1, 9):
        data = {}
        if n == 5:
            data = {"liq_now": liq_now, "liq_at_scan": liq_at_scan, "lp_locked_pct": 100.0, "drop_pct": 50.0}
        out.append({"layer": n, "ok": True, "detail": "ok", "data": data, "push": False})
    return out


class Ctx:
    def __init__(self, pair=None, rug=None, details=None, fetched_at=1_800_000_000.0):
        self.mint = MINT
        self.pool = "POOL"
        self.dex_fetched_at = fetched_at
        self._pair, self._rug, self._details = pair, rug, details

    def dex_pair(self):
        return self._pair

    def rug(self):
        if isinstance(self._rug, Exception):
            raise self._rug
        return self._rug

    def details(self):
        return self._details


class ExecutorFieldTests(unittest.TestCase):
    def test_iso_utc_format(self):
        self.assertEqual(XF.iso_utc(1_800_000_000), "2027-01-15T08:00:00Z")

    def test_price_and_liq_copied(self):
        pair = {"priceUsd": "0.00042", "liquidity": {"usd": 11111}, "pairAddress": "POOL"}
        d = XF.gather(Ctx(pair=pair), {"mint": MINT, "scanner_liq_usd": 20000, "price_usd": 9},
                      layers(12345, 20000), now=1_800_000_000, balance_fn=lambda *a, **k: 1)
        self.assertEqual(d["price_usd"], 0.00042)
        self.assertEqual(d["price_ts"], "2027-01-15T08:00:00Z")  # from ctx.dex_fetched_at, ISO UTC Z
        self.assertEqual(d["price_ts_format"], "iso_utc_z")
        self.assertEqual(d["liquidity_usd"], 12345)              # layer 5 liq_now, not pair
        self.assertEqual(d["scanner_liq_usd"], 20000)

    def test_liq_fallback_when_layer5_missing(self):
        pair = {"priceUsd": 1.5, "liquidity": {"usd": 77}}
        d = XF.gather(Ctx(pair=pair), {"mint": MINT, "scanner_liq_usd": 88},
                      [{"layer": 5, "ok": False, "data": {}}], now=1, balance_fn=lambda *a, **k: None)
        self.assertEqual(d["liquidity_usd"], 77)
        self.assertEqual(d["scanner_liq_usd"], 88)

    def test_creator_from_rugcheck(self):
        d = XF.gather(Ctx(rug={"creator": CREATOR, "risks": []}), {"mint": MINT}, layers(),
                      balance_fn=lambda o, m, **k: 12.5)
        self.assertEqual(d["creator"], CREATOR)
        self.assertEqual(d["creator_balance"], 12.5)
        self.assertTrue(d["creator_balance_ts"].endswith("Z"))

    def test_creator_missing_is_null_no_rpc(self):
        calls = []
        d = XF.gather(Ctx(rug={}), {"mint": MINT}, layers(),
                      balance_fn=lambda *a, **k: calls.append(1) or 0)
        self.assertIsNone(d["creator"]); self.assertIsNone(d["creator_balance"])
        self.assertIsNone(d["creator_balance_ts"]); self.assertEqual(calls, [])

    def test_balance_zero_is_real_empty_not_error(self):
        d = XF.gather(Ctx(rug={"creator": CREATOR}), {"mint": MINT}, layers(),
                      balance_fn=lambda *a, **k: 0.0)
        self.assertEqual(d["creator_balance"], 0.0)
        self.assertIsNotNone(d["creator_balance_ts"])

    def test_balance_429_is_none_not_zero(self):
        def boom(*a, **k):
            raise RuntimeError("429 Too Many Requests")
        d = XF.gather(Ctx(rug={"creator": CREATOR}), {"mint": MINT}, layers(), balance_fn=boom)
        self.assertIsNone(d["creator_balance"])
        self.assertIsNone(d["creator_balance_ts"])

    def test_fallback_empty_accounts_is_zero(self):
        class Rpc:
            def call(self, method, params):
                self.method, self.params = method, params
                return {"value": []}
        self.assertEqual(XF._rpc_token_balance_fallback(CREATOR, MINT, rpc=Rpc()), 0.0)

    def test_fallback_sums_ui_amount(self):
        class Rpc:
            def call(self, method, params):
                return {"value": [
                    {"account": {"data": {"parsed": {"info": {"tokenAmount": {"uiAmountString": "1.5"}}}}}},
                    {"account": {"data": {"parsed": {"info": {"tokenAmount": {"uiAmount": 2.25}}}}}},
                ]}
        self.assertEqual(XF._rpc_token_balance_fallback(CREATOR, MINT, rpc=Rpc()), 3.75)

    def test_warnings_from_fomo(self):
        tw = XF.extract_token_warnings({"tokenWarnings": {"buying": True, "selling": False, "disableSelling": True}}, None)
        self.assertEqual(tw["source"], "fomo_coin")
        self.assertTrue(tw["disableSelling"]); self.assertFalse(tw["selling"])

    def test_warnings_from_rugcheck_risks(self):
        tw = XF.extract_token_warnings(None, {"risks": [{"name": "Rug", "level": "warn", "score": 1}]})
        self.assertEqual(tw["source"], "rugcheck_risks")
        self.assertIsNone(tw["buying"]); self.assertIsNone(tw["selling"]); self.assertIsNone(tw["disableSelling"])
        self.assertEqual(tw["risks"][0]["name"], "Rug")

    def test_warnings_null_without_source(self):
        self.assertIsNone(XF.extract_token_warnings(None, None))
        self.assertIsNone(XF.extract_token_warnings({}, {}))  # no risks key

    def test_coin_url_placeholder_without_authoritative_base(self):
        class Links:
            FOMO_BASE_URL = "https://TODO-fomo-base-url.invalid"
            COIN_PATH = "/coin/{mint}"
            def coin_url(self, mint):
                return self.FOMO_BASE_URL + self.COIN_PATH.format(mint=mint)
        class Desk:
            links = Links()
            def settings(self): return {}
        url = XF.coin_url(MINT, desk=Desk(), env={}, settings={})
        self.assertTrue(XF.coin_url_is_placeholder(url))
        self.assertIn(MINT, url)

    def test_coin_url_uses_desk_base_from_settings(self):
        url = XF.coin_url(MINT, env={}, settings={"fomo_base_url": "https://fomo-desk.netlify.app/"})
        self.assertEqual(url, f"https://fomo-desk.netlify.app/coin/{MINT}")
        self.assertNotIn("savipwm", url)

    def test_coin_url_falls_back_to_links_py_without_base(self):
        url = XF.coin_url(MINT, env={}, settings={})
        self.assertEqual(url, f"https://fomo.family/coin?address={MINT}&chainId=1399811149&source=share_link")

    def test_analyze_includes_keys_without_rpc_when_no_creator(self):
        class Desk:
            def __init__(self):
                self.acks = []; self.pubs = []; self.emits = []; self.pushes = []
            def ack(self, c): self.acks.append(c)
            def publish_brain(self, d): self.pubs.append(d)
            def emit_layer(self, m, r): self.emits.append(r)
            def push(self, *a, **k): self.pushes.append(a)
            def coin_url(self, m): return f"https://TODO-fomo-base-url.invalid/coin/{m}"
            def settings(self): return {"analyst_threshold": "80"}
        class St:
            def rejected_tonight(self, m): return False
            def reject(self, *a, **k): pass
        import analyst.analyst as A
        orig, orig_ctx = A.run_layer, A.Context
        class FakeCtx:
            def __init__(self, c, rpc=None):
                self.c = c; self.errors = []; self.mint = c["mint"]; self.dex_fetched_at = 1_800_000_000
            def dex_pair(self):
                return {"priceUsd": "0.01", "volume": {"h1": 0}, "priceChange": {"h1": 0},
                        "txns": {"h1": {}, "m5": {}}, "liquidity": {"usd": 9}}
            def details(self): return None
            def rug(self): return {"creator": None}
            def holders(self): return [], set()
        def fake_run(n, ctx, now_s=None):
            data = {"liq_now": 50, "liq_at_scan": 100} if n == 5 else {}
            return L._r(n, False if n == 4 else True, "x" if n == 4 else "ok", **data)
        A.run_layer, A.Context = fake_run, FakeCtx
        try:
            d = A.analyze({"mint": MINT, "pool": "P", "scanner_liq_usd": 100, "symbol": "T"},
                          Desk(), St(), dry_run=True)
            for k in ("price_usd", "price_ts", "liquidity_usd", "scanner_liq_usd",
                      "creator", "creator_balance", "creator_balance_ts", "token_warnings", "coin_url"):
                self.assertIn(k, d)
            self.assertEqual(d["price_usd"], 0.01)
            self.assertEqual(d["price_ts"], "2027-01-15T08:00:00Z")
            self.assertEqual(d["liquidity_usd"], 50)
            self.assertEqual(d["scanner_liq_usd"], 100)
            self.assertIsNone(d["creator"])
            self.assertIn(MINT, d["coin_url"])
        finally:
            A.run_layer, A.Context = orig, orig_ctx


if __name__ == "__main__":
    unittest.main()
