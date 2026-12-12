#!/usr/bin/env python3
"""matching.py, matchstore.py and the ?dt= narrowing: synthetic patients and
requests only (no server, no Hipocrate, no PACS)."""

import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import matching
from matching import Config, Order, Query
from matchstore import MatchStore
from matchsources import query_from_parameters, to_fhir, to_json
from hippoclient import narrow_by_dt, _previous_year_for


def run(coro):
    """runtests.py already runs an event loop: run each test's own in a thread."""
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, coro).result()


def make_cnp(sex=1, yy=80, mm=5, dd=17, county=40, nnn=123):
    body = f"{sex}{yy:02d}{mm:02d}{dd:02d}{county:02d}{nnn:03d}"
    total = sum(int(a) * int(b) for a, b in zip(body, "279146358279")) % 11
    return body + str(1 if total == 10 else total)


CNP = make_cnp()
OTHER_CNP = make_cnp(nnn=456)
EXAM = datetime(2026, 12, 11, 10, 35)


def iso(d):
    return d.isoformat(timespec='minutes')


class FakeSources:
    def __init__(self, patients=None, rows=None, orders=None, pacs=None, store=None, names=None):
        self.patients = patients or {CNP: ['P1']}
        self.names = names or {}
        self.rows = rows or []           # [{'pid','id','type','date_time','regions'}]
        self.orders = orders or {}       # id → Order
        self.pacs = pacs                 # None (no PACS) or [{'uid','start'}]
        self.store = store or MatchStore(':memory:')
        self.opened = []
        self.listed = []

    async def patients_by_cnp(self, cnp):
        return list(self.patients.get(cnp, []))

    async def patients_by_name(self, name):
        return list(self.names.get(name, []))

    async def requests(self, pid, type, year):
        self.listed.append((pid, type, year))
        return [r for r in self.rows if r['pid'] == pid and r['type'] == type
                and r['date_time'][:4] == str(year)]

    async def order(self, rid):
        self.opened.append(rid)
        return self.orders.get(rid)

    async def stored(self, uid):
        return self.store.lookup(uid)

    async def claims(self, ids):
        return self.store.claims(ids)

    async def pacs_studies(self, cnp, day, modality):
        return None if self.pacs is None else list(self.pacs)


def req(rid, authored, type='ct', pid='P1', regions=()):
    return {'pid': pid, 'id': rid, 'type': type, 'date_time': iso(authored), 'regions': list(regions)}


def order(rid, authored, performed=None, cnp=CNP, cancelled=False, n_exams=1):
    return Order(id=rid, cnp=cnp, authored=authored, performed=performed, cancelled=cancelled, n_exams=n_exams)


def q(**kw):
    base = dict(when=EXAM, cnp=CNP, modalities=['CT'], study_uid='1.2.3.4.100')
    base.update(kw)
    return Query(**base)


