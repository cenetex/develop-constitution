import unittest
from unittest.mock import Mock, patch
import actions_projects as p
from outcome_delivery import Gap, _utc


class ActionsProjects(unittest.TestCase):
    def setUp(self):
        self.total = dict(minutes=4, gross_usd=.06, discounts_usd=.05, net_usd=.01)
        self.api = Mock()
        self.item = dict(product="Actions", unitType="Minutes", quantity=4, grossAmount=.05,
                         discountAmount=.05, netAmount=0, repositoryName="Example")
        self.api.get.return_value = dict(usageItems=[
            self.item, dict(self.item, unitType="storage", quantity=28, grossAmount=.01,
                            discountAmount=0, netAmount=.01)])
        self.repo = "org/Example"
        self.state = dict(anchor=0, actions={"0":{"local":14}})
        self.repos = {self.repo: "local"}

    def test_reconciles_storage_and_minutes_by_origin(self):
        detail = p.breakdown(self.api, "organizations/org", 0, self.total)
        with self.assertRaises(Gap):
            p.breakdown(self.api, "organizations/org", 0, dict(self.total, minutes=7))
        ledger = {str(t): {"projects":detail} for t in range(0, p.WEEK, p.DAY)}
        self.state["billing"] = {"ORG":ledger}
        row, = p.report(self.state, self.repos)
        self.assertEqual((row["minutes"], row["net_usd"], row["first_job_p50_s"]), (28, .07, None))
        del ledger["0"]
        self.assertIsNone(next(p.report(self.state, self.repos))["net_usd"])
        self.assertIsNone(next(p.report(self.state, {"other/Example":"local"}))["minutes"])

    def test_run_sample_is_cached_and_uses_first_real_runner(self):
        run = dict(id=3, run_attempt=1, path="ci", event="push", created_at=_utc(4),
                   status="completed", conclusion="failure")
        self.api.get.return_value = dict(workflow_runs=[run, dict(run, id=4, conclusion="cancelled")])
        job = dict(started_at=_utc(10), completed_at=_utc(20), runner_id=4, conclusion="failure")
        self.api.pages.side_effect = [[dict(job, started_at=_utc(5), conclusion="skipped"),
                                       dict(job, started_at=_utc(20), completed_at=_utc(32)), job], []]
        with patch.object(p, "GitHub", return_value=self.api):
            self.assertFalse(p.collect(self.state, self.repos, p.WEEK-1))
            self.api.get.assert_not_called()
            for _ in range(2):
                self.assertFalse(p.collect(self.state, self.repos, p.WEEK))
        self.api.get.assert_called_once()
        self.assertIn("/attempts/1/jobs", self.api.pages.call_args.args[0])
        row, = p.report(self.state, self.repos)
        self.assertEqual((row["runs"], row["sampled_runs"], row["timed_runs"]), (14, 2, 1))
        self.assertEqual((row["sample_jobs"], row["sample_runner_s"], row["elapsed_p50_s"]), (2, 22, 28))
        self.assertEqual((row["first_job_p50_s"], row["sample_failures"], row["sample_cancelled"]), (6, 1, 1))
        self.assertIn("/3/attempts/1", next(p.runs(self.state))["url"])

    def test_partial_weeks_retry_instead_of_reporting_zero(self):
        self.api.get.return_value = dict(workflow_runs=[dict(status="queued")])
        with patch.object(p, "GitHub", return_value=self.api):
            self.assertTrue(p.collect(self.state, self.repos, p.WEEK))
        self.assertEqual(self.state["action_samples"]["0"], {})
        self.assertIsNone(next(p.report(self.state, self.repos))["sample_jobs"])
