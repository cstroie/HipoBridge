#!/usr/bin/env python3
"""Replay study ↔ request matching (matching.py) over studies whose request
is known, and print COUNTS ONLY: by grade, right / wrong / unresolved. No
names, no CNPs, no UIDs are printed; wrong answers are listed by request id
with --show-wrong, for a person to look at.

The matcher runs in this process. It reads Hipocrate through a running
HippoBridge (/api routes, so the server's caches and session are reused,
always with background=1) and the PACS directly ([pacs] in hippobridge.cfg).
Nothing is written: the match store is an empty in-memory one, so no study
looks claimed. The accession and the worklist-UID shortcut are withheld, so
the matcher has to find each request on its own.

Sources of known pairs:
  --pacs-worklist DAYS   studies the worklist stamped in the last DAYS days:
                         StudyInstanceUID 1.2.840.99999999.1.{request id}
                         (devices that take the worklist; ultrasound here).
                         True ground truth.
  --csv FILE             rows study_uid,cnp,datetime,modality,description,request_id
                         (e.g. another app's matches): measures agreement. An
                         empty request_id counts what the matcher finds at all.

  HYP_USER/HYP_PASS (or --user/--password) as for the other tools.

Usage:
  .python/bin/python3 tools/match_replay.py --pacs-worklist 14 --limit 300
  .python/bin/python3 tools/match_replay.py --csv pairs.csv --show-wrong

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

import argparse
import asyncio
import csv
import os
import random
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import logging

import aiohttp

import matching
import pacs
from hippobridge import load_config
from matching import Config, HisUnavailable, Order, Query, _parse_dt
from matchstore import MatchStore

_WL_UID = re.compile(r'^1\.2\.840\.99999999\.1\.(\d+)$')


class HttpSources:
    """matching.Sources over a running HippoBridge's /api routes."""

    def __init__(self, session, base, pacs_query):
        self.s, self.base, self.pacs = session, base.rstrip('/'), pacs_query
        self.store = MatchStore(':memory:')
        self.fetches = 0

    async def _get(self, path, **params):
        self.fetches += 1
        params['background'] = '1'
        async with self.s.get(self.base + path, params=params) as r:
            if r.status in (401, 403):
                raise HisUnavailable(f'HTTP {r.status}')
            if r.status >= 500 and r.status != 503:
                raise HisUnavailable(f'HTTP {r.status}')
            try:
                return await r.json()
            except Exception:
                return {}

    async def patients_by_cnp(self, cnp):
        d = await self._get('/api/patient', q=cnp)
        if (d.get('patient') or {}).get('id'):
            return [str(d['patient']['id'])]
        return [str(p['id']) for p in d.get('patients') or [] if p.get('id')]

    async def patients_by_name(self, name):
        d = await self._get('/api/patient', q=name)
        if (d.get('patient') or {}).get('id'):
            return [{'id': str(d['patient']['id']), 'birth_date': d['patient'].get('birth_date') or ''}]
        return [{'id': str(p['id']), 'birth_date': p.get('birth_date') or ''} for p in d.get('patients') or []]

    async def requests(self, pid, type, year):
        d = await self._get('/api/request', patient=pid, type=type, year=str(year))
        return d.get('requests') or []

    async def order(self, rid):
        d = await self._get(f'/api/request/{rid}/patient')
        if d.get('status') != 'success':
            return None
        return Order(id=str(rid), cnp=str((d.get('patient') or {}).get('cnp') or ''),
                     authored=_parse_dt((d.get('request') or {}).get('date_time')),
                     performed=_parse_dt(d.get('performed_at')), cancelled=bool(d.get('cancelled')),
                     n_exams=len(d.get('exams') or []) or 1)

    async def stored(self, uid):
        return None

    async def claims(self, ids):
        return {}

    async def pacs_studies(self, cnp, day, modality):
        return None if not self.pacs else await self.pacs.patient_day(cnp, day.date(), modality)


async def worklist_pairs(pq, days, modality):
    """(Query, request id) for studies whose UID the worklist made."""
    out = []
    for n in range(1, days + 1):
        day = date.today() - timedelta(days=n)
        ident = pacs.Dataset()
        ident.QueryRetrieveLevel = 'STUDY'
        ident.PatientID = ''
        ident.StudyDate = day.strftime('%Y%m%d')
        ident.ModalitiesInStudy = modality
        ident.StudyTime = ''
        ident.StudyInstanceUID = ''
        ident.StudyDescription = ''
        found = await pq._find(ident) or []
        for ds in found:
            uid = str(getattr(ds, 'StudyInstanceUID', '') or '')
            m = _WL_UID.match(uid)
            start = pacs.dicom_datetime(getattr(ds, 'StudyDate', None), getattr(ds, 'StudyTime', None))
            cnp = str(getattr(ds, 'PatientID', '') or '').strip()
            if m and start and cnp:
                out.append((Query(when=_parse_dt(start), cnp=cnp, modalities=[modality], study_uid=uid,
                                  description=str(getattr(ds, 'StudyDescription', '') or '')), m.group(1)))
    return out


