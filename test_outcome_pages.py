from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import outcome_pages as p


class Pages(unittest.TestCase):
    def setUp(self):
        path = tempfile.TemporaryDirectory()
        self.addCleanup(path.cleanup)
        self.cache = Path(path.name)
        self.repo = "atimics/ratipaint"
        self.url = "https://atimics.github.io/ratipaint/"

    def read(self, revision, result, after=None):
        with patch.object(p, "deployment", side_effect=[(revision, self.url), (after or revision, self.url)]), \
             patch.object(p, "probe", return_value={self.repo:result}):
            events, gaps = p.collect(None, {self.repo:"project"}, 1, 10, self.cache)
            return [row["kind"] for row in events], bool(gaps)

    def test_first_observation_and_republished_assets(self):
        self.assertEqual(self.read("1", "a"*64), (["observed"], False))
        self.assertEqual(self.read("2", "a"*64), (["observed"], False))
        self.assertEqual(self.read("3", "b"*64), (["verified"], False))
        self.assertEqual(self.read("1", "a"*64), (["observed"], False))

    def test_missing_proof_and_retry(self):
        self.assertEqual(self.read("1", None), ([], True))
        self.assertEqual(self.read("2", "a"*64, "3"), ([], True))
        self.assertEqual(self.read("3", "a"*64), (["observed"], False))
        self.assertEqual(self.read("4", "fail"), (["failed"], False))
        self.assertEqual(self.read("4", "b"*64), (["verified"], False))

    def test_release_checksum_mismatch(self):
        assets = [dict(name="SHA256SUMS.txt", id=3),
                  dict(name="Ares-linux.zip", size=10, digest="sha256:"+"a"*64)]
        with patch.object(p, "api", side_effect=[dict(assets=assets), b"bad Ares-linux.zip"]):
            with self.assertRaises(ValueError):
                p.packages("example/site")
