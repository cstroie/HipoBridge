#!/usr/bin/env python3
"""Study ↔ request matching: which Hipocrate request (cerere) a PACS study
belongs to.

Pure logic. Everything that reads Hipocrate, the PACS or the match store is
reached through a `Sources` object the caller passes in (hippobridge.py binds
it to the caller's credentials; tests pass a fake), so this module never does
I/O of its own and runs offline in tests.

The answer is a grade per candidate, FHIR Patient $match style:
  certain   — accession verified, or marked performed within strong_min of
              the study and nothing else competes;
  probable  — one request fits (performed within tolerance, or written
              before the exam within window_before_h and alone);
  possible  — several fit, or only weak evidence: shown, never applied.
Callers act on certain/probable only. Fail-safe means: when in doubt,
"possible" — a wrong certain is the one outcome to avoid.

See docs/ARCHITECTURE.md, "Study ↔ request matching".

Copyright (C) 2026 Costin Stroie <costinstroie@eridu.eu.org>

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""

import itertools
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Protocol, Sequence

from extractors import parse_cnp

# DICOM modality → Hipocrate request types, most likely first. One table for
# the whole server (hippoclient.DICOM_MODALITY, worklist._MODALITY_CODE and
# hippoclient._SEARCH_MODALITY each answer a different question).
TYPES_FOR_MODALITY: Dict[str, List[str]] = {
    'CT': ['ct'],
    'CR': ['radio'],
    'DX': ['radio'],
    'MG': ['radio'],
    'PX': ['radio'],
    'RF': ['rads', 'radio'],
    'XA': ['rads', 'radio'],
    'MR': ['irm'],
    'US': ['eco'],
}
IMAGING_TYPES = ['radio', 'ct', 'irm', 'eco', 'rads']
# Not the modality of an exam: an SR, a key-object note, a presentation state.
_SIDE_MODALITIES = {'SR', 'KO', 'PR', 'DOC', 'OT', 'REG', 'SEG'}

# The worklist stamps StudyInstanceUID = 1.2.840.99999999.1.{request_id}
# (worklist.py, docs/WORKLIST.md), so such a UID names its request.
_WORKLIST_UID_RE = re.compile(r'^1\.2\.840\.99999999\.1\.(\d+)$')
# Request ids are 7 digits (2026); devices that number studies themselves
# use other lengths (6-digit DX accessions), which would only cost a fetch.
_ACCESSION_RE = re.compile(r'^\d{7,9}$')

# DICOM BodyPartExamined (PS3.16 CID 4031 terms) → regions.cfg region names.
# Only parts whose region is unambiguous; anything else stays unknown.
BODY_PART_REGION: Dict[str, str] = {
    'CHEST': 'chest', 'THORAX': 'chest', 'LUNG': 'chest',
    'ABDOMEN': 'abdomen', 'KIDNEY': 'abdomen', 'LIVER': 'abdomen',
    'SKULL': 'skull', 'HEAD': 'skull', 'BRAIN': 'brain',
    'SINUS': 'sinuses', 'NOSE': 'nose', 'JAW': 'mandible', 'TMJ': 'mandible',
    'NECK': 'neck', 'LARYNX': 'neck',
    'SPINE': 'spine', 'CSPINE': 'spine', 'TSPINE': 'spine', 'LSPINE': 'spine',
    'SSPINE': 'spine', 'COCCYX': 'spine', 'SACRUM': 'spine',
    'PELVIS': 'pelvis', 'HIP': 'hip',
    'HAND': 'hand', 'WRIST': 'hand', 'FINGER': 'hand',
    'FOREARM': 'upper_limb', 'ARM': 'upper_limb', 'HUMERUS': 'upper_limb',
    'ELBOW': 'elbow', 'SHOULDER': 'shoulder', 'CLAVICLE': 'clavicle',
    'SCAPULA': 'shoulder', 'RIB': 'ribs', 'RIBS': 'ribs', 'STERNUM': 'sternum',
    'KNEE': 'knee', 'FEMUR': 'lower_limb', 'LEG': 'lower_limb', 'TIBIA': 'lower_limb',
    'ANKLE': 'ankle', 'FOOT': 'foot', 'TOE': 'foot', 'HEEL': 'foot',
}


@dataclass
class Config:
    lookback_days: int = 30        # oldest request still considered
    window_before_h: float = 168   # an unperformed request this old still "fits"
    after_h: float = 2             # written this long after the exam still fits
    late_h: float = 24             # written later than this: not a candidate at all
    strong_min: float = 15         # performed this close: strong evidence
    tolerance_h: float = 2         # performed this close: good evidence
    max_open: int = 6              # order forms opened per match


@dataclass
class Query:
    when: datetime                       # the exam (study) start, naive local time
    cnp: str = ''
    name: str = ''
    birth_date: str = ''                 # YYYY-MM-DD
    modalities: Sequence[str] = ()
    body_part: str = ''
    description: str = ''
    accession: str = ''
    study_uid: str = ''


@dataclass
class Order:
    """What an opened order form (cerere.asp) says."""
    id: str
    cnp: str = ''
    authored: Optional[datetime] = None
    performed: Optional[datetime] = None
    cancelled: bool = False
    n_exams: int = 1


@dataclass
class Candidate:
    id: str
    type: str = ''
    authored: Optional[datetime] = None
    regions: List[str] = field(default_factory=list)
    order: Optional[Order] = None        # set once the form was opened
    tier: str = ''                       # S | G | W | X, see _tier
    grade: str = ''
    score: float = 0.0
    evidence: List[str] = field(default_factory=list)

    @property
    def n_exams(self) -> int:
        return max(1, self.order.n_exams) if self.order else 1


@dataclass
class Result:
    outcome: str                          # matched | ambiguous | no-request | no-patient | his-unavailable | bad-input
    candidates: List[Candidate] = field(default_factory=list)
    reason: str = ''
    patient_ids: List[str] = field(default_factory=list)
    cnp: str = ''                         # the verified patient key, for the store
    pacs_checked: bool = False

    @property
    def best(self) -> Optional[Candidate]:
        return self.candidates[0] if self.candidates else None


class HisUnavailable(Exception):
    """Hipocrate (or the session) could not answer; nothing can be concluded."""


class Sources(Protocol):
    async def patients_by_cnp(self, cnp: str) -> List[str]: ...
    async def patients_by_name(self, name: str) -> List[dict]: ...      # [{'id', 'birth_date'}]
    async def requests(self, patient_id: str, type: str, year: int) -> List[dict]: ...
    async def order(self, request_id: str) -> Optional[Order]: ...
    async def stored(self, study_uid: str) -> Optional[dict]: ...        # {'request_id', 'grade', ...}
    async def claims(self, request_ids: List[str]) -> Dict[str, List[str]]: ...  # id → study uids
    async def pacs_studies(self, cnp: str, day: datetime, modality: str) -> Optional[List[dict]]: ...  # [{'uid', 'start'}]


GRADES = ['certain', 'probable', 'possible']


def _down(grade: str, steps: int = 1) -> str:
    return GRADES[min(len(GRADES) - 1, GRADES.index(grade) + steps)]


def _parse_dt(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    s = str(value or '').strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace('Z', '+00:00').replace(' ', 'T')).replace(tzinfo=None)
    except ValueError:
        return None


def exam_modality(modalities: Sequence[str]) -> str:
    """The exam's modality out of ModalitiesInStudy (which also lists SR/KO/PR)."""
    mods = [str(m).strip().upper() for m in modalities if str(m).strip()]
    for m in mods:
        if m in TYPES_FOR_MODALITY:
            return m
    for m in mods:
        if m not in _SIDE_MODALITIES:
            return m
    return mods[0] if mods else ''


