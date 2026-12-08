"""Offline tests of recurring.py: the recurring-investigation flag."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import recurring as rc  # noqa: E402


def row(i, date, typ="ct", regions=("head",)):
    return {"id": str(i), "type": typ, "regions": list(regions), "date_time": date + "T10:00:00"}


class TestRecurring(unittest.TestCase):
    def test_two_prior_flags(self):
        rows = [row(1, "2026-03-01"), row(2, "2026-06-01"), row(3, "2026-09-01")]
        r = rc.assess(3, rows)
        self.assertTrue(r["flag"])
        self.assertEqual((r["count"], r["type"], r["region"]), (3, "ct", "head"))
        self.assertEqual(r["median_gap_days"], 92)

    def test_one_prior_does_not(self):
        self.assertFalse(rc.assess(2, [row(1, "2026-06-01"), row(2, "2026-09-01")])["flag"])

    def test_outside_window_ignored(self):
        rows = [row(1, "2025-01-01"), row(2, "2026-06-01"), row(3, "2026-09-01")]
        self.assertFalse(rc.assess(3, rows)["flag"])

    def test_other_region_or_type_ignored(self):
        rows = [row(1, "2026-03-01", regions=("chest",)), row(2, "2026-06-01", typ="eco"),
                row(3, "2026-09-01")]
        self.assertFalse(rc.assess(3, rows)["flag"])

    def test_later_requests_ignored(self):
        rows = [row(1, "2026-03-01"), row(2, "2026-06-01"), row(3, "2026-09-01")]
        self.assertFalse(rc.assess(1, rows)["flag"])

    def test_unknown_request_or_type(self):
        self.assertFalse(rc.assess(9, [row(1, "2026-03-01")])["flag"])
        rows = [row(i, f"2026-0{i}-01", typ="unknown") for i in (1, 2, 3)]
        self.assertFalse(rc.assess(3, rows)["flag"])

    def test_thresholds_overridable(self):
        rows = [row(1, "2026-06-01"), row(2, "2026-09-01")]
        self.assertTrue(rc.assess(2, rows, min_prior=1)["flag"])
