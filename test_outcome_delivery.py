import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import outcome_delivery as delivery


SHA = "a" * 40
NOW = 1800000000
REPOS = {"owner/sample": "local"}
DEV = "Deploy main to .dev"
STEPS = delivery.RULES["deploy.yml"][DEV][1:]


def run(rid=10, workflow="deploy.yml", **extra):
    return dict({"id": rid, "path": ".github/workflows/" + workflow, "head_sha": SHA,
                 "run_attempt": 1, "status": "completed", "event": "push",
                 "updated_at": delivery._utc(NOW + 20)}, **extra)


def job(steps=STEPS, name=DEV, attempt=1, start=0):
    return {"name": name, "id": 100 + start + attempt, "head_sha": SHA, "run_attempt": attempt,
            "conclusion": "success", "steps": [
                {"name": s, "conclusion": "success", "started_at": delivery._utc(NOW + n),
                 "completed_at": delivery._utc(NOW + n + 1)}
                for n, s in enumerate(steps, start)]}


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)
        self.rows = [run()]
        self.history = [[job()]]
        self.calls = []

        def get(path):
            self.calls.append(path)
            if "/contents/" in path:
                labels = [name for job in self.history[0] for name in
                          [job["name"], *(s["name"] for s in job["steps"])]]
                if DEV in labels:
                    labels.extend(STEPS)
                text = "\n".join(f"    name: {label}" for label in labels)
                return {"content": base64.b64encode(text.encode()).decode()}
            if "/attempts/" in path:
                data = self.history[int(path.split("/")[-2]) - 1]
                return {"total_count": len(data), "jobs": data}
            if "/runs?" in path:
                return {"total_count": len(self.rows), "workflow_runs": self.rows}
            filename = self.rows[0]["path"]
            return {"total_count": 1, "workflows": [
                {"name": delivery.WORKFLOWS.get(filename.split("/")[-1], "Publish"), "path": filename}]}

        mock = patch.object(delivery.GitHub, "get", side_effect=get)
        mock.start()
        self.addCleanup(mock.stop)

    def collect(self, since=NOW, until=NOW + 60):
        return delivery.collect(REPOS, since, until, self.cache)

    def test_verified_on_cancelled_train_and_redacted_cache(self):
        self.rows = [run(conclusion="cancelled", display_title="private")]
        self.history[0][0]["steps"].append({"name": "private"})
        rows, warnings = self.collect(NOW + 3)
        self.assertEqual(warnings, [])
        self.assertEqual(rows, [dict(id="10/1/101", project="local", kind="verified",
                                    environment="dev", sha=SHA, time=NOW + 3,
                                    url="https://github.com/owner/sample/actions/runs/10/job/101")])
        self.assertNotIn("private", next(self.cache.glob("v1-*.json")).read_text())
        self.assertFalse(self.collect(until=NOW + 3)[0])
        self.assertEqual(sum("/attempts/" in path for path in self.calls), 1)

    def test_noop_rollout_not_counted(self):
        self.history[0][0]["steps"][0]["conclusion"] = "skipped"
        self.assertEqual(self.collect()[0], [])

    def test_health_alone_not_enough(self):
        self.history = [[job(STEPS[:2])]]
        self.assertEqual(self.collect()[0][0]["kind"], "deployed")

    def test_failed_deploy_is_not_failed_user_check(self):
        self.history[0][0]["steps"][0]["conclusion"] = "failure"
        self.assertEqual(self.collect()[0][0]["kind"], "candidate")

    def test_early_play_check_not_proof(self):
        self.history[0][0]["steps"][-1]["started_at"] = delivery._utc(NOW - 1)
        self.assertEqual(self.collect()[0][0]["kind"], "deployed")

    def test_wrong_step_order_with_equal_timestamps(self):
        steps = self.history[0][0]["steps"]
        for step in steps:
            step["started_at"] = step["completed_at"] = delivery._utc(NOW)
        steps.reverse()
        self.assertEqual(self.collect()[0][0]["kind"], "deployed")

    def test_keep_failure_and_one_success_on_retry(self):
        self.rows = [run(run_attempt=3)]
        self.history = [[job(attempt=n, start=n * 4)] for n in (1, 2, 3)]
        self.history[0][0]["steps"][-1]["conclusion"] = "failure"
        self.assertEqual([r["kind"] for r in self.collect()[0]], ["failed", "verified"])

    def test_separate_play_job(self):
        self.rows = [run(workflow="deploy-fly.yml")]
        main = "Launch or deploy app"
        rollout, health, live = delivery.RULES["deploy-fly.yml"][main][1:]
        self.history = [[job([rollout, health], main), job([live], delivery.PLAY, start=3)]]
        rows, _ = self.collect()
        self.assertEqual(rows[0]["kind"], "verified")
        self.assertTrue(rows[0]["url"].endswith("/104"))

    def test_different_revision_fails_closed(self):
        self.history[0][0]["head_sha"] = "0" * 40
        rows, warnings = self.collect()
        self.assertFalse(rows)
        self.assertIn("mismatch", str(warnings))

    def test_unreviewed_pipeline_is_a_gap(self):
        self.rows = [run(workflow="other.yml")]
        rows, warnings = self.collect()
        self.assertFalse(rows)
        self.assertIn("1/1", str(warnings))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(json.loads((self.cache / "coverage.json").read_text()), {})

    def test_same_workflow_name_different_deploy_is_uncovered(self):
        self.history = [[job(name="Unreviewed deploy")]]
        rows, warnings = self.collect()
        self.assertFalse(rows)
        self.assertIn("1/1", str(warnings))
        self.assertEqual(len(self.calls), 2)

    def test_verified_delivery_contract(self):
        filename = "verified-delivery.yml"
        self.assertEqual(delivery.WORKFLOWS[filename], "Verified delivery")
        self.rows = [run(workflow=filename)]
        steps = ["Deploy revision", "Verify deployed revision", "Verify live user path"]
        self.history = [[job(steps, "Deploy production"), job(steps, "Deploy development", start=4)]]
        rows, warnings = self.collect()
        self.assertFalse(warnings)
        self.assertEqual([(r["kind"], r["environment"]) for r in rows],
                         [("verified", "production"), ("verified", "dev")])
        self.assertEqual(json.loads((self.cache / "coverage.json").read_text()), {"local": [filename]})

    def test_production_screens_gate(self):
        self.rows = [run(workflow="fly.yml")]
        self.history = [[job(["Run flyctl deploy --image registry.invalid/app",
                              "Verify production", "Render every production screen"], "Deploy app")]]
        self.assertEqual(self.collect()[0][0]["kind"], "verified")

    def test_incomplete_runs_refresh(self):
        self.rows = [run(status="in_progress")]
        self.history = [[job(STEPS[:1])]]
        self.assertEqual(self.collect()[0][0]["kind"], "deployed")
        self.history = [[job()]]
        self.assertEqual(self.collect()[0][0]["kind"], "verified")

    def test_skipped_revision_check_blocks_user_claim(self):
        self.history[0][0]["steps"][1]["conclusion"] = "skipped"
        self.assertEqual(self.collect()[0][0]["kind"], "deployed")

    def test_pagination(self):
        def page(path):
            count = 100 if "page=1" in path.split("per_page=100&")[-1] else 5
            return {"total_count": 105, "jobs": [None] * count}

        with patch.object(delivery.GitHub, "get", side_effect=page):
            self.assertEqual(len(list(delivery.GitHub().pages("jobs", "jobs"))), 105)
