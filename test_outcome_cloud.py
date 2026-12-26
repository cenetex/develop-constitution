import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import outcome_cloud as cloud


class CloudUsageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cache = self.root / "cache"
        self.prefix = "tasks/Owner/Repo/task_a_b/"

    def collect(self):
        return cloud.collect(self.root, {"owner/repo": "project"}, 10, 30, self.cache)

    def row(self, name, tag="a", size=120):
        return [self.prefix + name, "1970-01-01T00:00:20Z", tag, size]

    def test_attempts_recorded_once_and_cached_by_etag(self):
        items = [self.row(name) for name in (
            "usage-task-1.json", "usage-task-1.json", "usage-task-2.json", "metadata.json", "agent.log")]
        items += [self.row("usage-task-1.json")]
        items[-1][0] = "tasks/owner/other/task_c/usage-task-1.json"
        counters = dict(version=1, start=5, end=19, input=40, cached=15, output=7, private="ignored")
        expected = dict(project="project", agent="github-agent-task", start=10, end=19,
                        input=40, cached=15, output=7)
        with patch.object(cloud, "_list", return_value=("private", items)), \
                patch.object(cloud, "_aws", return_value=counters) as aws:
            self.assertEqual(self.collect(), ([expected, expected], []))
            self.assertEqual(self.collect(), ([expected, expected], []))
            self.assertEqual(aws.call_count, 2)
            items[0][2] = "updated"
            self.collect()
            self.assertEqual(aws.call_count, 3)
            for call in aws.call_args_list:
                self.assertIn("/usage-task-", call.args[2])
        for path in self.cache.iterdir():
            self.assertEqual(set(json.loads(path.read_bytes())), {"version", *cloud.FIELDS})

    def test_review_boundaries_and_missing_history(self):
        items = [self.row("usage-review-1.json"), self.row("usage-task-2.json"), self.row("usage-task-3.json")]
        self.prefix = "tasks/owner/repo/task_old/"
        items += [self.row("agent.log"), self.row("metadata.json")]
        review = dict(version=1, start=11, end=19, input=40, cached=15, output=7)
        with patch.object(cloud, "_list", return_value=("private", items)), \
                patch.object(cloud, "_aws", side_effect=[review, dict(review, end=30), dict(review, cached=41)]):
            rows, warnings = self.collect()
        self.assertEqual([r["agent"] for r in rows], ["github-agent-review"])
        self.assertEqual(len(warnings), 2)
        self.assertTrue(all(" 1 " in w for w in warnings))

    def test_credentials_and_private_errors_stay_out_of_report(self):
        result = subprocess.CompletedProcess([], 1, b"", b"secret expired credentials")
        with patch.dict(os.environ, {"GITHUB_AGENT_ARTIFACTS_BUCKET": ""}), \
                patch.object(cloud.subprocess, "run", return_value=result):
            self.assertEqual(self.collect(), ([], ["GitHub Agent usage unavailable (AWS session expired)"]))

    def test_no_private_log_reads(self):
        with patch.dict(os.environ, {"GITHUB_AGENT_ARTIFACTS_BUCKET": "bucket"}), \
                patch.object(cloud, "_aws", return_value=[self.row("review.log")]) as aws:
            samples, warnings = self.collect()
        self.assertFalse(samples)
        self.assertTrue(warnings)
        self.assertEqual(aws.call_count, 1)
        self.assertEqual(aws.call_args.args[:2], ("s3api", "list-objects-v2"))


if __name__ == "__main__":
    unittest.main()
