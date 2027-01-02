#!/usr/bin/env python3
"""
HippoBridge - FHIR Bridge for Hipocrate Medical System

Copyright (C) 2025 Costin Stroie <costinstroie@eridu.eu.org>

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

FHIR R4 API bridge to Hipocrate: scrapes HTML on every request, no database.
Routes: /api/* returns raw HippoData JSON; /fhir/* returns FHIR R4 resources.
Config: hippobridge.cfg (gitignored; copy from examples/hippobridge.cfg),
layered over the in-code DEFAULT_CONFIG fallback.
"""
import asyncio
import glob
import math
import copy
import os
import re
import time
import aiohttp
from aiohttp import web
from typing import Dict, Any, Optional
import json
import logging
from logging.handlers import RotatingFileHandler
import functools
from datetime import datetime, timedelta, timezone
import configparser
import base64
import signal
from hashlib import sha256
from urllib.parse import urlparse, parse_qs

from fhir import Bundle, DocumentReference, ImagingStudy, OperationOutcome, Patient, Resource

from hippoclient import ANALYSIS_TYPES, inflight_snapshot, identify_study_type_and_region, resolve_clinical_indication
from hippoclient import HippoClient, HippoClientPatient, HippoClientPatientSearch, HippoClientImagingStudy, HippoClientDiagnosticReport, HippoClientServiceRequest, HippoClientServiceRequestSearch, HippoClientCheckout, HippoClientCheckin, HippoClientCheckup, HippoClientSchedule, HippoClientCerere, HippoClientBuletinSolicitare, HippoClientPresentation, HippoClientObservationBundle, HippoClientWhoami, HippoClientReportWrite, HippoClientReportValidate, HippoClientCererePerform, HippoClientFUPU, HippoClientTriage
from hippoclient import user_session_manager, url_cache, foreground
from hippoclient import evict_patient_cache
from hippoclient import is_meaningful_text as _is_meaningful_text
from urlcache import URLCache
from sqlcache import SqliteCache, AiCacheView
from hippodata import HippoData
import search
import control
import recurring
import appropriateness
import queuestats
import snippets
from hippoclient import search_meta_checkout, search_meta_imaging

from extractors import parse_cnp
from worklist import start_worklist
import pacs
import matching
import matchsources
from matchstore import MatchStore
from events import event_bus

from llm.config import init_llm
from llm.router import build_client
from llm.prompts import PROMPTS as LLM_PROMPTS
from llm.prompts import STREAMING_KINDS
from llm.prompts import summarize as llm_summarize
from llm.prompts import summarize_stream as llm_summarize_stream
from llm.prompts import has_meaningful_content
from llm.backend import strip_think_block

# Root logger stays permissive (DEBUG) so nothing is filtered out before it
# reaches a handler; each handler then applies its own level. Console stays
# at LOG_LEVEL/--log-level (default INFO, quiet) while a configured log file
# always captures DEBUG (full detail) regardless of console verbosity — see
# the RotatingFileHandler setup in init_app().
_LOG_FORMAT = '%(asctime)s | %(levelname)8s | %(message)s'
logging.getLogger().setLevel(logging.DEBUG)
_console_handler = logging.StreamHandler()
_console_handler.setLevel(getattr(logging, os.getenv('LOG_LEVEL', 'INFO').upper(), logging.INFO))
_console_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
logging.getLogger().addHandler(_console_handler)
logger = logging.getLogger('HippoBridge')

DEFAULT_CONFIG = {
    'server': {
        'port': '44660',
        'host': '0.0.0.0'
    },
    'hipocrate': {
        'service_url': 'http://127.0.0.1/hipocrate'
    },
    'cache': {
        'dir': '',
        'ttl': '604800',
        'max_age_days': '30',
    },
    'radiology': {
        'allowed_radiologists': '',
    },
    'control': {
        'roster': '',
    },
    'appropriateness': {
        'snapshot': 'data/iris.json',
        'min_score': '3.0',
        'margin': '1.25',
    },
    'recurring': {
        'window_days': '365',
        'min_prior': '2',
    },
    'logging': {
        'file': '',
        'max_bytes': '10485760',
        'backup_count': '5',
    },
    'match': {
        'db': '',
        'lookback_days': '30',
        'window_before_h': '168',
        'strong_min': '15',
        'tolerance_h': '2',
        'max_open': '6',
        'use_pacs': 'yes',
    },
    'pacs': {
        'host': '',
        'port': '104',
        'called_ae_title': '',
        'calling_ae_title': 'HIPPOBRIDGE',
        'poll_interval_seconds': '600',
        'cold_start_lookback_hours': '8',
        'max_queries_per_cycle': '200',
        'acse_timeout': '10',
        'network_timeout': '15',
        'dimse_timeout': '15',
        'username': '',
        'password': '',
    },
}


def get_basic_auth(request):
    """Extract (username, password) from Basic Auth header, or None."""
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Basic '):
        return None

    try:
        encoded_credentials = auth_header.split(' ', 1)[1]
        decoded_credentials = base64.b64decode(encoded_credentials).decode('utf-8')
        username, password = decoded_credentials.split(':', 1)
        return (username, password)
    except Exception:
        return None

def require_auth(handler):
    """Decorator: enforce Basic Auth and attach credentials to request.auth_credentials."""
    @functools.wraps(handler)
    async def wrapper(request):
        auth = get_basic_auth(request)
        if not auth:
            return web.Response(status=401, headers={'WWW-Authenticate': 'Basic realm="HippoBridge"'})
        username, password = auth
        request['auth_credentials'] = (username, password)
        # Count interactive requests so background cache prefills (background=1)
        # can yield to them. The LLM endpoints don't touch Hipocrate, and
        # prefill requests themselves must not count.
        if request.query.get('background') == '1' or request.path.startswith('/api/ai/'):
            return await handler(request)
        foreground.enter(username)
        try:
            return await handler(request)
        finally:
            foreground.leave(username)
    return wrapper


@require_auth
async def search_patient(request):
    """Search patients by name, CNP, or patient code. Returns raw HippoData JSON."""
    search_term = request.query.get('q', '')
    if not search_term:
        return web_error_response("Search term is required")
    logger.info(f"Searching for patients with term: {search_term}")

    client = HippoClientPatientSearch(SERVICE_URL, request)
    parsed_data = await client.search(search_term)
    return web_json_response(parsed_data)

@require_auth
async def search_fhir_patient(request):
    """Search patients. Returns FHIR Patient resource or Bundle."""
    content = request.query.get('content', '').strip()
    if content:
        return await _search_fhir_patient_content(request, content)
    search_term = request.query.get('q', '')
    if not search_term:
        return web_fhir_response("Search term is required")
    logger.info(f"Searching for patients with term: {search_term}")

    client = HippoClientPatientSearch(SERVICE_URL, request)
    parsed_data = await client.search(search_term)

    if parsed_data.get('patient'):
        response = client.fhir_response(parsed_data)
    elif parsed_data.get('patients'):
        response = client.fhir_bundle_response(parsed_data, http_request=request)
    else:
        response = OperationOutcome.from_error(
            message="No patients found for the specified search criteria",
            code="not-found",
            severity="information"
        )

    return web_fhir_response(response)


@require_auth
async def get_patient(request):
    """Retrieve patient by ID. Returns raw HippoData JSON. ?refresh=1 forces a
    live reload of demographic, imaging/lab list, and Observation data."""
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Patient ID is required")
    logger.info(f"Retrieving patient with ID: {id}")

    client = HippoClientPatient(SERVICE_URL, request)
    if request.rel_url.query.get('refresh') == '1':
        await evict_patient_cache(client, id)

    debug_resp = await web_debug_response(client, request, id=id)
    if debug_resp is not None:
        return debug_resp

    parsed_data = await client.fetch_and_parse(id=id)
    return web_json_response(parsed_data)

@require_auth
async def get_fhir_patient(request):
    """Retrieve patient by ID. Returns FHIR Patient resource. ?refresh=1 forces
    a live reload of demographic, imaging/lab list, and Observation data."""
    id = request.match_info.get('id')
    if not id:
        return web_fhir_response("Patient ID is required")
    logger.info(f"Retrieving patient with ID: {id}")

    client = HippoClientPatient(SERVICE_URL, request)
    if request.rel_url.query.get('refresh') == '1':
        await evict_patient_cache(client, id)
    response = await client.fetch_respond_fhir(id=id)
    return web_fhir_response(response)


@require_auth
async def search_request(request):
    """Search service requests for a patient. Returns raw HippoData JSON
    (each row also carries type_display). ?refresh=1 forces a live reload of
    the patient's imaging/lab lists; ?type=&year= lists one year of one type."""
    patient_id = request.query.get('patient', '')
    if not patient_id:
        return web_error_response("Patient ID is required")
    logger.info(f"Retrieving service requests for patient with ID: {patient_id}")

    exam_type = request.query.get('type')
    exam_region = request.query.get('region')
    exam_datetime = request.query.get('dt')

    client = HippoClientServiceRequestSearch(SERVICE_URL, request)
    if request.rel_url.query.get('refresh') == '1':
        await evict_patient_cache(client, patient_id)
    # One wait budget for the whole request (both searches below), not 30 s
    # per domain: 15 lab domains x 30 s held a browser connection ~15 min,
    # and Chrome's 6 per host ran out after a few patients.
    background = (foreground.budgeted(request['auth_credentials'][0], REQUEST_LIST_BACKGROUND_BUDGET)
                  if request.query.get('background') == '1' else None)
    year = request.query.get('year')
    year = int(year) if year and year.isdigit() else None
    parsed_data = await client.search(patient_id, type=exam_type, region=exam_region, dt=exam_datetime,
                                      background=background, year=year)
    # ?expect=<request id>: the caller knows this request exists (e.g. it was
    # opened from the Schedule), so a list without it came from a stale cache.
    expect = request.query.get('expect')
    if expect and expect not in {str(r.get('id')) for r in parsed_data.get("requests") or []}:
        logger.info(f"Request {expect} missing from cached list of patient {patient_id}; refetching")
        await evict_patient_cache(client, patient_id)
        parsed_data = await client.search(patient_id, type=exam_type, region=exam_region, dt=exam_datetime,
                                          background=background, year=year)
    for req in parsed_data.get("requests") or []:
        # Display name of the request type ("Ultrasound") — the same text the
        # FHIR ServiceRequest carries as code.coding[0].display.
        req["type_display"] = ANALYSIS_TYPES.get(req.get("type"), {}).get("display") or req.get("type")
    return web_json_response(parsed_data)

@require_auth
async def search_fhir_service_request(request):
    """Search service requests for a patient. Returns FHIR ServiceRequest Bundle.
    ?refresh=1 forces a live reload of the patient's imaging/lab lists."""
    patient_id = request.query.get('patient', '')
    if not patient_id:
        return web_fhir_response("Patient ID is required")
    logger.info(f"Retrieving service requests for patient with ID: {patient_id}")

    exam_type = request.query.get('type')
    exam_region = request.query.get('region')
    exam_datetime = request.query.get('dt')

    client = HippoClientServiceRequestSearch(SERVICE_URL, request)
    if request.rel_url.query.get('refresh') == '1':
        await evict_patient_cache(client, patient_id)
    parsed_data = await client.search(patient_id, type=exam_type, region=exam_region, dt=exam_datetime)
    response = client.fhir_bundle_response(parsed_data, http_request=request, patient_id=patient_id)
    return web_fhir_response(response)


# Study ↔ request matching (matching.py). Set up by init_app().
_match_store: Optional[MatchStore] = None
_match_cfg = matching.Config()
_pacs_query = None


# Total seconds a ?background=1 $match may spend yielding to the same user's
# interactive requests, across all its HIS fetches.
MATCH_BACKGROUND_BUDGET = 5.0
# The same for a ?background=1 request-list prefill (/api/request, lab domains).
REQUEST_LIST_BACKGROUND_BUDGET = 30.0


async def _run_match(request):
    """Shared by POST /fhir/ServiceRequest/$match and POST /api/match:
    parse the body, fill gaps from the PACS, match, persist a sure link.
    Returns the Result."""
    try:
        body = await request.json()
        q = matchsources.query_from_parameters(body)
    except (ValueError, json.JSONDecodeError) as exc:
        return matching.Result('bad-input', reason=str(exc) or 'body must be JSON')
    username = request['auth_credentials'][0]
    if q.study_uid and _pacs_query and (not q.when or not (q.cnp or q.name)):
        study = await _pacs_query.study(q.study_uid)
        if study is None:
            return matching.Result('pacs-unavailable', reason='the PACS could not be asked about the study')
        if not study:
            return matching.Result('bad-input', reason='the PACS has no such study')
        matchsources.fill_from_pacs(q, study)
    if not q.when:
        return matching.Result('bad-input', reason='datetime is required (or a studyInstanceUid the PACS knows)')
    if not (q.cnp or q.name or q.accession):
        return matching.Result('bad-input', reason='cnp, name or accession is required')
    # One wait budget for the whole match, not 30 s per HIS fetch: a match
    # makes up to ~8 fetches, and the caller (Dozimetrix) gives up at ~120 s.
    background = (foreground.budgeted(username, MATCH_BACKGROUND_BUDGET)
                  if request.query.get('background') == '1' else None)
    src = matchsources.HisSources(SERVICE_URL, request, _match_store, _pacs_query,
                                  background=background, refresh=request.query.get('refresh') == '1')
    try:
        result = await matching.match(q, src, _match_cfg,
                                      region_of=lambda d: identify_study_type_and_region(d)[1])
    except matching.HisUnavailable as exc:
        return matching.Result('his-unavailable', reason=str(exc) or 'Hipocrate did not answer')
    best = result.best
    if (result.outcome == 'matched' and q.study_uid and _match_store and best
            and best.grade in ('certain', 'probable') and 'stored' not in best.evidence):
        if not _match_store.claim(q.study_uid, best.id, best.grade, best.evidence, username,
                                  capacity=best.n_exams):
            best.evidence.append('claimed-full')
            best.grade = 'possible'
            result.outcome, result.reason = 'ambiguous', 'the request is already linked to other studies'
    logger.info("Match %s: %s, request %s, %s, %d candidates, %d HIS fetches",
                'study' if q.study_uid else 'header', result.outcome,
                best.id if best and result.outcome == 'matched' else '-',
                best.grade if best else '-', len(result.candidates), src.fetches)
    return result