def types_for(modalities: Sequence[str]) -> List[str]:
    return TYPES_FOR_MODALITY.get(exam_modality(modalities)) or list(IMAGING_TYPES)


def request_id_from(accession: str, study_uid: str) -> Optional[str]:
    """The request an accession or a worklist-made study UID names, if any."""
    m = _WORKLIST_UID_RE.match((study_uid or '').strip())
    if m:
        return m.group(1)
    acc = (accession or '').strip()
    return acc if _ACCESSION_RE.match(acc) else None


def study_regions(query: Query, region_of=None) -> set:
    """Regions the study names: BodyPartExamined through BODY_PART_REGION,
    and the description through region_of (hippoclient's regions.cfg rules,
    which know Hipocrate's Romanian exam names — some devices copy them)."""
    out = set()
    bp = re.sub(r'[^A-Z]', '', (query.body_part or '').upper())
    if bp in BODY_PART_REGION:
        out.add(BODY_PART_REGION[bp])
    if region_of and query.description:
        r = region_of(query.description)
        if r and r != 'unknown':
            out.add(r)
    return out


def _tier(c: Candidate, when: datetime, cfg: Config) -> str:
    """S: performed within strong_min; G: performed within tolerance;
    W: not (known to be) performed, written in the window before the exam;
    X: evidence against (performed at another time, too old, written late)."""
    o = c.order
    if o and o.performed:
        delta = abs((o.performed - when).total_seconds()) / 60
        c.evidence.append(f"performed-time {round(delta)} min")
        if delta <= cfg.strong_min:
            return 'S'
        if delta <= cfg.tolerance_h * 60:
            return 'G'
        return 'X'
    if not c.authored:
        return 'X'
    hours = (when - c.authored).total_seconds() / 3600
    if hours >= 0:
        c.evidence.append(f"requested-before {round(hours, 1)} h")
    else:
        c.evidence.append(f"requested-after {round(-hours, 1)} h")
    if -cfg.after_h <= hours <= cfg.window_before_h:
        return 'W'
    return 'X'


