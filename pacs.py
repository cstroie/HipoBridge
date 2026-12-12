#!/usr/bin/env python3
"""PACS "study performed" checker (DICOM Query/Retrieve SCU).

Periodically checks whether currently-scheduled imaging patients already
have a study in the external PACS, by C-FIND at STUDY level keyed on
PatientID = CNP (not AccessionNumber — many modalities never go through
hippobridge's own MWL/MPPS, so accession numbers don't reliably line up
across all devices; CNP is the one identifier every device and every
Hipocrate record share).

This is a signal independent of Hipocrate's own "performed_at" (Data
Efectuarii) field, which is only ever set when staff manually mark it —
some devices never trigger that. If images landed in the PACS, the exam
happened, regardless of whether Hipocrate's own status was ever updated.

Configuration: the [pacs] section of hippobridge.cfg (not a separate file —
this subsystem has exactly one PACS to talk to, unlike worklist.cfg's
per-device profiles).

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

import asyncio
import logging
import os
import threading
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

try:
    from pydicom import Dataset
    from pynetdicom import AE
    from pynetdicom.sop_class import Verification, StudyRootQueryRetrieveInformationModelFind
    DICOM_AVAILABLE = True
except ImportError:
    DICOM_AVAILABLE = False

from worklist import WorklistRefresher, WorklistCache, _MODALITY_CODE, _MODALITY_SLUG_TO_LAB_ID
from extractors import parse_cnp

logger = logging.getLogger('Pacs')

_ENV_USER_KEYS = ('HYP_USER',)
_ENV_PASS_KEYS = ('HYP_PASS',)

# Confidence ranking used when a single query returns multiple matching
# studies — the strongest classification found wins (see _query_pacs_sync).
_OUTCOME_RANK = {'not_found': 0, 'error': 0, 'likely': 1, 'performed': 2}


def dicom_datetime(date_s, time_s) -> Optional[str]:
    """DICOM DA 'YYYYMMDD' + TM 'HHMM[SS[.ffffff]]' -> 'YYYY-MM-DDTHH:MM:SS',
    or None when either part is missing or malformed."""
    d = str(date_s or '').strip()
    t = str(time_s or '').strip().split('.')[0]
    if len(d) != 8 or len(t) < 4 or not (d.isdigit() and t.isdigit()):
        return None
    t = (t + '00')[:6]
    try:
        return datetime.strptime(d + t, '%Y%m%d%H%M%S').isoformat(timespec='seconds')
    except ValueError:
        return None


def _load_config(config) -> dict:
    """Read the [pacs] section of the already-parsed hippobridge.cfg.

    config is a configparser.ConfigParser with DEFAULT_CONFIG['pacs']
    defaults already merged in by hippobridge.load_config().
    """
    username = config.get('pacs', 'username').strip() or os.environ.get('HYP_USER', '')
    password = config.get('pacs', 'password').strip() or os.environ.get('HYP_PASS', '')
    return {
        'host':                      config.get('pacs', 'host').strip(),
        'port':                      config.getint('pacs', 'port'),
        'called_ae_title':           config.get('pacs', 'called_ae_title').strip(),
        'calling_ae_title':          config.get('pacs', 'calling_ae_title').strip(),
        'poll_interval_seconds':     config.getint('pacs', 'poll_interval_seconds'),
        'cold_start_lookback_hours': config.getint('pacs', 'cold_start_lookback_hours'),
        'max_queries_per_cycle':     config.getint('pacs', 'max_queries_per_cycle'),
        'acse_timeout':              config.getint('pacs', 'acse_timeout'),
        'network_timeout':           config.getint('pacs', 'network_timeout'),
        'dimse_timeout':             config.getint('pacs', 'dimse_timeout'),
        'username':                  username,
        'password':                  password,
    }


class PacsQuery:
    """On-demand STUDY-level C-FINDs for matching.py: one study by its UID,
    and one patient's studies on one day. Needs only the DICOM half of
    [pacs] (host, port, AE titles, timeouts), not the poller's Hipocrate
    credentials. Each call opens its own short association, off the event loop."""

    def __init__(self, cfg: dict) -> None:
        self._cfg = cfg

    def _find_sync(self, ident: 'Dataset') -> Optional[List['Dataset']]:
        ae = AE(ae_title=self._cfg['calling_ae_title'])
        ae.add_requested_context(StudyRootQueryRetrieveInformationModelFind)
        ae.acse_timeout    = self._cfg['acse_timeout']
        ae.network_timeout = self._cfg['network_timeout']
        ae.dimse_timeout   = self._cfg['dimse_timeout']
        out: List['Dataset'] = []
        try:
            assoc = ae.associate(self._cfg['host'], self._cfg['port'], ae_title=self._cfg['called_ae_title'])
            if not assoc.is_established:
                logger.warning("PACS match query: association failed")
                return None
            try:
                for status, ds in assoc.send_c_find(ident, StudyRootQueryRetrieveInformationModelFind):
                    if status and status.Status in (0xFF00, 0xFF01) and ds is not None:
                        out.append(ds)
                    elif status and status.Status not in (0x0000, 0xFF00, 0xFF01):
                        logger.warning("PACS match query: C-FIND status 0x%04X", status.Status)
                        return None
            finally:
                assoc.release()
        except Exception as exc:
            logger.warning("PACS match query failed: %s", exc)
            return None
        return out

    async def _find(self, ident: 'Dataset') -> Optional[List['Dataset']]:
        return await asyncio.get_event_loop().run_in_executor(None, self._find_sync, ident)

    async def study(self, study_uid: str) -> Optional[dict]:
        """{'cnp', 'name', 'start', 'modalities', 'description', 'accession', 'birth_date'}
        for one study; {} when the PACS has no such study; None when it can't be asked."""
        ident = Dataset()
        ident.QueryRetrieveLevel = 'STUDY'
        ident.StudyInstanceUID = study_uid
        for key in ('PatientID', 'PatientName', 'PatientBirthDate', 'StudyDate', 'StudyTime', 'ModalitiesInStudy',
                    'StudyDescription', 'AccessionNumber'):
            setattr(ident, key, '')
        found = await self._find(ident)
        if found is None:
            return None
        found = [ds for ds in found if str(getattr(ds, 'StudyInstanceUID', '') or '') == study_uid]
        if not found:
            return {}
        ds = found[0]
        mods = getattr(ds, 'ModalitiesInStudy', None)
        mods = [] if mods in (None, '') else ([mods] if isinstance(mods, str) else list(mods))
        bd = str(getattr(ds, 'PatientBirthDate', '') or '')
        return {
            'cnp': str(getattr(ds, 'PatientID', '') or '').strip(),
            'name': str(getattr(ds, 'PatientName', '') or '').replace('^', ' ').strip(),
            'start': dicom_datetime(getattr(ds, 'StudyDate', None), getattr(ds, 'StudyTime', None)),
            'modalities': [str(m) for m in mods],
            'description': str(getattr(ds, 'StudyDescription', '') or ''),
            'accession': str(getattr(ds, 'AccessionNumber', '') or '').strip(),
            'birth_date': f"{bd[:4]}-{bd[4:6]}-{bd[6:8]}" if len(bd) == 8 and bd.isdigit() else '',
        }

    async def patient_day(self, cnp: str, day: date, modality: str) -> Optional[List[dict]]:
        """The patient's studies of one modality on one day: [{'uid', 'start'}].
        A study whose returned ModalitiesInStudy lacks the modality is left
        out (some PACS ignore that matching key, see PacsChecker._classify)."""
        ident = Dataset()
        ident.QueryRetrieveLevel = 'STUDY'
        ident.PatientID = cnp
        ident.StudyDate = day.strftime('%Y%m%d')
        ident.ModalitiesInStudy = modality or ''
        ident.StudyTime = ''
        ident.StudyInstanceUID = ''
        found = await self._find(ident)
        if found is None:
            return None
        out = []
        for ds in found:
            mods = getattr(ds, 'ModalitiesInStudy', None)
            if modality and mods not in (None, ''):
                mods = [mods] if isinstance(mods, str) else list(mods)
                if modality not in mods:
                    continue
            uid = str(getattr(ds, 'StudyInstanceUID', '') or '')
            if uid:
                out.append({'uid': uid, 'start': dicom_datetime(getattr(ds, 'StudyDate', None),
                                                                getattr(ds, 'StudyTime', None))})
        return out