@require_auth
async def post_fhir_service_request_match(request):
    """POST /fhir/ServiceRequest/$match — which request a PACS study belongs
    to. Body: FHIR Parameters (cnp, name, birthDate, datetime, modality,
    bodyPart, description, accession, studyInstanceUid; studyInstanceUid
    alone lets the PACS fill the rest). ?background=1 yields to interactive
    users, ?refresh=1 reloads the request lists. Returns a searchset Bundle,
    each entry graded certain|probable|possible (docs/ARCHITECTURE.md,
    "Study ↔ request matching")."""
    result = await _run_match(request)
    base = f"{request.scheme}://{request.host}"
    status = {'bad-input': 400, 'his-unavailable': 503, 'pacs-unavailable': 503}.get(result.outcome, 200)
    return web.json_response(matchsources.to_fhir(result, base).to_dict(), status=status,
                             content_type='application/fhir+json')


@require_auth
async def post_api_match(request):
    """POST /api/match — the same as $match, as plain JSON (same body)."""
    result = await _run_match(request)
    status = {'bad-input': 400, 'his-unavailable': 503, 'pacs-unavailable': 503}.get(result.outcome, 200)
    return web.json_response(matchsources.to_json(result), status=status)


@require_auth
async def delete_api_match(request):
    """DELETE /api/match/{study_uid} — undo a wrong link. Allowed for the
    user who made it and for [radiology] allowed_radiologists."""
    if not _match_store:
        return web_error_response("Match store not configured", 404)
    uid = request.match_info.get('uid', '')
    username = request['auth_credentials'][0]
    row = _match_store.lookup(uid)
    if not row:
        return web_error_response("No link for this study", 404)
    if username != row.get('matched_by') and username not in _ALLOWED_RADIOLOGISTS:
        return web_error_response("Only the user who made the link or a radiologist may remove it", 403)
    _match_store.forget(uid)
    logger.info("Match link removed by %s: request %s (was %s)", username, row['request_id'], row['grade'])
    return web.json_response({'status': 'success', 'removed': row})


@require_auth
async def get_request(request):
    """Retrieve the request/order form by ID. Returns raw HippoData JSON.

    Backed by BuletinSolicitare.asp — see HippoClientBuletinSolicitare — plus,
    best-effort, a few fields only cerere.asp has: patient.id, performed_at,
    cancelled and request.previous (id/code/day_month). They are simply absent
    when cerere.asp can't be read (e.g. a lab the user can't open); the full
    cerere data is at /api/request/{id}/patient.
    """
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Service request ID is required")
    logger.info(f"Retrieving service request with ID: {id}")

    client = HippoClientBuletinSolicitare(SERVICE_URL, request)

    debug_resp = await web_debug_response(client, request, id=id)
    if debug_resp is not None:
        return debug_resp

    parsed_data = await client.fetch_and_parse(id=id)
    if parsed_data.get("status") != "error":
        cerere_data = await HippoClientCerere(SERVICE_URL, request).fetch_and_parse(id=id)
        if cerere_data.get("status") != "error":
            for key in ("patient.id", "performed_at"):
                parsed_data.store(key, cerere_data.get(key))
            parsed_data["cancelled"] = bool(cerere_data.get("cancelled"))
            previous = cerere_data.get("request.previous")
            if previous:
                parsed_data.store_list("request.previous", [
                    {k: e[k] for k in ("id", "code", "day_month")} for e in previous])
    return web_json_response(parsed_data)

@require_auth
async def get_fhir_service_request(request):
    """Retrieve the request/order form by ID. Returns FHIR ServiceRequest resource.

    Backed by BuletinSolicitare.asp (see HippoClientBuletinSolicitare) — region,
    indication, and the true ordering physician ("Medic solicitant").
    """
    id = request.match_info.get('id')
    if not id:
        return web_fhir_response("Service request ID is required")
    logger.info(f"Retrieving service request with ID: {id}")

    client = HippoClientBuletinSolicitare(SERVICE_URL, request)
    response = await client.fetch_respond_fhir(id=id)
    return web_fhir_response(response)

async def _cached_imaging_summary(parsed_data) -> Optional[str]:
    """AI summary already in ai_cache for this study's report text, else None.

    Same key the exam list uses when it summarises a previous exam
    (kind "imaging", non-empty studies[].result joined by a blank line), so
    a hit here means the client needs no separate check_only call. Never
    generates — cache lookup only.
    """
    text = '\n\n'.join(t for t in (
        (st.get("result") or '').strip() for st in (parsed_data.get("studies") or [])) if t)
    if not text:
        return None
    return await ai_cache.get_async(_ai_cache_key('imaging', text))

async def _enrich_imaging_justification(parsed_data, id, request) -> None:
    """Fill request.justification (or, last resort, checkin.diagnosis) on an
    imaging study from the request's other pages. Priority: buletinRecoltari.asp's
    "Comentariile medicului" first, then cerere.asp's Justificare, then
    BuletinSolicitare.asp's own clinical fields (Date clinico-paraclinice /
    Diagnostic de trimitere / Indicatii speciale — often the richest source,
    e.g. trauma circumstances), then cerere.asp's clinical-situation diagnosis
    (falling back to buletinRecoltari.asp's DIAGNOSTIC field) as a last
    resort. Shared by /api/study and /fhir/ImagingStudy; mutates parsed_data
    (callers hold their own copy, not the parse-cache entry).
    """
    sr_client = HippoClientServiceRequest(SERVICE_URL, request)
    sr_data = await sr_client.fetch_and_parse(id=id)
    comment = sr_data.get("request.comment")
    if _is_meaningful_text(comment):
        parsed_data.store("request.justification", comment)
        return
    cerere_client = HippoClientCerere(SERVICE_URL, request)
    cerere_data = await cerere_client.fetch_and_parse(id=id)
    justification = cerere_data.get("request.justification")
    if _is_meaningful_text(justification):
        parsed_data.store("request.justification", justification)
        return
    solicitare_client = HippoClientBuletinSolicitare(SERVICE_URL, request)
    solicitare_data = await solicitare_client.fetch_and_parse(id=id)
    solicitare_indication = next((t for t in (
        solicitare_data.get("request.clinical_data"),
        solicitare_data.get("request.diagnosis_referral"),
        solicitare_data.get("request.special_indications"),
    ) if _is_meaningful_text(t)), None)
    if solicitare_indication:
        parsed_data.store("request.justification", solicitare_indication)
        return
    diagnosis = cerere_data.get("request.diagnosis") or sr_data.get("request.diagnosis")
    if diagnosis:
        parsed_data.store("checkin.diagnosis", diagnosis)

@require_auth
async def get_study(request):
    """Retrieve imaging study by ID. Returns raw HippoData JSON, with the
    request's clinical indication merged in as request.justification (see
    _enrich_imaging_justification; ?justification=0 skips it) and a cached AI
    summary as `summary` when one exists."""
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Imaging study ID is required")
    logger.info(f"Retrieving imaging study with ID: {id}")

    client = HippoClientImagingStudy(SERVICE_URL, request)

    debug_resp = await web_debug_response(client, request, id=id)
    if debug_resp is not None:
        return debug_resp

    parsed_data = await client.fetch_and_parse(id=id)
    if parsed_data.get("status") == "success":
        # ?justification=0 skips the (cached, but up to 3) extra page fetches
        # for callers that only want the report text, e.g. previous exams.
        if request.query.get('justification') != '0':
            await _enrich_imaging_justification(parsed_data, id, request)
        summary = await _cached_imaging_summary(parsed_data)
        if summary:
            parsed_data["summary"] = summary
    return web_json_response(parsed_data)

@require_auth
async def get_fhir_imaging_study(request):
    """Retrieve imaging study by ID, following Hipocrate redirect chains. Returns FHIR ImagingStudy."""
    id = request.match_info.get('id')
    if not id:
        return web_fhir_response("Imaging study ID is required")
    logger.info(f"Retrieving imaging study with ID: {id}")

    client = HippoClientImagingStudy(SERVICE_URL, request)
    parsed_data = await client.fetch_and_parse(id=id)

    if parsed_data.get("status") != "error":
        await _enrich_imaging_justification(parsed_data, id, request)

    response = client.fhir_response(parsed_data, id=id, http_request=request)
    if isinstance(response, Resource) and response.data.get("resourceType") == "ImagingStudy":
        summary = await _cached_imaging_summary(parsed_data)
        if summary:
            response.data.setdefault("extension", []).append({
                "url": f"{request.scheme}://{request.host}/fhir/StructureDefinition/ai-summary",
                "valueString": summary,
            })
    return web_fhir_response(response)


@require_auth
async def get_report(request):
    """Retrieve diagnostic report by ID. Returns raw HippoData JSON."""
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Diagnostic report ID is required")
    logger.info(f"Retrieving diagnostic report with ID: {id}")

    client = HippoClientDiagnosticReport(SERVICE_URL, request)

    debug_resp = await web_debug_response(client, request, id=id)
    if debug_resp is not None:
        return debug_resp

    parsed_data = await client.fetch_and_parse(id=id)
    return web_json_response(parsed_data)

@require_auth
async def get_fhir_diagnostic_report(request):
    """Retrieve diagnostic report by ID. Returns FHIR DiagnosticReport resource."""
    id = request.match_info.get('id')
    if not id:
        return web_fhir_response("Diagnostic report ID is required")
    logger.info(f"Retrieving diagnostic report with ID: {id}")

    client = HippoClientDiagnosticReport(SERVICE_URL, request)
    response = await client.fetch_respond_fhir(id=id)
    return web_fhir_response(response)


def _encounter_summary(enc: Dict[str, Any]) -> Dict[str, Any]:
    """Flat view of a FHIR Encounter dict for /api consumers, derived from the
    same resource /fhir/Encounter serves so the two can never disagree:

      status, class ('EMER'/'AMB'…), start/end (period), service, wards
      (location displays, first → last), medic (first participant), attender
      (ATND participant), diagnosis (discharge diagnosis 'DD', else the first
      one), working (72h diagnosis), secondary (comorbidities 'CC'), reason,
      notes (note texts, in order), disposition (discharge disposition code).
    """
    period = enc.get("period") or {}
    diagnoses = enc.get("diagnosis") or []

    def displays(code):
        return [(d.get("condition") or {}).get("display") for d in diagnoses
                if any(c.get("code") == code for c in ((d.get("use") or {}).get("coding") or []))]

    dd = displays("DD")
    first_dx = (diagnoses[0].get("condition") or {}).get("display") if diagnoses else None
    working = displays("working")
    participants = enc.get("participant") or []
    attender = next((p for p in participants
                     if any(c.get("code") == "ATND" for t in (p.get("type") or []) for c in (t.get("coding") or []))), None)
    disposition = (((enc.get("hospitalization") or {}).get("dischargeDisposition") or {}).get("coding") or [{}])[0]
    return {
        "status": enc.get("status"),
        "class": (enc.get("class") or {}).get("code"),
        "start": period.get("start"),
        "end": period.get("end"),
        "service": (enc.get("serviceType") or {}).get("display"),
        "wards": [(l.get("location") or {}).get("display") or "" for l in (enc.get("location") or [])],
        "medic": ((participants[0].get("individual") or {}).get("display") if participants else None) or "",
        "attender": ((attender or {}).get("individual") or {}).get("display"),
        "diagnosis": (dd[0] if dd else None) or first_dx or None,
        "working": (working[0] if working else None) or None,
        "secondary": [d for d in displays("CC") if d],
        "reason": ((enc.get("reasonCode") or [{}])[0]).get("text") or "",
        "notes": [n.get("text") or "" for n in (enc.get("note") or [])],
        "disposition": disposition.get("code"),
    }


async def _encounter_api_response(client, request, id) -> web.Response:
    """Raw HippoData for an encounter-type page plus an `encounter` summary
    (see _encounter_summary), built from the client's own FHIR mapping."""
    parsed_data = await client.fetch_and_parse(id=id)
    if parsed_data.get("status") == "success":
        fhir = client.fhir_response(parsed_data, id=id)
        if isinstance(fhir, Resource) and fhir.data.get("resourceType") == "Encounter":
            parsed_data["encounter"] = _encounter_summary(fhir.to_dict())
    return web_json_response(parsed_data)

@require_auth
async def get_checkout(request):
    """Retrieve discharge summary by ID. Returns raw HippoData JSON (patient,
    checkin, checkout, investigations) — no `encounter` summary; the frontend
    reads the fields directly. /fhir/Encounter/{id}?type=checkout still serves
    the FHIR view."""
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Checkout ID is required")
    logger.info(f"Retrieving checkout with ID: {id}")

    client = HippoClientCheckout(SERVICE_URL, request)

    debug_resp = await web_debug_response(client, request, id=id)
    if debug_resp is not None:
        return debug_resp

    return web_json_response(await client.fetch_and_parse(id=id))

@require_auth
async def get_checkin(request):
    """Retrieve admission record by ID. Returns raw HippoData JSON (patient,
    presentation, checkin, and checkout once discharged); unlike the other
    encounter routes there is no `encounter` summary — the frontend reads the
    admission-form fields directly. /fhir/Encounter/{id}?type=checkin still
    serves the FHIR view."""
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Checkin ID is required")
    logger.info(f"Retrieving checkin with ID: {id}")
    client = HippoClientCheckin(SERVICE_URL, request)
    debug_resp = await web_debug_response(client, request, id=id)
    if debug_resp is not None:
        return debug_resp
    return web_json_response(await client.fetch_and_parse(id=id))

@require_auth
async def get_checkup(request):
    """Retrieve outpatient/emergency consultation by ID. Returns raw HippoData JSON."""
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Checkup ID is required")
    logger.info(f"Retrieving checkup with ID: {id}")
    client = HippoClientCheckup(SERVICE_URL, request)
    debug_resp = await web_debug_response(client, request, id=id)
    if debug_resp is not None:
        return debug_resp
    parsed_data = await client.fetch_and_parse(id=id)
    return web_json_response(parsed_data)

@require_auth
async def get_fupu(request):
    """Retrieve the ER intake/triage sheet (FUPU.asp) by ID. Returns raw HippoData JSON.

    Backed by HippoClientFUPU — currently just the triage-priority checkbox
    group and a few core header fields (record number, date, arrival mode,
    presentation reason); see that class for what's not parsed yet.
    """
    id = request.match_info.get('id')
    if not id:
        return web_error_response("FUPU ID is required")
    logger.info(f"Retrieving FUPU with ID: {id}")
    client = HippoClientFUPU(SERVICE_URL, request)
    debug_resp = await web_debug_response(client, request, id=id)
    if debug_resp is not None:
        return debug_resp
    parsed_data = await client.fetch_and_parse(id=id)
    return web_json_response(parsed_data)

