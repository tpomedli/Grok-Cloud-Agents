import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from analyst import social_engine as E
from analyst import social as GATE
from analyst.state import State

MINT = "CMmfK9KFjFRPgAEkixMpchNnA5zTz7xYdQkSSc8Upump"
NOW = 1_800_000_000.0
CFG = E.load_cfg(env={}, settings={})
DAY = 86400


def post(i, text=None, followers=5000, age_days=400, t=None, verified=False, urls=None, author=None):
    return {"id": str(i), "text": text if text is not None else f"unique take number {i} about {MINT} flipping soon {i*7}",
            "author_id": author or f"a{i}", "username": author or f"user{i}",
            "created_at": NOW - (t if t is not None else i * 120), "followers": followers,
            "account_created_at": NOW - age_days * DAY, "verified": verified, "urls": urls or []}


def norm(ps):
    return [E.normalize_post(p) for p in ps]


def analyze(ps, **kw):
    return E.analyze_posts(norm(ps), MINT, CFG, now=NOW, **kw)


class FactorTests(unittest.TestCase):
    def test_organic_spread(self):
        topics = ["gm degens this one is cooking", "chart looks clean imo", "dev doxxed and active", "bought a bag earlier",
                  "community is growing fast", "lp burned checked on rug", "volume picking up nicely", "new ath incoming maybe"]
        ps = [post(i, f"{topics[i % 8]} {MINT} #{i}", followers=200 * (i + 1) ** 2, verified=(i % 9 == 0)) for i in range(40)]
        r = analyze(ps)
        self.assertFalse(r["shill_ring"])
        self.assertEqual(r["unique_authors"], 40)
        self.assertEqual(r["factors"]["b"], 1.0)
        self.assertEqual(r["factors"]["x"], 1.0)
        self.assertEqual(r["factors"]["v"], round(min(1, (40 / 2) / 30), 4))
        self.assertGreater(r["factors"]["c"], 0.4)
        self.assertEqual(r["factors"]["smart"], 0.0)       # empty smart list -> 0
        self.assertGreater(r["social"], 0.6)
        self.assertEqual(len(r["sample_post_ids"]), 5)

    def test_credibility_log_scaling(self):
        lo = analyze([post(1, followers=10, age_days=1)])["factors"]["c"]
        hi = analyze([post(1, followers=100000, age_days=365, verified=True)])["factors"]["c"]
        mid = analyze([post(1, followers=1000, age_days=365)])["factors"]["c"]
        self.assertLess(lo, mid); self.assertLess(mid, hi); self.assertAlmostEqual(hi, 1.0)
        # log scale: 1k followers is already 0.6 of the follower score
        self.assertAlmostEqual(mid, 0.5 * (3.0004 / 5.0) + 0.3, places=2)

    def test_smart_hits(self):
        ps = [post(i) for i in range(4)]
        r = analyze(ps, smart={"user0", "user1", "nobody"})
        self.assertAlmostEqual(r["factors"]["smart"], 2 / 3, places=3)
        self.assertEqual(r["smart_hits"], ["user0", "user1"])

    def test_retweets_dupes_and_window(self):
        a = post(1); rt = post(2); rt["text"] = "RT @x: hi " + MINT
        old = post(3, t=3 * 3600); dup = post(1)
        r = analyze([a, rt, old, dup])
        self.assertEqual(r["n_posts"], 1)

    def test_weights_normalized(self):
        cfg = {**CFG, "social_w_v": 1, "social_w_b": 0, "social_w_c": 0, "social_w_x": 0, "social_w_smart": 0}
        r = E.analyze_posts(norm([post(i) for i in range(60)]), MINT, cfg, now=NOW)
        self.assertEqual(r["social"], r["factors"]["v"])

    def test_empty_result(self):
        r = analyze([])
        self.assertEqual(r["social"], 0.0); self.assertFalse(r["shill_ring"]); self.assertEqual(r["reason"], "no_posts")


