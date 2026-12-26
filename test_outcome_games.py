import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import outcome_games as games


class GameEvidence(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = Path(temp.name)

    def scan(self, marker, sha=None, now=10, passed=True, host="fly"):
        probe = dict(passed=passed, sha=sha or marker, stage="solo leap")
        with patch.object(games, "ROUTES", {"sample": {host: "https://example.com/"}}), \
                patch.object(games, "_play", return_value=probe) as self.play, \
                patch.object(games, "_fingerprint", return_value=marker), \
                patch.object(games.time, "time", return_value=now):
            return games.collect(self.cache, {"test/sample": "sample"}, 5, 20, self.cache)

    def test_freshness_and_change(self):
        first, gaps = self.scan("a" * 64)
        self.play.assert_called_once()
        self.assertEqual(first[0]["kind"], "observed")
        self.assertFalse(first[0]["cached"])
        self.assertEqual(first[0]["surface"], "fly")
        self.assertFalse(gaps)
        second, _ = self.scan("a" * 64, now=11)
        self.play.assert_not_called()
        self.assertEqual(second[0]["kind"], "observed")
        self.assertTrue(second[0]["cached"])
        self.assertNotEqual(first[0]["id"], second[0]["id"])
        third, _ = self.scan("b" * 64, now=12)
        self.play.assert_called_once()
        self.assertEqual(third[0]["kind"], "verified")
        self.assertEqual(third[0]["time"], 12)
        self.assertEqual(self.scan("b" * 64, now=13)[0][0]["kind"], "observed")

    def test_failure_keeps_last_good_digest_and_can_recover(self):
        self.scan("a" * 64)
        failed, gaps = self.scan("b" * 64, passed=False)
        self.assertTrue(gaps)
        self.assertEqual(failed[0]["kind"], "failed")
        proof = json.loads((self.cache / "games.json").read_text())
        self.assertEqual(proof["https://example.com/"]["sha"], "a" * 64)
        self.assertEqual(self.scan("b" * 64)[0][0]["kind"], "verified")

    def test_no_unattributed_failures_or_mixed_builds(self):
        self.assertFalse(self.scan("a" * 64, passed=False)[0])
        self.assertFalse(self.scan("a" * 64, sha="b" * 64)[0])
        self.assertFalse((self.cache / "games.json").exists())

    def test_changed_listing_with_same_actual_client(self):
        self.scan("a" * 64, sha="f" * 64, host="blazium")
        rows, _ = self.scan("b" * 64, sha="f" * 64, host="blazium")
        self.assertEqual(rows[0]["kind"], "observed")

    def test_no_historical_backfill(self):
        self.assertEqual(self.scan("a" * 64, now=21), ([], []))
        self.play.assert_not_called()

    def test_itch_requires_known_embed_host(self):
        with patch.object(games, "_read", return_value=b'<iframe src="https://example.org/index.html">'):
            with self.assertRaises(ValueError):
                games._fingerprint("itch", "https://example.com")

    def test_trusted_module_required(self):
        with patch.dict(games.os.environ, {"CC_PLAYWRIGHT_MODULE": "playwright"}):
            with self.assertRaises(ValueError):
                games._play("fly", "https://example.com", "a" * 64)