@require_auth
async def get_presentation(request):
    """Retrieve outpatient/ER presentation by ID. Returns raw HippoData JSON
    plus an `encounter` summary (see _encounter_summary). A page that can't be
    read (e.g. the visit became an inpatient admission) is a 404, like
    /fhir/Encounter?type=presentation."""
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Presentation ID is required")
    logger.info(f"Retrieving presentation with ID: {id}")
    client = HippoClientPresentation(SERVICE_URL, request)
    debug_resp = await web_debug_response(client, request, id=id)
    if debug_resp is not None:
        return debug_resp
    response = await _encounter_api_response(client, request, id)
    if response.status >= 500:
        return web_error_response("Presentation not available", 404)
    return response

@require_auth
async def get_request_patient(request):
    """Return patient and request metadata for a given request ID. Fetches cerere.asp."""
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Request ID is required")
    client = HippoClientCerere(SERVICE_URL, request)
    debug_resp = await web_debug_response(client, request, id=id)
    if debug_resp is not None:
        return debug_resp
    parsed_data = await client.fetch_and_parse(id=id)
    return web_json_response(parsed_data)

@require_auth
async def get_request_triage(request):
    """Look up the patient's ER presentation/triage data for a request.
    Returns triage_priority/triage_priority_code (the Schedule page's
    per-row UPU badge), plus other FUPU fields for display. See HippoClientTriage
    for the resolution chain (cerere.asp -> patient page -> most recent FUPU.asp)
    and the UPU-section business rule gating it.
    """
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Request ID is required")
    client = HippoClientTriage(SERVICE_URL, request)
    return web_json_response(await client.fetch_and_parse(id=id))

# Per-row results (planned control, recurring investigation, appropriateness) are
# kept, so a page reload does not recompute them nor refetch what they read:
# keyed by (kind, request id, version of the rules/data they were computed with).
# Positive answers live 7 days, negative ones 6 h (an indication can still be
# filled in). Persisted in cache.db's cache_ai table when the disk cache is on,
# else a small in-memory dict. Errors are never stored; the radiologist gate
# stays outside, in each handler.
_row_store = None                  # SqliteCache, set in init_app() when the disk cache is on
_row_mem: Dict[str, tuple] = {}    # fallback: key -> (expires_at, json text)
_ROW_TTL_POS = 7 * 86400
_ROW_TTL_NEG = 6 * 3600


async def _row_cached(kind: str, id: str, version: str, compute):
    key = f"row-{kind}:{id}:{version}"
    now = time.time()
    if _row_store is not None:
        text = await asyncio.to_thread(_row_store.get_ai, key)
    else:
        hit = _row_mem.get(key)
        text = hit[1] if hit and hit[0] > now else None
    if text:
        try:
            return HippoData(**json.loads(text))
        except ValueError:
            pass
    result = await compute()
    if result.get('status') == 'success':
        ttl = _ROW_TTL_POS if result.get('flag') else _ROW_TTL_NEG
        text = json.dumps(result, ensure_ascii=False)
        if _row_store is not None:
            await asyncio.to_thread(_row_store.put_ai, key, f"row-{kind}", text, ttl)
        else:
            if len(_row_mem) > 5000:
                _row_mem.clear()
            _row_mem[key] = (now + ttl, text)
    return result


def _control_version() -> str:
    """Roster files' names and mtimes: a new roster changes the answer."""
    parts = []
    for pattern in [p.strip() for p in (_CONTROL_ROSTER or '').split(',') if p.strip()]:
        for path in sorted(glob.glob(pattern)):
            try:
                parts.append(f"{path}:{int(os.path.getmtime(path))}")
            except OSError:
                pass
    return sha256('|'.join(parts).encode()).hexdigest()[:12]

@require_auth
async def get_request_control(request):
    """Possible planned control (control.py): for a UPU request, a score from the
    child's history, the visit and the surgical on-call roster ([control] roster),
    known when the request is made. Answered to radiologists only
    ([radiology] allowed_radiologists); anyone else, and any non-UPU request,
    gets flag false. Reasons are codes with day counts, never a name."""
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Request ID is required")
    data = HippoData(status="success", message="")
    data["flag"] = False
    username, _ = request['auth_credentials']
    if username not in _ALLOWED_RADIOLOGISTS:
        return web_json_response(data)
    async def compute():
        cerere = await HippoClientCerere(SERVICE_URL, request).fetch_and_parse(id=id)
        if cerere.get('status') == 'error':
            return cerere
        if (cerere.get('request.section') or '').strip().upper() != 'UPU':
            return data
        req_time = control.parse_time(cerere.get('request.date_time'))
        patient_id = cerere.get('patient.id')
        if not req_time or not patient_id:
            return data
        patient = await HippoClientPatient(SERVICE_URL, request).fetch_and_parse(id=patient_id)
        history = patient.get('history') or []
        prid, _start = control.presentation_for(req_time, history)
        transport = ''
        if prid:
            pres = await HippoClientPresentation(SERVICE_URL, request).fetch_and_parse(id=prid)
            transport = pres.get('presentation.transport_type') or ''
        try:
            roster = control.load_roster(_CONTROL_ROSTER)
        except OSError as e:
            logger.warning(f"Control roster unreadable: {e}")
            roster = {}
        result = control.assess(req_time, history, transport, roster)
        data["flag"] = result["flag"]
        data["score"] = result["score"]
        data["reasons"] = result["reasons"]
        return data

    return web_json_response(await _row_cached('control', id, _control_version(), compute))

@require_auth
async def get_request_recurring(request):
    """Recurring investigation (recurring.py): flag true when the patient had the
    same modality and region requested at least twice before within the last
    12 months. Open to every authenticated user; the answer is counts only."""
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Request ID is required")
    data = HippoData(status="success", message="")
    data["flag"] = False
    async def compute():
        cerere = await HippoClientCerere(SERVICE_URL, request).fetch_and_parse(id=id)
        if cerere.get('status') == 'error':
            return cerere
        patient_id = cerere.get('patient.id')
        if not patient_id:
            return data
        found = await HippoClientServiceRequestSearch(SERVICE_URL, request).search(patient_id, type='imaging')
        if found.get('status') == 'error':
            return found
        result = recurring.assess(id, found.get('requests') or [],
                                  window_days=_RECURRING_WINDOW_DAYS, min_prior=_RECURRING_MIN_PRIOR)
        data.update(result)
        return data

    return web_json_response(await _row_cached(
        'recurring', id, f"{_RECURRING_WINDOW_DAYS}-{_RECURRING_MIN_PRIOR}", compute))

_GUIDE = None  # appropriateness.Guide, loaded lazily from [appropriateness] snapshot
_GUIDE_ERR = False


def _guide():
    """The guide snapshot, loaded on first use; None when missing or unreadable."""
    global _GUIDE, _GUIDE_ERR
    if _GUIDE is None and not _GUIDE_ERR:
        try:
            _GUIDE = appropriateness.load(_APPROPRIATENESS_SNAPSHOT)
        except (OSError, ValueError, KeyError) as e:
            logger.warning(f"Guide snapshot {_APPROPRIATENESS_SNAPSHOT} unusable: {e}")
            _GUIDE_ERR = True
    return _GUIDE

def _assess_args(indication, exam, exam_type, age, sex, detail):
    """appropriateness.assess() with the configured thresholds. `exam` is the
    investigation text; its type comes from the same rules the rest of the
    server uses, unless the caller names `exam_type` (radio|ct|irm|eco|rads)."""
    if not exam_type:
        exam_type, _region = identify_study_type_and_region(exam or '')
    return appropriateness.assess(_guide(), indication, exam_type, exam or '', age=age, sex=sex,
                                  min_score=_APPROPRIATENESS_MIN_SCORE, margin=_APPROPRIATENESS_MARGIN,
                                  detail=detail)

@require_auth
async def post_appropriateness(request):
    """Standalone appropriateness decision (appropriateness.py), no Hipocrate
    call: POST {indication, exam | exam_type, age?, sex? ('M'/'F')}, ?detail=1
    adds the situation's recommendation table. Answers {flag, reason, candidates,
    ...rating}; reason says why there is no rating (no_indication, no_match,
    no_exam_row). Radiologists only. A hint from a beta guide, not a verdict."""
    username, _ = request['auth_credentials']
    if username not in _ALLOWED_RADIOLOGISTS:
        return web_error_response("Not allowed", status_code=403)
    if _guide() is None:
        return web_error_response("Guide snapshot unavailable", status_code=503)
    try:
        body = await request.json()
    except ValueError:
        return web_error_response("JSON body required")
    if not isinstance(body, dict):
        return web_error_response("JSON object required")
    age = body.get('age')
    data = HippoData(status="success", message="")
    data.update(_assess_args(str(body.get('indication') or ''), str(body.get('exam') or ''),
                             str(body.get('exam_type') or ''),
                             age if isinstance(age, (int, float)) and not isinstance(age, bool) else None,
                             str(body.get('sex') or ''), request.rel_url.query.get('detail') == '1'))
    return web_json_response(data)

@require_auth
async def get_request_appropriateness(request):
    """Appropriateness of one request (appropriateness.py): the indication, exam,
    age and sex are read from Hipocrate and passed to the same decision as POST
    /api/appropriateness. Radiologists only ([radiology] allowed_radiologists),
    flag false for anyone else. ?detail=1 adds the recommendation table."""
    id = request.match_info.get('id')
    if not id:
        return web_error_response("Request ID is required")
    data = HippoData(status="success", message="")
    data["flag"] = False
    username, _ = request['auth_credentials']
    if username not in _ALLOWED_RADIOLOGISTS or _guide() is None:
        return web_json_response(data)
    detail = request.rel_url.query.get('detail') == '1'
    async def compute():
        solicitare = await HippoClientBuletinSolicitare(SERVICE_URL, request).fetch_and_parse(id=id)
        if solicitare.get('status') == 'error':
            return solicitare
        cerere = await HippoClientCerere(SERVICE_URL, request).fetch_and_parse(id=id)
        cerere = cerere if cerere.get('status') != 'error' else {}
        exam = solicitare.get('request.investigation') or solicitare.get('request.organ') or ''
        indication = resolve_clinical_indication(cerere or None, solicitare)
        age = cerere.get('patient.age')
        result = _assess_args(indication or '', exam, '', age if isinstance(age, int) else None,
                              {'male': 'M', 'female': 'F'}.get(cerere.get('patient.gender'), ''),
                              detail)
        data.update(result)
        return data

    version = f"{_guide().version}-{_APPROPRIATENESS_MIN_SCORE}-{_APPROPRIATENESS_MARGIN}"
    return web_json_response(await _row_cached(
        'guide-d' if detail else 'guide', id, version, compute))

@require_auth
async def get_schedule(request):
    """List imaging/lab requests. ?start_date=&end_date=&lab_id=&section_name=&status=&patient_text=&limit=&refresh=1

    status accepts a comma-separated list of FHIR ServiceRequest statuses
    (e.g. status=draft,active) to match any of them — see
    HippoClientSchedule._apply_filters. Rows carry standard English values,
    translated once in the parser: status (FHIR ServiceRequest status),
    priority ('urgent'|'routine'), payment_type (English slug)."""
    start_date   = request.rel_url.query.get('start_date') or request.rel_url.query.get('date')
    end_date     = request.rel_url.query.get('end_date')
    lab_id       = request.rel_url.query.get('lab_id')
    section_name = request.rel_url.query.get('section_name')
    status       = request.rel_url.query.get('status')
    patient_text = request.rel_url.query.get('patient_text')
    force        = request.rel_url.query.get('refresh') == '1'
    limit_raw    = request.rel_url.query.get('limit')
    limit        = int(limit_raw) if limit_raw and limit_raw.isdigit() else None
    client = HippoClientSchedule(SERVICE_URL, request)
    debug_resp = await web_debug_response(client, request, start_date=start_date, end_date=end_date,
                                          lab_id=lab_id, patient_text=patient_text, limit=limit)
    if debug_resp is not None:
        return debug_resp
    parsed_data = await client.fetch_and_parse(start_date=start_date, end_date=end_date,
                                               lab_id=lab_id, section_name=section_name, status=status,
                                               patient_text=patient_text, force=force, limit=limit)
    return web_json_response(parsed_data)

# Times found in cached pages for /api/schedule/queue, by (kind, request_id).
# A found time is a fact that no longer changes, so it is kept for the
# process lifetime; a miss is retried after _QUEUE_MISS_TTL (a retry sweep
# re-parses the cerere/patient pages: ~10 s), by when the
# idle-prefetch may have cached the page. parse_cache (300 entries) is far
# too small for the ~1000 pages one 24 h analysis reads.
_queue_found: Dict[tuple, object] = {}
_queue_miss: Dict[tuple, float] = {}
_QUEUE_MISS_TTL = 600.0  # the 10-minute tick; a retry sweep costs ~10 s
_QUEUE_MEMO_MAX = 20000

async def _queue_memo(key, lookup):
    if key in _queue_found:
        return _queue_found[key]
    if _queue_miss.get(key, 0.0) > time.monotonic():
        return None
    value = await lookup()
    if len(_queue_found) > _QUEUE_MEMO_MAX or len(_queue_miss) > _QUEUE_MEMO_MAX:
        _queue_found.clear()
        _queue_miss.clear()
    if value is None:
        _queue_miss[key] = time.monotonic() + _QUEUE_MISS_TTL
    else:
        _queue_found[key] = value
    return value

async def _queue_report_time(client, request_id):
    """{'t': latest validation, 'regions': [each study's region], 'validator':
    who validated the latest study, 'n': validated studies} from the cached
    report page; None until the report is validated. The validator only
    tells the on-call team and whose work accumulates (queuestats); it is
    never logged or returned by /api/schedule/queue."""
    data = await client.parse_cached(id=request_id)
    studies = data.get('studies') if data else None
    t = queuestats.latest_validation(studies)
    if t is None:
        return None
    dicts = [s for s in studies if isinstance(s, dict)]
    latest = next((s for s in dicts if queuestats.parse_ts(s.get('validation_date')) == t), {})
    return {'t': t, 'regions': [s.get('region') for s in dicts if s.get('region')],
            'validator': latest.get('validator') or None,
            'n': sum(1 for s in dicts if s.get('validation_date'))}

