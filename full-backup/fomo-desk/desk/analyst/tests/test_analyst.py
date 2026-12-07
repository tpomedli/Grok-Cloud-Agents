import tempfile
import unittest
from analyst import layers as L, score as SC, sources as S, social as SO
from analyst.redact import redact, redact_obj
from analyst.analyst import rate_limited, analyze
from types import SimpleNamespace
from analyst.state import State
from analyst.solana_util import pump_bonding_curve, b58decode, b58encode

SUP = 1_000_000_000


class ScoreTests(unittest.TestCase):
    def base(self, **kw):
        a = dict(volume_h1=25000, price_change_h1=0, unique_buys=80, unique_sells=10,
                 unique_buys_5m=10, unique_sells_5m=5)
        a.update(kw)
        return SC.compute_score(**a)

    def test_perfect(self):
        r = self.base()
        self.assertEqual(r["score"], 100); self.assertEqual(r["social_pts"], 0)

    def test_alive_clamp_and_half(self):
        self.assertEqual(self.base(volume_h1=12500)["alive"], 0.5)
        self.assertEqual(self.base(volume_h1=10**9)["alive"], 1.0)

    def test_organic_fallback(self):
        r = self.base(unique_buys=None, unique_sells=None, buys_h1=75)
        self.assertEqual(r["organic"], 0.5); self.assertEqual(r["sources"]["organic"], "dexscreener_fallback")

    def test_four_penalties_stack(self):
        r = self.base(unique_sells=81, bundled_count=3, curve_fill_s=599, fresh_ratio=0.5)
        self.assertAlmostEqual(r["organic"], 1 / 16)
        self.assertEqual(len(r["penalties"]), 4)

    def test_penalty_edges_not_triggered(self):
        r = self.base(unique_sells=80, bundled_count=2, curve_fill_s=600, fresh_ratio=0.49)
        self.assertEqual(r["organic"], 1.0)

    def test_flush(self):
        self.assertEqual(self.base(unique_buys_5m=10, unique_sells_5m=10)["flush"], 1.0)
        self.assertEqual(self.base(unique_buys_5m=10, unique_sells_5m=15)["flush"], 0.5)
        self.assertEqual(self.base(unique_buys_5m=10, unique_sells_5m=16)["flush"], 0.0)
        r = self.base(unique_buys_5m=None, unique_sells_5m=None, buys_m5=4, sells_m5=6)
        self.assertEqual(r["flush"], 0.5); self.assertEqual(r["sources"]["flush"], "dexscreener_m5")

    def test_chase(self):
        self.assertEqual(self.base(price_change_h1=100)["score"], 88)  # core 3.5 -> 87.5 -> 88
        self.assertEqual(self.base(price_change_h1=-50)["chase"], 0)
        self.assertEqual(self.base(price_change_h1=500)["score"], 75)

    def test_social_w(self):
        # spec literally: score = round(100*core/4 + w*social), w = 0.5
        r = self.base(price_change_h1=100, social=1.0)   # 87.5 + 0.5 = 88.0
        self.assertEqual(r["score"], 88); self.assertEqual(r["social_pts"], 0)
        r = self.base(price_change_h1=101, social=1.0)   # 87.375+0.5=87.875 -> 88 vs base 87
        self.assertEqual(r["score"], 88); self.assertEqual(r["social_pts"], 1)
        self.assertEqual(self.base(social=None)["w"], 0)

    def test_pass(self):
        self.assertTrue(SC.passes(70, 70, True))
        self.assertFalse(SC.passes(69, 70, True))
        self.assertFalse(SC.passes(100, 70, False))
        self.assertFalse(SC.passes(100, None, True))


class ChaseCapTests(unittest.TestCase):
    def test_h1_49_passes(self):
        ok, reason = SC.eval_chase_cap(49, 50)
        self.assertTrue(ok)
        self.assertIsNone(reason)

    def test_h1_51_rejects(self):
        ok, reason = SC.eval_chase_cap(51, 50)
        self.assertFalse(ok)
        self.assertEqual(reason, "chase h1 +51% > 50%")

    def test_missing_h1_is_not_a_reject(self):
        ok, reason = SC.eval_chase_cap(None, 50)
        self.assertTrue(ok)
        self.assertIsNone(reason)