class TestMatch(unittest.TestCase):
    def test_written_days_before_performed_at_exam(self):
        """The case that started this: written a week before, performed at the exam."""
        authored = EXAM - timedelta(days=7, hours=2)
        src = FakeSources(rows=[req('100', authored)],
                          orders={'100': order('100', authored, EXAM + timedelta(minutes=8))})
        r = run(matching.match(q(), src))
        self.assertEqual(r.outcome, 'matched')
        self.assertEqual((r.best.id, r.best.grade), ('100', 'certain'))
        self.assertIn('performed-time 8 min', r.best.evidence)

    def test_performed_half_an_hour_off_is_probable(self):
        authored = EXAM - timedelta(days=7, hours=2)
        src = FakeSources(rows=[req('100', authored)],
                          orders={'100': order('100', authored, EXAM + timedelta(minutes=31))})
        r = run(matching.match(q(), src))
        self.assertEqual((r.outcome, r.best.grade), ('matched', 'probable'))

    def test_unperformed_request_alone_is_probable(self):
        authored = EXAM - timedelta(hours=3)
        src = FakeSources(rows=[req('100', authored)], orders={'100': order('100', authored)})
        r = run(matching.match(q(), src))
        self.assertEqual((r.outcome, r.best.id, r.best.grade), ('matched', '100', 'probable'))

    def test_two_unperformed_requests_are_ambiguous(self):
        a, b = EXAM - timedelta(hours=3), EXAM - timedelta(hours=1)
        src = FakeSources(rows=[req('100', a), req('101', b)],
                          orders={'100': order('100', a), '101': order('101', b)})
        r = run(matching.match(q(), src))
        self.assertEqual(r.outcome, 'ambiguous')
        self.assertEqual({c.grade for c in r.candidates}, {'possible'})

    def test_performed_beats_unperformed(self):
        a, b = EXAM - timedelta(days=2), EXAM - timedelta(hours=1)
        src = FakeSources(rows=[req('100', a), req('101', b)],
                          orders={'100': order('100', a, EXAM + timedelta(minutes=5)), '101': order('101', b)})
        r = run(matching.match(q(), src))
        self.assertEqual((r.outcome, r.best.id), ('matched', '100'))
        # Without the PACS nothing proves '101' isn't a second study: probable at most.
        self.assertEqual(r.best.grade, 'probable')
        self.assertEqual(r.candidates[1].grade, 'possible')

    def test_two_studies_two_requests_same_morning(self):
        """The PACS shows two CT studies that morning: each gets its own request."""
        s1, s2 = datetime(2026, 12, 11, 9, 0), datetime(2026, 12, 11, 10, 30)
        a = EXAM - timedelta(days=1)
        rows = [req('100', a), req('101', a + timedelta(minutes=10))]
        orders = {'100': order('100', a, s1 + timedelta(minutes=40)),
                  '101': order('101', a + timedelta(minutes=10), s2 - timedelta(minutes=35))}
        pacs = [{'uid': 'S1', 'start': iso(s1)}, {'uid': 'S2', 'start': iso(s2)}]
        r1 = run(matching.match(q(when=s1, study_uid='S1'), FakeSources(rows=rows, orders=orders, pacs=pacs)))
        r2 = run(matching.match(q(when=s2, study_uid='S2'), FakeSources(rows=rows, orders=orders, pacs=pacs)))
        self.assertEqual((r1.outcome, r1.best.id), ('matched', '100'))
        self.assertEqual((r2.outcome, r2.best.id), ('matched', '101'))
        self.assertTrue(r1.pacs_checked)

    def test_year_boundary(self):
        exam = datetime(2027, 1, 2, 9, 0)
        authored = datetime(2026, 12, 30, 14, 0)
        src = FakeSources(rows=[req('100', authored)],
                          orders={'100': order('100', authored, exam + timedelta(minutes=3))})
        r = run(matching.match(q(when=exam), src))
        self.assertEqual((r.outcome, r.best.id), ('matched', '100'))
        self.assertIn(('P1', 'ct', 2026), src.listed)

    def test_accession_names_the_request(self):
        authored = EXAM - timedelta(days=3)
        src = FakeSources(orders={'1805555': order('1805555', authored)})
        r = run(matching.match(q(accession='1805555', study_uid=''), src))
        self.assertEqual((r.outcome, r.best.id, r.best.grade), ('matched', '1805555', 'certain'))
        self.assertEqual(r.best.evidence, ['accession'])

    def test_worklist_study_uid_names_the_request(self):
        src = FakeSources(orders={'777': order('777', EXAM - timedelta(hours=2))})
        r = run(matching.match(q(study_uid='1.2.840.99999999.1.777'), src))
        self.assertEqual((r.best.id, r.best.grade), ('777', 'certain'))

    def test_accession_of_another_patient_is_not_trusted(self):
        authored = EXAM - timedelta(hours=2)
        src = FakeSources(rows=[req('100', authored)],
                          orders={'1805555': order('1805555', authored, cnp=OTHER_CNP), '100': order('100', authored)})
        r = run(matching.match(q(accession='1805555'), src))
        self.assertEqual((r.outcome, r.best.id), ('matched', '100'))
        self.assertIn('accession-other-patient', r.best.evidence)

    def test_request_naming_another_patient_is_dropped(self):
        authored = EXAM - timedelta(hours=2)
        src = FakeSources(rows=[req('100', authored)], orders={'100': order('100', authored, cnp=OTHER_CNP)})
        r = run(matching.match(q(), src))
        self.assertEqual(r.outcome, 'no-request')

    def test_cancelled_and_other_day_are_dropped(self):
        a = EXAM - timedelta(days=5)
        src = FakeSources(rows=[req('100', a), req('101', a)],
                          orders={'100': order('100', a, cancelled=True),
                                  '101': order('101', a, performed=EXAM - timedelta(days=2))})
        r = run(matching.match(q(), src))
        self.assertEqual(r.outcome, 'no-request')

    def test_claimed_request_is_not_given_twice(self):
        authored = EXAM - timedelta(hours=2)
        store = MatchStore(':memory:')
        store.claim('OTHER', '100', 'certain', ['performed-time 1 min'], 'u')
        src = FakeSources(rows=[req('100', authored)],
                          orders={'100': order('100', authored, EXAM + timedelta(minutes=1))}, store=store)
        r = run(matching.match(q(), src))
        self.assertNotEqual(r.outcome, 'matched')
        self.assertIn('claimed-full', r.candidates[0].evidence)

    def test_claim_without_uid_is_ambiguous_not_refused(self):
        authored = EXAM - timedelta(hours=2)
        store = MatchStore(':memory:')
        store.claim('SOME', '100', 'certain', [], 'u')
        src = FakeSources(rows=[req('100', authored)],
                          orders={'100': order('100', authored, EXAM + timedelta(minutes=1))}, store=store)
        r = run(matching.match(q(study_uid=''), src))
        self.assertEqual((r.outcome, r.best.id, r.best.grade), ('ambiguous', '100', 'possible'))
        self.assertIn('studyInstanceUid', r.reason)

    def test_request_with_two_exams_takes_two_studies(self):
        authored = EXAM - timedelta(hours=2)
        store = MatchStore(':memory:')
        store.claim('OTHER', '100', 'certain', [], 'u', capacity=2)
        src = FakeSources(rows=[req('100', authored)],
                          orders={'100': order('100', authored, EXAM + timedelta(minutes=1), n_exams=2)},
                          store=store)
        r = run(matching.match(q(), src))
        self.assertEqual((r.outcome, r.best.id, r.best.grade), ('matched', '100', 'probable'))

    def test_stored_link_answers_without_listing(self):
        authored = EXAM - timedelta(hours=2)
        store = MatchStore(':memory:')
        store.claim('1.2.3.4.100', '100', 'probable', [], 'u')
        src = FakeSources(orders={'100': order('100', authored)}, store=store)
        r = run(matching.match(q(), src))
        self.assertEqual((r.best.id, r.best.grade, r.best.evidence[0]), ('100', 'probable', 'stored'))
        self.assertEqual(src.listed, [])

    def test_name_fallback_with_two_patients_is_no_patient(self):
        src = FakeSources(names={'POP ION': [{'id': 'P1', 'birth_date': '1980-05-17'},
                                             {'id': 'P2', 'birth_date': '1980-05-17'}]})
        r = run(matching.match(q(cnp='', name='POP ION', birth_date='1980-05-17'), src))
        self.assertEqual(r.outcome, 'no-patient')

    def test_name_fallback_with_birth_date_picks_one(self):
        authored = EXAM - timedelta(hours=2)
        src = FakeSources(names={'POP ION': [{'id': 'P1', 'birth_date': '1980-05-17'},
                                             {'id': 'P2', 'birth_date': '1990-01-01'}]},
                          rows=[req('100', authored)], orders={'100': order('100', authored, cnp=CNP)})
        r = run(matching.match(q(cnp='', name='POP ION', birth_date='1980-05-17'), src))
        self.assertEqual((r.outcome, r.best.id), ('matched', '100'))

    def test_unknown_modality_searches_every_imaging_type(self):
        authored = EXAM - timedelta(hours=2)
        src = FakeSources(rows=[req('100', authored, type='eco')], orders={'100': order('100', authored)})
        r = run(matching.match(q(modalities=['XX']), src))
        self.assertEqual(r.best.id, '100')
        self.assertEqual({t for _, t, _ in src.listed}, set(matching.IMAGING_TYPES))

    def test_region_contradiction_downgrades(self):
        authored = EXAM - timedelta(days=1)
        src = FakeSources(rows=[req('100', authored, regions=['knee'])],
                          orders={'100': order('100', authored, EXAM + timedelta(minutes=2))})
        r = run(matching.match(q(body_part='CHEST'), src))
        self.assertEqual(r.best.grade, 'probable')
        self.assertIn('region-mismatch', r.best.evidence)

    def test_no_patient(self):
        r = run(matching.match(q(cnp=OTHER_CNP), FakeSources()))
        self.assertEqual(r.outcome, 'no-patient')

    def test_side_modalities_are_skipped(self):
        self.assertEqual(matching.exam_modality(['SR', 'CT']), 'CT')
        self.assertEqual(matching.types_for(['KO', 'DX']), ['radio'])