async def _queue_upu_arrival(cerere_client, patient_client, fupu_client, presentation_client, row):
    """UPU arrival from cached pages only: cerere.asp -> patient page ->
    each presentation id, newest first: the FUPU sheet's date + box 10 intake
    time ('Preluat de: La ora', cached for most UPU rows by the triage badge),
    else FisaPrezentare's 'Data prezentare'. Stops at the first one at or
    before the request (queuestats.pick_presentation)."""
    t_req = queuestats.parse_ts(row.get('date_time'))
    cerere = await cerere_client.parse_cached(id=row.get('request_id'))
    patient_id = cerere.get('patient.id') if cerere else None
    if not t_req or not patient_id:
        return None
    patient = await patient_client.parse_cached(id=patient_id)
    ids = (patient.get('presentation') if patient else None) or []
    if not isinstance(ids, list):  # HippoData stores a one-id list as the bare id
        ids = [ids]
    for pid in sorted(ids, key=lambda v: int(v) if str(v).isdigit() else 0, reverse=True)[:5]:
        fupu = await fupu_client.parse_cached(id=pid)
        t = queuestats.fupu_arrival(fupu.get('fupu.date'), fupu.get('fupu.intake_time')) if fupu else None
        if t is None:
            pres = await presentation_client.parse_cached(id=pid)
            t = queuestats.parse_ts(pres.get('presentation.date_time')) if pres else None
        if t and t <= t_req:
            return queuestats.pick_presentation([t], t_req)
    return None

async def _queue_cnp(cerere_client, patient_client, row):
    """The patient's CNP from cached pages only (cerere.asp -> patient page)."""
    cerere = await cerere_client.parse_cached(id=row.get('request_id'))
    patient_id = cerere.get('patient.id') if cerere else None
    patient = await patient_client.parse_cached(id=patient_id) if patient_id else None
    cnp = patient.get('patient.cnp') if patient else None
    return str(cnp).strip() if cnp else None

@require_auth
async def get_schedule_queue(request):
    """Queue-theory metrics of the UPU ultrasound requests and the on-call
    shift's work in every modality (queuestats.py).
    ?end=YYYY-MM-DD[THH:MM]&hours=12|24&start=YYYY-MM-DDTHH:MM&refresh=1

    Fetches the schedule of each imaging lab (queuestats.SCOPE_LABS) from a
    day before the span (so the queues it starts with are right): the UPU
    ultrasound rows are the exam queue (in_scope), every other row a read.
    Report validation and UPU arrival times come from cached pages only —
    this endpoint never adds Hipocrate requests beyond the listings."""
    q = request.rel_url.query
    t0 = time.perf_counter()
    as_of = queuestats.parse_anchor(q.get('end'), datetime.now())
    hours = 12 if q.get('hours') == '12' else 24
    start = queuestats.parse_ts(q.get('start'))   # historical view: an explicit span (e.g. 08:00 to 08:00)
    if start is not None and start < as_of:
        hours = min(queuestats.MAX_SPAN_H, max(1, math.ceil((as_of - start).total_seconds() / 3600.0)))
    last_day = (as_of - timedelta(minutes=1)).date()
    first_day = (as_of - timedelta(hours=hours + 24)).date()
    client = HippoClientSchedule(SERVICE_URL, request)
    # One listing per lab (Hipocrate serves a session's requests one at a
    # time, so in turn). The ultrasound one is needed; another lab failing
    # only leaves its reads out.
    rows, truncated = [], False
    for modality, lab_id in queuestats.SCOPE_LABS.items():
        parsed = await client.fetch_and_parse(start_date=first_day.isoformat(), end_date=last_day.isoformat(),
                                              lab_id=lab_id, force=q.get('refresh') == '1',
                                              limit=queuestats.FETCH_LIMIT)
        if parsed.get('status') == 'error':
            if modality == queuestats.SCOPE_MODALITY:
                return web_error_response(parsed.get('message') or 'Schedule not available', 502)
            logger.warning("schedule/queue: lab %s listing not available", lab_id)
            continue
        raw = parsed.get('requests') or []
        truncated = truncated or len(raw) >= queuestats.FETCH_LIMIT
        rows.extend(r for r in raw if r.get('status') not in queuestats.EXCLUDED_STATUSES)

    t1 = time.perf_counter()
    sem = asyncio.Semaphore(8)
    study_client = HippoClientImagingStudy(SERVICE_URL, request)
    cerere_client = HippoClientCerere(SERVICE_URL, request)
    patient_client = HippoClientPatient(SERVICE_URL, request)
    fupu_client = HippoClientFUPU(SERVICE_URL, request)
    presentation_client = HippoClientPresentation(SERVICE_URL, request)

    async def report_time(r):
        async with sem:
            return await _queue_memo(('report', r['request_id']),
                                     lambda: _queue_report_time(study_client, r['request_id']))

    async def upu_arrival(r):
        async with sem:
            return await _queue_memo(('upu', r['request_id']),
                                     lambda: _queue_upu_arrival(cerere_client, patient_client, fupu_client,
                                                                presentation_client, r))

    # Only the rows the analysis can use: reports for jobs requested since
    # the warm-up began, UPU arrivals for requests inside the span.
    span_start = as_of - timedelta(hours=hours)
    warmup_start = span_start - queuestats.OPEN_MAX

    def req_after(r, t):
        t_req = queuestats.parse_ts(r.get('date_time'))
        return t_req is not None and t < t_req <= as_of

    with_id = [r for r in rows if r.get('request_id')]
    need_report = [r for r in with_id if req_after(r, warmup_start)
                   and (r.get('status') in queuestats.LEFT_STATUSES or r.get('performed_at'))]
    us_rows = [r for r in with_id if queuestats.in_scope(r)]   # the exam queue: PACS starts, UPU arrivals
    upu_rows = [r for r in us_rows if req_after(r, span_start)]
    rep = await asyncio.gather(*(report_time(r) for r in need_report), return_exceptions=True)
    arr = await asyncio.gather(*(upu_arrival(r) for r in upu_rows), return_exceptions=True)
    report_times = {r['request_id']: v['t'] for r, v in zip(need_report, rep) if isinstance(v, dict)}
    regions = {r['request_id']: v['regions'] for r, v in zip(need_report, rep) if isinstance(v, dict)}
    validators = {r['request_id']: v.get('validator') for r, v in zip(need_report, rep) if isinstance(v, dict)}
    counts = {r['request_id']: v.get('n') for r, v in zip(need_report, rep) if isinstance(v, dict)}
    arrivals = {r['request_id']: t for r, t in zip(upu_rows, arr) if isinstance(t, datetime)}

    t2 = time.perf_counter()
    # Exam starts from the PACS. The checker's table (no I/O) covers what the
    # poll loop has reached; the rest comes from one on-demand C-FIND per day
    # (cached, past days for good), matched to the requests by CNP.
    pacs_studies = {}
    if _pacs_checker is not None:
        for r in us_rows:
            found = _pacs_checker.status_for(r['request_id']).get('studies')
            if found:
                pacs_studies[r['request_id']] = list(found)
        # Every ultrasound study of the days analysed (cached: a past day for
        # good, today for 5 min), for the requests the poll loop has not
        # reached, matched by CNP.
        days, d = [], warmup_start.date()
        while d <= (as_of - timedelta(minutes=1)).date():
            days.append(d)
            d += timedelta(days=1)
        by_day = await asyncio.gather(*(_pacs_checker.studies_for_day(day) for day in days))
        by_cnp = {}
        for studies in by_day:
            for cnp, lst in (studies or {}).items():
                by_cnp.setdefault(cnp, []).extend(lst)
        missing = [r for r in us_rows if r['request_id'] not in pacs_studies and req_after(r, warmup_start)]
        if missing and by_cnp:
            async def cnp_of(r):
                async with sem:
                    return await _queue_memo(('cnp', r['request_id']),
                                             lambda: _queue_cnp(cerere_client, patient_client, r))
            cnps = await asyncio.gather(*(cnp_of(r) for r in missing), return_exceptions=True)
            for r, cnp in zip(missing, cnps):
                if isinstance(cnp, str) and cnp in by_cnp:
                    pacs_studies[r['request_id']] = by_cnp[cnp]
    result = await asyncio.to_thread(queuestats.compute, rows, report_times, arrivals, as_of,
                                     hours=hours, truncated=truncated, pacs_studies=pacs_studies,
                                     regions=regions, validators=validators, counts=counts,
                                     now=datetime.now())
    logger.debug("schedule/queue: %d rows, listing %.2fs, cached times %.2fs, compute %.2fs",
                 len(rows), t1 - t0, t2 - t1, time.perf_counter() - t2)
    return web.json_response(result)

@require_auth
async def get_pacs_status(request):
    """List the PACS study-check results known so far (in-memory, since last
    poll cycle or manual refresh). Independent of Hipocrate's own
    performed_at — see pacs.py."""
    if _pacs_checker is None:
        return web.json_response({'enabled': False, 'results': []})
    return web.json_response({'enabled': True, 'results': _pacs_checker.status()})

@require_auth
async def post_pacs_refresh(request):
    """Trigger an immediate (throttled) PACS study-check poll cycle, e.g.
    when the frontend refreshes the schedule view."""
    if _pacs_checker is None:
        return web.json_response({'enabled': False, 'results': []})
    results = await _pacs_checker.refresh_now()
    return web.json_response({'enabled': True, 'results': results})

@require_auth
async def get_pacs_request_status(request):
    """Look up the PACS study-check outcome for one request_id — lazy,
    per-row enrichment (see fetchAndApplyPacsStatus/pacsStatusObserver in
    scripts.js) instead of shipping the whole in-memory table, which grows
    long and can go stale on a busy schedule. Pure in-memory dict lookup,
    no PACS I/O — cheap enough to call per visible row/card."""
    request_id = request.match_info['id']
    if _pacs_checker is None:
        return web.json_response({'enabled': False, 'outcome': 'unknown'})
    return web.json_response({'enabled': True, **_pacs_checker.status_for(request_id)})

@require_auth
async def get_fhir_schedule(request):
    """FHIR Bundle of ServiceRequest resources for the worklist. ?start_date=&end_date=&lab_id=&section_name=&status=&patient_text=&refresh=1

    status accepts a comma-separated list of FHIR ServiceRequest statuses
    (e.g. status=draft,active) to match any of them — see
    HippoClientSchedule._apply_filters."""
    start_date   = request.rel_url.query.get('start_date') or request.rel_url.query.get('date')
    end_date     = request.rel_url.query.get('end_date')
    lab_id       = request.rel_url.query.get('lab_id')
    section_name = request.rel_url.query.get('section_name')
    status       = request.rel_url.query.get('status')
    patient_text = request.rel_url.query.get('patient_text')
    force        = request.rel_url.query.get('refresh') == '1'
    limit_raw    = request.rel_url.query.get('limit')
    limit        = int(limit_raw) if limit_raw and limit_raw.isdigit() else None
    client = HippoClientSchedule(SERVICE_URL, request)
    response = await client.fetch_respond_fhir(
        start_date=start_date, end_date=end_date,
        lab_id=lab_id, section_name=section_name, status=status, patient_text=patient_text,
        force=force, limit=limit, http_request=request)
    return web_fhir_response(response)

@require_auth
async def get_fhir_observation(request):
    """FHIR Bundle of Observations aggregated from all lab DiagnosticReports for a patient.
    ?patient={id}&start_date=YYYY-MM-DD&end_date=YYYY-MM-DD&refresh=1"""
    patient_id = request.rel_url.query.get('patient')
    if not patient_id:
        return web_fhir_response("patient parameter is required")
    start_date = request.rel_url.query.get('start_date')
    end_date   = request.rel_url.query.get('end_date')
    client = HippoClientObservationBundle(SERVICE_URL, request)
    if request.rel_url.query.get('refresh') == '1':
        await evict_patient_cache(client, patient_id)
    response = await client.fetch_respond_fhir(
        patient_id=patient_id,
        start_date=start_date,
        end_date=end_date,
    )
    return web_fhir_response(response)

@require_auth
async def get_observation(request):
    """Raw HippoData aggregation of lab Observations for a patient.
    ?patient={id}&start_date=YYYY-MM-DD&end_date=YYYY-MM-DD&refresh=1"""
    patient_id = request.rel_url.query.get('patient')
    if not patient_id:
        return web_error_response("patient parameter is required")
    start_date = request.rel_url.query.get('start_date')
    end_date   = request.rel_url.query.get('end_date')
    client = HippoClientObservationBundle(SERVICE_URL, request)
    if request.rel_url.query.get('refresh') == '1':
        await evict_patient_cache(client, patient_id)
    parsed = await client.fetch_and_parse(
        patient_id=patient_id,
        start_date=start_date,
        end_date=end_date,
    )
    return web_json_response(parsed)

async def _snippets_user(request):
    """(username, None) when the caller's credentials are valid, else (None,
    the 401 response). The snippet routes never reach Hipocrate, and a user's
    own snippets hang on the username alone, so it is checked for real."""
    denied = await _text_search_denied(request)
    if denied is not None:
        return None, denied
    return request['auth_credentials'][0], None

@require_auth
async def get_snippets(request):
    """Report-editor snippets for ?modality=<slug>: snippets.cfg's [common]
    overlaid by that modality's section, then by the caller's own snippets
    (snippets.py), as {name: text} (empty when none)."""
    user, denied = await _snippets_user(request)
    if denied is not None:
        return denied
    return web.json_response(snippets.get_snippets(request.query.get('modality', ''), user=user))

@require_auth
async def get_snippets_all(request):
    """Every section's snippets for the manager: the shared ones and the
    caller's own ({sections: [{id, label, snippets: [{name, text, mine, shared}]}]})."""
    user, denied = await _snippets_user(request)
    if denied is not None:
        return denied
    return web.json_response(snippets.list_all(user))

@require_auth
async def put_snippet(request):
    """Store one of the caller's own snippets: body {text[, name][, rename_from]}.
    `name` in the body renames the one in the URL (rename_from defaults to it)."""
    user, denied = await _snippets_user(request)
    if denied is not None:
        return denied
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return web_error_response("A JSON object is expected")
    url_name = request.match_info['name']
    new_name = body.get('name') or url_name
    rename_from = body.get('rename_from') or (url_name if new_name != url_name else '')
    try:
        name = await asyncio.to_thread(snippets.set_snippet, user, request.match_info['section'], new_name,
                                       body.get('text'), rename_from)
    except snippets.SnippetError as e:
        return web_error_response(str(e))
    return web.json_response({'status': 'success', 'name': name})

@require_auth
async def delete_snippet(request):
    """Remove one of the caller's own snippets (a shared one of that name shows again)."""
    user, denied = await _snippets_user(request)
    if denied is not None:
        return denied
    found = await asyncio.to_thread(snippets.delete_snippet, user, request.match_info['section'],
                                    request.match_info['name'])
    if not found:
        return web_error_response("Not one of your snippets", 404)
    return web.json_response({'status': 'success'})

@require_auth
async def get_whoami(request):
    """Return the logged-in Hipocrate user identity. Returns raw HippoData JSON."""
    client = HippoClientWhoami(SERVICE_URL, request)
    debug_resp = await web_debug_response(client, request)
    if debug_resp is not None:
        return debug_resp
    parsed_data = await client.fetch_and_parse()
    parsed_data.store("hipocrate_url", SERVICE_URL)
    username, _ = request['auth_credentials']
    parsed_data.store("can_write_reports", username in _ALLOWED_RADIOLOGISTS)
    parsed_data.store("ai_anonymize", _ai_client.anonymize if _ai_client else True)
    parsed_data.store("ai_context", _ai_client.context if _ai_client else 8192)
    return web_json_response(parsed_data)

