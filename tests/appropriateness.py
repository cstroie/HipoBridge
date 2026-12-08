"""Offline tests of appropriateness.py: guide situation matching and exam rating."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import appropriateness as ap  # noqa: E402

LEGEND = {
    "indication": {"values": {
        "Indicat": {"tier": 1, "tone": "go"},
        "Neindicat": {"tier": 5, "tone": "stop"},
        "Doar în cazuri particulare": {"tier": 2, "tone": "caution"},
    }},
    "dose": {"scale": [{"level": 0, "band": "Fără iradiere"}, {"level": 2, "band": "Redusă"}]},
}


def rec(nr, tip, exam, ind, dose=0, grade="B"):
    return {"nr": nr, "tip": tip, "exam": exam, "indication": ind, "grade": grade,
            "comments": "", "doseMin": dose, "doseMax": dose}


SNAP = {
    "meta": {"source": "test"}, "legend": LEGEND, "synonyms": [],
    "situations": [
        {"id": "a", "name": "Durere paroxistică. Invaginație intestinală acută", "chapter": "Pediatrie",
         "subchapter": "Aparat digestiv", "recommendations": [
             rec(1, "E", "Ecografie", "Indicat"), rec(2, "T", "CT", "Neindicat", 2),
             rec(3, "G", "Radiografie abdominală simplă", "Doar în cazuri particulare", 2)]},
        {"id": "b", "name": "Cefalee acute brutale", "chapter": "Cap", "subchapter": "",
         "recommendations": [rec(1, "T", "CT cerebral", "Indicat", 2), rec(2, "M", "IRM cerebral", "Indicat")]},
        {"id": "c", "name": "Cefalee progresive neobișnuite", "chapter": "Cap", "subchapter": "",
         "recommendations": [rec(1, "M", "IRM cerebral", "Indicat")]},
    ],
}
KW = {"a": ["colica", "scaun cu sange"]}


class TestGuide(unittest.TestCase):
    def setUp(self):
        self.g = ap.Guide(SNAP, KW)
        self.m = lambda *a, **k: self.g.match(*a, min_score=2.0, **k)  # tiny corpus, low idf

    def test_name_match_with_diacritics_stripped(self):
        s = self.m("suspiciune invaginatie intestinala")
        self.assertEqual(s["id"], "a")

    def test_keyword_match(self):
        self.assertEqual(self.m("colica, scaun cu sange", age=2)["id"], "a")

    def test_no_match_below_threshold(self):
        self.assertIsNone(self.m("tuse"))
        self.assertIsNone(self.m(""))

    def test_tie_gives_nothing(self):
        # "cefalee" alone fits two situations equally
        self.assertIsNone(self.m("cefalee"))

    def test_age_bias_towards_paediatric(self):
        c_child = dict((sid, sc) for sc, sid in self.g.candidates("durere intestinala acuta", age=3))
        c_adult = dict((sid, sc) for sc, sid in self.g.candidates("durere intestinala acuta", age=60))
        self.assertGreater(c_child["a"], c_adult["a"])

    def test_rate_modality_and_status(self):
        s = self.g.situations["a"]
        r = self.g.rate(s, "eco", "Ecografia abdominala")
        self.assertEqual((r["status"], r["tone"], r["tier"]), ("Indicat", "go", 1))
        r = self.g.rate(s, "ct", "Tomografia computerizata abdomen")
        self.assertEqual((r["status"], r["tone"], r["dose_band"]), ("Neindicat", "stop", "Redusă"))
        self.assertEqual(r["alternatives"], ["Ecografie"])

    def test_rate_no_row_for_modality(self):
        self.assertIsNone(self.g.rate(self.g.situations["a"], "irm", "Rezonanta magnetica abdomen"))
        self.assertIsNone(self.g.rate(self.g.situations["a"], "other", "x"))

    def test_rate_region_row_needs_region_hit(self):
        s = self.g.situations["b"]
        self.assertEqual(self.g.rate(s, "ct", "Tomografia computerizata cerebrala")["status"], "Indicat")
        self.assertIsNone(self.g.rate(s, "ct", "Tomografia computerizata torace"))

    def test_detail_sorted_by_tier(self):
        d = self.g.detail(self.g.situations["a"], requested="CT")
        self.assertEqual([r["indication"] for r in d["recommendations"]],
                         ["Indicat", "Doar în cazuri particulare", "Neindicat"])
        self.assertEqual(d["requested"], "CT")


if __name__ == "__main__":
    unittest.main()
