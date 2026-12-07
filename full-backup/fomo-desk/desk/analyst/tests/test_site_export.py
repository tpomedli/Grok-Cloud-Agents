import json
import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ["ANALYST_NO_SECRETS"] = "1"
from analyst import site_export as SE  # noqa: E402

MINT = "6B5X3keXJ4J8LLvswa2mbqMhrRDbt85Jo88sbB6apump"


def dec(**kw):
    d = {"mint": MINT, "symbol": "X", "pass": False, "reason": "L4 top10 too high", "ts": 1.0, "green": 3,
         "score": None, "social": None, "coin_url": "https://x/coin/" + MINT}
    d.update(kw)
    return d


class SiteExport(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "netlify.toml").write_text("t")
        self._old = (SE.SITE_DIR, SE.PUBLIC, SE.DECISIONS, SE.SUMMARY, SE.STATE_FILE, SE.DEPLOY_ENV)
        SE.SITE_DIR = self.tmp; SE.PUBLIC = self.tmp / "public"; SE.DECISIONS = SE.PUBLIC / "decisions"
        SE.SUMMARY = SE.PUBLIC / "decisions-summary.json"; SE.STATE_FILE = self.tmp / "state.json"
        SE.DEPLOY_ENV = self.tmp / "deploy.env"

    def tearDown(self):
        (SE.SITE_DIR, SE.PUBLIC, SE.DECISIONS, SE.SUMMARY, SE.STATE_FILE, SE.DEPLOY_ENV) = self._old

    def test_writes_decision_and_summary(self):
        self.assertTrue(SE.export_decision(dec()))
        self.assertTrue((SE.DECISIONS / f"{MINT}.json").exists())
        s = json.loads(SE.SUMMARY.read_text())
        self.assertEqual((s["decisions"], s["rejects"], s["passes"]), (1, 1, 0))
        self.assertNotIn("generated_at", s)

    def test_idempotent_no_change(self):
        SE.export_decision(dec())
        self.assertFalse(SE.export_decision(dec()))

    def test_retry_later_and_dryrun_not_exported(self):
        self.assertFalse(SE.export_decision(dec(retry_later=True)))
        self.assertFalse(SE.export_decision(dec(dry_run=True)))
        self.assertFalse(list(SE.DECISIONS.glob("*.json")) if SE.DECISIONS.exists() else [])

    def test_dryrun_file(self):
        self.assertTrue(SE.export_dryrun(dec(dry_run=True)))
        self.assertTrue((SE.PUBLIC / f"dryrun-{MINT}.json").exists())

    def test_bad_mint_rejected(self):
        self.assertFalse(SE.export_decision(dec(mint="../../etc/passwd")))

    def test_secrets_are_redacted_or_blocked(self):
        os.environ["HELIUS_API_KEY"] = "abcdef1234567890SECRET"
        try:
            SE.export_decision(dec(reason="rpc https:<REDACTED> failed"))
            txt = (SE.DECISIONS / f"{MINT}.json").read_text()
            self.assertNotIn("abcdef1234567890SECRET", txt)
            self.assertNotIn("api-key=abcdef", txt)
            with self.assertRaises(SE.LeakError):
                SE._check_leak("leak abcdef1234567890SECRET")
        finally:
            os.environ.pop("HELIUS_API_KEY")

    def test_leftover_site_password_blocked(self):
        os.environ["ANALYST_SITE_PASSWORD"] = "hunter2hunter2hunter2"
        try:
            with self.assertRaises(SE.LeakError):
                SE._check_leak("x hunter2hunter2hunter2")
            self.assertFalse(SE.export_decision(dec(reason="hunter2hunter2hunter2")) and
                             "hunter2" in (SE.DECISIONS / f"{MINT}.json").read_text())
        finally:
            os.environ.pop("ANALYST_SITE_PASSWORD", None)

    def test_deploy_due_rules(self):
        SE.export_decision(dec())
        self.assertEqual(SE.deploy_due()[1], "no deploy credential")
        SE.DEPLOY_ENV.write_text("NETLIFY_MCP_PROXY_PATH=https://x/proxy/abc\n")
        self.assertEqual(SE.deploy_due(), (True, "changed"))
        SE._save_state(last_attempt_ts=time.time())
        self.assertEqual(SE.deploy_due()[1], "throttled")
        SE._save_state(last_attempt_ts=0, deployed_hash=SE.tree_hash())
        self.assertEqual(SE.deploy_due()[1], "unchanged")
        SE.export_decision(dec(mint="So11111111111111111111111111111111111111112"))
        self.assertEqual(SE.deploy_due(), (True, "changed"))

    def test_deploy_allowed_without_gate(self):
        SE.export_decision(dec())
        SE.DEPLOY_ENV.write_text("NETLIFY_MCP_PROXY_PATH=https://x/proxy/abc\n")
        self.assertFalse((self.tmp / "netlify" / "edge-functions" / "gate.ts").exists())
        self.assertEqual(SE.deploy_due(), (True, "changed"))


if __name__ == "__main__":
    unittest.main()