def _publish_if_ok(event_type, request_id, result):
    """Publish an SSE invalidation hint after a successful write."""
    try:
        if result.get('status') == 'success':
            event_bus.publish(event_type, request_id)
    except Exception:
        logger.debug("event publish failed", exc_info=True)

@require_auth
async def get_events(request):
    """SSE stream of invalidation hints (`event: <type>`, `data: {"request_id": ...}`).
    No patient data; clients refetch through the normal endpoints."""
    resp = web.StreamResponse(headers={
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        'X-Accel-Buffering': 'no',
    })
    await resp.prepare(request)
    q = event_bus.subscribe()
    try:
        await resp.write(b'retry: 5000\n\n')
        while True:
            try:
                item = await asyncio.wait_for(q.get(), 25)
            except asyncio.TimeoutError:
                await resp.write(b': ping\n\n')
                continue
            if event_bus.is_close(item):
                break
            etype, rid = item
            await resp.write(f'event: {etype}\ndata: {json.dumps({"request_id": rid})}\n\n'.encode())
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        event_bus.unsubscribe(q)
    return resp

@require_auth
async def post_study_report(request):
    """Write a radiology report text for a request (cerere) via Hipocrate Rezultate.asp."""
    cerere_id = request.match_info['id']
    username, _ = request['auth_credentials']
    if username not in _ALLOWED_RADIOLOGISTS:
        return web.Response(status=403, text='Not authorised to write reports')
    try:
        body = await request.json()
        anl_id = (body.get('anl_id') or '').strip()
        text = (body.get('text') or '').strip()
    except Exception:
        return web.Response(status=400, text='Invalid JSON body')
    if not anl_id or not text:
        return web.Response(status=400, text='anl_id and text are required')
    client = HippoClientReportWrite(SERVICE_URL, request)
    result = await client.write(cerere_id, anl_id, text)
    _publish_if_ok('request_changed', cerere_id, result)
    return web_json_response(result)

@require_auth
async def post_report_validate(request):
    """Validate or devalidate a radiology report result."""
    cerere_id = request.match_info['id']
    username, _ = request['auth_credentials']
    if username not in _ALLOWED_RADIOLOGISTS:
        return web.Response(status=403, text='Not authorised to validate reports')
    try:
        body = await request.json()
        anl_id = (body.get('anl_id') or '').strip()
        id_grup = str(body.get('id_grup', '0'))
        validated = bool(body.get('validated'))
    except Exception:
        return web.Response(status=400, text='Invalid JSON body')
    if not anl_id:
        return web.Response(status=400, text='anl_id is required')
    client = HippoClientReportValidate(SERVICE_URL, request)
    result = await client.validate(cerere_id, anl_id, id_grup, validated)
    _publish_if_ok('request_changed', cerere_id, result)
    return web_json_response(result)

@require_auth
async def post_study_perform(request):
    """Mark a radiology exam as performed by setting DataEfectuarii on cerere.asp."""
    cerere_id = request.match_info['id']
    username, _ = request['auth_credentials']
    if username not in _ALLOWED_RADIOLOGISTS:
        return web.Response(status=403, text='Not authorised to perform exams')
    try:
        body = await request.json()
        performed_at = (body.get('performed_at') or '').strip() or None
    except Exception:
        performed_at = None
    client = HippoClientCererePerform(SERVICE_URL, request)
    result = await client.perform(cerere_id, performed_at)
    _publish_if_ok('request_changed', cerere_id, result)
    return web_json_response(result)

@require_auth
async def post_request_cancel(request):
    """Cancel a request by replaying cerere.asp with hdnAction=A (the Anulează button)."""
    cerere_id = request.match_info['id']
    username, _ = request['auth_credentials']
    if username not in _ALLOWED_RADIOLOGISTS:
        return web.Response(status=403, text='Not authorised to cancel requests')
    client = HippoClientCererePerform(SERVICE_URL, request)
    result = await client.cancel(cerere_id)
    _publish_if_ok('request_changed', cerere_id, result)
    return web_json_response(result)

@require_auth
async def post_request_uncancel(request):
    """Restore a cancelled request by replaying cerere.asp with hdnAction=DA (the Dezanulează button)."""
    cerere_id = request.match_info['id']
    username, _ = request['auth_credentials']
    if username not in _ALLOWED_RADIOLOGISTS:
        return web.Response(status=403, text='Not authorised to un-cancel requests')
    client = HippoClientCererePerform(SERVICE_URL, request)
    result = await client.uncancel(cerere_id)
    _publish_if_ok('request_changed', cerere_id, result)
    return web_json_response(result)

@require_auth
async def post_request_send(request):
    """Send a 'not sent' request to the lab (buletinRecoltari.asp?close=true)."""
    cerere_id = request.match_info['id']
    username, _ = request['auth_credentials']
    if username not in _ALLOWED_RADIOLOGISTS:
        return web.Response(status=403, text='Not authorised to send requests')
    client = HippoClientCererePerform(SERVICE_URL, request)
    result = await client.send(cerere_id)
    _publish_if_ok('request_changed', cerere_id, result)
    return web_json_response(result)

@require_auth
async def post_logout(request):
    """Close the user's Hipocrate session held by the bridge."""
    username, password = request['auth_credentials']
    await user_session_manager.close_user_session(username, password)
    return web_json_response(HippoData(status="success", message=""))

@require_auth
async def get_fhir_encounter(request):
    """Retrieve encounter by ID.

    Accepts an optional ?type=checkout|checkin|checkup|presentation hint so the
    caller can skip straight to the right scraper.  Without the hint the handler
    falls through checkout → checkin → presentation as before.
    """
    id = request.match_info.get('id')
    if not id:
        return web_fhir_response("Encounter ID is required")
    enc_type = request.rel_url.query.get('type', '').lower()
    logger.info(f"Retrieving encounter {id} (type={enc_type or 'auto'})")

    if enc_type == 'presentation':
        presentation_client = HippoClientPresentation(SERVICE_URL, request)
        return web_fhir_response(await presentation_client.fetch_respond_fhir(id=id))

    if enc_type == 'checkin':
        checkin_client = HippoClientCheckin(SERVICE_URL, request)
        checkin_data = await checkin_client.fetch_and_parse(id=id)
        return web_fhir_response(checkin_client.fhir_response(checkin_data, id=id))

    if enc_type == 'checkout':
        checkout_client = HippoClientCheckout(SERVICE_URL, request)
        checkout_data = await checkout_client.fetch_and_parse(id=id)
        return web_fhir_response(checkout_client.fhir_response(checkout_data, id=id))

    if enc_type == 'checkup':
        checkup_client = HippoClientCheckup(SERVICE_URL, request)
        checkup_data = await checkup_client.fetch_and_parse(id=id)
        return web_fhir_response(checkup_client.fhir_response(checkup_data, id=id))

    # No hint — try checkout (completed discharge) first
    checkout_client = HippoClientCheckout(SERVICE_URL, request)
    checkout_data = await checkout_client.fetch_and_parse(id=id)
    checkout_name = (checkout_data.get("patient.name") or "").replace("-", "").replace(" ", "")
    if checkout_data.get("status") != "error" and checkout_name:
        return web_fhir_response(checkout_client.fhir_response(checkout_data, id=id))

    logger.info(f"Checkout {id} not found or empty — trying checkin")
    checkin_client = HippoClientCheckin(SERVICE_URL, request)
    checkin_data = await checkin_client.fetch_and_parse(id=id)
    if checkin_data.get("status") != "error" and checkin_data.get("checkin.diagnosis"):
        return web_fhir_response(checkin_client.fhir_response(checkin_data, id=id))

    logger.info(f"Checkin {id} not found or empty — trying presentation")
    presentation_client = HippoClientPresentation(SERVICE_URL, request)
    return web_fhir_response(await presentation_client.fetch_respond_fhir(id=id))


def _load_spec_template() -> Dict[str, Any] | None:
    """Read and parse static/spec.json once at import time.

    The file is static (bundled with the app, never edited at runtime), so
    re-reading and re-parsing it from disk on every /fhir/spec request was
    pure blocking I/O for no benefit — load it once here instead; the route
    handler below only patches a per-request deep copy's server URL."""
    spec_path = os.path.join(os.path.dirname(__file__), 'static', 'spec.json')
    try:
        with open(spec_path, 'r') as f:
            return json.load(f)
    except FileNotFoundError:
        logger.error(f"spec.json not found at {spec_path}")
        return None
    except json.JSONDecodeError as e:
        logger.error(f"spec.json parse error: {e}")
        return None


_SPEC_TEMPLATE = _load_spec_template()


async def serve_spec(request):
    """Serve spec.json as OpenAPI specification, updating the server URL dynamically."""
    logger.info("GET /fhir/spec endpoint accessed")

    if _SPEC_TEMPLATE is None:
        return web_error_response("Specification file not found or invalid", 500)
    # Deep copy: servers[0] must not be shared/mutated across concurrent
    # requests, which may see different scheme/host (e.g. behind a proxy).
    spec = copy.deepcopy(_SPEC_TEMPLATE)
    spec["servers"][0]["url"] = f"{request.scheme}://{request.host}"
    return web.json_response(spec)


async def serve_fhir_analysis_types(request):
    """Serve FHIR CodeSystem resource listing the Hipocrate analysis types."""
    concepts = [
        {"code": code, "display": details["display"], "definition": details["definition"]}
        for code, details in ANALYSIS_TYPES.items()
    ]

    code_system = Resource(
        resourceType="CodeSystem",
        id="analysis-types",
        url=f"{request.scheme}://{request.host}/fhir/CodeSystem/analysis-types",
        version="1.0.0",
        name="HipocrateAnalysisTypes",
        title="Hipocrate Analysis Types",
        status="active",
        experimental=False,
        date=datetime.now(timezone.utc).strftime('%Y-%m-%d'),
        publisher="Hipocrate",
        description="Code system for analysis types used by the Hipocrate",
        caseSensitive=True,
        content="complete",
        concept=concepts
    )

    return web_fhir_response(code_system)


async def serve_fhir_metadata(request):
    """Serve FHIR CapabilityStatement for this server."""
    logger.info("GET /fhir/Metadata endpoint accessed")

    capability_statement = Resource(
        resourceType="CapabilityStatement",
        id="hippobridge-fhir-capability-statement",
        url=f"{request.scheme}://{request.host}/fhir/Metadata",
        version="1.0.0",
        name="HippoBridgeFHIRCapabilityStatement",
        title="HippoBridge FHIR Capability Statement",
        status="active",
        experimental=False,
        date=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S'),
        publisher="HippoBridge",
        description="This is the FHIR capability statement for the HippoBridge FHIR API",
        kind="instance",
        software={
            "name": "HippoBridge",
            "version": "1.0.0"
        },
        fhirVersion="4.0.1",
        format=["application/fhir+json", "application/json"],
        rest=[
            {
                "mode": "server",
                "resource": [
                    {
                        "type": "Patient",
                        "interaction": [
                            {"code": "read"},
                            {"code": "search-type"}
                        ]
                    },
                    {
                        "type": "ServiceRequest",
                        "interaction": [
                            {"code": "read"},
                            {"code": "search-type"}
                        ],
                        "operation": [
                            {"name": "match", "definition": "ServiceRequest/$match"}
                        ]
                    },
                    {
                        "type": "DiagnosticReport",
                        "interaction": [
                            {"code": "read"}
                        ]
                    },
                    {
                        "type": "ImagingStudy",
                        "interaction": [
                            {"code": "read"}
                        ]
                    },
                    {
                        "type": "Encounter",
                        "interaction": [
                            {"code": "read"}
                        ]
                    }
                ]
            }
        ]
    )

    return web_fhir_response(capability_statement)


_ai_client = None  # llm.router.LLMClient, built once in init_app()

# AI summaries are keyed by (kind, sha256(text)) — same input always regenerates
# the same key, so a page reload can redisplay a prior summary without calling
# the LLM again. No TTL-driven staleness here: the only way to get a fresh
# summary for the same text is the explicit "regenerate" (force=True) request.
# init_app() attaches an AiCacheView (backed by the same SqliteCache/cache.db
# as url_cache, cache_ai table) so summaries also survive a restart, unless
# --no-disk-cache is set.
ai_cache = URLCache(max_size=1000, timeout=365 * 86400)


def _ai_cache_key(kind: str, text: str) -> str:
    return f"{kind}:{sha256(text.encode('utf-8')).hexdigest()}"


@require_auth
async def post_ai_summarize(request):
    """Generate a free-text AI summary for one item, in-process against the
    configured LLM provider (llm.cfg) — same auth gate as every other /api/*
    route.

    Body: {"kind": "report|epicrisis|imaging|lab|pre_exam_brief", "text": "...",
    "force": bool, "check_only": bool, "stream": bool}. Each kind maps to a
    (model tier, prompt) in llm/prompts.py. These are deliberately
    weak-guarantee aids: no schema, no validation — the frontend presents
    them as unverified ("AI-generated — verify against source").

    Results are cached (in-memory + disk) keyed by (kind, sha256(text)), so
    the same input never re-hits the LLM unless force=True. check_only=True
    skips generation entirely and just reports whether a cached summary
    exists — used on page load to silently redisplay a prior summary
    (never combined with stream=True by any caller).

    stream=True switches to a chunked text/plain response instead of a JSON
    body, for the kinds where perceived latency matters (llm.prompts's
    STREAMING_KINDS) — see _post_ai_summarize_stream below. kind must be in
    STREAMING_KINDS or the request is rejected before any LLM call."""
    if _ai_client is None:
        return web_error_response("AI summaries are not configured", 503)
    try:
        data = await request.json()
    except json.JSONDecodeError:
        return web_error_response("Invalid JSON data")

    kind = data.get('kind', '')
    text = data.get('text', '')
    force = bool(data.get('force'))
    check_only = bool(data.get('check_only'))
    stream = bool(data.get('stream'))
    if kind not in LLM_PROMPTS:
        return web_error_response(f"unknown summary kind: {kind!r}")
    if not isinstance(text, str) or not text.strip():
        return web_error_response("'text' field must be a non-empty string")

    if stream:
        if kind not in STREAMING_KINDS:
            return web_error_response(f"kind {kind!r} does not support streaming")
        return await _post_ai_summarize_stream(request, kind, text, force)

    cache_key = _ai_cache_key(kind, text)
    if not force:
        cached = ai_cache.get(cache_key)
        if cached is not None:
            return web_json_response({"status": "success", "summary": cached, "cached": True})
    if check_only:
        return web_json_response({"status": "not_cached"})

    if not has_meaningful_content(text):
        # Don't hand the model an effectively-empty record — small models
        # fabricate a full scenario (including demographics) rather than
        # admit there is nothing to summarize. Fail before the LLM call.
        return web_error_response(
            "not enough clinical content to summarize (input is empty or "
            "only contains headers/placeholders)")

    try:
        summary = await llm_summarize(_ai_client, kind, text)
    except asyncio.TimeoutError:
        logger.warning(
            f"AI summarization timed out ({kind}, ~{len(text)} chars) — the model "
            f"is slower than the [llm] timeout; raise it or shorten the input")
        return web_error_response(
            "AI summary timed out (the model took too long) — try again or raise "
            "the [llm] timeout", 504)
    except Exception as exc:
        # str(exc) is empty for several aiohttp errors — log the type too.
        logger.warning(f"AI summarization failed ({kind}): {type(exc).__name__}: {exc}")
        return web_error_response("AI summary service is unreachable", 503)

    ai_cache.put(cache_key, summary)
    return web_json_response({"status": "success", "summary": summary, "cached": False})