class RingTests(unittest.TestCase):
    def test_dup_ring(self):
        tmpl = "🚀 $SHILL 100x guaranteed ape now before it pumps send it to the moon %s " % MINT
        ps = [post(i, tmpl + f"wallet{i%2}", followers=3000) for i in range(20)]
        r = analyze(ps)
        self.assertTrue(r["shill_ring"]); self.assertIn("dup", r["ring"]["rules"])
        self.assertLessEqual(r["social"], CFG["social_ring_cap"])

    def test_burner_burst(self):
        ps = [post(i, f"completely different words {i} {'abc'*i} token {MINT} line{i*13}", followers=3, age_days=1, t=60 + i * 20)
              for i in range(12)]
        r = analyze(ps)
        self.assertTrue(r["shill_ring"]); self.assertIn("burst", r["ring"]["rules"])

    def test_burner_spread_out_not_burst(self):
        ps = [post(i, f"distinct words {i} {'q'*i} {MINT} z{i*17}", followers=3, age_days=1, t=i * 1500) for i in range(5)]
        self.assertFalse(analyze(ps)["shill_ring"])

    def test_same_link(self):
        ps = [post(i, f"alpha {i} {'w'*i} {MINT} k{i*19}", urls=["https://scam.example/claim?ref=%d" % i]) for i in range(8)]
        r = analyze(ps)
        self.assertTrue(r["shill_ring"]); self.assertIn("links", r["ring"]["rules"])

    def test_allowlisted_links_ok(self):
        ps = [post(i, f"alpha {i} {'w'*i} {MINT} k{i*19}", urls=[f"https://pump.fun/coin/{MINT}"]) for i in range(8)]
        self.assertFalse(analyze(ps)["shill_ring"])

    def test_small_sample_never_ring(self):
        tmpl = "same same same same same same " + MINT
        self.assertFalse(analyze([post(i, tmpl) for i in range(3)])["shill_ring"])


class ImpostorTests(unittest.TestCase):
    def test_ticker_only(self):
        ps = [post(i, f"$PUMP is the next big thing {i} {'z'*i} cashtag only k{i*31}") for i in range(10)]
        r = analyze(ps)
        self.assertEqual(r["factors"]["x"], 0.0); self.assertTrue(r["impostor_suspected"])
        self.assertLessEqual(r["social"], CFG["social_impostor_cap"])
        self.assertIn("impostor_ticker", r["reason"])

    def test_mixed_share(self):
        ps = [post(i, (f"{MINT} " if i < 3 else "$TICK ") + f"w{i} {'y'*i}") for i in range(10)]
        self.assertAlmostEqual(analyze(ps)["factors"]["x"], 0.3)


class QueryTests(unittest.TestCase):
    def test_query(self):
        q = E.build_query(MINT, "PUMPCHAN", "Pump Chan")
        self.assertIn(f'"{MINT}"', q); self.assertIn("$PUMPCHAN", q); self.assertIn('"Pump Chan"', q); self.assertIn("-is:retweet", q)
        self.assertNotIn("$", E.build_query(MINT, "1", None))
        self.assertLess(len(q), 512)

    def test_parse_x(self):
        j = {"data": [{"id": "1", "text": "hi", "author_id": "u1", "created_at": "2026-11-26T10:00:00Z",
                       "entities": {"urls": [{"expanded_url": "https://a.b/c"}]}},
                      {"id": "2", "text": "rt", "author_id": "u1", "referenced_tweets": [{"type": "retweeted"}]}],
             "includes": {"users": [{"id": "u1", "username": "Bob", "created_at": "2020-01-01T00:00:00Z",
                                     "verified": True, "public_metrics": {"followers_count": 42}}]}, "meta": {"next_token": "n"}}
        ps, nxt = E.parse_x_response(j)
        n = [E.normalize_post(p) for p in ps]
        self.assertEqual(nxt, "n"); self.assertEqual(n[0]["followers"], 42); self.assertTrue(n[1]["is_retweet"])
        self.assertEqual(n[0]["username"], "bob"); self.assertEqual(n[0]["urls"], ["https://a.b/c"])