class ChaseCapAnalyzeTests(unittest.TestCase):
    """Wire the cap through analyze(): 8/8 stays intact; social cannot override."""

    def _run(self, h1, dry_run=True):
        import analyst.analyst as A
        import analyst.layers as L

        class Desk:
            def __init__(self):
                self.acks = []; self.pubs = []; self.emits = []; self.pushes = []
            def ack(self, c): self.acks.append(c)
            def publish_brain(self, d): self.pubs.append(d)
            def emit_layer(self, m, r): self.emits.append(r)
            def push(self, *a, **k): self.pushes.append(a)
            def coin_url(self, m): return None
            def settings(self): return {"analyst_threshold": "80"}

        class St:
            def __init__(self):
                self.rejected = []
            def rejected_tonight(self, m): return False
            def reject(self, mint, reason, ts=None): self.rejected.append((mint, reason))
            def social_done(self, m): return False
            def social_count_last_hour(self, now=None): return 0
            def record_social(self, *a, **k): pass

        class FakeCtx:
            def __init__(self, c, rpc=None):
                self.c = c; self.errors = []; self.dex_fetched_at = 1000
            def dex_pair(self):
                pc = {} if h1 is _MISSING else {"h1": h1}
                return {"priceUsd": 0.00042, "liquidity": {"usd": 15000},
                        "volume": {"h1": 25000}, "priceChange": pc,
                        "txns": {"h1": {"buys": 150}, "m5": {"buys": 10, "sells": 5}}}
            def details(self):
                return {"uniqueBuys": 80, "uniqueSells": 10,
                        "uniqueBuys5m": 10, "uniqueSells5m": 5}
            def holders(self):
                return [], set()
            def rug(self):
                return None
            def supply(self):
                raise S.SourceError("unused")

        def fake_run(n, ctx, now_s=None):
            data = {}
            if n == 5:
                data = {"liq_now": 15000, "liq_at_scan": 14000, "lp_locked_pct": 100.0}
            return L._r(n, True, "ok", **data)

        social_calls = []
        def fake_social(mint, state, all_green):
            social_calls.append(all_green)
            return None, "skipped: test"

        orig = (A.run_layer, A.Context, A.get_social)
        A.run_layer, A.Context, A.get_social = fake_run, FakeCtx, fake_social
        try:
            desk, st = Desk(), St()
            d = A.analyze({"mint": "TESTCHASE", "pool": "P", "scanner_liq_usd": 14000},
                          desk, st, dry_run=dry_run)
            return d, desk, st, social_calls
        finally:
            A.run_layer, A.Context, A.get_social = orig

    def test_analyze_h1_49_passes(self):
        d, desk, st, social = self._run(49)
        self.assertTrue(d["all_green"])
        self.assertTrue(d["pass"])
        self.assertEqual(d["reason"], "pass")
        self.assertEqual(d["price_usd"], 0.00042)
        self.assertEqual(d["liquidity_usd"], 15000)

    def test_analyze_h1_51_rejects(self):
        d, desk, st, social = self._run(51)
        self.assertTrue(d["all_green"])  # 8/8 layers still green
        self.assertFalse(d["pass"])
        self.assertEqual(d["reason"], "chase h1 +51% > 50%")
        self.assertEqual(d["social_note"], "skipped: chase cap")
        self.assertEqual(social, [])  # social never runs, cannot override
        self.assertEqual(d["price_usd"], 0.00042)
        self.assertEqual(d["liquidity_usd"], 15000)

    def test_analyze_missing_h1_passes(self):
        d, desk, st, social = self._run(_MISSING)
        self.assertTrue(d["all_green"])
        self.assertTrue(d["pass"])
        self.assertEqual(d["reason"], "pass")
        self.assertEqual(d["price_usd"], 0.00042)
        self.assertEqual(d["liquidity_usd"], 15000)


_MISSING = object()


def H(owner, amt, acct=None):
    return {"account": acct or owner + "_ata", "owner": owner, "amount": amt}