_TIER_GRADE = {'S': 'certain', 'G': 'probable', 'W': 'probable', 'X': 'possible'}
_TIER_SCORE = {'S': 0.95, 'G': 0.8, 'W': 0.65, 'X': 0.3}


def _distance(c: Candidate, when: datetime) -> float:
    """Minutes between the exam and the candidate's best-known time."""
    t = c.order.performed if c.order and c.order.performed else c.authored
    if not t:
        return 1e9
    minutes = (when - t).total_seconds() / 60
    # Written after the exam is less likely than the same gap before it.
    return minutes if minutes >= 0 else -minutes * 3


def _rank(c: Candidate, when: datetime):
    return ('SGWX'.index(c.tier), 'region-mismatch' in c.evidence, 'region' not in c.evidence,
            _distance(c, when))


def assign(studies: List[dict], cands: List[Candidate], capacity: Dict[str, int],
           fixed: Dict[str, str]) -> Optional[Dict[str, Optional[str]]]:
    """Give each of the patient's studies that day one request (or none),
    minimising the time distance. `studies`: [{'uid', 'start'}]; `fixed`:
    studies already linked in the store (they keep their request). A request
    takes at most `capacity[id]` studies. Returns {uid: request_id|None}, or
    None when two assignments cost the same (no unique answer)."""
    free = [s for s in studies if s['uid'] not in fixed]
    cap = dict(capacity)
    for rid in fixed.values():
        if rid in cap:
            cap[rid] -= 1
    options = [c for c in cands if c.tier in 'SGW' and cap.get(c.id, 0) > 0]
    if len(free) > 6 or len(options) > 8:
        return None   # far beyond a patient's day: refuse rather than guess

    def cost(study, c):
        t0 = _parse_dt(study.get('start'))
        if not t0:
            return 1e6
        if c.order and c.order.performed:
            return abs((c.order.performed - t0).total_seconds()) / 60
        if c.authored and c.authored <= t0 + timedelta(hours=2):
            return 600 + (t0 - c.authored).total_seconds() / 3600   # unperformed: after any performed fit
        return 1e5

    UNASSIGNED = 5e4
    best_cost, best, tie = None, None, False
    choices = [None] + options
    for combo in itertools.product(choices, repeat=len(free)):
        used: Dict[str, int] = {}
        ok = True
        total = 0.0
        for s, c in zip(free, combo):
            if c is None:
                total += UNASSIGNED
                continue
            used[c.id] = used.get(c.id, 0) + 1
            if used[c.id] > cap[c.id]:
                ok = False
                break
            total += cost(s, c)
        if not ok:
            continue
        if best_cost is None or total < best_cost - 1e-6:
            best_cost, best, tie = total, combo, False
        elif abs(total - best_cost) <= 1e-6 and combo != best:
            tie = True
    if best is None or tie:
        return None
    out = {s['uid']: (c.id if c else None) for s, c in zip(free, best)}
    out.update(fixed)
    return out


