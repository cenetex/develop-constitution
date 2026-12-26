import contextlib
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import merge_ready as m


HEAD, BASE = "a" * 40, "b" * 40


def pr(number, path):
    files = dict(totalCount=1, nodes=[dict(path=path, changeType="MODIFIED")])
    return dict(number=number, baseRefName="main", files=files, headRefOid=HEAD)


class MergeReady(unittest.TestCase):
    def setUp(self):
        self.checks = dict(state="SUCCESS", contexts=dict(totalCount=1, nodes=[dict(conclusion="SUCCESS")]))
        self.ref = dict(target=dict(oid=BASE, statusCheckRollup=dict(state="SUCCESS")),
                        refUpdateRule=None, branchProtectionRule=None)
        self.commit = dict(oid=HEAD, statusCheckRollup=self.checks)
        self.pr = dict(pr(7, "lib/a"), state="OPEN", isDraft=False, reviewDecision=None,
                       mergeable="MERGEABLE", mergeStateStatus="CLEAN", baseRefOid=BASE,
                       baseRef=self.ref, commits=dict(nodes=[dict(commit=self.commit)]))
        self.peers = dict(totalCount=2, nodes=[pr(7, "lib/a"), pr(8, "lib/a")])
        self.repo = dict(pullRequest=self.pr, pullRequests=self.peers, squashMergeAllowed=True)

    def run_check(self, changed=None, expected=1):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(m, "base_delta", return_value=changed):
            status = m.assess("owner/project", self.repo, 7)
        self.assertEqual(status, expected)
        self.assertEqual("gh pr merge" in output.getvalue(), expected == 0)
        return output.getvalue()

    def test_unrelated_base_and_overlap_advisory(self):
        text = self.run_check({"docs/file"}, 0)
        self.assertIn("Compare edits with #8", text)
        self.assertIn("Other changed base paths · 1", text)
        self.assertIn("--match-head-commit " + HEAD, text)

    def test_overlap_unknown_drift_and_partial_results(self):
        self.assertIn("retest", self.run_check({"lib/a"}))
        self.assertIn("fetch", self.run_check())
        self.peers["totalCount"] += 1
        self.assertIn("incomplete", self.run_check(set()))
        self.peers["totalCount"] -= 1
        self.peers["nodes"][1]["files"]["totalCount"] += 1
        self.assertIn("incomplete", self.run_check(set()))

    def test_changed_head_and_base(self):
        self.commit["oid"] = BASE
        self.assertIn("revision changed", self.run_check(set()))
        self.commit["oid"] = HEAD
        self.ref["target"]["oid"] = HEAD
        self.assertIn("revision changed", self.run_check(set()))

    def test_missing_base_rollup(self):
        self.ref["target"]["statusCheckRollup"] = None
        self.assertIn("inspect base checks", self.run_check(set()))

    def test_skipped_draft_checks_never_prove_readiness(self):
        contexts = self.checks["contexts"]
        for value in ("SKIPPED", "NEUTRAL", None):
            contexts["nodes"] = [dict(conclusion=value)]
            self.assertIn("no passing head checks", self.run_check(set()))
        contexts["totalCount"] = 2
        self.assertIn("incomplete head checks", self.run_check(set()))
        contexts["nodes"] = [dict(conclusion="SKIPPED"), dict(state="SUCCESS")]
        self.run_check(set(), 0)

    def test_failed_pending_and_unknown(self):
        for state in ("FAILURE", "PENDING", "ERROR", "UNKNOWN"):
            self.checks["state"] = state
            self.run_check(set())
        self.commit["statusCheckRollup"] = None
        self.ref["refUpdateRule"] = dict(requiredStatusCheckContexts=["test"])
        self.assertIn("required checks missing", self.run_check(set()))
        self.ref["refUpdateRule"] = None
        with patch.object(m, "call", return_value=""):
            self.assertIn("verify local checks", self.run_check(set()))

    def test_conflict_review_draft_and_base_failure(self):
        for field, value in [("state", "MERGED"), ("isDraft", True), ("mergeable", "UNKNOWN"),
                             ("mergeStateStatus", "DIRTY"), ("reviewDecision", "CHANGES_REQUESTED")]:
            original = self.pr[field]
            self.pr[field] = value
            self.run_check(set())
            self.pr[field] = original
        self.ref["target"]["statusCheckRollup"]["state"] = "FAILURE"
        self.run_check(set())

    def test_one_remote_read_and_no_mutation(self):
        response = json.dumps(dict(data=dict(repository=self.repo)))
        with patch.object(m, "call", side_effect=["git@github.com:owner/project.git", response, ""]) as call, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(m.ready(SimpleNamespace(pr=7)), 0)
        commands = [c.args[:2] for c in call.call_args_list]
        self.assertEqual(commands, [("git", "remote"), ("gh", "api"), ("git", "diff")])