class LayerTests(unittest.TestCase):
    def test_pending_1_3_red(self):
        for n in (1, 2, 3):
            r = L.eval_pending(n); self.assertFalse(r.ok); self.assertEqual(r.detail, "layer not configured")

    def test_scanner_l1_3_only_when_trusted(self):
        sl = {"layer1": {"status": "pass", "reason": "ok"}, "layer2": {"status": "pending"},
              "layer3": {"status": "fail", "reason": "x"}}
        self.assertFalse(L.eval_pending(1, sl, trust=False).ok)
        self.assertTrue(L.eval_pending(1, sl, trust=True).ok)
        self.assertEqual(L.eval_pending(2, sl, trust=True).detail, "layer not configured")
        self.assertFalse(L.eval_pending(3, sl, trust=True).ok)

    def test_top10(self):
        hs = [H("pool", 500_000_000), H("curve", 100_000_000)] + [H(f"w{i}", 25_000_000) for i in range(12)]
        r = L.eval_top10(SUP, hs, {"pool", "curve"})
        self.assertTrue(r.ok); self.assertEqual(r.data["pct"], 25.0)  # exactly 25 = ok
        hs.append(H("whale", 10_000_001))
        r = L.eval_top10(SUP, hs, {"pool", "curve"})
        self.assertTrue(r.ok)  # whale replaces a 2.5% wallet? no: 10,000,001 < 25M -> not in top 10
        hs.append(H("whale2", 30_000_000))
        r = L.eval_top10(SUP, hs, {"pool", "curve"})
        self.assertFalse(r.ok); self.assertEqual(r.detail, "top 10 hold 25.5%")

    def test_liquidity(self):
        mk = [{"pubkey": "P", "lp": {"lpLockedPct": 100}}]
        r = L.eval_liquidity(mk, "P", 6000, 10000); self.assertTrue(r.ok); self.assertEqual(r.detail, "100% burned")
        self.assertTrue(L.eval_liquidity([{"pubkey": "P", "lp": {"lpLockedPct": 99}}], "P", 10, 10).ok)
        r = L.eval_liquidity([{"pubkey": "P", "lp": {"lpLockedPct": 98.9}}], "P", 10, 10)
        self.assertFalse(r.ok); self.assertEqual(r.detail, "liquidity unlocked")
        self.assertTrue(L.eval_liquidity(mk, "P", 5000, 10000).ok)        # exactly -50% ok
        self.assertFalse(L.eval_liquidity(mk, "P", 4999, 10000).ok)
        self.assertFalse(L.eval_liquidity(mk, "OTHER", 10, 10).ok)        # must match Scanner's pool
        self.assertFalse(L.eval_liquidity(mk, "P", 10, None).ok)

    def test_pool_age(self):
        now = 1_000_000
        self.assertTrue(L.eval_pool_age((now - 600) * 1000, now).ok)
        r = L.eval_pool_age((now - 599) * 1000, now); self.assertFalse(r.ok); self.assertEqual(r.detail, "pool too young")

    def test_bundles_group_size(self):
        holders = {f"h{i}": 1_000_000 for i in range(5)}
        funders = {f"h{i}": "F" for i in range(4)}
        r = L.eval_bundles(SUP, holders, funders, [], False)
        self.assertTrue(r.ok); self.assertEqual(r.data["biggest_group"], 4); self.assertEqual(r.data["bundled_count"], 4)
        funders["h4"] = "h0"  # holder->holder edge joins the group -> 5
        r = L.eval_bundles(SUP, holders, funders, [], False)
        self.assertFalse(r.ok); self.assertEqual(r.data["biggest_group"], 5)

    def test_bundles_pct_and_key(self):
        holders = {"a": 100_000_000, "b": 50_000_000, "c": 900}
        funders = {"a": "F", "b": "F"}
        r = L.eval_bundles(SUP, holders, funders, [], False)
        self.assertTrue(r.ok); self.assertEqual(r.data["pct"], 15.0)  # exactly 15 ok
        nets = [{"currentHolding": 1}]
        self.assertTrue(L.eval_bundles(SUP, holders, funders, nets, False).ok)  # no key = 0 networks
        r = L.eval_bundles(SUP, holders, funders, nets, True)
        self.assertFalse(r.ok); self.assertEqual(r.data["insider_networks"], 1)

    def test_delegations(self):
        accts = [{"owner": f"o{i}", "amount": 1, "delegate": None, "delegatedAmount": 0} for i in range(90)]
        accts += [{"owner": f"d{i}", "amount": 1, "delegate": "D", "delegatedAmount": 1} for i in range(10)]
        r = L.eval_delegations(accts); self.assertTrue(r.ok)  # 10/100 = 10% not over
        accts.append({"owner": "d10", "amount": 1, "delegate": "D", "delegatedAmount": 1})
        r = L.eval_delegations(accts); self.assertFalse(r.ok); self.assertEqual(r.data["wallets"], 11)
        self.assertEqual(L.eval_delegations(accts[:90]).detail, "None")
        r = L.eval_delegations([], refused=True)
        self.assertFalse(r.ok); self.assertEqual(r.detail, "no data: delegations"); self.assertTrue(r.push)
        self.assertEqual(L.eval_delegations([]).detail, "no data: delegations")  # silent empty = refusal