async def match(q: Query, src: Sources, cfg: Config = Config(), region_of=None) -> Result:
    if not isinstance(q.when, datetime):
        return Result('bad-input', reason='datetime is required')
    q.cnp = (q.cnp or '').strip()

    # 0. Already linked.
    if q.study_uid:
        row = await src.stored(q.study_uid)
        if row:
            o = await src.order(row['request_id'])
            if o and not o.cancelled and (not q.cnp or o.cnp == q.cnp):
                grade = row.get('grade') if row.get('grade') in GRADES else 'probable'
                c = Candidate(id=o.id, authored=o.authored, order=o, tier='S', grade=grade,
                              score=1.0 if grade == 'certain' else 0.8,
                              evidence=['stored'] + list(row.get('evidence') or []))
                return Result('matched', [c], cnp=o.cnp)

    # 1. The accession (or a worklist-made study UID) names the request.
    notes: List[str] = []
    rid = request_id_from(q.accession, q.study_uid)
    if rid:
        o = await src.order(rid)
        if o and o.cnp and q.cnp and o.cnp == q.cnp and not o.cancelled:
            c = Candidate(id=o.id, authored=o.authored, order=o, tier='S', grade='certain', score=1.0,
                          evidence=['accession'])
            return Result('matched', [c], cnp=o.cnp)
        if o and o.cnp and q.cnp and o.cnp != q.cnp:
            notes.append('accession-other-patient')
        elif o and o.cancelled:
            notes.append('accession-cancelled')

    # 2. The patient.
    patient_ids: List[str] = []
    if q.cnp and parse_cnp(q.cnp).get('valid'):
        patient_ids = await src.patients_by_cnp(q.cnp)
    elif q.name:
        found = await src.patients_by_name(q.name)
        if q.birth_date:
            found = [p for p in found if (p.get('birth_date') or '')[:10] == q.birth_date[:10]]
        if len(found) == 1:
            patient_ids = [found[0]['id']]
        elif found:
            return Result('no-patient', reason='name matches several patients')
    if not patient_ids:
        return Result('no-patient', reason='patient not found')

    # 3. Candidates: requests of the fitting types written in the window.
    lo = q.when - timedelta(days=cfg.lookback_days)
    hi = q.when + timedelta(hours=cfg.late_h)
    years = sorted({lo.year, q.when.year, hi.year})
    wanted = types_for(q.modalities)
    by_id: Dict[str, Candidate] = {}
    for pid in patient_ids:
        for t in wanted:
            for y in years:
                for row in await src.requests(pid, t, y):
                    rid_ = str(row.get('id') or '')
                    authored = _parse_dt(row.get('date_time'))
                    if not rid_ or rid_ in by_id or not authored or not lo <= authored <= hi:
                        continue
                    if row.get('type') and row['type'] != t:
                        continue
                    by_id[rid_] = Candidate(id=rid_, type=t, authored=authored,
                                            regions=list(row.get('regions') or []))
    if not by_id:
        return Result('no-request', reason='no request of this type in the window', patient_ids=patient_ids)

    # 4. Open the forms, nearest first; drop other patients' and cancelled ones.
    cands = sorted(by_id.values(), key=lambda c: _distance(c, q.when))
    for c in cands[:cfg.max_open]:
        c.order = await src.order(c.id)
    kept: List[Candidate] = []
    verified_cnp = ''
    for c in cands:
        o = c.order
        if o and o.cancelled:
            continue
        if o and q.cnp and o.cnp and o.cnp != q.cnp:
            continue
        if o and o.performed and o.performed.date() != q.when.date() \
                and abs((o.performed - q.when).total_seconds()) > cfg.tolerance_h * 3600:
            continue   # performed on another day: another exam
        if o and o.cnp:
            verified_cnp = verified_cnp or o.cnp
        kept.append(c)
    if not kept:
        return Result('no-request', reason='every request in the window is cancelled or performed elsewhere',
                      patient_ids=patient_ids)

    # Evidence.
    regions = study_regions(q, region_of)
    claims = await src.claims([c.id for c in kept])
    for c in kept:
        c.tier = _tier(c, q.when, cfg)
        if regions and c.regions:
            c.evidence.append('region' if regions & set(c.regions) else 'region-mismatch')
        others = [u for u in claims.get(c.id, []) if u != q.study_uid]
        if others and not q.study_uid:
            # Without the study's UID the claim may well be this very study.
            c.evidence.append('claimed-by-a-study')
        elif others:
            c.evidence.append(f"claimed-by-other-study {len(others)}/{c.n_exams}")
            if len(others) >= c.n_exams:
                c.tier = 'X'
                c.evidence.append('claimed-full')

    # 5. The patient's day in the PACS: give each study its own request.
    pacs_checked = False
    competing = [c for c in kept if c.tier in 'SGW']
    if q.study_uid and q.cnp:
        studies = await src.pacs_studies(q.cnp, q.when, exam_modality(q.modalities))
        if studies is not None:
            pacs_checked = True
            if not any(s.get('uid') == q.study_uid for s in studies):
                studies = studies + [{'uid': q.study_uid, 'start': q.when.isoformat()}]
            if len(studies) > 1 and competing:
                fixed = {}
                for c in competing:
                    for u in claims.get(c.id, []):
                        if u != q.study_uid and any(s.get('uid') == u for s in studies):
                            fixed[u] = c.id
                plan = assign(studies, competing, {c.id: c.n_exams for c in competing}, fixed)
                if plan is None:
                    for c in competing:
                        c.evidence.append('pacs-day-ambiguous')
                else:
                    mine = plan.get(q.study_uid)
                    for c in competing:
                        if c.id == mine:
                            c.evidence.append(f"pacs-day {len(studies)} studies")
                        elif c.id in plan.values():
                            c.evidence.append('pacs-day-other-study')
                    competing = [c for c in competing if c.id == mine or c.id not in plan.values()]
                    if mine is None:
                        competing = []

    # 6. Grade.
    for c in kept:
        c.grade = _TIER_GRADE[c.tier]
        c.score = _TIER_SCORE[c.tier]
        if 'region-mismatch' in c.evidence:
            c.grade, c.score = _down(c.grade), c.score - 0.1
        elif 'region' in c.evidence:
            c.score += 0.03
        if any(e.startswith('claimed-by-other-study') for e in c.evidence) and c.tier != 'X':
            c.grade, c.score = _down(c.grade), c.score - 0.1
        if 'claimed-by-a-study' in c.evidence:
            c.grade = 'possible'
        if 'pacs-day-ambiguous' in c.evidence:
            c.grade = _down(c.grade, 2)
        if c not in competing and c.tier != 'X':
            c.grade, c.score = 'possible', min(c.score, 0.4)   # taken by another study that day
    competing.sort(key=lambda c: _rank(c, q.when))
    if competing:
        best = competing[0]
        rivals = competing[1:]
        if rivals:
            close = [r for r in rivals if r.tier in 'SG']
            if best.tier == 'W':
                # Two unperformed requests: nothing tells them apart.
                for c in competing:
                    c.grade = 'possible'
            elif close:
                best.grade = _down(best.grade)
                for r in rivals:
                    r.grade = 'possible'
            else:
                for r in rivals:
                    r.grade = 'possible'
                if not pacs_checked:
                    best.grade = GRADES[max(GRADES.index(best.grade), GRADES.index('probable'))]
    for c in kept:
        c.score = round(max(0.0, min(1.0, c.score)), 2)
    kept.sort(key=lambda c: (GRADES.index(c.grade), _rank(c, q.when)))
    if notes and kept:
        kept[0].evidence.extend(notes)

    best = kept[0]
    sure = [c for c in kept if c.grade in ('certain', 'probable')]
    reason = ''
    if len(sure) == 1 and sure[0] is best:
        outcome = 'matched'
    elif not any(c.tier in 'SGW' for c in kept):
        outcome = 'no-request'   # only requests the evidence speaks against: shown, as possible
        reason = 'no request fits the study; the ones listed are against the evidence'
    else:
        outcome = 'ambiguous'
        reason = ('a fitting request is already linked to a study: send studyInstanceUid'
                  if any('claimed-by-a-study' in c.evidence for c in kept)
                  else 'several requests fit the study equally')
        for c in kept:
            if c.grade != 'possible':
                c.grade = 'possible'
    return Result(outcome, kept, reason=reason, patient_ids=patient_ids, cnp=verified_cnp or q.cnp,
                  pacs_checked=pacs_checked)
