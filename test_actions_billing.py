import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import actions_billing as b

ITEM = dict(product="Actions", unitType="minutes", grossQuantity=9, grossAmount=.08,
            discountAmount=.07, netAmount=.01)


class Charges(unittest.TestCase):
    def test_reports_net_and_storage_only_in_dollars(self):
        with patch.object(b.GitHub, "get", return_value=dict(usageItems=[
                ITEM, dict(ITEM, unitType="gigabyte-hours"), dict(product="other")])) as api:
            result = b.read(b.GitHub(), "organizations", "org", b.datetime.date(2026, 12, 24))
            self.assertIn("day=24", api.call_args.args[0])
            self.assertEqual((result["net_usd"], result["minutes"]), (.02, 9))

    def test_missing_days_do_not_become_free_usage(self):
        state = dict(anchor=0, until=b.DAY*7)
        with tempfile.TemporaryDirectory() as tmp, patch.object(b.GitHub, "get", side_effect=[
                dict(usageItems=[ITEM]), dict(usageItems=[dict(ITEM, quantity=9, repositoryName="repo")])]*7+[b.Gap("access")]):
            (Path(tmp)/"billing-sources.json").write_text('{"organizations":["a"],"users":["b"]}')
            self.assertTrue(b.collect(state, Path(tmp), state["until"]))
            first, second = b.weeks(state)
            self.assertEqual(first["net_usd"], .07)
            self.assertIsNone(second["net_usd"])
            self.assertEqual(second["days"], 0)
