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
        s = self.m("durere paroxistica invaginatie intestinala acuta")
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


SNAPSHOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "iris.json")


class TestAssess(unittest.TestCase):
    """The decision on the tiny fixture: sex filter, negation, reasons."""

    def setUp(self):
        snap = dict(SNAP)
        snap["situations"] = SNAP["situations"] + [
            {"id": "d", "name": "Scrot dureros", "chapter": "Aparat uro-genital", "subchapter": "",
             "recommendations": [rec(1, "E", "Ecografie scrotală", "Indicat")]},
            {"id": "e", "name": "Calcul renal în absența colicii", "chapter": "Aparat uro-genital",
             "subchapter": "", "recommendations": [rec(1, "E", "Ecografie", "Neindicat")]},
            {"id": "f", "name": "Colică renală", "chapter": "Aparat uro-genital",
             "subchapter": "", "recommendations": [rec(1, "E", "Ecografie", "Indicat")]},
        ]
        self.g = ap.Guide(snap, KW)
        self.a = lambda *x, **k: ap.assess(self.g, *x, min_score=2.0, **k)

    def test_reasons(self):
        self.assertEqual(self.a("", "eco")["reason"], "no_indication")
        self.assertEqual(self.a("tuse", "eco")["reason"], "no_match")
        r = self.a("invaginatie intestinala", "irm", "Rezonanta abdomen", age=3)
        self.assertEqual((r["flag"], r["reason"]), (False, "no_exam_row"))

    def test_flagged_has_rating_and_candidates(self):
        r = self.a("invaginatie intestinala", "eco", "Ecografia abdominala", age=3)
        self.assertTrue(r["flag"])
        self.assertEqual(r["status"], "Indicat")
        self.assertEqual(r["candidates"][0]["situation"], SNAP["situations"][0]["name"])

    def test_sex_filter(self):
        self.assertTrue(self.a("scrot dureros", "eco", "Ecografie scrot", sex="M")["flag"])
        self.assertNotEqual(self.a("scrot dureros", "eco", "Ecografie scrot", sex="F").get("situation"),
                            "Scrot dureros")

    def test_negation_in_situation_name(self):
        r = self.a("colica renala", "eco", "Ecografie", sex="M")
        self.assertEqual(r["situation"] if "situation" in r else None, "Colică renală")
        r = self.a("calcul renal fara colica", "eco", "Ecografie")
        self.assertEqual(r["status"], "Neindicat")

    def test_strip_negated(self):
        self.assertEqual(ap.strip_negated("durere, fara deficit neurologic, febra"), "durere, , febra")


@unittest.skipUnless(os.path.exists(SNAPSHOT), "no data/iris.json")
class TestRealGuide(unittest.TestCase):
    """Regression cases on the real snapshot: (indication, age, sex, type, exam) -> situation."""
    CASES = [
        ("durere abdominala dreapta jos, suspiciune apendicita", 9, "", "eco", "Ecografia abdominala", "Apendicită"),
        ("cefalee brusca", 40, "", "ct", "Tomografia computerizata cerebrala", "Cefalee acute brutale"),
        ("TCC, varsaturi", 4, "", "ct", "Tomografia computerizata cerebrala", "Traumatism cranio-cerebral la copil"),
        ("lombalgie", 50, "", "irm", "Rezonanta magnetica coloana lombara", "Lombalgie acută / lombo-radiculalgie mecanică"),
        ("masa tumorala mamara", 45, "F", "eco", "Ecografia mamara", None),
        # from the 2026-12-08 replay on real requests (de-identified: indication text only)
        ("Sinuzita acuta", 4, "M", "radio", "RADIOGRAFIA SINUSULUI PARANAZAL", "Sinuzită"),
        ("HIDRONEFROZA BILATERALA", 5, "", "eco", "ULTRASONOGRAFIA ABDOMINALA", "Dilatație de căi urinare (depistare întâmplătoare)"),
        ("VARSATURI", 6, "", "eco", "ULTRASONOGRAFIA ABDOMINALA", "Vărsături acute la copil"),
    ]

    @classmethod
    def setUpClass(cls):
        cls.g = ap.load(SNAPSHOT)

    def test_cases(self):
        for ind, age, sex, typ, exam, want in self.CASES:
            r = ap.assess(self.g, ind, typ, exam, age=age, sex=sex)
            if want:
                self.assertEqual(r.get("situation"), want, ind)
            self.assertIn("flag", r)

    def test_known_wrong_matches_stay_fixed(self):
        """Matches that were wrong in the replay: nothing is better than these."""
        for ind, age, typ, exam, bad in [
            ("tuse seaca", 6, "radio", "RADIOGRAFIA TORACELUI", "Traumatism toracic la copil"),
            ("TCC MINOR NIVEL 1", 8, "ct", "TOMOGRAFIA COMPUTERIZATA A CREIERULUI", "Traumatism abdominal minor la copil"),
            ("HIDRONEFROZA BILATERALA", 5, "eco", "ULTRASONOGRAFIA ABDOMINALA", "Hidrocefalie / Disfuncție de șunt"),
        ]:
            r = ap.assess(self.g, ind, typ, exam, age=age)
            self.assertNotEqual(r.get("situation"), bad, ind)

    def test_snapshot_shape(self):
        self.assertGreater(len(self.g.situations), 400)
        self.assertTrue(self.g.meta.get("giri_commit"))


def _run(coro):
    """Fresh event loop in a thread (runtests.py already drives everything through one asyncio.run())."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as ex:
        return ex.submit(asyncio.run, coro).result()


class TestRowCache(unittest.TestCase):
    """hippobridge._row_cached: computed once per (kind, id, version); errors and other versions not shared."""

    def setUp(self):
        import hippobridge as hb
        self.hb = hb
        hb._row_store = None
        hb._row_mem.clear()
        self.calls = 0

    def _compute(self, result):
        async def compute():
            self.calls += 1
            return self.hb.HippoData(**result)
        return compute

    def test_second_call_is_cached(self):
        c = self._compute({"status": "success", "flag": True, "x": 1})
        a = _run(self.hb._row_cached("guide", "7", "v1", c))
        b = _run(self.hb._row_cached("guide", "7", "v1", c))
        self.assertEqual((a, self.calls), (b, 1))

    def test_version_and_kind_separate(self):
        c = self._compute({"status": "success", "flag": False})
        for kind, ver in (("guide", "v1"), ("guide", "v2"), ("control", "v1")):
            _run(self.hb._row_cached(kind, "7", ver, c))
        self.assertEqual(self.calls, 3)

    def test_errors_not_cached(self):
        c = self._compute({"status": "error", "message": "boom"})
        _run(self.hb._row_cached("guide", "7", "v1", c))
        _run(self.hb._row_cached("guide", "7", "v1", c))
        self.assertEqual(self.calls, 2)