# Mid-stream failures can't change the HTTP status once response.prepare()
# has been called — the client has already committed to a 200. Signal them
# with a rare sentinel instead: the ASCII Unit Separator (never appears in
# generated prose) delimiting an "ERROR" marker and message, in the same
# spirit as markdown.py's STX/ETX sentinel convention for structured signals
# inside a plain text stream.
_STREAM_ERROR_SENTINEL = "\x1f"


async def _finish_ai_stream_in_background(kind: str, cache_key: str, agen, parts: list) -> None:
    """Keep draining an LLM stream after its client has disconnected mid-
    generation, so the eventual result still gets cached — a page reload
    (or an auto-probe like imaging_trend's) then serves it instantly
    instead of re-running the same slow generation from scratch.

    `agen` is the same async generator _post_ai_summarize_stream was already
    iterating (not a fresh call) — Python generators resume exactly where
    they left off regardless of which coroutine drives them next, as long
    as only one driver runs at a time, which holds here since the caller
    stops iterating before handing off. `parts` is the pieces collected so
    far; this appends to the same list.

    Best-effort: if the generation itself fails/times out from here, or the
    server restarts before this finishes, the result is simply never
    cached — same as if this function didn't exist, not a new failure
    mode."""
    try:
        async for piece in agen:
            parts.append(piece)
    except Exception as exc:
        logger.debug(
            f"AI summarization (stream) background completion failed ({kind}): "
            f"{type(exc).__name__}: {exc}")
        return
    summary = strip_think_block(''.join(parts)).strip()
    ai_cache.put(cache_key, summary)
    logger.info(
        f"AI summarization (stream) finished after client disconnect ({kind}) "
        f"— cached for the next request")


async def _post_ai_summarize_stream(request, kind: str, text: str, force: bool):
    """Streaming branch of post_ai_summarize (stream=True in the body),
    reached only after that function has already validated kind/text and
    confirmed kind is in STREAMING_KINDS.

    Same cache (ai_cache, keyed by (kind, sha256(text))) as the plain JSON
    path — a result cached by either path is visible to both. On a cache
    hit the full cached text is written as a single chunk (no fake delay).
    On error, see _STREAM_ERROR_SENTINEL above."""
    if not has_meaningful_content(text):
        return web_error_response(
            "not enough clinical content to summarize (input is empty or "
            "only contains headers/placeholders)")

    cache_key = _ai_cache_key(kind, text)
    cached = None if force else ai_cache.get(cache_key)

    response = web.StreamResponse(
        status=200,
        headers={'Content-Type': 'text/plain; charset=utf-8'},
    )
    await response.prepare(request)

    if cached is not None:
        await response.write(cached.encode('utf-8'))
        await response.write_eof()
        return response

    async def _write_stream_error(message: str) -> None:
        # The exception that got us here may itself have been a broken
        # connection (client aborted/reset mid-stream) — in that case the
        # transport is already closing, and this write (plus write_eof)
        # would raise the *same* ConnectionError again, uncaught, producing
        # a second unhandled traceback for what's really one client-side
        # disconnect (confirmed live: "Cannot write to closing transport"
        # raised twice for a single aborted request). Nothing useful can be
        # delivered to a client that's already gone, so swallow it here.
        try:
            await response.write(
                f"{_STREAM_ERROR_SENTINEL}ERROR{_STREAM_ERROR_SENTINEL}{message}".encode('utf-8'))
            await response.write_eof()
        except (ConnectionError, OSError):
            pass

    parts = []
    agen = llm_summarize_stream(_ai_client, kind, text)
    try:
        async for piece in agen:
            parts.append(piece)
            try:
                await response.write(piece.encode('utf-8'))
            except (ConnectionError, OSError) as exc:
                # Client disconnected (tab closed, navigated away, or its own
                # inactivity abort fired) — not a service failure. The
                # generation itself is still running server-side (this is a
                # slow model; abandoning it here would waste the work an
                # instant before it would've finished) — hand the same
                # async generator to a detached task that keeps draining it
                # and caches the eventual result, so a reload (or the
                # imaging_trend-style auto-probe) picks it up from cache
                # instead of re-running the same slow generation. aiohttp
                # cancels *this* request's task shortly after a connection
                # loss (web_protocol.py's connection_lost), so the
                # continuation must be a genuinely separate task, not just
                # "keep looping here".
                logger.debug(
                    f"AI summarization (stream) client disconnected ({kind}); "
                    f"continuing generation in the background so the result "
                    f"still gets cached: {exc}")
                asyncio.create_task(_finish_ai_stream_in_background(kind, cache_key, agen, parts))
                return response
    except asyncio.TimeoutError:
        logger.warning(
            f"AI summarization (stream) timed out ({kind}, ~{len(text)} chars) — "
            f"the model is slower than the [llm] timeout; raise it or shorten the input")
        await _write_stream_error(
            "AI summary timed out (the model took too long) — try again or raise "
            "the [llm] timeout")
        return response
    except Exception as exc:
        logger.warning(f"AI summarization (stream) failed ({kind}): {type(exc).__name__}: {exc}")
        await _write_stream_error("AI summary service is unreachable")
        return response

    summary = strip_think_block(''.join(parts)).strip()
    ai_cache.put(cache_key, summary)
    await response.write_eof()
    return response


@require_auth
async def serve_validate_cnp(request):
    """Validate a Romanian CNP and return parsed demographic data."""
    cnp = request.query.get('id')
    if not cnp:
        return web_error_response("CNP is required")
    logger.info(f"Validating CNP: {cnp}")

    parsed_data = parse_cnp(cnp)

    response_data = {
        "status": "success",
        "cnp": cnp,
        "valid": parsed_data.get("valid", False)
    }

    if parsed_data.get("valid"):
        response_data.update({
            "gender": parsed_data.get("gender"),
            "birth_date": parsed_data.get("birth_date"),
            "county_code": parsed_data.get("county_code"),
            "county_name": parsed_data.get("county_name"),
            "serial": parsed_data.get("serial"),
            "control_digit": parsed_data.get("control_digit")
        })

    return web_json_response(response_data)


async def serve_web_page(request):
    """Serve the SPA. Auth is handled client-side via JS login dialog."""
    return web.FileResponse(os.path.join(os.path.dirname(__file__), 'static', 'main.html'))


@web.middleware
async def no_cache_static_middleware(request, handler):
    """Force revalidation on the SPA shell and its static assets. Mobile
    browsers (no dev-tools "disable cache" option) otherwise keep serving a
    stale styles.css/scripts.js/main.html indefinitely — aiohttp's static
    handler sets Last-Modified but no Cache-Control, so heuristic caching
    can go stale for a long time with nothing forcing a check. no-cache
    (not no-store) still lets an unchanged file short-circuit via a 304, so
    this doesn't force a full re-download on every load — just a mandatory
    freshness check with the server first."""
    response = await handler(request)
    if request.path == '/' or request.path.startswith('/static/'):
        response.headers['Cache-Control'] = 'no-cache'
    return response


def web_error_response(message: str, status_code: int = 400, details: Dict[str, Any] = None) -> web.Response:
    """Return a standardized JSON error response."""
    if status_code >= 500:
        logger.error(message)
    else:
        logger.warning(message)
    response_data = {"status": "error", "message": message}
    if details:
        response_data["details"] = details
    return web.json_response(response_data, status=status_code)


def web_json_response(data: Dict[str, Any]) -> web.Response:
    """Return 200 for successful HippoData, 401 for auth failures, 404 for not-found,
    503 when Hipocrate bounced to its main page, 500 for other errors."""
    s = data.get("status")
    if s == "success":
        status = 200
    elif s == "error":
        msg = data.get("message", "").lower()
        # Distinguish auth failures (401) and not-found (404) from generic upstream failures (500)
        if "authentication failed" in msg:
            status = 401
        elif "returned its main page" in msg:
            status = 503   # transient upstream hiccup (see hippoclient.MAIN_PAGE_ERROR)
        elif "not found" in msg:
            status = 404
        else:
            status = 500
    else:
        status = 200
    return web.json_response(data, status=status)


async def web_debug_response(client, request, **kwargs) -> web.Response:
    """Return raw Hipocrate HTML when ?debug=page is set, else None."""
    if request.query.get('debug') == 'page':
        result = await client.debug_page(**kwargs)
        return web.Response(text=result, content_type="text/html")
    return None


def web_fhir_response(data) -> web.Response:
    """Return a FHIR-typed JSON response.

    Strings are wrapped in OperationOutcome (400 — caller omitted a required param).
    Resource objects are serialized via to_dict(). HTTP status is derived from
    OperationOutcome issue code: 'not-found' → 404, 'information' severity → 200,
    other errors → 500, warnings → 400.
    """
    FHIR_CONTENT_TYPE = 'application/fhir+json'

    if isinstance(data, str):
        operation_outcome = OperationOutcome.from_error(message=data, code="required", severity="error")
        return web.json_response(operation_outcome.to_dict(), status=400,
                                 content_type=FHIR_CONTENT_TYPE)

    if hasattr(data, 'to_dict'):
        response_data = data.to_dict()
    else:
        response_data = data

    status_code = 200
    if isinstance(response_data, dict) and response_data.get('resourceType') == 'OperationOutcome':
        issues = response_data.get('issue', [])

        def _text(issue):
            return (issue.get('details', {}) or {}).get('text', '').lower()

        if any(i.get('code') == 'not-found' for i in issues):
            status_code = 404
        elif any('authentication failed' in _text(i) for i in issues):
            status_code = 401
        elif any(i.get('severity') in ['error', 'fatal'] for i in issues):
            status_code = 500
        elif any(i.get('severity') == 'warning' for i in issues):
            status_code = 400
        # 'information' severity (e.g. search returning zero results) stays 200

    return web.json_response(response_data, status=status_code,
                             content_type=FHIR_CONTENT_TYPE)


@require_auth
async def get_cache_stats(request):
    """Return disk cache statistics as JSON, including a by_table breakdown."""
    if url_cache.fs_cache is None:
        return web.json_response({'enabled': False})
    # stats() aggregates across every cache table with indexed SQL queries —
    # still runs off the event loop like cleanup() below, since it's a
    # blocking sqlite3 call and shouldn't stall concurrent requests.
    stats = await asyncio.get_event_loop().run_in_executor(None, url_cache.fs_cache.stats)
    return web.json_response({'enabled': True, **stats})


@require_auth
async def get_inflight(request):
    """Live upstream (Hipocrate) calls waiting for or holding a slot — for diagnosing lag/hangs."""
    return web.json_response(inflight_snapshot())


@require_auth
async def post_cache_cleanup(request):
    """Trigger a disk cache cleanup and return deleted/freed counts."""
    if url_cache.fs_cache is None:
        return web.json_response({'enabled': False, 'deleted': 0, 'freed_bytes': 0})
    result = await asyncio.get_event_loop().run_in_executor(
        None, url_cache.fs_cache.cleanup
    )
    return web.json_response({'enabled': True, **result})


async def _text_search_denied(request):
    """None if the caller's credentials are valid, else the 401 response."""
    # Unlike every other route, the text searches never forward credentials to
    # Hipocrate — there's nothing to scrape — so @require_auth's bare
    # presence-of-a-header check is the only thing standing between a
    # made-up Basic header and PHI already sitting in the index. Validate
    # for real via the (cached, see docs/HIPOCRATE_USAGE.md) whoami call,
    # same as every other route effectively does by having Hipocrate itself
    # reject bad credentials.
    whoami_data = await HippoClientWhoami(SERVICE_URL, request).fetch_and_parse()
    if whoami_data.get("status") != "success":
        return web.Response(status=401, headers={'WWW-Authenticate': 'Basic realm="HippoBridge"'})
    return None


async def _run_text_search(request, query: str):
    """Shared by /api/search/text and /fhir/Patient?content=. Returns
    (results, None) — results is None when the index is disabled — or
    (None, error_response)."""
    if search.instance is None:
        return None, None
    denied = await _text_search_denied(request)
    if denied is not None:
        return None, denied
    try:
        snippet_length = int(request.query.get('snippet_length', 12))
    except ValueError:
        return None, web_error_response("snippet_length must be an integer")
    return await search.instance.search(query, snippet_length=snippet_length), None


@require_auth
async def search_text(request):
    """Free-text search over epicrisis/imaging report text already indexed by
    this server (see search.py) — scoped to patients viewed here, not a
    Hipocrate-wide search (Hipocrate has no such API; see docs/SITE_SURVEY.md)."""
    query = request.query.get('q', '').strip()
    if search.instance is not None and not query:
        return web_error_response("Search query is required")
    results, err = await _run_text_search(request, query)
    if err is not None:
        return err
    if search.instance is None:
        return web.json_response({'enabled': False})
    return web.json_response({'enabled': True, 'results': results})


