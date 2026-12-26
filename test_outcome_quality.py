import unittest
from unittest.mock import patch

import outcome_quality as quality

START = "2026-12-19T00:00:00Z"
END = "2026-12-26T00:00:00Z"
OLD = "2026-12-01T00:00:00Z"


def items(*nodes, after=None):
    return dict(nodes=nodes, pageInfo=dict(hasNextPage=bool(after), endCursor=after))


def pr(key, title="Fix a bug", branch="main", merged=START, message=""):
    return dict(id=key, url="https://example.org/" + key, baseRefName=branch, title=title,
                updatedAt=END, createdAt=OLD, mergedAt=merged, mergeCommit=dict(messageBody=message))


def root(*nodes, after=None):
    return dict(items=items(*nodes, after=after), defaultBranchRef=dict(name="main"))


class Quality(unittest.TestCase):
    def collect(self, *replies):
        with patch.object(quality, "request", side_effect=replies) as self.request:
            return quality.collect({"owner/name": "project"}, quality.timestamp(START),
                                   quality.timestamp(END), None)

    def test_only_default_branch_and_explicit_reversions_in_window(self):
        first = root(pr("a"), pr("b", "Revert a change"), pr("c", branch="feature"),
                     pr("d", merged=END), pr("e", merged=OLD), after="next")
        second = root(pr("b", "Revert a change"), pr("f", message="This reverts commit ABC1234."),
                      pr("g", "Roll back release"), dict(updatedAt=OLD), after="unneeded")
        events, gaps = self.collect(dict(data=dict(r0=first, r1=root())), dict(data=dict(r0=second)))
        self.assertEqual(gaps, [])
        self.assertEqual({e["id"] for e in events}, {"merged:a", "merged:b", "merged:f",
                                                      "merged:g", "revert:b", "revert:f", "revert:g"})
        self.assertEqual(next(e["merge_seconds"] for e in events if e["id"] == "merged:a"), 18*86400)
        self.assertNotIn("Fix a bug", str(events))
        self.assertIn('after:"next"', self.request.call_args[0][0])

    def test_issue_pages_include_individual_reopens_and_current_labels(self):
        issue = dict(id="i", url="https://example.org/i", createdAt=START,
                     labels=items(after="labels"), reopens=items(after="timeline"))
        old = dict(issue, createdAt=OLD, id="old", reopens=items(dict(id="old-r", createdAt=START)))
        first = dict(data=dict(r0=root(), r1=root(issue, old, after="issues")))
        second = dict(data=dict(r0=root(dict(name="Regression")), r1=root(dict(id="r", createdAt=START),
                                dict(id="late", createdAt=END)), r2=root()))
        events, gaps = self.collect(first, second)
        self.assertEqual(gaps, [])
        self.assertEqual([e["id"] for e in events], ["regression:i", "reopened:old-r", "reopened:r"])
        self.assertTrue(all(e["project"] == "project" for e in events))
        self.assertIn('after:"timeline"', self.request.call_args[0][0])

    def test_unscoped_graphql_error_keeps_surviving_evidence_and_warns(self):
        reply = dict(data=dict(r0=root(pr("p")), r1=root()), errors=[dict(path=None)])
        events, gaps = self.collect(reply)
        self.assertEqual(len(events), 1)
        self.assertEqual(len(gaps), 2)

    def test_missing_partial_and_capped_pages_warn_without_leaking_messages(self):
        with patch.object(quality, "PAGE_LIMIT", 1):
            events, gaps = self.collect(dict(data=dict(r0=root(pr("a"), after="more"), r1=None),
                                             errors=[dict(path=["r1"], message="private")]))
        self.assertEqual(len(events), 1)
        self.assertNotIn("private", str(gaps))
        self.assertTrue(any("pagination" in w for w in gaps))
        self.assertTrue(any("issues" in w for w in gaps))
        self.assertTrue(self.collect(OSError())[1])
