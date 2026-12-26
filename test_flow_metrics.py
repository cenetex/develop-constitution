import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import flow_metrics as flow
from outcome_delivery import Gap


class Timings(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        env = patch.dict(os.environ, SHARED_RUN_DIR=folder.name)
        env.start()
        self.addCleanup(env.stop)

    def log(self, file, *rows):
        (self.path / file).write_text("".join(json.dumps(r)+"\n" for r in rows))

    def test_wait_percentiles_and_reuse(self):
        task = dict(end=10, started=True, exit=0, wait_ms=1000, run_ms=150)
        self.log("history.jsonl", task, dict(task, wait_ms=3000, exit=7, quick=True),
                 dict(task, started=False), dict(task, end=20), {})
        check = dict(time=10, action="reused", elapsed_ms=5, saved_ms=150)
        self.log("checks.jsonl", check, dict(check, action="joined", saved_ms=None))
        row = flow.summary(10, 20, [dict(kind="merged", time=12, merge_seconds=90)])
        self.assertEqual((row["jobs"], row["failures"], row["unstarted"]), (2, 1, 1))
        self.assertEqual((row["queue_p50_s"], row["queue_p95_s"], row["run_s"]), (2, 3, .3))
        self.assertEqual((row["reused"], row["joined"], row["avoided_run_s"]), (1, 1, .15))
        self.assertEqual((row["merge_p50_min"], row["invalid_rows"]), (1.5, 1))

    def test_readiness_privacy_and_missing_samples(self):
        self.assertIsNone(flow.summary(0, 20)["queue_p50_s"])
        self.assertEqual(flow.timed(lambda _: 1, "private"), 1)
        self.assertNotIn("private", (self.path / "ready.jsonl").read_text())
        self.assertEqual(flow.summary(0, 2**32)["lookups"], 1)

    @patch("outcome_delivery.GitHub.get", side_effect=[dict(total_count=3), Gap("error"), dict(total_count=0)])
    def test_only_closed_weeks_retry_missing_counts(self, api):
        state = dict(anchor=0)
        repos = {"org/a":"a", "org/b":"b"}
        self.assertEqual(len(flow.actions(state, repos, 604801)), 1)
        self.assertEqual(flow.actions(state, repos, 604802), [])
        self.assertEqual(api.call_count, 3)
        self.assertEqual(sorted(state["actions"]["0"].values()), [0, 3])
        self.assertIn("1970-01-07T23:59:59Z", api.call_args.args[0])