def start_pacs_query(config) -> Optional[PacsQuery]:
    """A PacsQuery when [pacs] host is set and pynetdicom is installed."""
    if not DICOM_AVAILABLE:
        return None
    cfg = _load_config(config)
    return PacsQuery(cfg) if cfg['host'] else None


class PacsChecker:
    """Background asyncio task: periodically checks the PACS for scheduled
    patients' studies. Owns its own WorklistRefresher, fully independent of
    worklist.py's MWL SCP — the whole point is covering devices that never
    touch that path.
    """

    def __init__(self, cfg: dict, refresher: WorklistRefresher, on_change=None) -> None:
        self._on_change = on_change   # optional (request_id, result) callback on outcome change
        self._cfg = cfg
        self._refresher = refresher
        self._lock = threading.Lock()
        self._status: Dict[str, dict] = {}
        self._last_query_time: Optional[datetime] = None
        self._task: Optional[asyncio.Task] = None
        self._refresh_lock = asyncio.Lock()
        # (day, modality) -> (fetched_at, {cnp: [{'uid', 'start'}]}); see studies_for_day
        self._day_cache: Dict[tuple, tuple] = {}
        self._day_lock = asyncio.Lock()

    async def _poll_once(self) -> None:
        """One cycle: find candidates, batch-query the PACS, merge results."""
        now = datetime.now()
        since = self._last_query_time or (now - timedelta(hours=self._cfg['cold_start_lookback_hours']))

        # One fetch per known modality lab_id, not a single unfiltered
        # fetch — confirmed live that Hipocrate's unfiltered listing
        # (lab_id=None) silently omits CT rows entirely for this account/
        # date range (12 CT requests present when filtered by lab_id=26,
        # zero unfiltered, even at a much higher page size), contradicting
        # worklist.py's own "unfiltered == union of all filtered fetches"
        # assumption — that no longer holds, at least for CT. Looping per
        # modality also gets each one its correct lookahead window for free
        # (_LAB_ID_FETCH_DAYS: 7 days for CT/MRI, 3 for the rest) instead of
        # the flat default used by an unfiltered call.
        # Independent per-modality fetches — run concurrently instead of
        # paying 6 sequential round-trips (bounded by hippoclient's own
        # global Hipocrate semaphore, so this doesn't overrun anything).
        per_modality = await asyncio.gather(*[
            self._refresher._fetch_schedule(lab_id=lab_id)
            for lab_id in _MODALITY_SLUG_TO_LAB_ID.values()
        ])
        entries = []
        seen_request_ids = set()
        for lab_entries, _, _ in per_modality:
            for entry in lab_entries:
                request_id = entry.get('request_id')
                if request_id and request_id not in seen_request_ids:
                    seen_request_ids.add(request_id)
                    entries.append(entry)

        # Shared per-cycle memo so a patient with two active requests across
        # different modalities (or entries) only gets patient.asp fetched once.
        patient_data_cache: Dict[str, object] = {}
        patient_locks: Dict[str, asyncio.Lock] = {}

        candidates = []
        for entry in entries:
            request_id = entry.get('request_id')
            if not request_id:
                continue
            with self._lock:
                prior = self._status.get(request_id)
            if prior and prior.get('outcome') == 'performed':
                continue  # a study once found never un-happens
            modality = _MODALITY_CODE.get((entry.get('modality') or '').lower())
            if not modality:
                continue

            info = await self._refresher._enrich(request_id, patient_data_cache, patient_locks)
            cnp = info and info.get('cnp')
            if not cnp or not parse_cnp(cnp).get('valid'):
                logger.debug("Skipping request %s: no valid CNP", request_id)
                continue

            candidates.append({'request_id': request_id, 'cnp': cnp, 'modality': modality})
            if len(candidates) >= self._cfg['max_queries_per_cycle']:
                break

        if candidates:
            results = await asyncio.get_event_loop().run_in_executor(
                None, self._query_pacs_sync, candidates, since, now)
            changed = []
            with self._lock:
                for request_id, result in results.items():
                    prior = self._status.get(request_id)
                    if (result.get('outcome') in ('performed', 'likely')
                            and (not prior or prior.get('outcome') != result.get('outcome'))):
                        changed.append((request_id, result))
                    if result.get('outcome') == 'performed' and (not prior or prior.get('outcome') != 'performed'):
                        logger.info(
                            "PACS confirmed request %s (CNP %s): %s performed, %s instances",
                            request_id, result.get('cnp'), result.get('modality'), result.get('instances'),
                        )
                    self._status[request_id] = result
            if self._on_change:
                for request_id, result in changed:
                    try:
                        self._on_change(request_id, result)
                    except Exception:
                        logger.debug("PACS on_change callback failed", exc_info=True)
            outcomes = Counter(r['outcome'] for r in results.values())
            logger.info(
                "PACS poll cycle: %d candidates checked, outcomes=%s",
                len(candidates), dict(outcomes),
            )
        else:
            logger.debug("PACS poll cycle: no candidates to check")

        self._last_query_time = now

    def _query_pacs_sync(self, candidates: List[dict], since: datetime, until: datetime) -> Dict[str, dict]:
        """Blocking: one association, one C-FIND per candidate, then release.
        Runs off the event loop via run_in_executor."""
        out: Dict[str, dict] = {}
        ae = AE(ae_title=self._cfg['calling_ae_title'])
        ae.add_requested_context(Verification)
        ae.add_requested_context(StudyRootQueryRetrieveInformationModelFind)
        ae.acse_timeout    = self._cfg['acse_timeout']
        ae.network_timeout = self._cfg['network_timeout']
        ae.dimse_timeout   = self._cfg['dimse_timeout']

        try:
            assoc = ae.associate(self._cfg['host'], self._cfg['port'],
                                  ae_title=self._cfg['called_ae_title'])
            if not assoc.is_established:
                logger.warning("PACS association failed (host=%s port=%d called_ae=%s)",
                                self._cfg['host'], self._cfg['port'], self._cfg['called_ae_title'])
                return out
            try:
                if not assoc.send_c_echo():
                    logger.warning("PACS C-ECHO failed — proceeding with C-FIND anyway")
                else:
                    logger.debug("PACS association established, querying %d candidates", len(candidates))
                for c in candidates:
                    ident = self._build_identifier(c['cnp'], c['modality'], since, until)
                    # A query can return several matching studies (a PACS
                    # that ignores the ModalitiesInStudy matching key, or a
                    # patient with more than one study that day) — take the
                    # strongest classification across all of them rather
                    # than just the last response, so one wrong-modality
                    # match can't mask a real one found earlier.
                    outcome, detail = 'not_found', {}
                    studies = []   # every study of the asked modality: its start (StudyTime; the PACS gives no per-image times)
                    try:
                        for status, ds in assoc.send_c_find(
                                ident, StudyRootQueryRetrieveInformationModelFind):
                            if status and status.Status in (0xFF00, 0xFF01) and ds is not None:
                                candidate_outcome, candidate_detail = self._classify(ds, c['modality'])
                                if candidate_outcome != 'not_found':
                                    studies.append({
                                        'uid': str(getattr(ds, 'StudyInstanceUID', '') or '') or None,
                                        'start': dicom_datetime(getattr(ds, 'StudyDate', None),
                                                                getattr(ds, 'StudyTime', None)),
                                    })
                                if _OUTCOME_RANK[candidate_outcome] > _OUTCOME_RANK[outcome]:
                                    outcome, detail = candidate_outcome, candidate_detail
                        detail['studies'] = studies
                    except Exception as exc:
                        logger.warning("C-FIND failed for request %s: %s", c['request_id'], exc)
                        outcome = 'error'
                    out[c['request_id']] = {
                        'cnp': c['cnp'],
                        'modality': c['modality'],
                        'outcome': outcome,
                        **detail,
                        'checked_at': datetime.now().isoformat(timespec='seconds'),
                    }
            finally:
                assoc.release()
        except Exception as exc:
            logger.warning("PACS query batch failed: %s", exc)
        return out

    DAY_CACHE_TTL = timedelta(minutes=5)   # a day still in progress; a finished one never changes

    async def studies_for_day(self, day: date, modality: str = 'US') -> Optional[Dict[str, List[dict]]]:
        """On demand: every study of one modality on one day, by CNP:
        {cnp: [{'uid', 'start'}]}, from a single C-FIND without a patient key
        (the poll loop asks per patient and only for the current schedule, so
        it never sees a past day). A day that was already over when asked is
        kept for good, today for DAY_CACHE_TTL. None when the PACS cannot be
        reached (nothing cached then)."""
        key = (day, modality)
        async with self._day_lock:
            now = datetime.now()
            hit = self._day_cache.get(key)
            if hit and (hit[0].date() > day or now - hit[0] < self.DAY_CACHE_TTL):
                return hit[1]
            result = await asyncio.get_event_loop().run_in_executor(
                None, self._query_day_sync, day, modality)
            if result is not None:
                self._day_cache[key] = (now, result)
                return result
            return hit[1] if hit else None

    def _query_day_sync(self, day: date, modality: str) -> Optional[Dict[str, List[dict]]]:
        """Blocking: one association, one STUDY-level C-FIND for the day."""
        ae = AE(ae_title=self._cfg['calling_ae_title'])
        ae.add_requested_context(StudyRootQueryRetrieveInformationModelFind)
        ae.acse_timeout    = self._cfg['acse_timeout']
        ae.network_timeout = self._cfg['network_timeout']
        ae.dimse_timeout   = self._cfg['dimse_timeout'] * 4   # a whole day's list
        ident = Dataset()
        ident.QueryRetrieveLevel = 'STUDY'
        ident.PatientID = ''
        ident.StudyDate = day.strftime('%Y%m%d')
        ident.ModalitiesInStudy = modality
        ident.NumberOfStudyRelatedInstances = ''
        ident.StudyTime = ''
        ident.StudyInstanceUID = ''
        out: Dict[str, List[dict]] = {}
        try:
            assoc = ae.associate(self._cfg['host'], self._cfg['port'], ae_title=self._cfg['called_ae_title'])
            if not assoc.is_established:
                logger.warning("PACS day query: association failed")
                return None
            try:
                for status, ds in assoc.send_c_find(ident, StudyRootQueryRetrieveInformationModelFind):
                    if not (status and status.Status in (0xFF00, 0xFF01) and ds is not None):
                        continue
                    cnp = str(getattr(ds, 'PatientID', '') or '').strip()
                    outcome, _ = self._classify(ds, modality)
                    start = dicom_datetime(getattr(ds, 'StudyDate', None), getattr(ds, 'StudyTime', None))
                    if cnp and start and outcome != 'not_found':
                        out.setdefault(cnp, []).append({
                            'uid': str(getattr(ds, 'StudyInstanceUID', '') or '') or None, 'start': start})
            finally:
                assoc.release()
        except Exception as exc:
            logger.warning("PACS day query for %s failed: %s", day, exc)
            return None
        logger.info("PACS day query %s %s: %d patients, %d studies", day, modality, len(out),
                    sum(len(v) for v in out.values()))
        return out

    @staticmethod
    def _build_identifier(cnp: str, modality: str, since: datetime, until: datetime) -> 'Dataset':
        ds = Dataset()
        ds.QueryRetrieveLevel = 'STUDY'
        ds.PatientID = cnp
        ds.StudyDate = f"{since.strftime('%Y%m%d')}-{until.strftime('%Y%m%d')}"
        ds.ModalitiesInStudy = modality
        ds.NumberOfStudyRelatedInstances = ''
        ds.StudyTime = ''
        ds.StudyInstanceUID = ''
        ds.StudyDescription = ''
        return ds

    @staticmethod
    def _classify(ds: 'Dataset', requested_modality: str) -> Tuple[str, dict]:
        """ModalitiesInStudy and NumberOfStudyRelatedInstances are both
        OPTIONAL return keys per the DICOM Study Root C-FIND model — some
        PACS omit or don't populate them. An absent instance count must not
        be read as "not performed".

        ModalitiesInStudy is also a matching key we send in the query, but
        that alone isn't trustworthy: some PACS silently ignore optional
        matching keys and return every study for the patient/date range
        regardless of modality. A study can also legitimately carry several
        modalities (e.g. ['CR', 'SR'] — an image series plus its structured
        report) where only one of them is the one we actually asked about.
        So cross-check the modality actually present in the response before
        ever calling something "performed" — otherwise a patient scheduled
        for an X-ray who instead had an ultrasound that same day would get
        the X-ray request wrongly marked as done.
        """
        modalities_raw = getattr(ds, 'ModalitiesInStudy', None)
        if modalities_raw not in (None, ''):
            found_modalities = [modalities_raw] if isinstance(modalities_raw, str) else list(modalities_raw)
            if requested_modality not in found_modalities:
                return 'not_found', {
                    'study_date': str(getattr(ds, 'StudyDate', '') or '') or None,
                    'instances': None,
                    'modalities_in_study': found_modalities,
                }

        n = getattr(ds, 'NumberOfStudyRelatedInstances', None)
        detail = {
            'study_date': str(getattr(ds, 'StudyDate', '') or '') or None,
            'instances':  int(n) if n not in (None, '') else None,
        }
        if n not in (None, ''):
            return ('performed' if int(n) > 0 else 'not_found'), detail
        return 'likely', detail  # study matched, instance count just wasn't returned

    async def _loop(self) -> None:
        while True:
            try:
                await self._poll_once()
            except Exception as exc:
                logger.warning("PACS poll cycle failed: %s", exc)
            await asyncio.sleep(self._cfg['poll_interval_seconds'])

    async def refresh_now(self) -> List[dict]:
        """Manual/frontend-triggered immediate check, throttled so rapid
        clicks can't hammer the PACS — a call already in flight just waits
        for it and returns its result instead of starting a second one."""
        logger.info("PACS manual refresh triggered")
        async with self._refresh_lock:
            await self._poll_once()
        return self.status()

    def start(self) -> None:
        self._task = asyncio.get_event_loop().create_task(self._loop())

    def shutdown(self) -> None:
        if self._task is not None:
            self._task.cancel()

    def status(self) -> List[dict]:
        with self._lock:
            return [{'request_id': rid, **v} for rid, v in self._status.items()]

    def status_for(self, request_id: str) -> dict:
        """Single-request lookup for lazy per-row enrichment — avoids
        shipping the whole (potentially long, partly stale) table just to
        answer "is this one exam in PACS yet". `outcome: 'unknown'` means
        this request hasn't been reached by a poll cycle yet, distinct from
        `'not_found'` (checked, no matching study)."""
        with self._lock:
            entry = self._status.get(request_id)
        if entry is None:
            return {'outcome': 'unknown'}
        return dict(entry)


