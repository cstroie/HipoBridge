#!/usr/bin/env python3
"""matching.py's Sources, bound to one HTTP request's Hipocrate credentials,
the PACS (pacs.PacsQuery) and the match store; plus the request parsing
and the FHIR/JSON shapes of a match result.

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

import logging
from datetime import datetime
from typing import Dict, List, Optional

from fhir import Bundle, OperationOutcome
from hippoclient import (ANALYSIS_TYPES, HippoClientCerere, HippoClientPatientSearch,
                         HippoClientServiceRequestSearch, evict_patient_cache)
from matching import HisUnavailable, Order, Query, Result, _parse_dt

logger = logging.getLogger('Matching')

MATCH_GRADE_URL = 'http://hl7.org/fhir/StructureDefinition/match-grade'

# Parameters accepted by $match (FHIR Parameters.parameter[].name) → Query field.
PARAMS = {
    'cnp': 'cnp', 'name': 'name', 'birthDate': 'birth_date', 'datetime': 'when',
    'modality': 'modalities', 'bodyPart': 'body_part', 'description': 'description',
    'accession': 'accession', 'studyInstanceUid': 'study_uid',
}


def _unavailable(data) -> bool:
    msg = str(data.get('message') or '').lower()
    return 'authentication failed' in msg or 'returned its main page' in msg or 'timeout' in msg


class HisSources:
    """Everything matching.match() reads, for one caller."""

    def __init__(self, service_url: str, http_request, store, pacs_query, background=None,
                 refresh: bool = False) -> None:
        self._url = service_url
        self._req = http_request
        self._store = store
        self._pacs = pacs_query
        self._background = background
        self._refresh = refresh
        self._refreshed: set = set()
        self._orders: Dict[str, Optional[Order]] = {}
        self.fetches = 0

    async def _yield(self) -> None:
        self.fetches += 1
        if self._background:
            await self._background()

    async def patients_by_cnp(self, cnp: str) -> List[str]:
        await self._yield()
        data = await HippoClientPatientSearch(self._url, self._req).search(cnp)
        if data.get('status') == 'error':
            if _unavailable(data):
                raise HisUnavailable(data.get('message'))
            return []
        if data.get('patient.id'):
            return [str(data.get('patient.id'))]
        return [str(p['id']) for p in data.get('patients') or [] if p.get('id')]

    async def patients_by_name(self, name: str) -> List[dict]:
        await self._yield()
        data = await HippoClientPatientSearch(self._url, self._req).search(name)
        if data.get('status') == 'error':
            if _unavailable(data):
                raise HisUnavailable(data.get('message'))
            return []
        if data.get('patient.id'):
            return [{'id': str(data.get('patient.id')), 'birth_date': data.get('patient.birth_date') or ''}]
        return [{'id': str(p['id']), 'birth_date': p.get('birth_date') or ''}
                for p in data.get('patients') or [] if p.get('id')]

    async def requests(self, patient_id: str, type: str, year: int) -> List[dict]:
        client = HippoClientServiceRequestSearch(self._url, self._req)
        if self._refresh and patient_id not in self._refreshed:
            self._refreshed.add(patient_id)
            await evict_patient_cache(client, patient_id)
        await self._yield()
        data = await client.search(patient_id, type=type, year=year)
        if data.get('status') == 'error':
            if _unavailable(data):
                raise HisUnavailable(data.get('message'))
            return []
        return list(data.get('requests') or [])

    async def order(self, request_id: str) -> Optional[Order]:
        if request_id in self._orders:
            return self._orders[request_id]
        await self._yield()
        data = await HippoClientCerere(self._url, self._req).fetch_and_parse(id=request_id)
        if data.get('status') == 'error':
            # Hipocrate answers an id it doesn't know with its main page, so
            # here that means "no such request" (e.g. a device's own
            # accession numbering), not an outage. A failed login still is one.
            if 'authentication failed' in str(data.get('message') or '').lower():
                raise HisUnavailable(data.get('message'))
            self._orders[request_id] = None   # a form this user can't open, or no such request
            return None
        o = Order(id=str(request_id),
                  cnp=str(data.get('patient.cnp') or '').strip(),
                  authored=_parse_dt(data.get('request.date_time')),
                  performed=_parse_dt(data.get('performed_at')),
                  cancelled=bool(data.get('cancelled')),
                  n_exams=len(data.get('exams') or []) or 1)
        self._orders[request_id] = o
        return o

    async def stored(self, study_uid: str) -> Optional[dict]:
        return self._store.lookup(study_uid) if self._store else None

    async def claims(self, request_ids: List[str]) -> Dict[str, List[str]]:
        return self._store.claims(request_ids) if self._store else {}

    async def pacs_studies(self, cnp: str, day: datetime, modality: str) -> Optional[List[dict]]:
        if not self._pacs:
            return None
        return await self._pacs.patient_day(cnp, day.date(), modality)


def query_from_parameters(body) -> Query:
    """A FHIR Parameters resource (or a plain JSON object) → Query.
    Raises ValueError with the reason on bad input."""
    if not isinstance(body, dict):
        raise ValueError('body must be a FHIR Parameters resource')
    values: Dict[str, object] = {}
    if body.get('resourceType') == 'Parameters':
        for p in body.get('parameter') or []:
            name = p.get('name')
            if name not in PARAMS:
                continue
            v = next((p[k] for k in p if k.startswith('value')), None)
            if name == 'modality':
                values.setdefault(name, []).append(v)
            else:
                values[name] = v
    else:
        values = {k: body[k] for k in PARAMS if k in body}
    when = _parse_dt(values.get('datetime'))
    if values.get('datetime') and not when:
        raise ValueError('datetime is not an ISO date-time')
    mods = values.get('modality') or []
    if isinstance(mods, str):
        mods = [m for m in mods.replace('\\', ',').split(',')]
    return Query(when=when, cnp=str(values.get('cnp') or '').strip(),
                 name=str(values.get('name') or '').replace('^', ' ').strip(),
                 birth_date=str(values.get('birthDate') or '')[:10],
                 modalities=[str(m).strip().upper() for m in mods if str(m).strip()],
                 body_part=str(values.get('bodyPart') or ''),
                 description=str(values.get('description') or ''),
                 accession=str(values.get('accession') or '').strip(),
                 study_uid=str(values.get('studyInstanceUid') or '').strip())


def fill_from_pacs(q: Query, study: dict) -> None:
    """Fill what the caller left out from the PACS's own record of the study."""
    if not q.cnp:
        q.cnp = study.get('cnp') or ''
    if not q.name:
        q.name = study.get('name') or ''
    if not q.birth_date:
        q.birth_date = study.get('birth_date') or ''
    if not q.when:
        q.when = _parse_dt(study.get('start'))
    if not q.modalities:
        q.modalities = study.get('modalities') or []
    if not q.description:
        q.description = study.get('description') or ''
    if not q.accession:
        q.accession = study.get('accession') or ''