async def _search_fhir_patient_content(request, query: str):
    """GET /fhir/Patient?content=words — FHIR searchset Bundle of the Patients
    whose indexed report text matches. Entries are minimal Patient stubs
    (CNP identifier + name, id = CNP so Patient/{id} resolves); the snippet,
    counts and matching document ids ride along as extensions."""
    results, err = await _run_text_search(request, query)
    if err is not None:
        return err
    if results is None:
        return web_fhir_response(OperationOutcome.from_error(
            message="Full-text search is disabled (no cache.dir configured)",
            code="not-supported", severity="error"))
    base = f"{request.scheme}://{request.host}"
    ext = f"{base}/fhir/StructureDefinition/search-"
    bundle = Bundle(type="searchset", timestamp=datetime.now(timezone.utc).isoformat())
    for r in results:
        cnp = r.get('patient_cnp')
        patient = Patient(
            id=cnp,
            identifier=[{"system": f"{base}/fhir/NamingSystem/patient-cnp", "value": cnp}] if cnp else None,
            name=[{"text": r['patient_name']}] if r.get('patient_name') else None,
            extension=[
                {"url": ext + "snippet", "valueString": r['snippet']},
                {"url": ext + "count", "valueInteger": r['count']},
            ] + [
                {"url": ext + "document", "extension": [
                    {"url": "kind", "valueString": d['kind']},
                    {"url": "id", "valueString": d['source_id']}]}
                for d in r['documents']
            ],
        )
        bundle.append_entry(patient, fullUrl=f"{base}/fhir/Patient/{cnp}" if cnp else None,
                            search={"mode": "match"})
    if not results:
        bundle.set_total(0)
    return web_fhir_response(bundle)


def _fhir_date_bounds(values: list):
    """FHIR date prefixes (ge/gt/le/lt/eq or bare) → (from, to) ISO days.
    Raises ValueError on anything else. gt/lt are treated as ge/le (day grain)."""
    lo = hi = None
    for v in values:
        m = re.fullmatch(r'(eq|ge|gt|le|lt)?(\d{4}(?:-\d{2}(?:-\d{2})?)?)', v.strip())
        if not m:
            raise ValueError(f"invalid date '{v}'")
        op, day = m.group(1) or 'eq', m.group(2)
        first = day + ('-01-01', '-01', '')[(len(day) - 4) // 3]
        last = day + ('-12-31', '-31', '')[(len(day) - 4) // 3]
        if op in ('eq', 'ge', 'gt'):
            lo = max(lo, first) if lo else first
        if op in ('eq', 'le', 'lt'):
            hi = min(hi, last) if hi else last
    return lo, hi


async def _run_passage_search(request, kinds_override=None):
    """Shared by /fhir/DocumentReference and /fhir/ImagingStudy ?content=:
    parse the passage-search parameters, check credentials, query the index.
    Returns (results, None) or (None, error_response)."""
    q = request.query
    content = q.get('content', '').strip()
    if not content:
        return None, web_fhir_response("content is required")
    if search.instance is None:
        return None, web_fhir_response(OperationOutcome.from_error(
            message="Full-text search is disabled (no cache.dir configured)",
            code="not-supported", severity="error"))
    try:
        match = q.get('match', 'all')
        if match not in ('all', 'any'):
            raise ValueError("match must be 'all' or 'any'")
        status = q.get('status', 'final')
        if status not in ('final', 'draft', 'any'):
            raise ValueError("status must be final, draft or any")
        count = max(1, min(50, int(q.get('_count', 30))))
        min_match = max(1, int(q.get('min-match', 1)))
        max_chars = max(100, min(5000, int(q.get('max-chars', 900))))
        context = max(0, min(3, int(q.get('context', 0))))
        lo, hi = _fhir_date_bounds(q.getall('date', []))
        kinds = kinds_override or [k for k in q.get('kind', '').split(',') if k.strip()]
        modalities = [m.strip().upper() for m in q.get('modality', '').split(',') if m.strip()]
        if any(k not in ('epicrisis', 'imaging') for k in kinds):
            raise ValueError("kind must be epicrisis and/or imaging")
    except ValueError as e:
        return None, web_fhir_response(str(e))
    denied = await _text_search_denied(request)
    if denied is not None:
        return None, denied
    return await search.instance.search_passages(
        content, match=match, min_match=min_match, kinds=kinds, modalities=modalities,
        date_from=lo, date_to=hi, status=None if status == 'any' else status,
        limit=count, max_chars=max_chars, context=context), None


@require_auth
async def search_fhir_document_reference(request):
    """GET /fhir/DocumentReference?content=words — ranked passages, one
    DocumentReference per matching document (not per patient), best first.
    Params: content (required; "phrases" and a|b alternatives), match=all|any,
    min-match, kind (epicrisis,imaging), modality (MR,CT…), date (repeatable,
    ge/le…), status=final|draft|any (default final), _count (≤50), max-chars,
    context. The passage rides in content[0].attachment.data as plain text
    (not base64, deliberately — the one consumer asked for it)."""
    results, err = await _run_passage_search(request)
    if err is not None:
        return err
    base = f"{request.scheme}://{request.host}"
    ext = f"{base}/fhir/StructureDefinition/search-"
    bundle = Bundle(type="searchset", timestamp=datetime.now(timezone.utc).isoformat())
    for r in results:
        imaging = r['kind'] == 'imaging'
        doc = DocumentReference(
            id=r['source_id'],
            status="current" if r['status'] == 'final' else "preliminary",
            type={"text": r['kind']},
            category=[{"coding": [{"system": "http://dicom.nema.org/resources/ontology/DCM",
                                   "code": r['modality']}]}] if imaging and r['modality'] else None,
            date=r['doc_date'],
            description=r['title'],
            content=[{"attachment": {"contentType": "text/plain", "data": r['passage']}}],
            extension=[
                {"url": ext + "score", "valueDecimal": r['score']},
                {"url": ext + "matched", "valueInteger": r['matched']},
            ] + [
                {"url": ext + "passage", "valueString": p['section'] or ""}
                for p in r['passages']
            ] + (
                [{"url": ext + "identifiers", "extension": [
                    {"url": k, "valueString": v} for k, v in r['identifiers'].items()]}]
                if r['identifiers'] else []
            ),
        )
        bundle.append_entry(doc, search={"mode": "match", "score": r['score']})
    if not results:
        bundle.set_total(0)
    return web_fhir_response(bundle)


@require_auth
async def search_fhir_imaging_study(request):
    """GET /fhir/ImagingStudy?content=words — the imaging studies whose report
    text matches, one ImagingStudy per study (ids are unique in the index),
    best first. Same parameters as /fhir/DocumentReference (kind is fixed to
    imaging). Each id resolves via /fhir/ImagingStudy/{id}; the best passage is
    note[0].text, the patient is subject (Patient/{cnp})."""
    results, err = await _run_passage_search(request, kinds_override=['imaging'])
    if err is not None:
        return err
    base = f"{request.scheme}://{request.host}"
    ext = f"{base}/fhir/StructureDefinition/search-"
    bundle = Bundle(type="searchset", timestamp=datetime.now(timezone.utc).isoformat())
    for r in results:
        cnp = r['patient_cnp']
        study = ImagingStudy(
            id=r['source_id'],
            status="available" if r['status'] == 'final' else "registered",
            modality=[{"system": "http://dicom.nema.org/resources/ontology/DCM",
                       "code": r['modality']}] if r['modality'] else None,
            subject={"reference": f"Patient/{cnp}", **({"display": r['patient_name']} if r['patient_name'] else {})}
                    if cnp else None,
            started=r['doc_date'],
            description=r['title'],
            note=[{"text": r['passage']}],
            extension=[
                {"url": ext + "score", "valueDecimal": r['score']},
                {"url": ext + "matched", "valueInteger": r['matched']},
            ] + [{"url": ext + "passage", "valueString": p['section'] or ""} for p in r['passages']],
        )
        bundle.append_entry(study, fullUrl=f"{base}/fhir/ImagingStudy/{r['source_id']}",
                            search={"mode": "match", "score": r['score']})
    if not results:
        bundle.set_total(0)
    return web_fhir_response(bundle)


@require_auth
async def get_fhir_search_stats(request):
    """GET /fhir/DocumentReference/$stats — what the full-text index holds."""
    if search.instance is None:
        return web_fhir_response(OperationOutcome.from_error(
            message="Full-text search is disabled (no cache.dir configured)",
            code="not-supported", severity="error"))
    denied = await _text_search_denied(request)
    if denied is not None:
        return denied
    return web.json_response(await search.instance.stats())


def load_config(config_path: str = 'hippobridge.cfg'):
    """Load hippobridge.cfg, falling back to DEFAULT_CONFIG if absent."""
    config = configparser.ConfigParser()
    config.read_dict(DEFAULT_CONFIG)

    if os.path.exists(config_path):
        logger.info(f"Loading {config_path} configuration")
        config.read(config_path)
    else:
        logger.info(f"{config_path} not found, using default configuration")

    return config

_wl_server = None   # set by init_app; used by on_cleanup for graceful DICOM shutdown
_pacs_checker = None   # set by init_app; used by on_cleanup to cancel the PACS poll task

def _url_param(url: str, name: str) -> Optional[str]:
    return (parse_qs(urlparse(url).query).get(name) or [None])[0]

def _backfill_search_sync(fs_cache: SqliteCache, idx) -> dict:
    """Blocking: scan cached pages written since the last backfill run for
    checkout/imaging report text, and index anything not already in the
    search index (see search.py).

    Runs in a background thread (see _periodic_cache_cleanup below) so a
    large cache never delays the server or blocks a request — mainly useful
    the first time this feature is enabled against an already-populated
    disk cache, but cheap to repeat regularly afterwards: the persisted
    backfill cursor (idx.get/set_backfill_cursor_sync) means a repeat run
    only walks files written since last time instead of the whole cache
    dir, and already-indexed (kind, source_id) pairs are skipped without
    re-parsing their HTML even among those.

    Client instances are constructed with request=None purely to call their
    parse_data() (pure HTML parsing, no network/session use) — never
    fetch_and_parse(), so no credentials or live Hipocrate access needed.
    """
    existing = idx.indexed_keys_sync()
    cursor = idx.get_backfill_cursor_sync()
    checkout_client = HippoClientCheckout(SERVICE_URL, None)
    imaging_client = HippoClientImagingStudy(SERVICE_URL, None)
    scanned = 0
    indexed = 0
    newest_mtime = cursor
    oldest_failed = None   # cursor must not pass a page that failed to parse
    # One connection/transaction for the whole scan instead of a fresh
    # connect + commit per document (search.py:batch_writer) — this loop can
    # index hundreds of documents in one pass on a first run against an
    # already-populated disk cache.
    with idx.batch_writer() as index:
        for url, content, mtime in fs_cache.iter_entries(since_mtime=cursor):
            scanned += 1
            if mtime > newest_mtime:
                newest_mtime = mtime
            try:
                if '/gen_printabile/BiletExternare.asp' in url:
                    rel_id = _url_param(url, 'RelId')
                    if not rel_id or ('epicrisis', rel_id) in existing:
                        continue
                    data = checkout_client.parse_data(content, id=rel_id)
                    epicrisis = data.get('checkout.epicrisis')
                    if epicrisis:
                        index('epicrisis', rel_id, data.get('patient.cnp'),
                              data.get('patient.name'), epicrisis, search_meta_checkout(data))
                        indexed += 1
                elif '/PARA/Printabile/BuletinAnalize.asp' in url and _url_param(url, 'type') == '3':
                    study_id = _url_param(url, 'id')
                    if not study_id or ('imaging', study_id) in existing:
                        continue
                    data = imaging_client.parse_data(content, id=study_id)
                    studies = data.get('studies') or []
                    text = "\n\n".join(s.get('result') for s in studies if s.get('result'))
                    if text:
                        index('imaging', study_id, data.get('patient.cnp'),
                              data.get('patient.name'), text, search_meta_imaging(data))
                        indexed += 1
            except Exception as exc:
                logger.warning(f"Search index backfill: failed to parse cached page {url}: {exc}")
                if oldest_failed is None or mtime < oldest_failed:
                    oldest_failed = mtime
    if oldest_failed is not None:
        # Entries are compared with '>' against the cursor, so stop just
        # before the oldest failure: it (and everything newer) is rescanned
        # next run; already-indexed pairs are skipped without re-parsing.
        newest_mtime = min(newest_mtime, math.nextafter(oldest_failed, -math.inf))
    if newest_mtime > cursor:
        idx.set_backfill_cursor_sync(newest_mtime)
    return {'scanned': scanned, 'indexed': indexed}

async def _backfill_search():
    """Async wrapper: offload the blocking scan above to a thread. Called
    from _periodic_cache_cleanup's loop (once at startup, then every 24h) —
    not a separate timer, since the cursor already makes repeat runs cheap."""
    if url_cache.fs_cache is None or search.instance is None:
        return
    try:
        result = await asyncio.get_event_loop().run_in_executor(
            None, _backfill_search_sync, url_cache.fs_cache, search.instance)
        logger.info(f"Search index backfill: scanned {result['scanned']} cached pages, "
                    f"indexed {result['indexed']} new documents")
    except Exception as exc:
        logger.warning(f"Search index backfill failed: {exc}")

async def _periodic_cache_cleanup(no_search_backfill: bool = False):
    """Background task: run SqliteCache.cleanup(), SearchIndex.cleanup(),
    and the search-index cache backfill (unless disabled) once at startup
    then every 24 h. The backfill rides along on this same 24h cadence
    rather than getting its own timer — its persisted cursor (see
    _backfill_search_sync) makes repeat runs cheap enough that a
    separate schedule isn't worth the extra moving part."""
    while True:
        if url_cache.fs_cache is not None:
            try:
                result = await asyncio.get_event_loop().run_in_executor(
                    None, url_cache.fs_cache.cleanup
                )
                logger.info(f"Periodic cache cleanup: {result['deleted']} entries deleted, {result['freed_bytes']} bytes freed")
            except Exception as exc:
                logger.warning(f"Periodic cache cleanup failed: {exc}")
        if search.instance is not None:
            try:
                result = await search.instance.cleanup()
                logger.info(f"Periodic search index cleanup: {result['deleted']} documents deleted")
            except Exception as exc:
                logger.warning(f"Periodic search index cleanup failed: {exc}")
            if not no_search_backfill:
                await _backfill_search()
        await asyncio.sleep(86400)

async def on_shutdown(app):
    """End open SSE streams. Must run in on_shutdown, not on_cleanup:
    aiohttp waits for in-flight handlers (up to shutdown_timeout, 60s)
    between the two, and /api/events handlers never finish on their own."""
    event_bus.close_all()
    await asyncio.sleep(0)

async def on_cleanup(app):
    """Graceful shutdown: stop DICOM SCP then close Hipocrate/AI HTTP sessions."""
    logger.info("Application cleanup")
    if _wl_server is not None:
        await asyncio.get_event_loop().run_in_executor(None, _wl_server.shutdown)
    if _pacs_checker is not None:
        _pacs_checker.shutdown()
    await user_session_manager.close_all_sessions()
    if _ai_client is not None:
        await _ai_client.close()

async def init_app(no_disk_cache: bool = False, no_worklist: bool = False,
                   no_pacs: bool = False,
                   no_search_backfill: bool = False,
                   port: int = None, host: str = None, service_url: str = None,
                   log_file: str = None):
    """Load config, wire up routes and lifecycle handlers, return the configured app."""
    global _row_store, SERVICE_URL, _PORT, _HOST, _ALLOWED_RADIOLOGISTS, _ai_client, _CONTROL_ROSTER, _RECURRING_WINDOW_DAYS, _RECURRING_MIN_PRIOR, _APPROPRIATENESS_SNAPSHOT, _APPROPRIATENESS_MIN_SCORE, _APPROPRIATENESS_MARGIN
    config = load_config()
    _CONTROL_ROSTER = config.get('control', 'roster').strip()
    _RECURRING_WINDOW_DAYS = config.getint('recurring', 'window_days')
    _RECURRING_MIN_PRIOR = config.getint('recurring', 'min_prior')
    _APPROPRIATENESS_SNAPSHOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), config.get('appropriateness', 'snapshot').strip())
    _APPROPRIATENESS_MIN_SCORE = config.getfloat('appropriateness', 'min_score')
    _APPROPRIATENESS_MARGIN = config.getfloat('appropriateness', 'margin')
    SERVICE_URL = service_url or config.get('hipocrate', 'service_url')
    _PORT = port or config.getint('server', 'port')
    _HOST = host or config.get('server', 'host')
    _ALLOWED_RADIOLOGISTS = {
        u.strip() for u in config.get('radiology', 'allowed_radiologists').split(',') if u.strip()
    }
    logger.info(f"Service URL: {SERVICE_URL}")

    log_file = log_file or config.get('logging', 'file').strip()
    if log_file:
        log_dir = os.path.dirname(log_file)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=config.getint('logging', 'max_bytes'),
            backupCount=config.getint('logging', 'backup_count'),
        )
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        logging.getLogger().addHandler(file_handler)
        logger.info(f"Logging to file: {log_file} (DEBUG level, console stays at {logging.getLevelName(_console_handler.level)})")

    llm_config = init_llm()
    _ai_client = build_client(llm_config)
    logger.info(f"AI summary provider: {_ai_client.base_url} (anonymize={'yes' if _ai_client.anonymize else 'no'})")
    configured = _ai_client.configured_models()
    await _ai_client.resolve_context()
    try:
        available = await _ai_client.list_models()
        logger.info(f"LLM server model survey: {len(available)} available: {', '.join(available)}")
        for tier, model in configured.items():
            status = "available" if model in available else "NOT FOUND on server"
            logger.info(f"  tier '{tier}' configured as '{model}' — {status}")
    except Exception as exc:
        # A survey failure is diagnostic, not fatal — the server may just be
        # cold/unreachable right now and come up before the first AI call.
        logger.warning(f"LLM server model survey failed ({_ai_client.base_url}): {exc}")

    cache_dir = config.get('cache', 'dir').strip()
    if cache_dir and not no_disk_cache:
        cache_ttl = config.getint('cache', 'ttl')
        cache_max_age = config.getint('cache', 'max_age_days')
        # One SqliteCache/one WAL connection against cache.db, shared by both
        # url_cache (routes raw HTML across per-endpoint tables) and ai_cache
        # (always hits cache_ai via the AiCacheView adapter) — two independent
        # sqlite3.connect() pools writing WAL against the same file would be
        # asking for trouble, so both tiers go through this single instance.
        _sqlite_cache = SqliteCache(os.path.join(cache_dir, 'cache.db'), ttl=cache_ttl, max_age_days=cache_max_age)
        url_cache.fs_cache = _sqlite_cache
        _row_store = _sqlite_cache
        ai_cache.fs_cache = AiCacheView(_sqlite_cache, ttl=ai_cache.timeout)
        # max_age_days=0: indexed documents are never evicted (history is kept
        # on purpose, see tools/backfill_search.py); only the HTML cache expires.
        search.instance = search.SearchIndex(
            os.path.join(cache_dir, 'search.db'), max_age_days=0)
        if no_search_backfill:
            logger.info("Search index cache backfill disabled (--no-search-backfill)")
        asyncio.get_event_loop().create_task(_periodic_cache_cleanup(no_search_backfill=no_search_backfill))
    elif no_disk_cache and cache_dir:
        logger.info("Persistent filesystem cache disabled (--no-disk-cache)")
    else:
        logger.info("Persistent filesystem cache disabled (no cache.dir configured)")

    app = web.Application(middlewares=[no_cache_static_middleware])
    app.router.add_get('/', serve_web_page)
    app.router.add_get('/api/patient', search_patient)
    app.router.add_get('/api/patient/{id}', get_patient)
    app.router.add_get('/api/request', search_request)
    app.router.add_get('/api/request/{id}', get_request)
    app.router.add_post('/api/match', post_api_match)
    app.router.add_delete('/api/match/{uid}', delete_api_match)
    app.router.add_get('/api/study/{id}', get_study)
    app.router.add_get('/api/report/{id}', get_report)
    app.router.add_get('/api/checkout/{id}', get_checkout)
    app.router.add_get('/api/checkin/{id}', get_checkin)
    app.router.add_get('/api/checkup/{id}', get_checkup)
    app.router.add_get('/api/presentation/{id}', get_presentation)
    app.router.add_get('/api/fupu/{id}', get_fupu)
    app.router.add_get('/api/cnp', serve_validate_cnp)
    app.router.add_get('/api/request/{id}/patient', get_request_patient)
    app.router.add_get('/api/request/{id}/triage', get_request_triage)
    app.router.add_get('/api/request/{id}/control', get_request_control)
    app.router.add_get('/api/request/{id}/recurring', get_request_recurring)
    app.router.add_get('/api/request/{id}/appropriateness', get_request_appropriateness)
    app.router.add_post('/api/appropriateness', post_appropriateness)
    app.router.add_post('/api/request/{id}/report', post_study_report)
    app.router.add_post('/api/request/{id}/validate', post_report_validate)
    app.router.add_post('/api/request/{id}/perform', post_study_perform)
    app.router.add_post('/api/request/{id}/cancel', post_request_cancel)
    app.router.add_post('/api/request/{id}/uncancel', post_request_uncancel)
    app.router.add_post('/api/request/{id}/send', post_request_send)
    app.router.add_get('/api/schedule', get_schedule)
    app.router.add_get('/api/schedule/queue', get_schedule_queue)
    app.router.add_get('/api/events', get_events)
    app.router.add_get('/api/pacs/status', get_pacs_status)
    app.router.add_post('/api/pacs/refresh', post_pacs_refresh)
    app.router.add_get('/api/pacs/{id}', get_pacs_request_status)
    app.router.add_get('/fhir/Schedule', get_fhir_schedule)
    app.router.add_get('/api/whoami', get_whoami)
    app.router.add_get('/api/snippets', get_snippets)
    app.router.add_get('/api/snippets/all', get_snippets_all)
    app.router.add_put('/api/snippets/{section}/{name}', put_snippet)
    app.router.add_delete('/api/snippets/{section}/{name}', delete_snippet)
    app.router.add_post('/api/logout', post_logout)
    app.router.add_get('/api/cache/stats', get_cache_stats)
    app.router.add_get('/api/debug/inflight', get_inflight)
    app.router.add_post('/api/cache/cleanup', post_cache_cleanup)
    app.router.add_get('/api/search/text', search_text)
    app.router.add_get('/fhir/Patient', search_fhir_patient)
    app.router.add_get('/fhir/DocumentReference', search_fhir_document_reference)
    app.router.add_get('/fhir/DocumentReference/$stats', get_fhir_search_stats)
    app.router.add_get('/fhir/Patient/{id}', get_fhir_patient)
    app.router.add_get('/fhir/ServiceRequest', search_fhir_service_request)
    app.router.add_post('/fhir/ServiceRequest/$match', post_fhir_service_request_match)
    app.router.add_get('/fhir/ServiceRequest/{id}', get_fhir_service_request)
    app.router.add_get('/fhir/ImagingStudy', search_fhir_imaging_study)
    app.router.add_get('/fhir/ImagingStudy/{id}', get_fhir_imaging_study)
    app.router.add_get('/fhir/DiagnosticReport/{id}', get_fhir_diagnostic_report)
    app.router.add_get('/fhir/Encounter/{id}', get_fhir_encounter)
    app.router.add_get('/api/observation', get_observation)
    app.router.add_get('/fhir/Observation', get_fhir_observation)
    app.router.add_get('/fhir/ValueSet/cnp', serve_validate_cnp)
    app.router.add_post('/api/ai/summarize', post_ai_summarize)
    app.router.add_get('/fhir/CodeSystem/analysis-types', serve_fhir_analysis_types)
    app.router.add_get('/fhir/spec', serve_spec)
    app.router.add_get('/fhir/Metadata', serve_fhir_metadata)
    app.router.add_static('/static/', path=os.path.join(os.path.dirname(__file__), 'static'), name='static')

    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)

    global _wl_server
    if no_worklist:
        logger.info("DICOM worklist disabled (--no-worklist)")
        # The worklist would route pynetdicom to its own log; without it
        # pynetdicom's INFO dumps every C-FIND response (patient name and
        # ID included) into this log through the root logger.
        logging.getLogger('pynetdicom').setLevel(logging.WARNING)
    else:
        _wl_server = start_worklist(SERVICE_URL)

    global _match_store, _match_cfg, _pacs_query
    _match_cfg = matching.Config(
        lookback_days=config.getint('match', 'lookback_days'),
        window_before_h=config.getfloat('match', 'window_before_h'),
        strong_min=config.getfloat('match', 'strong_min'),
        tolerance_h=config.getfloat('match', 'tolerance_h'),
        max_open=config.getint('match', 'max_open'),
    )
    # Not in the cache dir: cache.db evicts and lives under /var/tmp; these
    # links are records (back the file up, see INSTALL.md).
    match_db = config.get('match', 'db').strip() or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'match.db')
    _match_store = MatchStore(match_db)
    logger.info("Study ↔ request links stored in %s", match_db)
    # On-demand C-FINDs only; independent of --no-pacs, which stops the poller.
    if config.getboolean('match', 'use_pacs'):
        _pacs_query = pacs.start_pacs_query(config)

    global _pacs_checker
    if no_pacs:
        logger.info("PACS study-check disabled (--no-pacs)")
    else:
        _pacs_checker = pacs.start_pacs_checker(
            SERVICE_URL, config, on_change=lambda rid, res: event_bus.publish('pacs', rid))

    return app

