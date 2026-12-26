import hashlib
import json
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import outcome_sites as sites


SHA = "a" * 40
LOG = "dist/\x1b[2massets/index-xyz.js 10KB\ndist/assets/index-abc.css 4KB"


class LiveChecks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = self.root / "sites"
        self.cache.mkdir()

    def test_first_sighting_failure_recovery_and_replay(self):
        def event(sha, fingerprint, ok, stamp):
            return sites.observe(self.cache, "project", "dev", stamp,
                                 (sha * 40, fingerprint, ok, "https://example.org"))
        first = event("a", "bundle1", True, 10)
        repeat = event("a", "bundle1", True, 11)
        self.assertEqual(first["kind"], "observed")
        self.assertEqual(repeat["kind"], "observed")
        self.assertNotEqual(first["id"], repeat["id"])
        self.assertEqual(event("b", "bundle1", True, 12)["kind"], "observed")
        self.assertEqual(event("c", "bundle2", False, 13)["kind"], "failed")
        self.assertEqual(event("c", "bundle2", True, 14)["kind"], "verified")
        self.assertEqual(event("a", "bundle1", True, 15)["kind"], "observed")

    @patch.object(sites, "execute", return_value=LOG)
    def test_both_live_hosts_must_match_deployed_assets(self, _):
        jobs = {name: dict(id=1, head_sha=SHA) for name in sites.SITES}
        probes = {name: dict(ok=True, assets=list(sites.assets(LOG))) for name in sites.SITES}
        def result():
            return sites.check_arc(jobs, ["production-a", "production-b"], probes)
        self.assertTrue(result()[2])
        probes["production-b"]["ok"] = False
        self.assertFalse(result()[2])
        jobs["production-a"]["head_sha"] = "b" * 40
        self.assertRaises(sites.Gap, result)
        jobs["production-a"]["head_sha"] = SHA
        probes["production-a"]["assets"] = []
        self.assertRaises(sites.Gap, result)
        self.assertRaises(sites.Gap, sites.assets, LOG.splitlines()[0])

    @patch.object(sites.time, "time", return_value=50000)
    @patch.object(sites, "check_paper")
    def test_private_probe_records_scan_time_or_access_gap(self, probe, _):
        config = self.root / "output" / "delivery-metrics" / "paper-site.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps(dict(repo="owner/project")))
        probe.return_value = (SHA, "code", True, "https://example.org")
        def scan(until):
            return sites.collect(self.root, {"owner/project": "project"}, 1, until, self.cache)
        self.assertEqual(scan(2)[0], [])
        probe.assert_not_called()
        rows, gaps = scan(50000)
        self.assertEqual((gaps, rows[0]["time"], rows[0]["kind"]), ([], 49999, "observed"))
        probe.side_effect = OSError("private details")
        rows, gaps = scan(50000)
        self.assertEqual(rows, [])
        self.assertIn("Fly access", gaps[0])
        self.assertNotIn("private details", gaps[0])

    def test_mismatched_source_cannot_run_and_stale_quotes_fail(self):
        folder = self.root / "runtime" / "reports"
        folder.mkdir(parents=True)
        path = folder / "trend_compare.py"
        report = dict(accounts=dict(original={}, confirmed={}, volatility={}),
                      matched_observations=50, coverage=dict(matched_minutes=30),
                      phase="running", age_seconds=601)
        path.write_text("print(" + repr(json.dumps(report)) + ")")
        command = [sys.executable, "-I", "-B", "-c", sites.PAPER, str(self.root), "reports"]
        content = path.read_bytes()
        blob = hashlib.sha1(b"blob %d" % len(content) + bytes(1) + content).hexdigest()
        tree = {"reports/trend_compare.py": blob}
        digest = hashlib.sha256(json.dumps(tree, sort_keys=True).encode()).hexdigest()
        result = subprocess.run(command + [digest], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "comparison invalid")
        path.write_text('print("comparison passed")')
        result = subprocess.run(command + [digest], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(result.stdout)