_OUTCOME_ISSUE = {
    'no-patient': ('not-found', 'information'),
    'no-request': ('not-found', 'information'),
    'ambiguous': ('multiple-matches', 'warning'),
    'his-unavailable': ('transient', 'error'),
    'bad-input': ('required', 'error'),
    'pacs-unavailable': ('transient', 'error'),
}


def _service_request(c, base: str, patient_ids: List[str]) -> dict:
    o = c.order
    status = 'active'
    if o and o.performed:
        status = 'completed'
    sr = {
        'resourceType': 'ServiceRequest',
        'id': c.id,
        'status': status,
        'intent': 'order',
        # The request id is also the exam's accession number (the schedule's
        # #NNNNNNN; the worklist sends it as AccessionNumber).
        'identifier': [{'system': f'{base}/fhir/NamingSystem/request-id', 'value': c.id,
                        'type': {'coding': [{'system': 'http://terminology.hl7.org/CodeSystem/v2-0203',
                                             'code': 'ACSN', 'display': 'Accession ID'}]}}],
    }
    if c.type:
        sr['code'] = {'coding': [{'system': f'{base}/fhir/CodeSystem/analysis-types', 'code': c.type,
                                  'display': ANALYSIS_TYPES.get(c.type, {}).get('display', c.type)}]}
    if c.authored:
        sr['authoredOn'] = c.authored.isoformat(timespec='minutes')
    if o and o.performed:
        sr['occurrenceDateTime'] = o.performed.isoformat(timespec='minutes')
    if c.regions:
        sr['bodySite'] = [{'text': r} for r in c.regions]
    if len(patient_ids) == 1:
        sr['subject'] = {'reference': f'Patient/{patient_ids[0]}'}
    return sr


def to_fhir(result: Result, base: str) -> Bundle:
    bundle = Bundle(type='searchset', total=0, timestamp=datetime.now().astimezone().isoformat(timespec='seconds'))
    for c in result.candidates:
        bundle.append_entry(
            resource=_service_request(c, base, result.patient_ids),
            fullUrl=f'{base}/fhir/ServiceRequest/{c.id}',
            search={'mode': 'match', 'score': c.score, 'extension': [
                {'url': MATCH_GRADE_URL, 'valueCode': c.grade},
                *({'url': f'{base}/fhir/StructureDefinition/match-evidence', 'valueString': e}
                  for e in c.evidence)]})
    if result.outcome != 'matched':
        code, severity = _OUTCOME_ISSUE.get(result.outcome, ('processing', 'error'))
        oo = OperationOutcome.from_error(message=result.reason or result.outcome, code=code, severity=severity)
        oo['issue'][0]['details']['coding'] = [{'system': f'{base}/fhir/CodeSystem/match-outcome',
                                                'code': result.outcome}]
        bundle.append_entry(resource=oo, search={'mode': 'outcome'})
    bundle['total'] = len(result.candidates)
    return bundle


def to_json(result: Result) -> dict:
    return {
        'status': 'success',
        'outcome': result.outcome,
        'reason': result.reason,
        'request_id': result.best.id if result.outcome == 'matched' and result.best else None,
        'pacs_checked': result.pacs_checked,
        'candidates': [{
            'id': c.id, 'type': c.type, 'grade': c.grade, 'score': c.score, 'evidence': c.evidence,
            'authored_on': c.authored.isoformat(timespec='minutes') if c.authored else None,
            'performed_at': c.order.performed.isoformat(timespec='minutes') if c.order and c.order.performed else None,
            'regions': c.regions,
        } for c in result.candidates],
    }