class PlanTests(unittest.TestCase):
    def test_no_creds_plan_c(self):
        r = E.run(MINT, env={}, cfg=CFG)
        self.assertIsNone(r["social"]); self.assertFalse(r["shill_ring"]); self.assertEqual(r["plan"], "C")

    def test_forced_plan_without_creds_falls_back(self):
        cfg = {**CFG, "social_plan": "A"}
        self.assertEqual(E.select_plan(cfg, {})[0], "C")
        self.assertEqual(E.select_plan({**CFG, "social_plan": "B"}, {})[0], "C")
        self.assertEqual(E.select_plan({**CFG, "social_plan": "C"}, {"SOCIAL_WEBHOOK_URL": "http://x"})[0], "C")

    def test_auto_order(self):
        self.assertEqual(E.select_plan(CFG, {"SOCIAL_WEBHOOK_URL": "u", "X_BEARER_TOKEN": "t"})[0], "A")
        self.assertEqual(E.select_plan(CFG, {"X_BEARER_TOKEN": "t"})[0], "B")
        self.assertEqual(E.select_plan(CFG, {"SOCIAL_BRIDGE": "1"})[0], "B")

    def test_plan_a_end_to_end(self):
        ps = [post(i) for i in range(10)]
        r = E.run(MINT, env={"SOCIAL_WEBHOOK_URL": "http://h"}, cfg=CFG, meta={"mint": MINT, "symbol": "T", "name": "Tok"},
                  fetchers={"A": lambda *a, **k: ps}, smart=set(), now=NOW)
        self.assertEqual(r["plan"], "A"); self.assertIsNotNone(r["social"]); self.assertIn("factors", r)

    def test_timeout_is_null_not_error(self):
        cfg = {**CFG, "social_deadline_s": 0.3}
        r = E.run(MINT, env={"SOCIAL_WEBHOOK_URL": "http://h"}, cfg=cfg, meta={"mint": MINT},
                  fetchers={"A": lambda *a, **k: time.sleep(5)})
        self.assertIsNone(r["social"]); self.assertEqual(r["reason"], "timeout"); self.assertFalse(r["shill_ring"])

    def test_429_is_null(self):
        def f(*a, **k): raise E.RateLimited("x")
        r = E.run(MINT, env={"X_BEARER_TOKEN": "t"}, cfg=CFG, meta={"mint": MINT}, fetchers={"B": f})
        self.assertIsNone(r["social"]); self.assertEqual(r["reason"], "rate_limited")

    def test_unexpected_exception_never_raises(self):
        def f(*a, **k): raise ValueError("boom with secret-token")
        r = E.run(MINT, env={"SOCIAL_WEBHOOK_URL": "http://h"}, cfg=CFG, meta={"mint": MINT}, fetchers={"A": f})
        self.assertIsNone(r["social"]); self.assertEqual(r["reason"], "error: ValueError")

    def test_http_429_via_session(self):
        class R:
            status_code = 429
        class S:
            def get(self, *a, **k): return R()
        with self.assertRaises(E.RateLimited):
            E.fetch_x_api("t", "q", "s", CFG, time.time() + 30, session=S())

    def test_bridge(self):
        with tempfile.TemporaryDirectory() as d:
            meta = {"mint": MINT, "window_h": 2}
            with self.assertRaises(E.FetchError):
                E.fetch_bridge(meta, "q", "s", CFG, time.time() + 30, wait_s=0.2, bdir=d, poll=0.05)
            self.assertTrue((Path(d) / "requests" / f"{MINT}.json").exists())
            (Path(d) / "responses" / f"{MINT}.json").write_text(json.dumps({"posts": [post(1)]}))
            self.assertEqual(len(E.fetch_bridge(meta, "q", "s", CFG, time.time() + 30, wait_s=1, bdir=d)), 1)

    def test_cfg_precedence(self):
        c = E.load_cfg(env={"SOCIAL_W_V": "0.9"}, settings={"social_w_v": "0.1", "social_w_b": "0.7"})
        self.assertEqual(c["social_w_v"], 0.9); self.assertEqual(c["social_w_b"], 0.7)
        self.assertEqual(E.load_cfg(env={"SOCIAL_PLAN": "b"}, settings={})["social_plan"], "B")


class CliAndGateTests(unittest.TestCase):
    def test_cli_no_creds_emits_plan_c_json(self):
        env = {k: v for k, v in os.environ.items() if k not in ("XAI_API_KEY", "X_BEARER_TOKEN", "SOCIAL_WEBHOOK_URL", "SOCIAL_BRIDGE")}
        env["ANALYST_NO_SECRETS"] = "1"
        p = subprocess.run([sys.executable, str(E.C.DESK_DIR / "social.py"), MINT], capture_output=True, text=True, env=env, timeout=60)
        j = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertIsNone(j["social"]); self.assertFalse(j["shill_ring"]); self.assertEqual(j["plan"], "C")

    def test_gate_plan_c_does_not_consume_budget(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as f:
            s = State(f.name)
            v, note = GATE.get_social("M", s, True, lambda m: {"social": None, "shill_ring": False, "plan": "C", "reason": "x"})
            self.assertIsNone(v["value"]); self.assertFalse(s.social_done("M")); self.assertIn("plan C", note)

    def test_gate_extras_passthrough_and_ring(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as f:
            s = State(f.name)
            v, note = GATE.get_social("M", s, True, lambda m: {"social": 0.12, "shill_ring": True, "plan": "A", "factors": {"v": 1}})
            self.assertTrue(v["shill_ring"]); self.assertEqual(v["detail"]["plan"], "A"); self.assertTrue(s.social_done("M"))


if __name__ == "__main__":
    unittest.main()