class TestAssign(unittest.TestCase):
    def test_tie_refuses(self):
        a = datetime(2026, 12, 11, 8, 0)
        c1 = matching.Candidate(id='1', authored=a, order=order('1', a), tier='W')
        c2 = matching.Candidate(id='2', authored=a, order=order('2', a), tier='W')
        studies = [{'uid': 'S1', 'start': iso(EXAM)}, {'uid': 'S2', 'start': iso(EXAM)}]
        self.assertIsNone(matching.assign(studies, [c1, c2], {'1': 1, '2': 1}, {}))


class TestStore(unittest.TestCase):
    def test_capacity_and_forget(self):
        s = MatchStore(':memory:')
        self.assertTrue(s.claim('A', '1', 'certain', ['x'], 'u'))
        self.assertFalse(s.claim('B', '1', 'certain', [], 'u'))
        self.assertTrue(s.claim('B', '1', 'certain', [], 'u', capacity=2))
        self.assertEqual(sorted(s.claims(['1'])['1']), ['A', 'B'])
        self.assertEqual(s.forget('A')['evidence'], ['x'])
        self.assertIsNone(s.lookup('A'))


class TestParameters(unittest.TestCase):
    def test_fhir_parameters(self):
        body = {'resourceType': 'Parameters', 'parameter': [
            {'name': 'cnp', 'valueString': CNP},
            {'name': 'datetime', 'valueDateTime': '2026-12-11T10:35:00'},
            {'name': 'modality', 'valueCode': 'CT'},
            {'name': 'modality', 'valueCode': 'SR'},
            {'name': 'studyInstanceUid', 'valueString': '1.2.3'},
        ]}
        qq = query_from_parameters(body)
        self.assertEqual((qq.cnp, qq.when, list(qq.modalities), qq.study_uid), (CNP, EXAM, ['CT', 'SR'], '1.2.3'))

    def test_bad_datetime(self):
        with self.assertRaises(ValueError):
            query_from_parameters({'datetime': 'yesterday'})

    def test_fhir_shape(self):
        authored = EXAM - timedelta(hours=2)
        src = FakeSources(rows=[req('100', authored)],
                          orders={'100': order('100', authored, EXAM + timedelta(minutes=4))})
        r = run(matching.match(q(), src))
        b = to_fhir(r, 'http://x').to_dict()
        e = b['entry'][0]
        self.assertEqual((b['total'], e['resource']['id'], e['search']['mode']), (1, '100', 'match'))
        self.assertEqual(e['search']['extension'][0]['valueCode'], 'certain')
        self.assertEqual(e['resource']['identifier'][0]['type']['coding'][0]['code'], 'ACSN')
        self.assertEqual(to_json(r)['request_id'], '100')


class TestNarrowByDt(unittest.TestCase):
    def rows(self, *times):
        return [{'id': str(i), 'date_time': t} for i, t in enumerate(times)]

    def test_halving_to_zero_keeps_the_last_set(self):
        rows = self.rows('2026-12-11T08:00', '2026-12-11T13:00')
        self.assertEqual(len(narrow_by_dt(rows, '2026-12-11T10:30')), 2)

    def test_single(self):
        rows = self.rows('2026-12-11T08:00', '2026-12-09T08:00')
        self.assertEqual([r['id'] for r in narrow_by_dt(rows, '2026-12-11T10:30')], ['0'])

    def test_unparsable_row_is_skipped(self):
        rows = self.rows('2026-12-11T08:00', 'ieri')
        self.assertEqual([r['id'] for r in narrow_by_dt(rows, '2026-12-11T10:30')], ['0'])

    def test_previous_year_on_first_of_january(self):
        self.assertEqual(_previous_year_for({'dt': '2027-01-01T03:00'}), 2026)
        self.assertIsNone(_previous_year_for({'dt': '2027-01-02T03:00'}))


if __name__ == '__main__':
    unittest.main()