def csv_pairs(path):
    out = []
    with open(path, newline='') as f:
        for row in csv.DictReader(f):
            when = _parse_dt(row.get('datetime'))
            if not when:
                continue
            out.append((Query(when=when, cnp=(row.get('cnp') or '').strip(),
                              modalities=[(row.get('modality') or '').strip().upper()],
                              description=row.get('description') or '',
                              study_uid=(row.get('study_uid') or '').strip()),
                        (row.get('request_id') or '').strip() or None))
    return out


async def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--base', default='http://127.0.0.1:44660')
    ap.add_argument('--user', default=os.environ.get('HYP_USER', ''))
    ap.add_argument('--password', default=os.environ.get('HYP_PASS', ''))
    ap.add_argument('--pacs-worklist', type=int, metavar='DAYS')
    ap.add_argument('--modality', default='US', help='modality for --pacs-worklist (default US)')
    ap.add_argument('--csv')
    ap.add_argument('--limit', type=int, default=300)
    ap.add_argument('--no-pacs', action='store_true', help='skip the patient-day PACS step')
    ap.add_argument('--strong-min', type=float)
    ap.add_argument('--tolerance-h', type=float)
    ap.add_argument('--show-wrong', action='store_true', help='list wrong/unresolved cases by request id')
    a = ap.parse_args()
    # pynetdicom logs each C-FIND response at INFO, patient name and ID included.
    logging.getLogger('pynetdicom').setLevel(logging.WARNING)
    if not a.user or not a.password:
        sys.exit('HYP_USER/HYP_PASS (or --user/--password) are required')

    config = load_config(os.path.join(os.path.dirname(__file__), '..', 'hippobridge.cfg'))
    cfg = Config(lookback_days=config.getint('match', 'lookback_days'),
                 window_before_h=config.getfloat('match', 'window_before_h'),
                 strong_min=a.strong_min or config.getfloat('match', 'strong_min'),
                 tolerance_h=a.tolerance_h or config.getfloat('match', 'tolerance_h'),
                 max_open=config.getint('match', 'max_open'))
    pq = pacs.start_pacs_query(config)

    if a.pacs_worklist:
        if not pq:
            sys.exit('--pacs-worklist needs [pacs] host in hippobridge.cfg')
        pairs = await worklist_pairs(pq, a.pacs_worklist, a.modality)
    elif a.csv:
        pairs = csv_pairs(a.csv)
    else:
        sys.exit('give --pacs-worklist DAYS or --csv FILE')
    random.seed(1)
    random.shuffle(pairs)
    pairs = pairs[:a.limit]

    # The answer must be found, not read off the accession or the UID.
    matching.request_id_from = lambda accession, study_uid: None
    from hippoclient import identify_study_type_and_region
    region_of = lambda d: identify_study_type_and_region(d)[1]

    tally = Counter()
    wrong = []
    auth = aiohttp.BasicAuth(a.user, a.password)
    async with aiohttp.ClientSession(auth=auth, timeout=aiohttp.ClientTimeout(total=600)) as s:
        src = HttpSources(s, a.base, None if a.no_pacs else pq)
        for i, (q, truth) in enumerate(pairs, 1):
            q.accession = ''
            try:
                r = await matching.match(q, src, cfg, region_of=region_of)
            except HisUnavailable:
                tally['his-unavailable'] += 1
                continue
            if truth is None:   # no known request: what the matcher finds at all
                tally[f"(unknown) {r.outcome}" + (f" {r.best.grade}" if r.outcome == 'matched' else '')] += 1
            elif r.outcome == 'matched':
                ok = r.best.id == truth
                tally[f"{r.best.grade} {'right' if ok else 'WRONG'}"] += 1
                if not ok:
                    wrong.append((r.best.grade, truth, r.best.id, r.best.evidence))
            else:
                listed = truth in {c.id for c in r.candidates}
                tally[f"{r.outcome} ({'truth listed' if listed else 'truth not listed'})"] += 1
                if a.show_wrong and r.outcome != 'no-patient':
                    wrong.append((r.outcome, truth, [c.id for c in r.candidates][:4], r.reason))
            if i % 25 == 0:
                print(f'  {i}/{len(pairs)} done, {src.fetches} fetches', file=sys.stderr)

    n = sum(tally.values())
    print(f'{n} studies (strong_min={cfg.strong_min} min, tolerance={cfg.tolerance_h} h, '
          f'PACS day step {"off" if a.no_pacs or not pq else "on"})')
    for k, v in sorted(tally.items()):
        print(f'  {k:40s} {v:5d}  {100 * v / max(n, 1):5.1f} %')
    if a.show_wrong:
        for w in wrong:
            print('  ', *w)


if __name__ == '__main__':
    asyncio.run(main())