# Module-level defaults — overridden by init_app() from the config files
SERVICE_URL: str = DEFAULT_CONFIG['hipocrate']['service_url']
_PORT: int = int(DEFAULT_CONFIG['server']['port'])
_CONTROL_ROSTER: str = ''
_RECURRING_WINDOW_DAYS: int = 365
_RECURRING_MIN_PRIOR: int = 2
_APPROPRIATENESS_SNAPSHOT: str = 'data/iris.json'
_APPROPRIATENESS_MIN_SCORE: float = 3.0
_APPROPRIATENESS_MARGIN: float = 1.25
_HOST: str = DEFAULT_CONFIG['server']['host']
_ALLOWED_RADIOLOGISTS: set = set()

if __name__ == "__main__":
    import argparse
    import asyncio

    parser = argparse.ArgumentParser(description='HippoBridge scraping proxy server')
    parser.add_argument(
        '--log-level', metavar='LEVEL',
        choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'],
        help='Override log level (default: INFO or $LOG_LEVEL)'
    )
    parser.add_argument(
        '--port', type=int, metavar='PORT',
        help='Override server port (default: from config)'
    )
    parser.add_argument(
        '--host', metavar='HOST',
        help='Override bind address (default: from config)'
    )
    parser.add_argument(
        '--service-url', metavar='URL',
        help='Override Hipocrate base URL (default: from config)'
    )
    parser.add_argument(
        '--log-file', metavar='PATH',
        help='Override log file path (default: from config, size-limited rotation)'
    )
    parser.add_argument(
        '--no-disk-cache', action='store_true',
        help='Disable persistent filesystem cache even if cache.dir is configured'
    )
    parser.add_argument(
        '--no-worklist', action='store_true',
        help='Disable DICOM worklist SCP even if worklist.cfg is present'
    )
    parser.add_argument(
        '--no-pacs', action='store_true',
        help='Disable PACS study-performed C-FIND checker even if [pacs] host is configured'
    )
    parser.add_argument(
        '--no-search-backfill', action='store_true',
        help='Skip the periodic (startup, then every 24h) scan of the on-disk '
             'cache for epicrisis/imaging text to backfill into the search '
             'index (see search.py). Cheap on repeat runs — a '
             'persisted cursor limits each scan to files written since the '
             'last one — so this is mainly for a very large cache on first '
             'enable, on slow disk.'
    )
    parser.add_argument(
        '--pidfile', metavar='PATH',
        help='Write the process PID to this file on startup and remove it on '
             'clean shutdown; enables the hippobridge control script to find '
             'and signal this process'
    )
    parser.add_argument(
        '--dev', action='store_true',
        help='Enable development mode (default: off, or $HB_DEV=1): currently '
             'gates per-request hot-reload checks like the LLM prompt template '
             'mtime check, which should not pay a stat() syscall per request '
             'once prompts are stable in production'
    )
    args = parser.parse_args()

    import devmode
    devmode.set_dev_mode(args.dev or os.environ.get('HB_DEV') == '1')

    if args.log_level:
        # Only the console handler's threshold changes — root logger and the
        # log file (if configured) stay at DEBUG regardless of this flag.
        _console_handler.setLevel(getattr(logging, args.log_level))

    async def _main():
        global SERVICE_URL, _PORT, _HOST
        app = await init_app(
            no_disk_cache=args.no_disk_cache,
            no_worklist=args.no_worklist,
            no_pacs=args.no_pacs,
            no_search_backfill=args.no_search_backfill,
            port=args.port,
            host=args.host,
            service_url=args.service_url,
            log_file=args.log_file,
        )
        logger.info(f"Starting HippoBridge server on {_HOST}:{_PORT}")
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, _HOST, _PORT)
        await site.start()

        # SIGTERM (sent by the hippobridge control script) and SIGINT (Ctrl-C) both resolve this
        # event instead of tearing the process down immediately, so
        # runner.cleanup() always runs and in-flight requests get a chance
        # to finish — a bare KeyboardInterrupt/default SIGTERM would skip
        # straight past the try/finally below.
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop_event.set)
        try:
            await stop_event.wait()
            logger.info("Shutdown signal received, stopping HippoBridge server")
        finally:
            await runner.cleanup()

    if args.pidfile:
        with open(args.pidfile, "w") as f:
            f.write(str(os.getpid()))

    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
    finally:
        if args.pidfile:
            try:
                os.remove(args.pidfile)
            except FileNotFoundError:
                pass