def start_pacs_checker(service_url: str, config, on_change=None) -> Optional[PacsChecker]:
    """Start the PACS checker if [pacs] host is configured. Returns the
    PacsChecker instance, or None if disabled (no host, pynetdicom missing,
    or no Hipocrate credentials).

    Must be called from inside a running asyncio event loop (e.g. inside
    hippobridge.init_app).
    """
    if not DICOM_AVAILABLE:
        logger.warning("pynetdicom/pydicom not installed — PACS study-check disabled. "
                       "Run: pip install pynetdicom pydicom")
        return None

    cfg = _load_config(config)
    if not cfg['host']:
        logger.info("[pacs] host not configured — PACS study-check disabled")
        return None
    if not cfg['username'] or not cfg['password']:
        logger.warning(
            "PACS checker Hipocrate credentials not configured (set username/password "
            "in [pacs] section of hippobridge.cfg, or export HYP_USER / HYP_PASS) "
            "— PACS study-check disabled"
        )
        return None

    refresher = WorklistRefresher(
        cache=WorklistCache(),
        service_url=service_url,
        username=cfg['username'],
        password=cfg['password'],
    )
    checker = PacsChecker(cfg, refresher, on_change=on_change)
    checker.start()
    logger.info(
        "PACS study-check started: host=%s:%d called_ae=%s calling_ae=%s poll=%ds cold_start_lookback=%dh",
        cfg['host'], cfg['port'], cfg['called_ae_title'], cfg['calling_ae_title'],
        cfg['poll_interval_seconds'], cfg['cold_start_lookback_hours'],
    )
    return checker