class InfraTests(unittest.TestCase):
    def test_retry_3x_2s(self):
        calls, sleeps = [], []
        def bad():
            calls.append(1); raise S.SourceError("x")
        with self.assertRaises(S.SourceError):
            S.with_retry(bad, sleep=sleeps.append)
        self.assertEqual(len(calls), 3); self.assertEqual(sleeps, [2.0, 2.0])

    def test_reject_persist(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as f:
            s = State(f.name); s.reject("M", "L4", ts=1_000_000)
            self.assertTrue(State(f.name).rejected_tonight("M", ts=1_000_100))

    def test_social_gates(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as f:
            s = State(f.name)
            run = lambda m: {"social": 0.7, "shill_ring": True}
            self.assertIsNone(SO.get_social("A", s, False, run)[0])
            v, note = SO.get_social("A", s, True, run); self.assertEqual(v["value"], 0.7); self.assertTrue(v["shill_ring"])
            self.assertIsNone(SO.get_social("A", s, True, run)[0])  # once per coin
            for i in range(19):
                s.record_social(f"x{i}", 0.1)
            v, note = SO.get_social("B", s, True, run); self.assertIsNone(v); self.assertIn("20/h", note)

    def test_pda_and_b58(self):
        k = "CMmfK9KFjFRPgAEkixMpchNnA5zTz7xYdQkSSc8Upump"
        self.assertEqual(b58encode(b58decode(k)), k)
        self.assertEqual(len(b58decode(pump_bonding_curve(k))), 32)




class RedactAndRetryTests(unittest.TestCase):
    def test_redact_query_param_and_url(self):
        import os
        old_k, old_u = os.environ.get("HELIUS_API_KEY"), os.environ.get("SOLANA_RPC_URL")
        os.environ["HELIUS_API_KEY"] = "supersecretkeyvalue"
        os.environ["SOLANA_RPC_URL"] = "<REDACTED>"
        try:
            msg = "<REDACTED> failed https://example.invalid/?api-key=supersecretkeyvalue extra"
            out = redact(msg)
            self.assertNotIn("supersecretkeyvalue", out)
            self.assertIn("api-key=REDACTED", out)
            self.assertNotIn("SOLANA_RPC_URL=<REDACTED>", redact("SOLANA_RPC_URL=https://example.invalid/?api-key=supersecretkeyvalue"))
            self.assertNotIn("supersecretkeyvalue", redact_obj({"error": msg})["error"])
        finally:
            if old_k is None: os.environ.pop("HELIUS_API_KEY", None)
            else: os.environ["HELIUS_API_KEY"] = old_k
            if old_u is None: os.environ.pop("SOLANA_RPC_URL", None)
            else: os.environ["SOLANA_RPC_URL"] = old_u

    def test_rate_limited_backoff_min_2s(self):
        calls, sleeps = [], []
        def bad():
            calls.append(1)
            raise S.RateLimited("x")
        with self.assertRaises(S.RateLimited):
            S.with_retry(bad, sleep=sleeps.append)
        self.assertEqual(len(calls), 3)
        # 2s, then 4s (exponential), each at least RETRY_DELAY_S
        self.assertEqual(sleeps, [2.0, 4.0])

    def test_rate_limited_retry_after_honored(self):
        sleeps = []
        def bad():
            raise S.RateLimited("x", retry_after=3)
        with self.assertRaises(S.RateLimited):
            S.with_retry(bad, sleep=sleeps.append)
        self.assertEqual(sleeps, [3.0, 3.0])

    def test_http_200_body_with_429_digits_is_not_rate_limit(self):
        self.assertFalse(S._rate_limit_message('{"result":{"value":[{"amount":"429123"}]}}'))
        self.assertTrue(S._rate_limit_message("rate limit exceeded"))
        self.assertTrue(S._rate_limit_message("Too many requests"))

    def test_rate_limited_flag(self):
        self.assertTrue(rate_limited([{"data": {"rate_limited": True}}, {"data": {}}]))
        self.assertFalse(rate_limited([{"data": {"error": "no data"}}]))

    def test_analyze_429_does_not_reject_or_ack(self):
        # Build a fake layer path by stubbing run_layer via a tiny desk/state
        class Desk:
            def __init__(self):
                self.acks = []; self.pubs = []; self.emits = []; self.pushes = []
            def ack(self, c): self.acks.append(c)
            def publish_brain(self, d): self.pubs.append(d)
            def emit_layer(self, m, r): self.emits.append(r)
            def push(self, *a, **k): self.pushes.append(a)
            def coin_url(self, m): return None
            def settings(self): return {"analyst_threshold": "80"}
        class St:
            def rejected_tonight(self, m): return False
            def reject(self, *a, **k): raise AssertionError("should not reject")
            def social_done(self, m): return False
            def social_count_last_hour(self, now=None): return 0
            def record_social(self, *a, **k): pass
        import analyst.analyst as A
        import analyst.layers as layers

        def fake_run(n, ctx, now_s=None):
            if n in (1, 2, 3, 5, 6, 8):
                return L._r(n, True, "ok")
            return L._r(n, False, "no data: top10_holders (rate limited, will retry)", rate_limited=True)

        orig = A.run_layer
        A.run_layer = fake_run
        # Context will still try network on score/details; stub dex too
        orig_ctx = A.Context

        class FakeCtx:
            def __init__(self, c, rpc=None):
                self.c = c; self.errors = []
            def dex_pair(self):
                return {"volume": {"h1": 0}, "priceChange": {"h1": 0}, "txns": {"h1": {}, "m5": {}}}
            def details(self):
                return None
        A.Context = FakeCtx
        try:
            desk, st = Desk(), St()
            d = A.analyze({"mint": "M", "pool": "P", "scanner_liq_usd": 1}, desk, st, dry_run=False)
            self.assertTrue(d["retry_later"])
            self.assertFalse(d["pass"])
            self.assertEqual(desk.acks, [])
            self.assertEqual(desk.pubs, [])
        finally:
            A.run_layer = orig
            A.Context = orig_ctx

    def test_analyze_definitive_red_despite_429(self):
        class Desk:
            def __init__(self):
                self.acks = []; self.pubs = []; self.emits = []; self.pushes = []
            def ack(self, c): self.acks.append(c)
            def publish_brain(self, d): self.pubs.append(d)
            def emit_layer(self, m, r): self.emits.append(r)
            def push(self, *a, **k): self.pushes.append(a)
            def coin_url(self, m): return None
            def settings(self): return {"analyst_threshold": "80"}
        class St:
            def __init__(self): self.rejected = []
            def rejected_tonight(self, m): return False
            def reject(self, mint, reason, ts=None): self.rejected.append((mint, reason))
        import analyst.analyst as A
        import analyst.layers as L
        def fake_run(n, ctx, now_s=None):
            if n == 4:
                return L._r(n, False, "top 10 hold 52.31%", pct=52.31)
            if n == 7:
                return L._r(n, False, "no data: bundles_insiders (rate limited, will retry)", rate_limited=True)
            return L._r(n, True, "ok")
        orig, orig_ctx = A.run_layer, A.Context
        class FakeCtx:
            def __init__(self, c, rpc=None):
                self.c = c; self.errors = []
            def dex_pair(self):
                return {"volume": {"h1": 0}, "priceChange": {"h1": 0}, "txns": {"h1": {}, "m5": {}}}
            def details(self):
                return None
            def holders(self):
                return [], set()
        A.run_layer, A.Context = fake_run, FakeCtx
        try:
            desk, st = Desk(), St()
            d = A.analyze({"mint": "M2", "pool": "P", "scanner_liq_usd": 1}, desk, st, dry_run=False)
            self.assertFalse(d["retry_later"])
            self.assertFalse(d["pass"])
            self.assertTrue(d["reason"].startswith("L4"))
            self.assertEqual(len(desk.acks), 1)
            self.assertEqual(len(desk.pubs), 1)
            self.assertEqual(st.rejected[0][0], "M2")
        finally:
            A.run_layer, A.Context = orig, orig_ctx



if __name__ == "__main__":
    unittest.main()
