from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch
import outcome_report as r


def sample(start, end, project="example", agent="codex", inputs=800):
    return dict(project=project, agent=agent, input=inputs, cached=300, output=200,
                start=start, end=end)


def event(i, kind, at=3600, sha="a", env="dev"):
    return dict(project="example", id=str(i), kind=kind, time=at, environment=env,
                sha=sha, url="https://github.com/org/example/actions/runs/1")


class Outcomes(unittest.TestCase):
    def test_parallel_time_and_denominators(self):
        usage = r.usage_days([sample(0, 3600), sample(1800, 5400, agent="codex-worker")], 0, r.DAY)
        result = r.totals(usage, [event(1, "verified"), event(2, "failed")])
        self.assertEqual(result["hours"], 1.5)
        self.assertEqual(result["tokens"], 2000)
        self.assertEqual(result["per_million"], 500)
        self.assertEqual(result["uncached_plus_output"], 1400)
        self.assertEqual(result["per_hour"], 0.666667)
        self.assertEqual(result["verification_failure_pct"], 50)
        self.assertIsNone(result["revert_pct"])

    def test_week_boundaries_dedup_and_retry(self):
        state = dict(anchor=0)
        checks = [event(1, "verified"), event(2, "verified", at=r.WEEK),
                  event(3, "verified", env="production"), event(4, "failed"),
                  event(5, "deployed"), event(6, "candidate"), event(7, "merged"),
                  event(8, "revert"), event(9, "regression"), event(10, "reopened")]
        samples = [sample(r.WEEK-1800, r.WEEK+1800)]
        for i in range(2):
            r.update(state, samples, checks, [], 0, 2*r.WEEK)
        weeks, projects, agents = r.report(state)
        self.assertEqual([w["verified"] for w in weeks], [2, 0])
        self.assertEqual([w["hours"] for w in weeks], [.5, .5])
        self.assertEqual([w["tokens"] for w in weeks], [0, 1000])
        self.assertTrue(weeks[0]["followup_7d"])
        self.assertFalse(weeks[1]["followup_7d"])
        self.assertEqual(weeks[0]["revert_pct"], 100)
        self.assertEqual(weeks[0]["regressions"], 1)
        self.assertEqual(weeks[0]["failed"], 1)
        self.assertEqual(weeks[0]["deployed_only"], 0)
        self.assertIsNone(weeks[0]["per_million"])
        self.assertEqual(len(projects), 2)
        self.assertEqual(len(agents), 2)

    def test_truncated_history_and_late_quality_event(self):
        state = dict(anchor=0)
        r.update(state, [sample(0, 100)], [], [], 0, r.DAY)
        r.update(state, [], [event(1, "regression")], [], 0, 2*r.DAY)
        self.assertIn("Retained", state["gaps"][0])
        r.update(state, [], [event(2, "reopened")], [], 2*r.DAY, 3*r.DAY)
        weeks, _, _ = r.report(state)
        self.assertEqual((weeks[0]["tokens"], weeks[0]["reopened"]), (1000, 1))
        self.assertFalse(weeks[0]["complete"])

    def test_import_id_and_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            payload = dict(sample(1, 2), id="1", text="private")
            (folder / "input.jsonl").write_text((json.dumps(payload)+"\n")*2+"not-json\n")
            samples, gaps = r.imports(folder, 0, 3)
            self.assertEqual(len(samples), 1)
            self.assertEqual(len(gaps), 1)
            self.assertNotIn("private", str(r.usage_days(samples, 0, 3)))

    def test_offline_html_escape_and_partial_week(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "output" / "delivery-metrics"
            folder.mkdir(parents=True)
            state = dict(anchor=0, coverage={}, repositories=["example"])
            r.update(state, [sample(1, 3601, "<script>")], [event(1, "verified")],
                     ["<unsafe>"], 0, r.WEEK+3900)
            r.write(folder / "evidence.json", json.dumps(state))
            with patch("builtins.print"):
                r.run(root, True)
            text = (folder / "index.html").read_text()
            self.assertNotIn("<script>", text)
            self.assertNotIn("<unsafe>", text)
            self.assertIn("Baseline recorded", text)
            self.assertIn("1970-01-08", (folder / "weekly.csv").read_text())
            self.assertIn("'=1", r.export([dict(project="=1")]))

    def test_increase_vs_baseline(self):
        base = dict(complete=True, per_million=2, per_hour=1, verification_failure_pct=0,
                    revert_pct=0, regressions=0, reopened=0)
        summary = r.comparison([base, dict(base, per_hour=2, regressions=1)])
        self.assertIn("+100.0%", summary)
        self.assertIn("Higher signals", summary)


if __name__ == "__main__":
    unittest.main()
