#!/usr/bin/env python3
"""Hipocrate medical system data retrieval client implementation.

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

This module provides client classes for interacting with the Hipocrate medical system,
a web-based medical record management system. It includes specialized clients for
different types of medical data retrieval and parsing, with support for authentication,
caching, and FHIR-compatible data formatting.

Key features:
- HippoClient: Base client for general Hipocrate service interactions
- HippoClientPatient: Specialized client for patient data
- HippoClientPatientSearch: Specialized client for patient search operations
- HippoClientCheckout: Specialized client for patient discharge/checkout data
- HippoClientServiceRequest: Specialized client for medical service requests
- HippoClientServiceRequestSearch: Specialized client for service request search operations
- HippoClientImagingStudy: Specialized client for imaging study data
- HippoClientDiagnosticReport: Specialized client for diagnostic report data
- Automatic session management with cookie handling
- Response caching with LRU eviction and timeout
- FHIR-compatible data structure conversion
- Robust error handling and logging

The module handles the complexities of web scraping medical data including:
- Authentication and session management
- Redirect following and form submission
- HTML parsing and data extraction
- Character encoding handling
- Data validation and normalization
"""

import os
import contextlib
import itertools
import aiohttp
from aiohttp import web
from yarl import URL
import hashlib
import logging
import re
import time
import uuid
from bs4 import BeautifulSoup, Comment
import html
import json
from datetime import date, datetime, timedelta
import configparser
from functools import lru_cache
from urllib.parse import quote, unquote

from typing import Any, Dict, List, Optional, Tuple, Union
from collections import OrderedDict

from extractors import extract_id_from_link, extract_ids_from_links, extract_selected_from_dropdown, extract_text_after_label, extract_text_from_element, extract_value_from_input
from extractors import parse_cnp, parse_date_time
from urlcache import URLCache, ParseResultCache
import search
import asyncio

# URLs whose content is user-specific or too volatile for long-term persistence.
# cache_put() sets persist=False for any URL that contains one of these substrings.
_NO_PERSIST_PATTERNS = (
    '/Template/menu.asp',      # whoami — user-specific content on a shared URL
    '/files/search.asp',       # patient search — ephemeral query results
    '/PARA/NOM/Listare/?id=',  # schedule listing — refreshed on demand
    'Listare/Rezultate.asp?from=Popup',  # ReportWrite form probe — guid-salted, never a repeat hit
    '/LISTARE/Ajax_Cerere.asp',          # ReportValidate — guid-salted, never a repeat hit
)

from markdown import html_to_markdown

# Import FHIR classes
from fhir import ServiceRequest as FHIRServiceRequest
from fhir import CodeableConcept as FHIRCodeableConcept
from fhir import Reference as FHIRReference
from fhir import Patient as FHIRPatient
from fhir import OperationOutcome as FHIROperationOutcome
from fhir import ImagingStudy as FHIRImagingStudy
from fhir import DiagnosticReport as FHIRDiagnosticReport
from fhir import Encounter as FHIREncounter
from fhir import Bundle as FHIRBundle
from fhir import Observation as FHIRObservation

# Import HippoData class
from hippodata import HippoData

logger = logging.getLogger('HippoClient')



# Analysis types dictionary for reuse across functions
ANALYSIS_TYPES = {
    "radio": {
        "display": "X-Ray",
        "definition": "Radiography",
        "domain": 36
    },
    "ct": {
        "display": "CT Scan",
        "definition": "Computed Tomography",
        "domain": 32
    },
    "irm": {
        "display": "MRI",
        "definition": "Magnetic Resonance Imaging",
        "domain": 34
    },
    "eco": {
        "display": "Ultrasound",
        "definition": "Echography",
        "domain": 33
    },
    "lab": {
        "display": "Laboratory",
        "definition": "Laboratory tests",
        "domain": 0
    },
    "lac": {
        "display": "Angiography and Cardiac Catheterization",
        "definition": "Angiography and Cardiac Catheterization",
        "domain": 0
    },
    "lii": {
        "display": "Interventional Radiology",
        "definition": "Interventional Radiology",
        "domain": 0
    },
    "rads": {
        "display": "Fluoroscopy and CEUS",
        "definition": "Fluoroscopy and Contrast-Enhanced Ultrasound",
        "domain": 37
    },
    "apa": {
        "display": "Anatomopathology",
        "definition": "Anatomopathology",
        "domain": 0
    }
}

# Lab domain IDs on this Hipocrate installation (from analysesALL.asp?type=PA dropdown).
# These are fetched in parallel alongside imaging domains in HippoClientServiceRequestSearch.
LAB_DOMAINS = [1, 2, 3, 5, 8, 9, 15, 19, 21, 22, 23, 24, 27, 39, 41]

# A patient's imaging request lists (analysesEpisod.asp, imaging domains) go
# stale as soon as a new request is placed, and are cheap to refetch (2-6 s),
# so they live only in L1 for _SHORT_TTL and never on disk (2026-11-18: a
# disk-cached list hid a request created the same day). Lab lists (~17 s
# per domain) keep the normal cache.
_SHORT_TTL = 300.0
_IMAGING_EPISODE_RE = re.compile(
    r'/Pacient/analysesEpisod\.asp\?.*\bstrDomeniu=(%s)(?:&|$)'
    % '|'.join(str(v['domain']) for v in ANALYSIS_TYPES.values() if v['domain'] != 0))

def _is_short_ttl(url: str) -> bool:
    return bool(_IMAGING_EPISODE_RE.search(url))


async def evict_patient_cache(client: 'HippoClient', patient_id: str) -> None:
    """Force-refresh a patient's demographic, imaging/lab list, and Observation
    data by evicting every cache entry keyed off patient_id.

    Scope is deliberately limited to list-level data (patient record, the
    per-domain request-search pages, the ObservationBundle aggregate) — it
    does not touch individual imaging/lab report detail pages
    (BuletinAnalize.asp / cerere.asp), since those are cheap to reopen
    individually and are already evicted correctly on report writes.
    """
    # Encode patient_id the same way _format_request_url() does for the URLs
    # that were actually fetched/cached — otherwise a patient_id containing
    # '&'/'#'/etc. would be evicted under a different key than it was stored
    # under, silently leaving the stale entry in place.
    safe_patient_id = quote(str(patient_id), safe="")
    episode_url = f"/Pacient/analysesEpisod.asp?pacid={safe_patient_id}"
    imaging_domains = [v['domain'] for v in ANALYSIS_TYPES.values() if v['domain'] != 0]
    urls = [f"/Pacient/edit.asp?id={safe_patient_id}"] + [
        f"{episode_url}&strDomeniu={domain_id}&NrPePag=100" for domain_id in imaging_domains + LAB_DOMAINS
    ]
    await asyncio.gather(*(client.cache_remove(client.get_full_url(u)) for u in urls))

    HippoClientObservationBundle.invalidate_cache(patient_id)




# Load region identification rules from config file
def load_region_rules(config_path: str = 'regions.cfg'):
    """Load region identification rules from regions.cfg file."""
    config = configparser.ConfigParser()
    if os.path.exists(config_path):
        config.read(config_path)
    else:
        logging.getLogger(__name__).warning(
            "%s not found — all region identification will return "
            "'unknown'; copy examples/regions.cfg to regions.cfg", config_path)

    def _section(name):
        return {k: [w.strip() for w in v.split(',')] for k, v in config[name].items()} if name in config else {}

    return _section('radiography'), _section('ultrasound'), _section('ct'), _section('mri'), _section('fluoroscopy')

# Load the region rules
RADIO_REGION_RULES, ECO_REGION_RULES, CT_REGION_RULES, MRI_REGION_RULES, FLUORO_REGION_RULES = load_region_rules()






# Maps internal study-type codes → DICOM modality (code, display)
DICOM_MODALITY = {
    "radio": ("CR",  "Computed Radiography"),
    "eco":   ("US",  "Ultrasound"),
    "ct":    ("CT",  "Computed Tomography"),
    "mri":   ("MR",  "Magnetic Resonance"),
    "other": ("OT",  "Other"),
}

# Headers for compatibility with Hipocrate service
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "ro-RO,ro;q=0.5",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
}


# Study descriptions come from Hipocrate's fixed exam/analysis catalog — a
# small, highly repetitive set of strings seen over and over across patients
# and pages (per-row schedule/report parsing calls this hundreds of times per
# request). Pure function of `desc` with no external mutable state (regions.cfg
# is loaded once at import), so memoizing is safe and eliminates almost all
# repeat keyword-scan work.
_FLUORO_PREFIXES = (
    'cistografi', 'uretro-cistografi', 'clisma', 'conductografi',
    'defecografi', 'fluoroscopi', 'insuflatia', 'pielografi',
    'reducerea', 'studii palatofaringiene', 'tranzitul baritat',
)
_FLUORO_CONTAINS = ('cistosonografi', 'urografi',)


@lru_cache(maxsize=512)
def identify_study_type_and_region(desc: str) -> Tuple[str, str]:
    """
    Identify the study type and anatomical region from the study description.

    Args:
        desc: Study description text

    Returns:
        tuple: (study_type, region) where study_type is 'radio', 'eco' or 'other'
               and region is the identified anatomical region or 'unknown'
    """
    if not desc:
        return 'other', 'unknown'

    desc_lower = desc.strip().lower()

    # Check if it's an MRI study
    if 'rezonanta' in desc_lower:
        study_type = 'irm'
        region_rules = MRI_REGION_RULES
    # Check if it's a CT study
    elif desc_lower.startswith('tomografia') or \
         desc_lower.startswith('angiotomografia') or \
         desc_lower.startswith('densitometria'):
        study_type = 'ct'
        region_rules = CT_REGION_RULES
    # Check if it's a fluoroscopy / contrast study (rads)
    elif any(desc_lower.startswith(p) for p in _FLUORO_PREFIXES) or \
         any(k in desc_lower for k in _FLUORO_CONTAINS) or \
         'radioscopie' in desc_lower:
        study_type = 'rads'
        region_rules = FLUORO_REGION_RULES
    # Check if it's a radiography study
    elif desc_lower.startswith('radiografia'):
        study_type = 'radio'
        region_rules = RADIO_REGION_RULES
    # Check if it's an ultrasound study
    elif desc_lower.startswith('ecografia') or desc_lower.startswith('ultrasonografia'):
        study_type = 'eco'
        region_rules = ECO_REGION_RULES
    else:
        study_type = 'other'
        region_rules = {}
    
    # Identify region based on keywords
    region = 'unknown'
    for region_key, keywords in region_rules.items():
        if any(i in desc_lower for i in keywords):
            region = region_key
            break
    
    return study_type, region



# Simple in-memory cache for HTTP responses (imported from urlcache module)
url_cache = URLCache(max_size=1000, timeout=30 * 60)

# Cache of parse_data() results, keyed by (url, parser class) — see
# ParseResultCache docstring. Same TTL as url_cache's L1 so a parsed result
# never outlives the raw page it was derived from.
parse_cache = ParseResultCache(max_size=300, timeout=url_cache.timeout)

# Hipocrate's per-lab rights denial ("you don't have enough rights to view a
# request from laboratory X"). Depends on who is asking, so never cached.
MAIN_PAGE_ERROR = "Hipocrate returned its main page instead of the requested one (session bounced); try again"
_MAIN_PAGE_RE = re.compile(r'<title>\s*HIPOCRATE - PAGINA PRINCIPALA', re.I)
_ACCESS_DENIED_MARKER = "Nu aveti suficiente drepturi"

# Global semaphore: cap total concurrent outbound requests to Hipocrate.
# 12 was too heavy on Hipocrate, so it is capped at 6. Trade-off: a single
# background burst (worklist enrichment: 3 patients x 2 fetches; pacs.py
# per-modality gather: 6) can claim the whole cap and briefly queue live
# /api/* and /fhir/* traffic behind it.
_auth_tokens: dict = {}
_hipocrate_semaphore = asyncio.Semaphore(6)

# Bounds every upstream call so a stalled Hipocrate response can't hold a
# semaphore slot (and with 6 slots, the whole server) for aiohttp's 300 s
# default. Observed slowest legitimate page: ~34 s (lab-domain lists).
HIPOCRATE_TIMEOUT = aiohttp.ClientTimeout(total=90, sock_connect=5)
# Per-user cap inside the global one, so one slow/greedy account can't take
# every slot from the others.
_PER_USER_LIMIT = 3
_user_semaphores: Dict[str, asyncio.Semaphore] = {}
# Live view of upstream calls for /api/debug/inflight: id -> (user, url, state, since)
_inflight_calls: Dict[int, list] = {}
_inflight_seq = itertools.count(1)


@contextlib.asynccontextmanager
async def _upstream(user: str, url: str):
    """Acquire the per-user then the global Hipocrate slot, tracking the call.

    Wrap only the actual network round trip. State is 'waiting' until both
    slots are held, then 'running'."""
    cid = next(_inflight_seq)
    entry = [user or '', url, 'waiting', time.monotonic()]
    _inflight_calls[cid] = entry
    usem = _user_semaphores.setdefault(user or '', asyncio.Semaphore(_PER_USER_LIMIT))
    try:
        async with usem:
            async with _hipocrate_semaphore:
                entry[2], entry[3] = 'running', time.monotonic()
                yield
    finally:
        _inflight_calls.pop(cid, None)


def inflight_snapshot() -> dict:
    """Upstream calls now waiting for / holding a slot, oldest first."""
    now = time.monotonic()
    calls = sorted(({'user': u, 'url': url, 'state': st, 'age_s': round(now - t, 1)}
                    for u, url, st, t in _inflight_calls.values()),
                   key=lambda c: -c['age_s'])
    return {
        'global_limit': 6,
        'per_user_limit': _PER_USER_LIMIT,
        'running': sum(c['state'] == 'running' for c in calls),
        'waiting': sum(c['state'] == 'waiting' for c in calls),
        'calls': calls,
    }


class ForegroundActivity:
    """Per-user count of in-flight interactive requests.

    Hipocrate works through one session's requests serially, so a background
    cache prefill (``background=1``) must not start its next upstream fetch
    while the user is actively clicking around: wait_idle() holds it back
    until the user's foreground requests have drained and stayed quiet for a
    short grace period (the frontend fires follow-ups in bursts).
    """

    def __init__(self):
        self._active: Dict[str, int] = {}
        self._last_busy: Dict[str, float] = {}

    def enter(self, user: str) -> None:
        self._active[user] = self._active.get(user, 0) + 1

    def leave(self, user: str) -> None:
        n = self._active.get(user, 1) - 1
        if n > 0:
            self._active[user] = n
        else:
            self._active.pop(user, None)
        self._last_busy[user] = time.monotonic()

    async def wait_idle(self, user: str, grace: float = 1.5, max_wait: float = 30.0,
                        deadline: Optional[float] = None) -> None:
        """Return once ``user`` has had no foreground request for ``grace`` s,
        or after ``max_wait`` s regardless so a busy user can't starve the
        prefill forever. ``deadline`` (time.monotonic()) caps it further."""
        limit = time.monotonic() + max_wait
        deadline = limit if deadline is None else min(deadline, limit)
        while time.monotonic() < deadline:
            if (not self._active.get(user)
                    and time.monotonic() - self._last_busy.get(user, float('-inf')) >= grace):
                return
            await asyncio.sleep(0.25)

    def budgeted(self, user: str, budget: float):
        """A wait_idle() callable whose waits, over all its calls, total at
        most ``budget`` s — for a multi-fetch request that someone is waiting
        on (e.g. $match from a modality), where 30 s per fetch adds up to
        minutes while the same user's browser keeps them busy."""
        deadline = time.monotonic() + budget
        return lambda: self.wait_idle(user, deadline=deadline)


foreground = ForegroundActivity()


def _session_key(username: str, password: str) -> str:
    """username + a short hash of password.

    Used as the UserSessionManager/HippoClientWhoami cache key instead of
    username alone — otherwise, once a username has ever authenticated
    successfully, is_authenticated(username) stays True for that username
    forever (or until a detected session expiry forces re-login), so any
    caller who supplies that same username with *any* password (even
    wrong) inherits the previously-verified session. Keying by
    (username, password) means a wrong password computes a different key,
    is_authenticated() is False for it, and a real login against Hipocrate
    is forced — which correctly fails. Hashed (not the raw password) so
    the plaintext password never sits as a literal dict key in memory.
    """
    pw_digest = hashlib.sha256((password or "").encode()).hexdigest()[:16]
    return f"{username}:{pw_digest}"


class UserSessionManager:
    """Manager for user-specific HTTP sessions with automatic cookie handling.

    Holds one aiohttp.ClientSession per (username, password) pair (for
    cookie reuse) plus one asyncio.Lock per pair so that concurrent
    requests never trigger two simultaneous logins for the same
    credentials. Keyed by _session_key(), not username alone — see its
    docstring for why.
    """

    def __init__(self):
        self.user_sessions: Dict[str, aiohttp.ClientSession] = {}
        # Per-credential lock: only one login sequence runs at a time per (username, password)
        self._login_locks: Dict[str, asyncio.Lock] = {}
        # Track which (username, password) pairs have an established Hipocrate session
        self._authenticated: Dict[str, bool] = {}

    def get_user_session(self, username: str, password: str) -> aiohttp.ClientSession:
        """Get or create a session for this (username, password) pair, with cookie support."""
        key = _session_key(username, password)
        if key not in self.user_sessions or self.user_sessions[key].closed:
            logger.debug(f"Creating new session for user {username}")
            self.user_sessions[key] = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True),
                                                              timeout=HIPOCRATE_TIMEOUT)
            self._authenticated[key] = False
        return self.user_sessions[key]

    def get_login_lock(self, username: str, password: str) -> asyncio.Lock:
        """Return the per-(username, password) login lock, creating it on first access."""
        key = _session_key(username, password)
        if key not in self._login_locks:
            self._login_locks[key] = asyncio.Lock()
        return self._login_locks[key]

    def is_authenticated(self, username: str, password: str) -> bool:
        """Return True if this exact (username, password) has an active Hipocrate session."""
        return self._authenticated.get(_session_key(username, password), False)

    def set_authenticated(self, username: str, password: str, value: bool) -> None:
        self._authenticated[_session_key(username, password)] = value

    async def close_user_session(self, username: str, password: str) -> None:
        """Close one user's session and forget its authentication state."""
        key = _session_key(username, password)
        session = self.user_sessions.pop(key, None)
        if session and not session.closed:
            logger.info(f"Closing session for user {username}")
            await session.close()
        self._authenticated.pop(key, None)
        # Popping the lock out of the dict doesn't affect any coroutine
        # already holding a direct reference to it (asyncio.Lock is keyed by
        # object identity) — a fresh lock is simply created on next login.
        self._login_locks.pop(key, None)
        HippoClientWhoami.invalidate_cache(username)

    async def close_all_sessions(self):
        """Close all user sessions and free associated resources."""
        logger.info("Closing all user sessions")
        for session in self.user_sessions.values():
            if session and not session.closed:
                await session.close()
        self.user_sessions.clear()
        self._authenticated.clear()
        self._login_locks.clear()


# Global user session manager instance
user_session_manager = UserSessionManager()


_MEANINGFUL_TEXT_RE = re.compile(r'[A-Za-z0-9À-ɏ]')
_REPEATED_CHAR_RE = re.compile(r'(.)\1{3,}')  # same char 4+ times in a row: "aaaa", "----"
_MEANINGFUL_TEXT_MIN_LEN = 3
_PLACEHOLDER_VALUES = frozenset((
    'na', 'n/a', 'nu', 'nil', 'none', 'null', 'test', 'testare', 'xxx', 'asdf',
))


def is_meaningful_text(text):
    """True if text looks like real physician-entered content rather than
    placeholder junk (". .. .", single letters, "aaaaaaa", "-----", "test").

    Requires: at least one letter/digit, a minimum length, no single character
    repeated more than 3 times in a row, not entirely one repeated
    letter/digit (e.g. "a.a.a.a"), and not a known placeholder token.
    """
    if not text:
        return False
    stripped = text.strip()
    if len(stripped) < _MEANINGFUL_TEXT_MIN_LEN:
        return False
    if not _MEANINGFUL_TEXT_RE.search(stripped):
        return False
    if _REPEATED_CHAR_RE.search(stripped):
        return False
    alnum_chars = [c.lower() for c in stripped if c.isalnum()]
    if len(alnum_chars) >= _MEANINGFUL_TEXT_MIN_LEN and len(set(alnum_chars)) == 1:
        return False
    if stripped.lower() in _PLACEHOLDER_VALUES:
        return False
    return True


def resolve_clinical_indication(cerere_data=None, solicitare_data=None, prefer_reason=False):
    """Best available physician-provided clinical indication, in priority order.

    prefer_reason=True (the worklist) ranks cerere.asp's "Motiv solicitare,
    date clinico-paraclinice" (request.reason) right after Justificare, above
    the "Situatie clinica" picked from Hipocrate's fixed list: the free text is
    the physician's own words ("dureri abdominale, varsaturi") and says more to
    the technician than a catalogue label ("Durere abdominala cu examen clinic
    normal"). The appropriateness matcher keeps the default order, since the
    catalogue label is what it matches against.

    cerere.asp's own Justificare and Situatie clinica come first — worklist.py
    passes cerere_data alone (no BuletinSolicitare.asp fetch, since cerere.asp
    exposes the same underlying fields), so each tier below pairs a cerere.asp
    field with its BuletinSolicitare.asp equivalent for the one remaining
    caller (HippoClientBuletinSolicitare.fhir_response) that passes only
    solicitare_data. "Diagnostic de trimitere"/"Diagnostic internare-prezentare"
    rank last since they're frequently reimbursement/admin boilerplate (e.g. an
    ICD billing code line) rather than real clinical text, and would otherwise
    beat genuinely useful fields just for being non-empty.
    """
    reason = ((cerere_data or {}).get('request.reason'),) if prefer_reason else ()
    candidates = (
        (cerere_data or {}).get('request.justification'),
        (solicitare_data or {}).get('request.justification'),
        *reason,
        (cerere_data or {}).get('request.diagnosis'),
        (solicitare_data or {}).get('request.clinical_situation'),
        (cerere_data or {}).get('request.reason'),
        (solicitare_data or {}).get('request.clinical_data'),
        (cerere_data or {}).get('request.diagnosis_referral'),
        (solicitare_data or {}).get('request.diagnosis_referral'),
        (cerere_data or {}).get('request.special_indications'),
        (solicitare_data or {}).get('request.special_indications'),
    )
    return next((t for t in candidates if is_meaningful_text(t)), None)


def _format_request_url(template: str, **kwargs) -> str:
    """Format a Hipocrate request-URL template, percent-encoding every
    interpolated value first.

    kwargs (id, patient_id, ...) ultimately trace back to unvalidated
    caller input (a URL path segment or query param on HippoBridge's own
    API). Without encoding, a value containing '&' or '#' injects extra
    query params or truncates the outbound Hipocrate URL — verified live
    that request.match_info values reach here unescaped. Non-string
    kwargs (e.g. an aiohttp Request passed through for context) are left
    alone; template.format() only substitutes the placeholders it
    actually references, so encoding a value nothing refers to would be
    wasted work, not a correctness issue either way.
    """
    safe_kwargs = {
        k: (quote(str(v), safe="") if isinstance(v, (str, int)) else v)
        for k, v in kwargs.items()
    }
    return template.format(**safe_kwargs)


class HippoClient:
    """Base client for interacting with the Hipocrate medical system.

    Provides core functionality for authenticating with the Hipocrate service,
    making HTTP requests, handling sessions, caching responses, and parsing
    medical data from HTML content. This class should be extended for specific
    use cases rather than used directly.
    """

    def __init__(self, service_url: str, request: Optional[web.Request] = None):
        """Initialize the Hipocrate client."""
        self.service_url = service_url
        self.request_url = f"main.asp"
        self.request = request
        self.headers = HEADERS.copy()
        self.url_cache = url_cache
        self.username = None
        self.password = None
        # Get session using the client's session manager
        self.session = None
        
        # Extract credentials from request if provided
        if self.request and 'auth_credentials' in self.request:
            self.username, self.password = self.request['auth_credentials']

    def set_credentials(self, username: str, password: str):
        """Set the username and password for authentication.

        Args:
            username: Username for Hipocrate service
            password: Password for Hipocrate service
        """
        self.username = username
        self.password = password

    def get_user_session(self):
        """Get or create a session for this instance's (username, password).

        Returns:
            aiohttp.ClientSession for the user
        """
        return user_session_manager.get_user_session(self.username, self.password)

    async def get_authenticated_session(self, username: str, password: str):
        """Get an authenticated session for the user.

        Attempts to authenticate with the Hipocrate service using provided
        credentials. Checks if already logged in before attempting login.

        Args:
            username: Username for authentication
            password: Password for authentication

        Returns:
            Tuple of (session, success) where success is boolean
        """
        session = user_session_manager.get_user_session(username, password)
        login_success = await self.login_if_needed(session, username, password)
        return session, login_success

    async def close_all_sessions(self):
        """Close all user sessions by delegating to the session manager."""
        await user_session_manager.close_all_sessions()


    async def cache_get(self, url: str) -> Optional[str]:
        """Get cached response for URL if exists and not expired.

        Args:
            url: URL to lookup in cache

        Returns:
            Cached response text or None if not found or expired
        """
        full_url = self.get_full_url(url)
        if _is_short_ttl(full_url):
            return await self.url_cache.get_async(full_url, max_age=_SHORT_TTL, l2=False)
        return await self.url_cache.get_async(full_url)

    async def cache_put(self, url: str, response_text: str) -> None:
        """Add response to cache.

        Args:
            url: URL key for caching
            response_text: Response text to cache
        """
        full_url = self.get_full_url(url)
        persist = not any(p in full_url for p in _NO_PERSIST_PATTERNS) and not _is_short_ttl(full_url)
        await self.url_cache.put_async(full_url, response_text, persist=persist)
        # A fresh fetch means any previously parsed result for this url is
        # now stale (could be a different report, a newly filled result,
        # etc.) — drop it so the next parse re-runs against the new content.
        parse_cache.evict(full_url)

    async def cache_demote(self, url: str):
        """Keep an unfinished page (unperformed request, open admission, empty
        report) for ~45 s in memory only, never on disk — see
        URLCache.demote_async(). Use instead of cache_remove() right after
        parsing; explicit invalidations (report writes) still use cache_remove."""
        await self.url_cache.demote_async(self.get_full_url(url))

    async def cache_remove(self, url: str):
        """Remove cached response for URL.

        Args:
            url: URL to remove from cache
        """
        # Callers already pass a full URL here (get_full_url is idempotent
        # on one, so this stays correct either way) — matches url_cache's
        # own key space, so parse_cache stays in lockstep with it.
        full_url = self.get_full_url(url)
        parse_cache.evict(full_url)
        return await self.url_cache.remove_async(full_url)

    def cache_clear(self) -> None:
        """Clear all cache entries."""
        self.url_cache.clear()

    def is_login_page(self, content: str) -> bool:
        """Detect if the provided content is a login page.

        Checks for 'Identificare' in the HTML title or common login form
        elements to determine if we're on the login page.

        Args:
            content: HTML content to check

        Returns:
            True if content appears to be a login page, False otherwise
        """
        # Parse the HTML content to extract the title
        try:
            soup = BeautifulSoup(content, 'html.parser')
            title = soup.find('title')
            is_login = title and 'Identificare' in title.get_text()
        except Exception:
            # Fallback to simple string check if parsing fails
            is_login = "Username" in content and "Password" in content
        # Log detection result
        if is_login:
            logger.debug("Detected login page")
        return is_login

    async def login_if_needed(self, session, username: str, password: str, force: bool = False) -> bool:
        """Ensure the user has an active Hipocrate session, logging in if necessary.

        Uses a per-user lock so that concurrent requests for the same user never
        trigger two simultaneous login sequences. All login HTTP calls go through
        the global semaphore so they count against the concurrency budget.

        Args:
            session: The aiohttp session for this user
            username: Hipocrate username
            password: Hipocrate password
            force: Skip the is-logged-in check and go straight to login.
                   Pass True when the caller already knows the session is expired.

        Returns:
            True if the session is authenticated, False on failure
        """
        if not username or not password:
            logger.warning("Username or password not set, skipping login")
            return False

        login_lock = user_session_manager.get_login_lock(username, password)

        async with login_lock:
            # Another coroutine may have completed login while we were waiting
            if not force and user_session_manager.is_authenticated(username, password):
                logger.debug(f"User {username} already authenticated (lock released by peer)")
                return True

            try:
                if not force:
                    # Check whether the existing session is still valid
                    main_url = f"{self.service_url}/main.asp"
                    logger.debug(f"Checking login state for {username}")
                    async with _upstream(username, main_url):
                        async with session.get(main_url, headers=self.headers) as resp:
                            main_text = await self.handle_response_encoding(resp)
                    if not self.is_login_page(main_text):
                        logger.info(f"User {username} already logged in")
                        user_session_manager.set_authenticated(username, password, True)
                        return True

                logger.info(f"Logging in user {username}")

                # Grab initial cookies from the default page
                default_url = f"{self.service_url}/default.asp"
                async with _upstream(username, default_url):
                    async with session.get(default_url, headers=self.headers) as resp:
                        logger.debug(f"Default page status: {resp.status}")

                login_data = {
                    "id_recuperare_pwd_2": "",
                    "strUser": username,
                    "strPwd": password,
                    "cboLang": "ro"
                }
                login_headers = {**self.headers, "Referer": default_url}
                login_url = f"{self.service_url}/security/logon.asp"

                async with _upstream(username, login_url):
                    async with session.post(login_url, data=login_data, headers=login_headers) as resp:
                        response_text = await self.handle_response_encoding(resp)
                        status = resp.status
                        location = resp.headers.get("Location", "")
                        logger.debug(f"Login response status: {status}")

                success = (status == 302 and "main.asp" in location) or \
                          (not self.is_login_page(response_text))

                if success:
                    logger.info(f"Login successful for user {username}")
                    user_session_manager.set_authenticated(username, password, True)
                else:
                    logger.warning(f"Login failed for user {username}")
                    user_session_manager.set_authenticated(username, password, False)

                return success

            except Exception as e:
                logger.error(f"Login error for user {username}: {e}")
                user_session_manager.set_authenticated(username, password, False)
                return False

    _AUTH_TOKEN_RE = re.compile(r"id=['\"]hipo-session-view['\"][^>]*>", re.I)

    async def _get_auth_tokens(self, username, password, refresh=False):
        """hdnAuthGeneration/hdnAuthUserId for POSTs, read from the hipo-session-view
        script of an authenticated page (cached per user; generation changes on login)."""
        key = (username, password)
        if refresh:
            _auth_tokens.pop(key, None)
        if key in _auth_tokens:
            return _auth_tokens[key]
        # Caller already holds an _upstream() slot (called from inside _make_request).
        async with self.session.get(f"{self.service_url}/files/search.asp?what=PA", headers=self.headers) as resp:
            page = await self.handle_response_encoding(resp)
        m = self._AUTH_TOKEN_RE.search(page)
        tokens = {}
        if m:
            gen = re.search(r"data-auth-generation=['\"]([^'\"]+)", m.group(0))
            uid = re.search(r"data-auth-user=['\"]([^'\"]+)", m.group(0))
            if gen and uid:
                tokens = {"hdnAuthGeneration": gen.group(1), "hdnAuthUserId": uid.group(1)}
        if tokens:
            _auth_tokens[key] = tokens
        else:
            logger.warning(f"No hipo-session-view tokens found for {username}")
        return tokens

    async def make_authenticated_request(self, url, method="GET", data=None, username=None, password=None):
        """Make an authenticated request to the Hipocrate service with automatic login handling.

        Handles the complete request lifecycle including authentication, caching,
        and error handling. Automatically retries requests with re-authentication
        if session expires.

        Args:
            url: The URL to request
            method: HTTP method ("GET" or "POST")
            data: Data to send with POST requests
            username: Username for login if needed
            password: Password for login if needed

        Returns:
            Tuple of (page_content, error_message) where error_message is None if no error
        """

        dead = {"session": False}  # a POST still rejected as session-expired after a token refresh

        async def _make_request():
            """Make a single HTTP request and return unescaped response text."""
            dead["session"] = False
            if method == "GET":
                logger.debug(f"Making GET request to: {url}")
                async with self.session.get(url, headers=self.headers) as response:
                    response_text = await self.handle_response_encoding(response)
                    logger.debug(f"GET response status: {response.status}")
            else:  # POST
                logger.debug(f"Making POST request to: {url}")
                # Strip Content-Type so aiohttp sets it automatically for form data
                post_headers = {k: v for k, v in self.headers.items() if k != "Content-Type"}
                # Hipocrate rejects (409 + X-Hipo-Session-Expired) any POST lacking the
                # page-identity fields its share_session.js adds to every form.
                for attempt in (0, 1):
                    tokens = await self._get_auth_tokens(username, password, refresh=bool(attempt))
                    body = {**(data or {}), **tokens}
                    async with self.session.post(url, data=body, headers=post_headers) as response:
                        response_text = await self.handle_response_encoding(response)
                        logger.debug(f"POST response status: {response.status}")
                        expired = response.status == 409 and response.headers.get("X-Hipo-Session-Expired") == "1"
                    if not expired:
                        break
                    logger.warning(f"POST rejected as session-expired for {username}; refreshing auth tokens")
                # rejected again with fresh tokens (or none to be found): the Hipocrate session
                # itself is dead, which the login-page check below cannot see in a 409 answer
                dead["session"] = expired
            text = re.sub(r'\s+', ' ', html.unescape(response_text))
            return text

        # Verify the caller's own credentials are valid *before* touching the
        # shared cache below — the cache has no notion of who's asking, so
        # without this gate any caller supplying *some* Basic Auth header
        # (never itself validated by @require_auth) could read any
        # previously-cached page regardless of whether their own credentials
        # are real. Cheap on the common warm path: login_if_needed() is a
        # dict lookup, not a network call, once this exact (username,
        # password) has been verified once.
        if username and password:
            if not await self.login_if_needed(self.session, username, password):
                return None, "Authentication failed: invalid Hipocrate username or password"

        # For GET requests: check cache first, then deduplicate in-flight fetches
        if method == "GET":
            # L1 check and inflight claim must happen with no intervening
            # await (see URLCache docstring) — otherwise concurrent requests
            # for the same cold URL can all miss L1/L2 and all fetch upstream.
            # So: check L1 synchronously, claim in-flight status synchronously,
            # *then* fall through to the (possibly awaiting) L2 check.
            cached_response = self.url_cache._l1_get(self.get_full_url(url))
            if cached_response is not None:
                return cached_response, None

            if self.url_cache.is_inflight(url):
                logger.debug(f"Waiting for in-flight request: {url}")
                await self.url_cache.wait_inflight(url)
                # After the wait, the result should be cached
                cached_response = await self.cache_get(url)
                if cached_response is not None:
                    return cached_response, None
                # Fell through (fetch failed for the other caller) — try ourselves

            # Mark URL as in-flight before fetching (and before the L2 await
            # below, so no other coroutine can race past the is_inflight check)
            inflight_event = self.url_cache.mark_inflight(url)

            # Now safe to await: any concurrent caller for this URL will see
            # is_inflight() == True and wait rather than duplicate this L2 lookup.
            cached_response = await self.cache_get(url)
            if cached_response is not None:
                self.url_cache.resolve_inflight(url)
                return cached_response, None

        try:
            # Limit concurrent outbound requests to Hipocrate
            async with _upstream(username, url):
                if self.session.cookie_jar:
                    cookies = self.session.cookie_jar.filter_cookies(URL(self.service_url))
                    logger.debug(f"Using {len(cookies)} cookies for request to {url}")

                response_text = await _make_request()

            # Check if we got redirected to login page (session expired)
            if dead["session"] or self.is_login_page(response_text):
                logger.warning(f"Session expired for {username}, re-logging in")
                user_session_manager.set_authenticated(username, password, False)
                _auth_tokens.pop((username, password), None)  # the generation changes on login
                login_success = await self.login_if_needed(self.session, username, password, force=True)
                if login_success:
                    async with _upstream(username, url):
                        response_text = await _make_request()
                    if dead["session"] or self.is_login_page(response_text):
                        if method == "GET":
                            self.url_cache.resolve_inflight(url)
                        return None, "Authentication failed: login succeeded but session is still invalid"
                else:
                    if method == "GET":
                        self.url_cache.resolve_inflight(url)
                    return None, "Authentication failed: invalid Hipocrate username or password"

            # Cache the response for GET requests and wake up any waiters
            if method == "GET":
                if _MAIN_PAGE_RE.search(response_text) and 'main.asp' not in url:
                    # Hipocrate sometimes answers a page request with its main
                    # page ("PAGINA PRINCIPALA") — a bounced session, not the
                    # page asked for. Caching it pinned a bogus cerere.asp for
                    # the full TTL (/patient 500s). Retry once; if it persists,
                    # report MAIN_PAGE_ERROR (→ 503) and never cache it.
                    logger.warning(f"Got Hipocrate main page instead of {url}; retrying once")
                    async with _upstream(username, url):
                        response_text = await _make_request()
                    if _MAIN_PAGE_RE.search(response_text):
                        logger.warning(f"Still got Hipocrate main page for {url}; not caching")
                        parse_cache.evict(self.get_full_url(url))
                        self.url_cache.resolve_inflight(url)
                        return None, MAIN_PAGE_ERROR
                    await self.cache_put(url, response_text)
                elif _ACCESS_DENIED_MARKER in response_text:
                    # A per-user rights denial must not enter the shared,
                    # user-blind cache — it would be served to accounts that do
                    # have access (confirmed: XRayVision's denied cerere.asp
                    # fetch blocked stroie.costin for the 7-day TTL). Also drop
                    # any parse result memoized from an earlier denial.
                    parse_cache.evict(self.get_full_url(url))
                else:
                    await self.cache_put(url, response_text)
                self.url_cache.resolve_inflight(url)

            return response_text, None
        except asyncio.TimeoutError:
            if method == "GET":
                self.url_cache.resolve_inflight(url)
            logger.warning(f"Hipocrate request timed out: {url}")
            return None, "Hipocrate request timed out"
        except Exception as e:
            if method == "GET":
                self.url_cache.resolve_inflight(url)
            return None, str(e)

    async def handle_response_encoding(self, response):
        """Handle response encoding for the Hipocrate service.

        Attempts to decode response content with appropriate character encoding,
        falling back to common encodings used by the Hipocrate service if UTF-8 fails.

        Args:
            response: The aiohttp response object

        Returns:
            Decoded response text
        """
        try:
            response_text = await response.text()
        except UnicodeDecodeError:
            # If UTF-8 fails, try to get raw bytes and decode with latin-1 or windows-1252
            raw_data = await response.read()
            try:
                response_text = raw_data.decode('windows-1252')
            except UnicodeDecodeError:
                response_text = raw_data.decode('latin-1')
        return response_text

    def is_expected_page(self, soup: BeautifulSoup, expected_title_text: str) -> bool:
        """Check if the parsed HTML content is the expected page by looking for specific text in the title.

        Args:
            soup: BeautifulSoup object of the parsed HTML content
            expected_title_text: Text that should be present in the page title

        Returns:
            True if the page title contains the expected text, False otherwise
        """
        title = soup.find('title')
        return title and expected_title_text in title.get_text()

    def get_full_url(self, url: str) -> str:
        """Construct full URL from service URL and relative path.

        Args:
            url: Relative path or full URL

        Returns:
            Full URL string
        """
        # Construct the full URL if a relative path is provided
        if url.startswith("http"):
            full_url = url
        elif url.startswith("/"):
            full_url = f'{self.service_url}{url}'
        else:
            full_url = f'{self.service_url}/{url}'
        return full_url

    def get_title(self, soup: BeautifulSoup) -> str:
        """Extract the title from a BeautifulSoup object.

        Args:
            soup: BeautifulSoup object to extract title from

        Returns:
            Title text or empty string if not found
        """
        try:
            title_tag = soup.find('title')
            if title_tag:
                return title_tag.get_text().strip()
            return ""
        except Exception as e:
            logger.error(f"Error extracting title: {e}")
            return ""

    def get_error(self, soup: BeautifulSoup) -> str:
        """Extract error message from a BeautifulSoup object.

        Args:
            soup: BeautifulSoup object to extract error message from

        Returns:
            Error message text or empty string if not found
        """
        try:
            error_div = soup.find('div', id='divError')
            if error_div:
                # Get the first child div which contains the actual error/success message
                first_child_div = error_div.find('div')
                if first_child_div:
                    return first_child_div.get_text().strip()
                # Fallback to getting text from the parent div
                return error_div.get_text().strip()
            return ""
        except Exception as e:
            logger.error(f"Error extracting error message: {e}")
            return ""

    async def post_form(self, url, data=None):
        """Submit a form to Hipocrate. Returns (page_content, error_message)."""
        current_url = self.get_full_url(url)

        if not self.session:
            self.session = self.get_user_session()

        start_time = datetime.now()
        response_text, error_response = await self.make_authenticated_request(
            current_url, "POST", data, self.username, self.password
        )
        duration = (datetime.now() - start_time).total_seconds()

        if error_response:
            error_msg = error_response.get("message", "Unknown error") if isinstance(error_response, dict) else str(error_response)
            logger.warning(f"POST failed in {duration:.2f}s: {error_msg}")
            return None, error_msg
        logger.info(f"Response received in {duration:.2f}s")
        return response_text, None

    async def get_page(self, url, max_redirects=5):
        """Retrieve a Hipocrate page with auth and caching. Returns (page_content, error_message).

        aiohttp follows redirects automatically; max_redirects is unused but kept for API compat.
        """
        current_url = self.get_full_url(url)

        if not self.session:
            self.session = self.get_user_session()

        start_time = datetime.now()
        response_text, error_response = await self.make_authenticated_request(
            current_url, "GET", None, self.username, self.password
        )
        duration = (datetime.now() - start_time).total_seconds()

        if error_response:
            error_msg = error_response.get("message", "Unknown error") if isinstance(error_response, dict) else str(error_response)
            logger.warning(f"GET failed in {duration:.2f}s: {current_url}: {error_msg}")
            return None, error_msg

        logger.info(f"Page retrieved in {duration:.2f}s: {current_url}")
        return response_text, None

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        """Override in subclasses to parse Hipocrate HTML into HippoData."""
        return HippoData(status="error", message="No data")

    async def _parse_data_cached(self, html_content: str, url: str, **kwargs) -> HippoData:
        """parse_data(), memoized in parse_cache by (full url, this class).

        Safe because every parse_data() implementation only reads kwargs
        already embedded in `url` (see ParseResultCache docstring) — so for
        a fixed url and parser class, the result is always the same until
        the underlying page itself changes (which evicts this entry too,
        see cache_put/cache_remove below).

        parse_data() is BeautifulSoup + regex over the full page HTML — CPU-
        bound, not I/O, so it doesn't suspend on its own and would otherwise
        run synchronously on the event loop, blocking every other coroutine
        (other requests, worklist/PACS refreshes) for however long a large
        page takes to parse. Offloaded to a thread via asyncio.to_thread,
        same as HippoClientSchedule.fetch_and_parse already did before this
        became the shared path — only on an actual cache miss, so the common
        warm-cache case stays a plain dict lookup with no thread-hop.
        """
        full_url = self.get_full_url(url)
        class_name = type(self).__name__
        cached = parse_cache.get(full_url, class_name)
        if cached is not None:
            return cached
        parsed = await asyncio.to_thread(self.parse_data, html_content, **kwargs)
        parse_cache.put(full_url, class_name, parsed)
        return parsed

    def fhir_response(self, parsed_data: HippoData, **kwargs) -> FHIROperationOutcome:
        """Override in subclasses to convert HippoData to a FHIR resource."""
        return FHIROperationOutcome.from_error(
            message="No data",
            code="not-supported",
            severity="error"
        )

    async def fetch_and_parse(self, *args, max_redirects=5, **kwargs):
        """Fetch request_url (formatted with kwargs) and return parsed HippoData."""
        data = HippoData(status="success", message="")
        url = _format_request_url(self.request_url, **kwargs)
        try:
            response_text, error_message = await self.get_page(url, max_redirects)
            if error_message:
                data.set_error(error_message)
                return data
            return await self._parse_data_cached(response_text, url, **kwargs)
        except Exception as e:
            logger.error(f"fetch_and_parse failed: {e}")
            data.set_error(f"Data retrieval failed: {e}")
            return data

    async def parse_cached(self, **kwargs) -> Optional[HippoData]:
        """parse_data() over the cached page only: None when request_url
        (formatted with kwargs) is not in the cache. Never asks Hipocrate —
        for read-only analyses (queuestats) that must add no load."""
        url = _format_request_url(self.request_url, **kwargs)
        html = await self.cache_get(url)
        if not html:
            return None
        try:
            # Straight parse_data, not _parse_data_cached: a sweep over ~1000
            # pages would flush the shared 300-entry parse_cache that
            # interactive views rely on (callers memoise what they extract).
            return await asyncio.to_thread(self.parse_data, html, **kwargs)
        except Exception as e:
            logger.debug(f"parse_cached failed for {url}: {e}")
            return None

    async def fetch_respond_fhir(self, *args, max_redirects=5, **kwargs):
        """Fetch, parse, and convert to FHIR. Returns resource or OperationOutcome."""
        try:
            parsed_data = await self.fetch_and_parse(**kwargs)
            if parsed_data.get("status") == "error":
                return FHIROperationOutcome.from_error(
                    message=parsed_data.get("message", "Unknown error"),
                    code="processing",
                    severity="error"
                )
            return self.fhir_response(parsed_data, **kwargs)
        except Exception as e:
            logger.error(f"Data retrieval failed: {str(e)}")
            return FHIROperationOutcome.from_exception(e, code="exception")

    async def debug_page(self, *args, max_redirects=5, **kwargs):
        """Return raw Hipocrate HTML for the request URL (used by ?debug=page)."""
        url = _format_request_url(self.request_url, **kwargs)
        try:
            response_text, error_message = await self.get_page(url, max_redirects)
            if error_message:
                return f"Page error: {error_message}"
            return response_text
        except Exception as e:
            return f"Page retrieval failed: {str(e)}"



def _select_current(soup, element_id: str) -> str:
    """Current value of a Hipocrate form <select>. AJAX-populated selects carry
    it in a `vs` attribute matching their (often single, unselected) option;
    static ones mark it with `selected`. Never falls back to the first option,
    unlike extract_selected_from_dropdown (whose fallback other scrapers rely on)."""
    el = soup.find('select', id=element_id)
    if not el:
        return ''
    vs = el.get('vs')
    option = None
    if vs is not None:
        option = next((o for o in el.find_all('option') if o.get('value') == vs), None)
    if option is None:
        option = el.find('option', selected=True)
    return option.get_text(' ', strip=True) if option else ''


def _header_block(soup, prefix: str) -> Tuple[str, str, Dict[str, str]]:
    """Read-only "<Title> [ id ]" header blocks on Hipocrate form pages
    ("Pacient [..]", "Prezentare [..]", "Internare [..]", "Externare [..]"):
    (linked id, link text, {label: value})."""
    title = next((d for d in soup.find_all('div', class_=re.compile(r'_titlu$'))
                  if d.get_text(' ', strip=True).startswith(prefix)), None)
    if title is None:
        return '', '', {}
    link = title.find('a', href=True)
    link_id, link_text = '', ''
    if link:
        m = re.search(r'id=(\d+)', link['href'])
        link_id = m.group(1) if m else ''
        link_text = link.get_text(' ', strip=True)
    fields = {}
    for p in title.parent.find_all('p', class_='p_amb'):
        value = p.find_next_sibling('div', class_='control')
        if value is not None:
            fields[p.get_text(' ', strip=True).rstrip(':').strip()] = value.get_text(' ', strip=True)
    return link_id, link_text, fields


class HippoClientPatient(HippoClient):
    """Specialized client for patient related operations in the Hipocrate medical system.

    Handles retrieval and parsing of patient information including personal data,
    contact information, medical identifiers, and related encounter IDs.
    """

    def __init__(self, service_url: Optional[str] = None, request: Optional[web.Request] = None):
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/Pacient/edit.asp?id={id}"

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        """Parse a Hipocrate patient page into HippoData (patient, presentation, checkin, checkout)."""
        data = HippoData(status="success")

        try:
            soup = BeautifulSoup(html_content, 'html.parser')

            if not self.is_expected_page(soup, 'Date pasaportale'):
                # Log snippet of response for debugging
                data.set_error(f"Unexpected page for Patient: {self.get_title(soup)}")
                logger.warning(f"{data['message']}: {self.get_error(soup)}")
                return data

            # Check if there is patient data on page by getting the name from the div with id "div_navbar"
            patient_name_from_navbar = extract_text_from_element(soup, element_id='div_navbar')
            if not patient_name_from_navbar:
                data.set_error("Patient name from navbar is empty, invalid patient id")
                return data

            data.store("patient.name", patient_name_from_navbar)

            data.store("patient.family_name", extract_value_from_input(soup, element_id="strNume"))
            data.store("patient.given_name", extract_value_from_input(soup, element_id="strPrenume"))
            if data.get("patient.family_name") and data.get("patient.given_name"):
                data.store("patient.name", f"{data.get('patient.family_name')} {data.get('patient.given_name')}")

            data.store("patient.cnp", extract_value_from_input(soup, element_id="strCNP"))
            data.store("patient.id", extract_value_from_input(soup, element_id="hdnCodeID"))
            data.store("patient.cid", extract_value_from_input(soup, element_id="strCID"))
            data.store("patient.phone", extract_value_from_input(soup, element_id="strTelefon"))
            data.store("patient.email", extract_value_from_input(soup, element_id="strEmail"))
            data.store("patient.weight", extract_value_from_input(soup, element_id="strGreutate"))
            data.store("patient.height", extract_value_from_input(soup, element_id="strInaltime"))
            data.store("patient.allergies", extract_text_from_element(soup, element_id="strAlergii"))
            data.store("patient.attention", extract_text_from_element(soup, element_id="strAtentie"))
            data.store("patient.observations", extract_text_from_element(soup, element_id="strObs"))
            data.store("patient.anamnesis", extract_text_from_element(soup, element_id="strAnamneza"))
            data.store("patient.mcp", extract_value_from_input(soup, element_id="strmcp"))
            city = _select_current(soup, 'strDomLegal_LocId')
            street = extract_value_from_input(soup, element_id='strDomLegal_strada')
            county = _select_current(soup, 'strDomLegal_JudId')
            address_parts = [p for p in [street, city] if p]
            data.store("patient.address", ", ".join(address_parts) if address_parts else None)
            data.store("patient.city", city)
            data.store("patient.county", county)

            # "Info transfuzii": blood group + Rh, e.g. "A II Rh pozitiv"
            blood_group = _select_current(soup, 'strGrupaSangeId')
            rh = _select_current(soup, 'strRHId')
            if blood_group or rh:
                data.store("patient.blood_group", " ".join(p for p in (blood_group, f"Rh {rh}" if rh else "") if p))

            if data.get("patient.cnp"):
                parsed_cnp = parse_cnp(data.get("patient.cnp"))
                data.store("patient.cnp_valid", parsed_cnp.get("valid", False))
                if parsed_cnp.get("valid"):
                    data.store("patient.sex", parsed_cnp.get("gender", "unknown"))
                    data.store("patient.birth_date", parsed_cnp.get("birth_date", ""))

            # Fallback for patients without a valid CNP (e.g. foreign nationals)
            if not data.get("patient.sex"):
                sex = _select_current(soup, 'strSexId').lower()
                if sex.startswith('masc'):
                    data.store("patient.sex", "male")
                elif sex.startswith('fem'):
                    data.store("patient.sex", "female")

            # Fallback: Hipocrate stores birth date as DD/MM/YYYY in strDataNastere
            if not data.get("patient.birth_date"):
                birth_date = extract_value_from_input(soup, element_id='strDataNastere')
                if birth_date and re.match(r'\d{2}/\d{2}/\d{4}', birth_date):
                    try:
                        day, month, year = birth_date.split('/')
                        data.store("patient.birth_date", f"{year}-{month}-{day}")
                    except Exception:
                        pass

            data.store_list("presentation", extract_ids_from_links(soup, r'../files/presentation\.asp\?id=(\d+)'))
            data.store_list("checkin", extract_ids_from_links(soup, r'../files/checkin\.asp\?id=(\d+)'))
            data.store_list("checkout", extract_ids_from_links(soup, r'../files/checkout\.asp\?id=(\d+)'))

            history = self._parse_history(soup)
            if history:
                data.store_list("history", history)

            return data

        except Exception as e:
            logger.error(f"Error parsing patient data: {e}")
            data.set_error(str(e))
            return data

    @staticmethod
    def _parse_history(soup) -> List[Dict[str, Any]]:
        """The "Istoricul pacientului in spital" table: one row per emergency
        presentation or admission (an admission row also links the
        presentation that led to it). Paired columns hold "entry - exit"."""
        title = next((d for d in soup.find_all('div', class_=re.compile(r'_titlu$'))
                      if 'Istoricul pacientului in spital' in d.get_text(' ', strip=True)), None)
        if title is None:
            return []

        def pair(text):
            parts = [p.strip() for p in text.split(' - ', 1)]
            return (parts[0], parts[1] if len(parts) > 1 else '')

        rows = []
        for tr in title.parent.find_all('tr'):
            tds = tr.find_all('td', recursive=False)
            if len(tds) != 8:
                continue
            cells = [td.get_text(' ', strip=True) for td in tds]
            type_m = re.match(r'([^(]+?)\s*(?:\(\s*(\w+)\s*:\s*(\S+?)\s*\))?$', cells[1])
            type_label = type_m.group(1).strip() if type_m else cells[1]
            if type_label.startswith('Spitalizare de zi'):
                kind = 'day_admission'
            elif type_label.startswith('Spitalizare'):
                kind = 'admission'
            elif type_label.startswith('Prezentare'):
                kind = 'presentation'
            else:
                continue  # header rows
            start, end = pair(cells[2])
            section_in, section_out = pair(cells[3])
            medic_in, medic_out = pair(cells[4])
            link_id = lambda pattern: next((m.group(1) for a in tr.find_all('a', href=True)
                                            if (m := re.search(pattern, a['href']))), '')
            rows.append({
                "kind": kind,
                "type": type_label,
                "record": f"{type_m.group(2)} {type_m.group(3)}" if type_m and type_m.group(2) else '',
                "registry": '' if cells[0].startswith('Fara') else cells[0],
                "start": start,
                "end": end,
                "section_in": section_in,
                "section_out": section_out,
                "medic_in": medic_in,
                "medic_out": medic_out,
                "diagnosis": cells[5],
                "presentation_id": link_id(r'presentation\.asp\?id=(\d+)'),
                "checkin_id": link_id(r'checkin\.asp\?id=(\d+)'),
            })
        return rows

    def fhir_response(self, parsed_data: HippoData, **kwargs) -> Union[FHIRPatient, FHIROperationOutcome]:
        """Convert parsed patient HippoData to a FHIR Patient resource."""
        http_request = kwargs.get('http_request', self.request)
        patient_id = kwargs.get('id', '')

        try:
            if parsed_data.get("status") == "error":
                return FHIROperationOutcome.from_error(
                    message=parsed_data.get("message", "Error in parsed patient data"),
                    code="processing",
                    severity="error"
                )

            family_name = parsed_data.get("patient.family_name", "")
            given_names = [parsed_data.get("patient.given_name", "")] if parsed_data.get("patient.given_name") else []

            if not family_name and not given_names:
                name_parts = parsed_data.get("patient.name", "").split()
                family_name = name_parts[0] if len(name_parts) > 0 else ""
                given_names = name_parts[1:] if len(name_parts) > 1 else []

            gender = parsed_data.get("patient.sex", "")
            birth_date = parsed_data.get("patient.birth_date", "")

            fhir_patient = FHIRPatient(
                id=parsed_data.get("patient.id", patient_id),
                active=True,
            )
            if gender:
                fhir_patient["gender"] = gender
            if birth_date:
                fhir_patient["birthDate"] = birth_date

            fhir_patient["name"] = [{
                "use": "official",
                "family": family_name,
                "given": given_names
            }]

            telecom = []
            if parsed_data.get("patient.phone"):
                telecom.append({"system": "phone", "value": parsed_data.get("patient.phone")})
            if parsed_data.get("patient.email"):
                telecom.append({"system": "email", "value": parsed_data.get("patient.email")})
            if telecom:
                fhir_patient["telecom"] = telecom

            if parsed_data.get("patient.address") or parsed_data.get("patient.city") or parsed_data.get("patient.county"):
                addr = {"text": parsed_data.get("patient.address") or ""}
                if parsed_data.get("patient.city"):
                    addr["city"] = parsed_data.get("patient.city")
                if parsed_data.get("patient.county"):
                    addr["district"] = parsed_data.get("patient.county")
                fhir_patient["address"] = [addr]

            extensions = []
            pid = parsed_data.get("patient.id", patient_id)
            if pid and self.service_url:
                extensions.append({
                    "url": "hipocrateUrl",
                    "valueUri": f"{self.service_url}/Pacient/edit.asp?id={pid}"
                })
            if parsed_data.get("patient.weight"):
                extensions.append({
                    "url": "http://hl7.org/fhir/us/vitals/StructureDefinition/body-weight",
                    "valueString": parsed_data.get("patient.weight")
                })
            if parsed_data.get("patient.height"):
                extensions.append({
                    "url": "http://hl7.org/fhir/us/vitals/StructureDefinition/height",
                    "valueString": parsed_data.get("patient.height")
                })

            presentations = parsed_data.get("presentation", [])
            if presentations and http_request:
                extensions.append({
                    "url": f"{http_request.scheme}://{http_request.host}/fhir/StructureDefinition/presentation-ids",
                    "valueString": ",".join(presentations) if isinstance(presentations, list) else str(presentations)
                })
            checkins = parsed_data.get("checkin", [])
            if checkins and http_request:
                extensions.append({
                    "url": f"{http_request.scheme}://{http_request.host}/fhir/StructureDefinition/checkin-ids",
                    "valueString": ",".join(checkins) if isinstance(checkins, list) else str(checkins)
                })
            checkouts = parsed_data.get("checkout", [])
            if checkouts and http_request:
                extensions.append({
                    "url": f"{http_request.scheme}://{http_request.host}/fhir/StructureDefinition/checkout-ids",
                    "valueString": ",".join(checkouts) if isinstance(checkouts, list) else str(checkouts)
                })
            if extensions:
                fhir_patient["extension"] = extensions

            identifiers = []
            if parsed_data.get("patient.cnp") and http_request:
                cnp_identifier = {
                    "use": "official",
                    "system": f"{http_request.scheme}://{http_request.host}/fhir/NamingSystem/patient-cnp",
                    "value": parsed_data.get("patient.cnp")
                }
                if parsed_data.get("patient.cnp_valid") is False:
                    cnp_identifier["extension"] = [{
                        "url": f"{http_request.scheme}://{http_request.host}/fhir/StructureDefinition/cnp-valid",
                        "valueBoolean": False
                    }]
                identifiers.append(cnp_identifier)
            if parsed_data.get("patient.cid") and http_request:
                identifiers.append({
                    "system": f"{http_request.scheme}://{http_request.host}/fhir/NamingSystem/patient-cid",
                    "value": parsed_data.get("patient.cid")
                })
            if parsed_data.get("patient.mcp") and http_request:
                identifiers.append({
                    "system": f"{http_request.scheme}://{http_request.host}/fhir/NamingSystem/patient-mcp",
                    "value": parsed_data.get("patient.mcp")
                })
            if identifiers:
                fhir_patient["identifier"] = identifiers

            return fhir_patient

        except Exception as e:
            logger.error(f"Error converting patient data to FHIR: {e}")
            return FHIROperationOutcome.from_exception(e, code="exception")


class HippoClientPatientSearch(HippoClientPatient):
    """Specialized client for patient search operations in the Hipocrate medical system.

    Handles searching for patients by various criteria including name, CNP (personal identification number),
    partial CNP, and patient code. Supports both single patient and multiple patient result parsing.
    """

    def __init__(self, service_url: Optional[str] = None, request: Optional[web.Request] = None):
        """Initialize the patient search client."""
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/files/search.asp?what=PA"

    async def search(self, search_term: str, **kwargs) -> HippoData:
        """Search for patients by various criteria.

        Handles searching for patients by name, CNP, partial CNP, or patient code.
        Automatically determines the search type based on the input format.

        Args:
            search_term: Search term - can be name, CNP, partial CNP (ending with *), or patient code
            **kwargs: Additional arguments

        Returns:
            HippoData containing search results or error information
        """
        data = HippoData(status="success", message="", patients=[])

        if search_term.isdigit():
            if len(search_term) == 13:
                if parse_cnp(search_term).get("valid", False):
                    logger.info(f"Performing CNP search for: {search_term}")
                else:
                    logger.info(f"Performing patient code search for: {search_term}")
            else:
                # Not a CNP length — treat as a direct patient ID and fetch the patient
                # page immediately instead of going through the search form (the form
                # does not accept raw numeric IDs of this length and returns an
                # unrecognised page).  Temporarily swap request_url so the inherited
                # fetch_and_parse uses the patient-detail URL, then restore it.
                logger.info(f"Performing direct patient ID lookup for: {search_term}")
                saved_url = self.request_url
                self.request_url = "/Pacient/edit.asp?id={id}"
                try:
                    return await self.fetch_and_parse(id=search_term)
                finally:
                    self.request_url = saved_url
        else:
            if search_term.endswith('*'):
                prefix = search_term[:-1]
                if prefix.isdigit() and len(prefix) < 13:
                    logger.info(f"Performing partial CNP search for: {search_term}")
                else:
                    logger.info(f"Searching for patients by name: {search_term}")
            else:
                logger.info(f"Searching for patients by name: {search_term}")

        search_data = {
            "hdnSearchType": "1",
            "pageNo": "1",
            # Hipocrate matches a bare prefix itself; a literal '*' matches nothing
            "strDescription": search_term.rstrip('*'),
            "strLastName": "",
            "strFirstName": "",
            "strCodePres": "",
            "strCNP": "",
            "strSDate": "",
            "strEDate": "",
            "strProfessionID": "",
            "strSex": "",
            "strReference": "",
            "selSection": "0",
            "selDoctor": "",
            "intDiagnosisP": "",
            "DiagnosisP": "",
            "intDiagnosisPDRG": "",
            "DiagnosisPDRG": "",
            "searchWhat": "PA",
            "strShowLastFile": "1",
            "strCheckedIn": "-1",
            "strCODQR": "",
            "btnCODQR": "IMPORTA COD QR",
            "btnCODQRClear": "STERGE COD QR",
            "hdnQRSave": "",
            "IdQR": ""
        }

        try:
            response_text, error_message = await self.post_form(self.request_url, search_data)

            if error_message:
                data.set_error(error_message)
                return data

            parsed_data = self.parse_one_patient_data(response_text, **kwargs)
            if parsed_data and parsed_data.get("status") == "success":
                return parsed_data
            
            parsed_data = self.parse_multiple_patients_data(response_text, **kwargs)
            if parsed_data and parsed_data.get("status") == "success":
                return parsed_data
            
            data.set_error("Patient not found")
            return data

        except Exception as e:
            data.set_error(f"Patient search failed: {str(e)}")
            return data

    def parse_one_patient_data(self, html_content: str, **kwargs) -> HippoData:
        """Parse a single-patient Hipocrate page (delegates to parse_data)."""
        return self.parse_data(html_content, **kwargs)

    def parse_multiple_patients_data(self, html_content: str) -> HippoData:
        """Parse a multi-patient Hipocrate search results page into HippoData."""
        data = HippoData(status="success", message="", patients=[])

        try:
            soup = BeautifulSoup(html_content, 'html.parser')

            if not self.is_expected_page(soup, 'Fisier'):
                data.set_error(f"Unexpected page for PatientSearch: {self.get_title(soup)}")
                logger.warning(f"{data['message']}: {self.get_error(soup)}")
                return data

            id_pattern = re.compile(r"\.\./Pacient/edit\.asp\?id=(\d+)", re.IGNORECASE)
            seen = set()
            patients = []
            for a in soup.find_all('a', href=id_pattern):
                href = a.get('href', '')
                m = id_pattern.search(href)
                if not m or m.group(1) in seen:
                    continue
                patient_id = m.group(1)
                seen.add(patient_id)
                row = a.find_parent('tr')
                cells = [td.get_text(separator=' ', strip=True) for td in row.find_all('td')] if row else []
                name = cells[1] if len(cells) > 1 else a.get_text(strip=True)
                sex_age = cells[2] if len(cells) > 2 else ''
                gender = 'male' if sex_age.upper().startswith('M') else ('female' if sex_age.upper().startswith('F') else None)
                raw_dob = cells[3] if len(cells) > 3 else ''
                birth_date = None
                if raw_dob:
                    try:
                        from datetime import datetime
                        birth_date = datetime.strptime(raw_dob.strip(), '%d/%m/%Y').strftime('%Y-%m-%d')
                    except ValueError:
                        pass
                patients.append({
                    'id': patient_id,
                    'name': name,
                    'gender': gender,
                    'birth_date': birth_date,
                })
            data["patients"] = patients

        except Exception as e:
            logger.error(f"Error parsing multiple patients data: {e}")
            data.set_error(str(e))

        return data

    def fhir_bundle_response(self, parsed_data: HippoData, **kwargs) -> Union[FHIRBundle, FHIROperationOutcome]:
        """Convert parsed patient search data to a FHIR Bundle of Patient resources."""
        http_request = kwargs.get('http_request', self.request)
        
        try:
            if parsed_data.get("status") == "error":
                return FHIROperationOutcome.from_error(
                    message=parsed_data.get("message", "Error in parsed patient search data"),
                    code="processing",
                    severity="error"
                )

            # Check if there are patients in response
            patients = parsed_data.get('patients') or []
            if patients:
                response = FHIRBundle(
                    type="searchset",
                    total=len(patients)
                )

                for p in patients:
                    patient_resource = FHIRPatient(id=p['id'])
                    patient_resource['name'] = [{"use": "official", "text": p['name']}]
                    if p.get('gender'):
                        patient_resource['gender'] = p['gender']
                    if p.get('birth_date'):
                        patient_resource['birthDate'] = p['birth_date']
                    # Expose patient id as identifier so frontend can display it
                    identifiers = [{"system": "http://hipocrate/fhir/NamingSystem/patient-id", "value": p['id']}]
                    # Derive CNP from patient ID if it looks like a CNP (13 digits starting with 1-9)
                    if re.match(r'^[1-9]\d{12}$', p['id']) and parse_cnp(p['id']).get('valid'):
                        base_url = f"{http_request.scheme}://{http_request.host}" if http_request else "http://hipocrate"
                        identifiers.append({"system": f"{base_url}/fhir/NamingSystem/patient-cnp", "value": p['id']})
                    patient_resource['identifier'] = identifiers
                    response.append_entry(resource=patient_resource)

                return response
            else:
                return FHIROperationOutcome.from_error(
                    message="No patients found for the specified search criteria",
                    code="not-found",
                    severity="information"
                )

        except Exception as e:
            logger.error(f"Error converting patient search data to FHIR FHIRBundle: {e}")
            return FHIROperationOutcome.from_exception(e, code="exception")


class HippoClientServiceRequest(HippoClient):
    """Specialized client for service request related operations in the Hipocrate medical system.

    Handles retrieval and parsing of medical service requests including laboratory
    orders, imaging requests, and other medical service requisitions.
    """

    def __init__(self, service_url: Optional[str] = None, request: Optional[web.Request] = None):
        """Initialize the service request client."""
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/PARA/Printabile/buletinRecoltari.asp?id={id}"

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        """Parse a Hipocrate buletinRecoltari page into HippoData."""
        data = HippoData(status="success", message="")
        try:
            soup = BeautifulSoup(html_content, 'html.parser')

            data.store("request.id", kwargs.get('id'))

            # Laboratory name from TitluPrintabil heading
            lab_p = soup.find('p', class_='TitluPrintabil')
            if lab_p:
                data.store("request.laboratory", lab_p.get_text(strip=True))

            # Info table — labeled cells: LABEL:<br><b>VALUE</b>
            # Row 1: COD CERERE | NR FO | NUME PACIENT | CNP | VARSTA
            # Row 2: DIAGNOSTIC | SECTIA | URGENTA
            for row in soup.find_all('tr', class_='Rap_tr_class_generic_4'):
                for td in row.find_all('td'):
                    b = td.find('b')
                    if not b:
                        continue
                    raw = td.get_text(' ', strip=True).upper()
                    value = b.get_text(strip=True)
                    if 'COD CERERE' in raw:
                        data.store("request.code", value)
                    elif 'NR FO' in raw:
                        data.store("request.fo_number", value)
                    elif 'NUME PACIENT' in raw:
                        data.store("patient.name", value)
                    elif raw.startswith('CNP'):
                        data.store("patient.cnp", value)
                        parsed_cnp = parse_cnp(value)
                        if parsed_cnp.get('valid'):
                            data.store("patient.gender", parsed_cnp.get("gender"))
                            data.store("patient.date", parsed_cnp.get("birth_date"))
                            data.store("patient.age", parsed_cnp.get("age"))
                    elif 'VARSTA' in raw:
                        data.store("patient.age_text", value)
                    elif 'DIAGNOSTIC' in raw:
                        data.store("request.diagnosis", value)
                    elif raw.startswith('SECTIA') or (raw.startswith('SECT') and 'SECTIA' in raw):
                        data.store("request.section", value)
                    elif 'URGENTA' in raw:
                        data.store("request.is_urgent", value.upper() == 'DA')
                    elif 'COMENTARIILE MEDICULUI' in raw:
                        data.store("request.comment", value)

            # Header Antet paragraphs for physician, section, payment type, dates
            for p in soup.find_all('p', class_='Antet'):
                text = p.get_text(' ', strip=True)
                if 'MEDICUL:' in text:
                    # "SECTIA: CHIRURGIE I MEDICUL: H52047 DR. CARDONEANU ANCUTA (Spitalizare de zi)"
                    m = re.search(r'SECTIA:\s*(.+?)\s+MEDICUL:', text)
                    if m and not data.get("request.section"):
                        data.store("request.section", m.group(1).strip())
                    m = re.search(r'MEDICUL:\s*(.+?)(?=\s*\(|$)', text)
                    if m:
                        physician = m.group(1).strip()
                        data.store("request.physician", physician)
                        data.store("checkin.medic", physician)  # backward compat for fhir_response
                    m = re.search(r'\(([^)]+)\)', text)
                    if m:
                        data.store("request.payment_type", m.group(1).strip())
                if 'INREGISTRAT DE:' in text:
                    m = re.search(r'INREGISTRAT DE:\s*(.+?)\s+DATA SI ORA', text)
                    if m:
                        data.store("request.registered_by", m.group(1).strip())
                if 'DATA SI ORA CERERII:' in text:
                    m = re.search(r'DATA SI ORA CERERII:\s*(.+)', text)
                    if m:
                        dt = parse_date_time(m.group(1).strip())
                        data.store("request.date_time", dt.isoformat() if dt else m.group(1).strip())

            # Request barcode (also available in the div_barCode element)
            barcode_div = soup.find('div', class_='div_barCode')
            if barcode_div and not data.get("request.code"):
                data.store("request.code", barcode_div.get_text(strip=True))

            # Checkin ID from back link "…/files/checkin.asp?id=654546"
            back_link = soup.find('a', href=re.compile(r'checkin\.asp\?id=', re.I))
            if back_link:
                m = re.search(r'checkin\.asp\?id=(\d+)', back_link.get('href', ''), re.I)
                if m:
                    data.store("checkin.id", m.group(1))

            # Urgency fallback: pUrgenta class used in some page variants
            if data.get("request.is_urgent") is None:
                data.store("request.is_urgent", bool(soup.find('p', class_='pUrgenta')))

            # Studies: numbered rows (3+ cells, first cell is digit)
            studies = []
            seen_titles = set()
            for row in soup.find_all('tr'):
                cells = row.find_all('td')
                if len(cells) >= 3:
                    first = cells[0].get_text().strip()
                    if first and first.isdigit():
                        study_text = cells[1].get_text().strip()
                        if study_text and study_text not in seen_titles:
                            seen_titles.add(study_text)
                            study_type, region = identify_study_type_and_region(study_text)
                            studies.append({"id": first, "title": study_text, "type": study_type, "region": region})
            data.store_list("studies", studies)

            return data

        except Exception as e:
            logger.error(f"Error parsing service request data: {e}")
            data.set_error(str(e))
            return data


def _previous_year_for(kwargs) -> Optional[int]:
    """The year before dt's, when dt is on 1 January (the ±24 h window of
    narrow_by_dt crosses into it); else None."""
    try:
        d = datetime.fromisoformat(str(kwargs.get('dt') or '').replace('Z', '+00:00').replace(' ', 'T'))
    except ValueError:
        return None
    return d.year - 1 if (d.month, d.day) == (1, 1) else None


def narrow_by_dt(requests: list, dt: str) -> list:
    """The /fhir/ServiceRequest?dt= narrowing: requests within ±24 h of dt,
    the window halved while more than one is left. Raises ValueError for an
    unparsable dt. (Matching a study to its request is matching.py's job;
    this stays for the clients that call ?dt=.)"""
    # Strip tzinfo so comparison with naive stored datetimes works
    target_dt = datetime.fromisoformat(dt.replace('Z', '+00:00')).replace(tzinfo=None)
    hours_range = 24
    max_attempts = 10
    # A row whose date isn't a parsable ISO time can't be placed in the
    # window: skip it, don't fail the search.
    dated = []
    for req in requests:
        try:
            dated.append((datetime.fromisoformat(req["date_time"]), req))
        except (KeyError, ValueError, TypeError):
            continue
    previous = None
    for attempt in range(max_attempts):
        start_dt = target_dt - timedelta(hours=hours_range)
        end_dt = target_dt + timedelta(hours=hours_range)
        filtered = [req for when, req in dated if start_dt <= when <= end_dt]
        if len(filtered) == 1:
            return filtered
        if not filtered and previous:
            # Halving jumped from several straight to none: the last
            # non-empty set is the honest answer.
            return previous
        if len(filtered) > 1 and attempt < max_attempts - 1:
            previous = filtered
            hours_range = hours_range / 2
            continue
        return filtered
    return []


class HippoClientServiceRequestSearch(HippoClientServiceRequest):
    """Specialized client for patient search operations in the Hipocrate medical system.

    Handles searching for patients by various criteria including name, CNP (personal identification number),
    partial CNP, and patient code. Supports both single patient and multiple patient result parsing.
    """

    def __init__(self, service_url: Optional[str] = None, request: Optional[web.Request] = None):
        """Initialize the patient search client."""
        super().__init__(service_url=service_url, request=request)
        self.request_url_all = "/Pacient/analysesALL.asp?type=PA&pacid={pacid}"
        self.request_url_episode = "/Pacient/analysesEpisod.asp?pacid={pacid}"

    async def search(self, patient_id: str, **kwargs) -> HippoData:
        """Search for service requests by patient ID.

        Retrieves all service requests associated with a specific patient.
        If no type is specified, filters by year extracted from the 'dt' parameter.
        type may also be 'imaging' or 'lab' to fetch just that group of domains.

        Args:
            patient_id: Patient identifier
            **kwargs: Additional arguments (e.g., 'full' for complete data, 
                     'type' for filtering by request type, 'region' for filtering by region,
                     'dt' for filtering by date_time - year will be extracted from this)

        Returns:
            HippoData containing service requests or error information
        """      
        data = HippoData(status="success", message="")

        try:
            group = kwargs.get('type') if kwargs.get('type') in ('imaging', 'lab') else None
            if kwargs.get('type') and not group:
                domain = ANALYSIS_TYPES[kwargs['type']]['domain']
                year_suffix = ""
                if kwargs.get('year'):
                    # One year's list, without the dt narrowing (matching.py
                    # asks for each year its window touches).
                    year_suffix = f"&strAN={int(kwargs['year'])}"
                elif kwargs.get('dt'):
                    try:
                        dt_param = kwargs['dt']
                        dt_obj = datetime.fromisoformat(dt_param.replace('Z', '+00:00').replace(' ', 'T'))
                        year_suffix = f"&strAN={dt_obj.year}"
                    except (ValueError, TypeError):
                        pass
                request_url = self.request_url_episode + f"&strDomeniu={domain}{year_suffix}&NrPePag=100"
            elif kwargs.get('dt') and not group:
                dt_param = kwargs.get('dt')
                try:
                    dt_obj = datetime.fromisoformat(dt_param.replace('Z', '+00:00').replace(' ', 'T'))
                    year = dt_obj.year
                except (ValueError, TypeError):
                    year = datetime.now().year
                request_url = self.request_url_episode + f"&strAN={year}&NrPePag=100"
            else:
                # Fetch the imaging and/or lab domains in parallel and merge
                # (type=imaging / type=lab restrict to one group; the lab
                # domains are the slow ones, so the Imaging tab skips them)
                imaging_types = [t for t, v in ANALYSIS_TYPES.items() if v['domain'] != 0]
                # (type_tag, domain_id) — imaging types use their slug; lab domains all map to 'lab'
                fetch_specs = []
                if group != 'lab':
                    fetch_specs += [(t, ANALYSIS_TYPES[t]['domain']) for t in imaging_types]
                if group != 'imaging':
                    fetch_specs += [('lab', d) for d in LAB_DOMAINS]
                urls = [_format_request_url(self.request_url_episode + f"&strDomeniu={domain_id}&NrPePag=100", pacid=patient_id)
                        for _type_tag, domain_id in fetch_specs]
                # One domain at a time: Hipocrate serves a session's requests
                # serially anyway, so firing them all at once only makes every
                # other request of the user queue behind the whole batch.
                # Cache prefill (background) additionally yields to the user's
                # foreground requests before each domain.
                results = []
                for url in urls:
                    if kwargs.get('background'):
                        await kwargs['background']()
                    results.append(await self.get_page(url))
                merged = HippoData(status="success", message="")
                seen_ids = set()
                all_requests = []
                for (type_tag, _domain_id), (html, err) in zip(fetch_specs, results):
                    if err or not html:
                        continue
                    parsed = self.parse_data(html)
                    if parsed.get('patient') and not merged.get('patient'):
                        merged['patient'] = parsed['patient']
                    for req in parsed.get('requests', []):
                        if req['id'] not in seen_ids:
                            seen_ids.add(req['id'])
                            # Lab domains override whatever type the barcode parser detected
                            if type_tag == 'lab':
                                req['type'] = 'lab'
                            all_requests.append(req)
                all_requests.sort(key=lambda r: r.get('date_time', ''), reverse=True)
                # For lab requests only: keep the current episode (within 90 days of
                # the most recent lab result). Imaging requests are kept in full —
                # the patient's imaging history is always relevant regardless of episode.
                lab_requests = [r for r in all_requests if r.get('type') == 'lab']
                imaging_requests = [r for r in all_requests if r.get('type') != 'lab']
                if lab_requests:
                    max_dt_str = lab_requests[0].get('date_time', '')
                    if max_dt_str:
                        try:
                            max_dt = datetime.fromisoformat(max_dt_str)
                            cutoff = (max_dt - timedelta(days=90)).strftime('%Y-%m-%d %H:%M')
                            lab_requests = [r for r in lab_requests if r.get('date_time', '') >= cutoff]
                        except ValueError:
                            pass
                all_requests = sorted(
                    imaging_requests + lab_requests,
                    key=lambda r: r.get('date_time', ''),
                    reverse=True,
                )
                merged['requests'] = all_requests
                return merged

            url = _format_request_url(request_url, pacid=patient_id)

            response_text, error_message = await self.get_page(url)

            if error_message:
                data.set_error(error_message)
                return data

            prev_year = _previous_year_for(kwargs) if kwargs.get('type') and not kwargs.get('year') else None
            if prev_year:
                # dt in the first day of January: its ±24 h window reaches
                # into last year's list, which strAN=<year> leaves out.
                no_dt = {k: v for k, v in kwargs.items() if k != 'dt'}
                parsed = self.parse_data(response_text, **no_dt)
                prev_url = _format_request_url(request_url.replace(f"&strAN={prev_year + 1}", f"&strAN={prev_year}"),
                                               pacid=patient_id)
                prev_text, prev_err = await self.get_page(prev_url)
                if not prev_err and prev_text and parsed.get("status") != "error":
                    seen = {r['id'] for r in parsed.get('requests') or []}
                    more = [r for r in self.parse_data(prev_text, **no_dt).get('requests') or [] if r['id'] not in seen]
                    rows = (parsed.get('requests') or []) + more
                    try:
                        rows = narrow_by_dt(rows, kwargs['dt'])
                    except (ValueError, TypeError):
                        pass
                    parsed.store_list('requests', rows)
                    return parsed

            return self.parse_data(response_text, **kwargs)

        except Exception as e:
            data.set_error(f"Data retrieval failed: {str(e)}")
            return data

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        """Parse a Hipocrate service request page into HippoData."""
        data = HippoData(status="success", message="")

        try:
            soup = BeautifulSoup(html_content, 'html.parser')

            if not self.is_expected_page(soup, 'Cereri de Laborator'):
                # Return empty list if not expected page
                data.set_error(f"Unexpected page for ServiceRequestSearch: {self.get_title(soup)}")
                logger.warning(f"{data['message']}: {self.get_error(soup)}")
                return data

            # Extract patient name and ID from the link
            patient_link = soup.find('a', href=re.compile(r'../Pacient/edit\.asp\?id='))
            if patient_link:
                data.store("patient.name", patient_link.get_text())
                data.store("patient.id", extract_id_from_link(patient_link))

            data.store("patient.cnp", extract_text_after_label(soup, r'CNP\s*:', 'tr'))
            if data.get("patient.cnp"):
                parsed_cnp = parse_cnp(data.get("patient.cnp"))
                if parsed_cnp.get("valid"):
                    data.store("patient.gender", parsed_cnp.get("gender"))
                    data.store("patient.date", parsed_cnp.get("birth_date"))
                    data.store("patient.age", parsed_cnp.get("age"))

            requests = []
            seen_ids = set()
            all_rows = soup.find_all('tr')
            # Compiled once outside the per-row loop below (was recompiled on
            # every row, of which there can be ~100 on a NrPePag=100 page).
            _recoltari_re = re.compile(r'buletinRecoltari\.asp\?id=(\d+)')
            _analize_re = re.compile(r'BuletinAnalize\.asp\?id=\d+&type=1')
            for row_idx, row in enumerate(all_rows):
                cells = row.find_all('td')
                if len(cells) != 8:
                    continue

                # Cell 0 contains buletinRecoltari link (request ID)
                recoltari_link = cells[0].find('a', href=_recoltari_re)
                if not recoltari_link:
                    continue
                request_id = re.search(r'buletinRecoltari\.asp\?id=(\d+)', recoltari_link['href'])
                if not request_id:
                    continue
                request_id = request_id.group(1)
                if request_id in seen_ids:
                    continue
                seen_ids.add(request_id)

                request = HippoData(id=request_id, type="unknown", regions=[])

                # Cell 1: "BARCODE - NNNN-type"
                cell1_text = cells[1].get_text(strip=True)
                type_match = re.search(r'\d{4}-(\w+)', cell1_text)
                if type_match:
                    extracted_type = type_match.group(1).lower()
                    if extracted_type in ANALYSIS_TYPES:
                        request.store("type", extracted_type)
                request.store("barcode", cell1_text.split(' - ')[0] if ' - ' in cell1_text else cell1_text)

                # Cell 2: checkup link
                request.store('checkup', extract_ids_from_links(cells[2], r'checkup\.asp\?cuid=(\d+)'))

                # Cell 3: date
                date_text = cells[3].get_text(strip=True)
                if date_text:
                    dt = parse_date_time(date_text)
                    if dt:
                        request.store("date_time", dt.isoformat())
                    else:
                        request.store("date_time", date_text)

                # Cell 4: priority
                request.store("is_urgent", "urgent" in cells[4].get_text().lower())

                # Cell 5: section code
                request.store("section", cells[5].get_text(strip=True))

                # Cell 6: doctor
                request.store("medic", cells[6].get_text(strip=True))

                # Check for BuletinAnalize link (results available)
                analize_link = cells[0].find('a', href=_analize_re)
                if analize_link:
                    result_id = re.search(r'BuletinAnalize\.asp\?id=(\d+)', analize_link['href'])
                    if result_id:
                        request.store("result_id", result_id.group(1))

                # Next 2-cell sibling row contains exam description
                try:
                    next_row = all_rows[row_idx + 1] if row_idx + 1 < len(all_rows) else None
                    if next_row:
                        next_cells = next_row.find_all('td')
                        if len(next_cells) == 2:
                            exams_text = next_cells[1].get_text(strip=True)
                            if exams_text:
                                regions = []
                                for exam in exams_text.split(';'):
                                    _, region = identify_study_type_and_region(exam)
                                    if region != 'unknown':
                                        regions.append(region)
                                if regions:
                                    request.store_list('regions', regions)
                except (IndexError, AttributeError, TypeError) as e:
                    # Narrowed from a blanket `except Exception`: everything in this
                    # block is defensive HTML navigation (length checks before
                    # indexing), so the realistic failure is an unexpected page
                    # shape, not a logic bug — which should propagate, not be
                    # swallowed as a per-request warning.
                    logger.warning(f"Error processing exam regions for request {request_id}: {e}")

                # Filter by type
                if kwargs.get('type') and kwargs['type'] != request.get('type'):
                    continue

                # Filter by region
                if kwargs.get('region') and kwargs['region'] not in request.get('regions', []):
                    continue

                requests.append(request)

            # Filter requests by date_time
            if kwargs.get('dt'):
                try:
                    requests = narrow_by_dt(requests, kwargs['dt'])
                except (ValueError, TypeError):
                    data.set_error(f"Invalid date_time format: {kwargs['dt']}")

            # Store the requests
            data.store_list('requests', requests)

        except Exception as e:
            logger.error(f"Error parsing service requests data: {e}")
            data.set_error(str(e))

        # Return the service requests
        return data

    def fhir_bundle_response(self, parsed_data: HippoData, **kwargs) -> Union[FHIRBundle, FHIROperationOutcome]:
        """Convert parsed service request HippoData to a FHIR Bundle of ServiceRequest resources."""
        http_request = kwargs.get('http_request', self.request)
        
        patient_id = kwargs.get('patient_id', '')
        
        try:
            if parsed_data.get("status") == "error":
                return FHIROperationOutcome.from_error(
                    message=parsed_data.get("message", "Error in parsed service request data"),
                    code="processing",
                    severity="error"
                )

            # Check if there are requests in response
            if 'requests' in parsed_data and len(parsed_data['requests']) > 0:
                # Convert multiple requests to FHIR FHIRBundle using the FHIRBundle class
                response = FHIRBundle(
                    type="searchset",
                    total=len(parsed_data['requests'])
                )

                for req in parsed_data['requests']:
                    # Create FHIR ServiceRequest using the FHIR class
                    fhir_service_request = FHIRServiceRequest(
                        id=req["id"],
                        # The list page has no status text: a linked result
                        # (BuletinAnalize) means the request was completed.
                        status="completed" if req.get("result_id") else "active",
                        intent="order",
                        priority="urgent" if req.get("is_urgent") else "routine"
                    )
                    
                    # Add subject reference
                    fhir_service_request["subject"] = FHIRReference(
                        reference=f"Patient/{patient_id}"
                    )
                    
                    # Add code
                    request_type = req["type"]
                    if request_type in ANALYSIS_TYPES:
                        code_display = ANALYSIS_TYPES[request_type]["display"]
                        code_definition = ANALYSIS_TYPES[request_type]["definition"]
                    else:
                        code_display = request_type
                        code_definition = request_type
                    
                    fhir_service_request["code"] = FHIRCodeableConcept(
                        coding=[{
                            "system": f"{http_request.scheme}://{http_request.host}/fhir/CodeSystem/analysis-types" if http_request else "http://example.com/fhir/CodeSystem/analysis-types",
                            "code": request_type,
                            "display": code_display
                        }],
                        text=code_definition
                    )
                    
                    # Add effective date_time if available
                    if req.get("date_time"):
                        fhir_service_request["authoredOn"] = req["date_time"]

                    # Add ordering physician
                    if req.get("medic"):
                        fhir_service_request["requester"] = FHIRReference(display=req["medic"])

                    # Add region information if available
                    if req.get("regions"):
                        fhir_service_request["bodySite"] = []
                        for region in req["regions"]:
                            fhir_service_request["bodySite"].append({
                                "text": region
                            })
                    
                    # Append the entry to the bundle
                    response.append_entry(resource=fhir_service_request)
                
                return response
            else:
                # Create FHIROperationOutcome for no requests found
                return FHIROperationOutcome.from_error(
                    message="No service requests found for the specified patient",
                    code="not-found",
                    severity="information"
                )

        except Exception as e:
            logger.error(f"Error converting service request data to FHIR FHIRBundle: {e}")
            return FHIROperationOutcome.from_exception(e, code="exception")


def _parse_buletin_header(soup, data: HippoData) -> None:
    """Parse the shared header of BuletinAnalize pages (type=1, type=2, type=3).

    Row 1 cell 1: "BULETIN ... Data si ora recoltarii: <date>"
    Row 1 cell 2: "Nr.Reg.<id>Cod cerere:<barcode>..."
    Row 2 cell 0: "NUME:<name>CNP:<cnp>..."
    Row 2 cell 1: "...COD PACIENT:<id>Urgenta:<urgency>SEX:<sex>"
    Row 2 cell 2: "SECTIE:<section>MEDIC:<medic>"
    """
    rows = soup.find_all('tr')
    if len(rows) < 3:
        return

    def extract_field(text, label, stop_labels=None):
        pattern = re.escape(label)
        m = re.search(pattern + r'(.*?)(?=' + '|'.join(re.escape(s) for s in (stop_labels or [])) + r'|$)', text, re.DOTALL)
        return m.group(1).strip() if m else None

    # Each field group below is parsed independently: BeautifulSoup/regex
    # calls here are already defensively guarded (length checks, `if m:`
    # before `.group()`), so the only realistic failure mode is an
    # unexpected HTML shape (a missing cell, a non-Tag node) surfacing as
    # IndexError/AttributeError/TypeError. Catching only those — instead of
    # a single blanket `except Exception` around the whole function — means
    # a genuine bug (e.g. a NameError from a future edit) propagates and
    # gets noticed, and a malformed one group (say, the footer note) can't
    # silently wipe out already-extracted patient name/CNP/gender/etc.
    _EXPECTED_HTML_ERRORS = (IndexError, AttributeError, TypeError)

    row1_cells = rows[1].find_all('td') if len(rows) > 1 else []
    # The patient row is normally rows[2], but some pages (e.g. ultrasound
    # buletins) carry an extra leading wrapper row that shifts it to rows[3],
    # leaving name/CNP unparsed. Locate it by content ("NUME:" in the first
    # of three direct cells); fall back to the fixed position otherwise.
    row2_cells = next(
        (tds for r in rows
         if len(tds := r.find_all('td', recursive=False)) >= 3
         and tds[0].get_text(strip=True).startswith('NUME:')),
        None)
    if row2_cells is None:
        row2_cells = rows[2].find_all('td') if len(rows) > 2 else []

    # Date and barcode from page header
    try:
        page_text = soup.get_text(' ')
        header_html = str(soup)
        date_m = re.search(r'Data si ora recoltarii setului de analize:\s*(.*?)(?:Data si ora|$)', page_text)
        if date_m:
            dt = parse_date_time(date_m.group(1).strip())
            data.store("request.date_time", dt.isoformat() if dt else date_m.group(1).strip())
        # Barcode: "Cod cerere: <b>CODE</b>" in raw HTML
        barcode_m = re.search(r'Cod cerere:?\s*<[^>]*>([^<]+)<', header_html)
        if not barcode_m:
            barcode_m = re.search(r'Cod cerere:([A-Z0-9]+)', page_text)
        if barcode_m:
            data.store("request.barcode", barcode_m.group(1).strip())
    except _EXPECTED_HTML_ERRORS as e:
        logger.warning(f"Error parsing buletin header date/barcode: {e}")

    if len(row2_cells) >= 3:
        # Patient name/CNP/birth_date/age (row2 cell 0)
        try:
            cell0 = row2_cells[0].get_text(strip=True)
            name_m = re.search(r'NUME:(.*?)(?:CNP:|$)', cell0)
            if name_m:
                data.store("patient.name", name_m.group(1).strip())
            cnp_m = re.search(r'CNP:(\d+)', cell0)
            parsed = None
            if cnp_m:
                cnp = cnp_m.group(1)
                data.store("patient.cnp", cnp)
                parsed = parse_cnp(cnp)
                data.store("patient.birth_date", parsed.get("birth_date"))
                data.store("patient.age", parsed.get("age"))
        except _EXPECTED_HTML_ERRORS as e:
            logger.warning(f"Error parsing buletin header patient identity: {e}")
            cnp_m = None
            parsed = None

        # Patient id/urgency/gender (row2 cell 1)
        try:
            cell1 = row2_cells[1].get_text(strip=True)
            pid_m = re.search(r'COD PACIENT:(\d+)', cell1)
            if pid_m:
                data.store("patient.id", pid_m.group(1))
            data.store("request.is_urgent", bool(re.search(r'Urgenta:DA', cell1)))

            sex_m = re.search(r'SEX:\s*([MF])', cell1, re.IGNORECASE)
            if sex_m:
                data.store("patient.gender", "male" if sex_m.group(1).upper() == "M" else "female")
            elif cnp_m and parsed and parsed.get("valid"):
                data.store("patient.gender", parsed.get("gender"))
        except _EXPECTED_HTML_ERRORS as e:
            logger.warning(f"Error parsing buletin header patient id/urgency/gender: {e}")

        # Section/ordering physician (row2 cell 2)
        try:
            cell2 = row2_cells[2].get_text(strip=True)
            section_m = re.search(r'SECTIE:(.*?)(?:MEDIC:|$)', cell2)
            if section_m:
                data.store("request.section", section_m.group(1).strip())
            medic_m = re.search(r'MEDIC:(.*?)$', cell2)
            if medic_m:
                data.store("checkin.medic", medic_m.group(1).strip())
        except _EXPECTED_HTML_ERRORS as e:
            logger.warning(f"Error parsing buletin header section/medic: {e}")

    # Clinical indication: "INFO SUPLIMENTAR: ..." footer note (p.NoteSubsol)
    try:
        for note_p in soup.find_all('p', class_='NoteSubsol'):
            note_text = note_p.get_text(' ', strip=True)
            info_m = re.match(r'INFO SUPLIMENTAR:\s*(.+)', note_text, re.IGNORECASE | re.DOTALL)
            if info_m:
                data.store("request.clinical_comments", info_m.group(1))
                break
    except _EXPECTED_HTML_ERRORS as e:
        logger.warning(f"Error parsing buletin header clinical indication: {e}")


def _parse_narrative_studies(soup: BeautifulSoup) -> list:
    """Parse the narrative/radiology BuletinAnalize layout (Rap_table_class_generic).

    Used for free-text results (imaging, and narrative-style lab buletins) as opposed
    to the tabular lab layout with DENUMIRE ANALIZA/REZULTAT/reference-range columns.
    One Rap_table_class_generic per result group:
      thead first Rap_tr_class_generic_2 row → section/modality label.
      tbody Rap_tr_class_generic_1 rows → one study per row, 2 cells:
        cell[0]: study name in <b> (strip nested <i>/<span>/<br>)
        cell[1]: result text (apply markdown conversion)
      tfoot Rap_tr_class_generic_3 row → validation info (shared per table)
    """
    studies = []
    seen = set()

    for table in soup.find_all('table', class_='Rap_table_class_generic'):
        body_rows = table.find_all('tr', class_='Rap_tr_class_generic_1')
        if not body_rows:
            continue  # skip footer/metadata tables

        # Section label from first thead row
        section_name = ''
        thead_row = table.find('tr', class_='Rap_tr_class_generic_2')
        if thead_row:
            b = thead_row.find('b')
            if b:
                section_name = b.get_text(strip=True)

        # Validation shared across all studies in this table
        validation_raw = ''
        tfoot_row = table.find('tr', class_='Rap_tr_class_generic_3')
        if tfoot_row:
            validation_raw = tfoot_row.get_text(' ', strip=True)
        date_m = re.search(r'(\d{2}\s+\w+\s+\d{4}(?:\s+\d{2}:\d{2})?|\d{2}/\d{2}/\d{4}(?:\s+\d{2}:\d{2})?)', validation_raw)
        dt = parse_date_time(date_m.group(1)) if date_m else None
        validator_m = re.search(r'Validat de:\s*(.*?)(?:\s+Parafa:|$)', validation_raw)
        validator = validator_m.group(1).strip() if validator_m else None

        for row in body_rows:
            cells = row.find_all('td')
            if len(cells) < 2:
                continue

            # Study name: first <b> in name cell; strip <i>, <span>, <br>
            name_cell = cells[0]
            b_tag = name_cell.find('b')
            if b_tag:
                for tag in b_tag.find_all(['i', 'em', 'span']):
                    tag.decompose()
                for br in b_tag.find_all('br'):
                    br.replace_with('\n')
                study_name = b_tag.get_text('\n').split('\n')[0].strip()
                study_name = re.sub(r'\s*Rezultat.*$', '', study_name, flags=re.IGNORECASE).strip()
            else:
                study_name = name_cell.get_text(strip=True)

            if not study_name or study_name in seen:
                continue
            seen.add(study_name)

            # Result text: second cell with markdown conversion.
            # IMPORTANT: process <br> first — html.parser nests following
            # elements as children of unclosed <br>, so extract them out
            # before replacing to avoid silently dropping content.
            result_cell = cells[1]
            for br in result_cell.find_all('br'):
                for child in list(br.children):
                    br.insert_before(child)
                br.replace_with('\n')
            # insert_before (not just after) so the boundary before the first
            # p/div — Hipocrate's unwrapped first paragraph — isn't lost; there's
            # no preceding tag to hang an insert_after('\n\n') off of for that one.
            for p in result_cell.find_all('p'):
                p.insert_before('\n\n')
                p.unwrap()
            for div in result_cell.find_all('div'):
                div.insert_before('\n\n')
                div.unwrap()
            for tag in result_cell.find_all(['b', 'strong']):
                if tag.get_text(strip=True):
                    tag.insert_before('**')
                    tag.insert_after('**')
                tag.unwrap()
            for tag in result_cell.find_all(['i', 'em']):
                if tag.get_text(strip=True):
                    tag.insert_before('*')
                    tag.insert_after('*')
                tag.unwrap()
            for tag in result_cell.find_all('u'):
                if tag.get_text(strip=True):
                    tag.insert_before('*')
                    tag.insert_after('*')
                tag.unwrap()
            raw = result_cell.get_text()
            raw = raw.replace('\xa0', ' ')
            raw = re.sub(r'\*{4,}', '***', raw)
            raw = re.sub(r'[ \t]+', ' ', raw)
            raw = re.sub(r'\n{3,}', '\n\n', raw)
            result_text = raw.strip()

            study_type, region = identify_study_type_and_region(study_name)
            studies.append({
                "title": study_name,
                "section": section_name,
                "result": result_text,
                "type": study_type,
                "region": region,
                "validation_date": dt.isoformat() if dt else None,
                "validator": validator,
            })

    return studies


_SEARCH_MODALITY = {'irm': 'MR', 'ct': 'CT', 'eco': 'US', 'radio': 'CR', 'rads': 'CR'}


def _iso_day(value: Optional[str]) -> Optional[str]:
    """'2026-03-02T…' or 'DD/MM/YYYY …' → 'YYYY-MM-DD', None if neither."""
    if not value:
        return None
    m = re.match(r'(\d{4}-\d{2}-\d{2})', value)
    if m:
        return m.group(1)
    m = re.match(r'(\d{2})/(\d{2})/(\d{4})', value)
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else None


_SEARCH_IDENTIFIER_FIELDS = {
    'name': 'patient.name', 'family-name': 'patient.family_name', 'given-name': 'patient.given_name',
    'cnp': 'patient.cnp', 'birth-date': 'patient.birth_date', 'address': 'patient.address',
    'city': 'patient.city', 'phone': 'patient.phone', 'email': 'patient.email',
    'insurance-number': 'patient.insurance_number', 'fo-number': 'checkout.fo_number',
    'barcode': 'request.barcode',
}


def search_identifiers(parsed: dict) -> dict:
    """Everything the parsed page knows that names the patient (for the
    consumer's de-identification). Relatives and employer are not on these pages."""
    out = {}
    for label, key in _SEARCH_IDENTIFIER_FIELDS.items():
        v = parsed.get(key)
        if v and str(v).strip():
            out[label] = str(v).strip()
    return out


def search_meta_imaging(parsed: dict) -> dict:
    """Search-index metadata of a parsed imaging study (see search.py). Final
    only once Hipocrate shows a validation date on a non-empty result."""
    studies = [s for s in parsed.get("studies") or [] if s.get("result")]
    first = studies[0] if studies else {}
    return {
        'doc_date': _iso_day(first.get("validation_date")) or _iso_day(parsed.get("request.date_time")),
        'modality': _SEARCH_MODALITY.get(first.get("type", ""), 'OT'),
        'title': "; ".join(s["title"] for s in studies if s.get("title")) or None,
        'status': 'final' if any(s.get("validation_date") for s in studies) else 'draft',
        'identifiers': search_identifiers(parsed),
    }


def search_meta_checkout(parsed: dict) -> dict:
    """Search-index metadata of a parsed discharge summary."""
    return {'doc_date': _iso_day(parsed.get("checkout.date_time")), 'status': 'final',
            'identifiers': search_identifiers(parsed)}


async def _attach_request_state(client, parsed_data, **kwargs) -> None:
    """Copy the request page's workflow state (status text, cancellation,
    performed-at) onto parsed_data. The request page (HippoClientCerere, same id)
    is the only place that has it; it is cached normally once performed/cancelled.
    Its request date (strRequestedDate + Hour, the date the patient's request
    list shows) comes along as `request.requested_at`.
    """
    try:
        cerere = await HippoClientCerere(client.service_url, client.request).fetch_and_parse(**kwargs)
        if cerere.get("status") != "error":
            for key in ("request.status_text", "cancelled", "performed_at"):
                if cerere.get(key):
                    parsed_data.store(key, cerere.get(key))
            if cerere.get("request.date_time"):
                parsed_data.store("request.requested_at", cerere.get("request.date_time"))
    except Exception as e:
        logger.warning(f"Could not fetch request page for request state: {e}")


def _use_requested_date(parsed_data) -> None:
    """request.date_time = the date the request was made, as the patient's request
    list and cerere.asp give it. The form's own "Data solicitarii" moves when the
    exam is performed (request 1803321: requested 04/12 08:47, performed 11/12 11:06,
    form dated 11/12 11:07); it is kept as request.form_date_time."""
    requested = parsed_data.get("request.requested_at")
    if not requested:
        return
    form_date = parsed_data.get("request.date_time")
    if form_date and form_date != requested:
        parsed_data.store("request.form_date_time", form_date)
    parsed_data.store("request.date_time", requested)


def _iso_minutes(text: str) -> str:
    """'2026-12-11 11:06' -> '2026-12-11T11:06' (FHIR dateTime, as the schedule emits)."""
    return (text or "").strip().replace(" ", "T")


def _request_status(parsed_data) -> str:
    """FHIR ServiceRequest.status from attached request state, via the schedule's
    mapping. Imaging requests carry no status text, so when it is unknown the
    performed date decides: performed → completed, else active."""
    if parsed_data.get("cancelled"):
        return "revoked"
    performed = bool(parsed_data.get("performed_at"))
    state = parsed_data.get("report.state")
    if state == "validated":
        return "ended"          # Terminată
    if state in ("written", "partial"):
        return "completed"      # Completată
    status = HippoClientSchedule._fhir_status(parsed_data.get("request.status_text") or "", performed)
    if status == "unknown":
        status = "completed" if performed else "active"
    return status


def _validated_flags(studies):
    """Per study with result text: validated? Lab parsing attaches "Validat de"
    only to the last study of a section, so a validated section validates all
    its studies. Returns [(study, validated)]."""
    with_result = [s for s in studies if isinstance(s, dict) and s.get("result")]
    ok_sections = {s.get("section") for s in with_result
                   if s.get("section") and (s.get("validator") or s.get("validation_date"))}
    return [(s, bool(s.get("validator") or s.get("validation_date") or s.get("section") in ok_sections))
            for s in with_result]


class HippoClientImagingStudy(HippoClient):
    """Specialized client for imaging study related operations in the Hipocrate medical system.

    Handles retrieval and parsing of medical imaging studies including radiology,
    ultrasound, CT, and MRI examination requests and results.
    """

    def __init__(self, service_url: Optional[str] = None, request: Optional[web.Request] = None):
        """Initialize the service request client."""
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/PARA/Printabile/BuletinAnalize.asp?id={id}&type=3&IdP=1"

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        """Parse a BuletinAnalize type=3 (radiology/imaging) page into HippoData."""
        data = HippoData(status="success", message="")

        try:
            soup = BeautifulSoup(html_content, 'html.parser')

            if not self.is_expected_page(soup, 'BULETIN ANALIZE MEDICALE'):
                data.set_error(f"Unexpected page for ImagingStudy: {self.get_title(soup)}")
                logger.warning(f"{data['message']}: {self.get_error(soup)}")
                return data

            # Parse shared header (patient, request date, barcode, medic, section)
            _parse_buletin_header(soup, data)

            # Type=3 layout: narrative/radiology Rap_table_class_generic tables.
            studies = _parse_narrative_studies(soup)

            data.store_list("studies", studies)

            return data

        except Exception as e:
            logger.error(f"Error parsing imaging study data: {e}")
            return HippoData(status="error", message=str(e))

    async def fetch_and_parse(self, *args, **kwargs) -> HippoData:
        """Fetch and parse an imaging study, evicting the cache if all results are empty.

        An empty result text means the report has not been filled yet in Hipocrate.
        Caching that response would prevent the next request from picking up real data.
        """
        parsed_data = await super().fetch_and_parse(*args, **kwargs)
        if parsed_data.get("status") != "error":
            await _attach_request_state(self, parsed_data, **kwargs)
            studies = parsed_data.get("studies") or []
            all_empty = all(not s.get("result") for s in studies) if studies else True
            if all_empty:
                url = _format_request_url(self.request_url, **kwargs)
                await self.cache_demote(self.get_full_url(url))
                logger.debug(f"Evicted empty imaging study from cache: {url}")
            else:
                # Single choke point for both /api/study/{id} and
                # /fhir/ImagingStudy/{id} (the route the frontend actually
                # uses) — both construct this same client. See search.py.
                text = "\n\n".join(s.get("result") for s in studies if s.get("result"))
                search.schedule_index(
                    "imaging", str(kwargs.get("id", "")),
                    parsed_data.get("patient.cnp"), parsed_data.get("patient.name"), text,
                    search_meta_imaging(parsed_data))
        return parsed_data

    def fhir_response(self, parsed_data: HippoData, **kwargs) -> Union[FHIRImagingStudy, FHIROperationOutcome]:
        """Convert parsed imaging study HippoData to a FHIR ImagingStudy resource."""
        http_request = kwargs.get('http_request', self.request)
        
        study_id = kwargs.get('id', '')
        
        try:
            if parsed_data.get("status") == "error":
                return FHIROperationOutcome.from_error(
                    message=parsed_data.get("message", "Error in parsed imaging study data"),
                    code="processing",
                    severity="error"
                )

            # Create FHIR ImagingStudy resource using the FHIR class
            # registered = not performed; cancelled / entered-in-error follow the
            # request; available once performed (same rules as DiagnosticReport).
            dr_status = _diagnostic_report_status(parsed_data)
            img_status = dr_status if dr_status in ("registered", "cancelled", "entered-in-error") else "available"
            fhir_imaging_study = FHIRImagingStudy(
                id=study_id,
                status=img_status,
                subject={
                    "reference": f"Patient/{parsed_data.get('patient.id', '')}"
                }
            )

            # Add basedOn reference if available
            if study_id:
                fhir_imaging_study["basedOn"] = [{
                    "reference": f"ServiceRequest/{study_id}"
                }]

            # Add started date_time if available
            # ImagingStudy.started = when the study began: performed_at once
            # known, else the request date; omitted while registered/cancelled.
            started = (parsed_data.get("performed_at") or "").replace(" ", "T") or parsed_data.get("request.date_time")
            if started and img_status == "available":
                fhir_imaging_study["started"] = started

            # Add modality if available in studies
            studies = parsed_data.get("studies", [])
            if studies and isinstance(studies[0], dict):
                mod_code, mod_display = DICOM_MODALITY.get(
                    studies[0].get("type", "").lower(), DICOM_MODALITY["other"]
                )
                fhir_imaging_study["modality"] = [{
                    "system": "http://dicom.nema.org/resources/ontology/DCM",
                    "code": mod_code,
                    "display": mod_display
                }]

            identifiers = []
            if parsed_data.get("patient.name"):
                identifiers.append({
                    "system": f"{http_request.scheme}://{http_request.host}/fhir/NamingSystem/patient-name" if http_request else "http://example.com/fhir/NamingSystem/patient-name",
                    "value": parsed_data.get("patient.name")
                })

            if parsed_data.get("patient.cnp"):
                identifiers.append({
                    "system": f"{http_request.scheme}://{http_request.host}/fhir/NamingSystem/patient-cnp" if http_request else "http://example.com/fhir/NamingSystem/patient-cnp",
                    "value": parsed_data.get("patient.cnp")
                })

            if identifiers:
                fhir_imaging_study["identifier"] = identifiers

            # Add description from first study
            if studies and len(studies) > 0 and isinstance(studies[0], dict):
                fhir_imaging_study["description"] = studies[0].get("title", "Imaging Study")

            # Add performer: use validator from first study, fall back to requesting medic
            validator = studies[0].get("validator") if studies and isinstance(studies[0], dict) else None
            performer_name = validator or parsed_data.get("checkin.medic")
            if performer_name:
                fhir_imaging_study["performer"] = [{"actor": {"display": performer_name}}]

            # Add referrer if requesting medic is available
            if parsed_data.get("checkin.medic"):
                fhir_imaging_study["referrer"] = {
                    "display": parsed_data.get("checkin.medic")
                }

            # Add series for each study
            series_list = []
            if studies:
                for i, study in enumerate(studies):
                    if not isinstance(study, dict):
                        continue
                        
                    series = {
                        "uid": f"urn:oid:1.2.840.99999999.1.{study_id}.{i+1}",
                        "number": i+1,
                        "modality": {
                            "system": "http://dicom.nema.org/resources/ontology/DCM",
                            "code": "OT",  # Other
                            "display": "Other"
                        },
                        "description": study.get("title", "Imaging Study")
                    }
                    
                    # Add started date_time if available
                    if started and img_status == "available":
                        series["started"] = started
                    
                    # Use the study modality for the series if available
                    s_code, s_display = DICOM_MODALITY.get(
                        study.get("type", "").lower(), DICOM_MODALITY["other"]
                    )
                    series["modality"] = {
                        "system": "http://dicom.nema.org/resources/ontology/DCM",
                        "code": s_code,
                        "display": s_display
                    }

                    region = study.get("region")
                    if region and region != "unknown":
                        series["bodySite"] = {"display": region.replace("_", " ").title()}

                    series_list.append(series)

            if series_list:
                fhir_imaging_study["series"] = series_list

            # Add reason for study if diagnosis is available
            if parsed_data.get("checkin.diagnosis"):
                fhir_imaging_study["reason"] = [
                    {
                        "text": parsed_data.get("checkin.diagnosis")
                    }
                ]

            # Add notes: clinical justification (category=clinical-indication) + per-study results
            notes = []
            if parsed_data.get("request.justification"):
                notes.append({
                    "text": parsed_data.get("request.justification"),
                    "category": [{"text": "clinical-indication"}]
                })
            for study in (studies or []):
                if isinstance(study, dict) and study.get("result"):
                    notes.append({"text": study["result"]})
            if notes:
                fhir_imaging_study["note"] = notes

            return fhir_imaging_study

        except Exception as e:
            logger.error(f"Error converting imaging study data to FHIR: {e}")
            return FHIROperationOutcome.from_exception(e, code="exception")


# ServiceRequest status (the schedule's vocabulary, HippoClientSchedule._fhir_status)
# → FHIR DiagnosticReport.status. Not sent/In lab → registered; In progress →
# preliminary; Completed (written, not validated) → preliminary; Finished (validated) → final; No analyses → entered-in-error;
# Cancelled → cancelled. 'unknown' (None) falls back to content.
_DR_FROM_SR = {
    'on-hold':          'registered',
    'draft':            'registered',
    'active':           'preliminary',
    'completed':        'preliminary',   # Completată: written, not validated
    'ended':            'final',         # Terminată: validated
    'revoked':          'cancelled',
    'entered-in-error': 'entered-in-error',
}
_DR_NO_EFFECTIVE = ('registered', 'cancelled', 'entered-in-error')


def _diagnostic_report_status(parsed_data) -> str:
    """FHIR DiagnosticReport.status for a parsed report, synced with the schedule.

    Schedule vocabulary: Completată = written, not validated (preliminary);
    Terminată = validated (final).

    1. cancelled (banner included) / entered-in-error ("fara analize") win.
    2. Result text decides from validation evidence, because the per-request
       status text is unreliable for imaging (the request page can still say
       "Trimisa in laborator" after the report was validated): every study
       validated → final; some → partial; none (written) → preliminary.
       Lab parsing attaches "Validat de" to the last study of a section, so a
       validated section validates all its studies (_validated_flags).
    3. No result text: the request state via HippoClientSchedule._fhir_status
       (incl. In lab + performed → In progress) → registered, or preliminary
       once performed; 'in lucru(pv)' / "partial validata" → partial.
    """
    flags = _validated_flags(parsed_data.get("studies") or [])
    performed = bool(parsed_data.get("performed_at"))
    text = (parsed_data.get("request.status_text") or "").strip().lower()

    if parsed_data.get("cancelled"):
        return "cancelled"
    status = _DR_FROM_SR.get(HippoClientSchedule._fhir_status(text, performed))
    if status == "entered-in-error":
        return status
    if flags:
        validated = sum(1 for _, ok in flags if ok)
        if validated == len(flags):
            return "final"
        return "partial" if validated else "preliminary"
    if "partial validata" in text or text == "in lucru(pv)":
        return "partial"
    return "preliminary" if performed or status in ("preliminary", "partial", "final") else "registered"


class HippoClientDiagnosticReport(HippoClient):
    """Specialized client for diagnostic report related operations in the Hipocrate medical system.

    Handles retrieval and parsing of diagnostic reports including laboratory results,
    imaging study reports, and other diagnostic examination results.
    """

    def __init__(self, service_url: Optional[str] = None, request: Optional[web.Request] = None):
        """Initialize the service request client."""
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/PARA/Printabile/BuletinAnalize.asp?id={id}&type=1&IdP=1"

    async def fetch_and_parse(self, *args, **kwargs):
        """Fetch and parse a diagnostic report, evicting the cache if no study results found.

        An empty studies list means the report has not been filled yet in Hipocrate.
        Caching that response would prevent the next request from picking up the real data,
        so we evict the URL from cache when studies is empty.
        """
        parsed_data = await super().fetch_and_parse(*args, **kwargs)
        if parsed_data.get("status") != "error":
            await _attach_request_state(self, parsed_data, **kwargs)
            studies = parsed_data.get("studies") or []
            all_empty = all(not s.get("result") for s in studies) if studies else True
            if all_empty:
                url = _format_request_url(self.request_url, **kwargs)
                await self.cache_demote(self.get_full_url(url))
                logger.debug(f"Evicted empty diagnostic report from cache: {url}")
        return parsed_data

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        """Parse a BuletinAnalize type=1 (lab diagnostics) page into HippoData."""
        data = HippoData(status="success", message="")

        try:
            soup = BeautifulSoup(html_content, 'html.parser')

            if not self.is_expected_page(soup, 'BULETIN ANALIZE MEDICALE'):
                data.set_error(f"Unexpected page for DiagnosticReport: {self.get_title(soup)}")
                logger.warning(f"{data['message']}: {self.get_error(soup)}")
                return data

            # Parse shared header
            _parse_buletin_header(soup, data)

            # 3-cell data rows: cell0=analysis name, cell1=result, cell2=reference range
            # Section structure (1-cell rows):
            #   "HEMATOLOGIE (device) Starea probei: ..."  → section name (before DENUMIRE header)
            #   "HEMOLEUCOGRAMA (Tip proba: ...)"          → subcategory (after DENUMIRE header)
            #   "Validat de: ..."                          → validator (end of section)
            SKIP_3CELL = ('DENUMIRE ANALIZA', 'NUME:', 'Afisat de:', 'Spitalul ', 'SPITALUL ')
            studies = []
            seen = set()
            section_name = ""
            subcategory = ""
            pending_section = ""   # 1-cell row seen before a DENUMIRE header
            after_header = False   # True immediately after DENUMIRE header row
            for row in soup.find_all('tr'):
                cells = row.find_all('td')
                nc = len(cells)

                if nc == 1:
                    txt = cells[0].get_text(strip=True)
                    if not txt or txt.startswith('Afisat de:') or txt.startswith('Data tiparirii') or txt.startswith('Data eliberarii'):
                        continue
                    if txt.startswith('Validat de:'):
                        # Extract validator for the current section
                        vm = re.search(r'Validat de:\s*(.*?)(?:Parafa:|$)', txt)
                        if vm and studies:
                            # attach validator to last study in this section
                            validator = vm.group(1).strip()
                            for s in reversed(studies):
                                if s.get('section') == section_name:
                                    s['validator'] = validator
                                    break
                        after_header = False
                        pending_section = ""
                        subcategory = ""
                        continue
                    if after_header:
                        # First 1-cell after DENUMIRE header is the subcategory
                        subcategory = re.sub(r'\s*\(Tip proba:.*?\)|\s*\(Metoda de Lucru:.*?\)', '', txt).strip()
                        after_header = False
                    else:
                        # Section name comes before the DENUMIRE header
                        pending_section = re.sub(r'\s*\(.*?\)\s*Starea probei:.*$', '', txt).strip()
                    continue

                if nc == 12:
                    section_name = cells[1].get_text(strip=True)
                    after_header = True
                    subcategory = ""
                    continue

                if nc == 3:
                    cell0_text = cells[0].get_text(strip=True)
                    cell1_text = cells[1].get_text(strip=True)
                    if not cell0_text or any(cell0_text.startswith(p) for p in SKIP_3CELL):
                        if cell0_text == 'DENUMIRE ANALIZA':
                            # Column header — next 1-cell is subcategory
                            if pending_section:
                                section_name = pending_section
                                pending_section = ""
                            after_header = True
                            subcategory = ""
                        continue
                    if 'REZULTAT' == cell0_text or 'Data validare' in cell0_text or 'Data tiparirii' in cell1_text:
                        continue
                    analysis_name = re.sub(r'\s*\(Tip proba:.*?\)|\s*\(Metoda de Lucru:.*?\)|\s*\*.*$', '', cell0_text).strip()
                    reference = cells[2].get_text(strip=True)
                    if not analysis_name or analysis_name in seen:
                        continue
                    seen.add(analysis_name)
                    study_type, region = identify_study_type_and_region(analysis_name)
                    studies.append({
                        "title": analysis_name,
                        "result": cell1_text,
                        "reference": reference,
                        "section": section_name,
                        "subcategory": subcategory,
                        "type": study_type,
                        "region": region
                    })

            # type=1 buletins can also carry narrative/radiology-style results
            # (e.g. an X-ray text report) instead of tabular lab rows — the lab-row
            # loop above finds nothing for those, so fall back to the narrative parser.
            if not studies:
                studies = _parse_narrative_studies(soup)

            # H/L/N flag per numeric result vs. its reference range, so
            # consumers (lab tables) don't re-derive it.
            for study in studies:
                flag = _parse_observation_value(study.get("result", ""), study.get("reference", ""))[4]
                if flag:
                    study["flag"] = flag

            data.store_list("studies", studies)

            return data

        except Exception as e:
            logger.error(f"Error parsing diagnostic report data: {e}")
            return HippoData(status="error", message=str(e))

    def fhir_response(self, parsed_data: HippoData, **kwargs) -> Union[FHIRDiagnosticReport, FHIROperationOutcome]:
        """Convert parsed diagnostic report HippoData to a FHIR DiagnosticReport resource."""
        http_request = kwargs.get('http_request', self.request)
        
        report_id = kwargs.get('id', '')
        
        try:
            if parsed_data.get("status") == "error":
                return FHIROperationOutcome.from_error(
                    message=parsed_data.get("message", "Error in parsed diagnostic report data"),
                    code="processing",
                    severity="error"
                )

            report_status = _diagnostic_report_status(parsed_data)

            # Create FHIR DiagnosticReport resource using the FHIR class
            fhir_report = FHIRDiagnosticReport(
                id=report_id,
                status=report_status,
                code={
                    "coding": [
                        {
                            "system": f"{http_request.scheme}://{http_request.host}/fhir/CodeSystem/report-types" if http_request else "http://example.com/fhir/CodeSystem/report-types",
                            "code": "imaging-report",
                            "display": "Imaging Report"
                        }
                    ],
                    "text": "Diagnostic Report"
                },
                subject={
                    "reference": f"Patient/{parsed_data.get('patient.id', '')}"
                }
            )

            # Add basedOn reference to ServiceRequest if available
            if report_id:
                fhir_report["basedOn"] = [{
                    "reference": f"ServiceRequest/{report_id}"
                }]

            # Add effective date only once the exam was performed
            # performed_at (DataEfectuarii) is the real exam time — preferred over
            # the request/checkin fallbacks, which are only order/admission times.
            study_datetime = parsed_data.get("study.date_time") or (
                (parsed_data.get("performed_at") or "").replace(" ", "T") or None)
            if report_status in _DR_NO_EFFECTIVE:
                pass
            elif study_datetime:
                fhir_report["effectiveDateTime"] = study_datetime
            else:
                request_date_time = parsed_data.get("request.date_time")
                if request_date_time:
                    fhir_report["effectiveDateTime"] = request_date_time
                else:
                    # Try to get date_time from checkin if available
                    checkin_datetime = parsed_data.get("checkin.date_time")
                    if checkin_datetime:
                        fhir_report["effectiveDateTime"] = checkin_datetime

            # Add results if studies are available
            studies = parsed_data.get("studies")
            if studies:
                fhir_report["result"] = [
                    {
                        "reference": f"Observation/{report_id}"
                    }
                ]

                # Add presentedForm with study results
                fhir_report["presentedForm"] = []
                for study in studies:
                    if isinstance(study, dict) and study.get("result"):
                        _, _, low, high, flag = _parse_observation_value(
                            study.get("result", ""), study.get("reference", "")
                        )
                        entry = {
                            "contentType": "text/markdown",
                            "title":     study.get("title", ""),
                            "data":      study["result"],
                            "type":      study.get("type", ""),
                            "region":    study.get("region", ""),
                            "reference": study.get("reference", ""),
                            "section":   study.get("section", ""),
                            "validator": study.get("validator", ""),
                            "validation_date": study.get("validation_date", ""),
                        }
                        if flag:
                            entry["flag"] = flag
                        fhir_report["presentedForm"].append(entry)

            # Add extensions for additional data
            extensions = []

            # Add requester information
            requester = parsed_data.get("checkin.medic")
            if requester:
                extensions.append({
                    "url": f"{http_request.scheme}://{http_request.host}/fhir/StructureDefinition/diagnostic-report-requester" if http_request else "http://example.com/fhir/StructureDefinition/diagnostic-report-requester",
                    "valueString": requester
                })

            # Add admission ID if available
            admission_id = parsed_data.get("checkin.id")
            if admission_id:
                extensions.append({
                    "url": f"{http_request.scheme}://{http_request.host}/fhir/StructureDefinition/diagnostic-report-encounter" if http_request else "http://example.com/fhir/StructureDefinition/diagnostic-report-encounter",
                    "valueString": admission_id if not isinstance(admission_id, list) else admission_id[0] if len(admission_id) > 0 else ""
                })

            # Add barcode if available
            barcode = parsed_data.get("request.barcode")
            if barcode:
                extensions.append({
                    "url": f"{http_request.scheme}://{http_request.host}/fhir/StructureDefinition/diagnostic-report-barcode" if http_request else "http://example.com/fhir/StructureDefinition/diagnostic-report-barcode",
                    "valueString": barcode
                })

            # Add diagnosis if available
            diagnosis = parsed_data.get("checkin.diagnosis")
            if diagnosis:
                extensions.append({
                    "url": f"{http_request.scheme}://{http_request.host}/fhir/StructureDefinition/diagnostic-report-diagnosis" if http_request else "http://example.com/fhir/StructureDefinition/diagnostic-report-diagnosis",
                    "valueString": diagnosis
                })

            # Add ICD10 code if available
            icd10 = parsed_data.get("request.icd10")
            if icd10:
                extensions.append({
                    "url": f"{http_request.scheme}://{http_request.host}/fhir/StructureDefinition/diagnostic-report-icd10" if http_request else "http://example.com/fhir/StructureDefinition/diagnostic-report-icd10",
                    "valueString": icd10
                })

            # Add lab comments if available
            lab_comments = parsed_data.get("request.lab_comments")
            if lab_comments:
                extensions.append({
                    "url": f"{http_request.scheme}://{http_request.host}/fhir/StructureDefinition/diagnostic-report-lab-comments" if http_request else "http://example.com/fhir/StructureDefinition/diagnostic-report-lab-comments",
                    "valueString": lab_comments
                })

            # Add justification if available
            justification = parsed_data.get("request.justification")
            if justification:
                extensions.append({
                    "url": f"{http_request.scheme}://{http_request.host}/fhir/StructureDefinition/diagnostic-report-justification" if http_request else "http://example.com/fhir/StructureDefinition/diagnostic-report-justification",
                    "valueString": justification
                })

            if extensions:
                fhir_report["extension"] = extensions

            # Clinical indication note (same shape as ImagingStudy, read by the frontend)
            if parsed_data.get("request.clinical_comments"):
                fhir_report["note"] = [{
                    "text": parsed_data.get("request.clinical_comments"),
                    "category": [{"text": "clinical-indication"}]
                }]

            identifiers = []

            # Add barcode as identifier if available
            if barcode:
                identifiers.append({
                    "system": f"{http_request.scheme}://{http_request.host}/fhir/NamingSystem/barcode" if http_request else "http://example.com/fhir/NamingSystem/barcode",
                    "value": barcode
                })

            if identifiers:
                fhir_report["identifier"] = identifiers

            return fhir_report

        except Exception as e:
            logger.error(f"Error converting diagnostic report data to FHIR: {e}")
            return FHIROperationOutcome.from_exception(e, code="exception")


class HippoClientCheckout(HippoClient):
    """Specialized client for checkout-related operations in the Hipocrate medical system.

    Handles retrieval and parsing of patient discharge/checkout information from
    the Hipocrate system, including admission details, discharge summaries,
    diagnoses, and medic information.
    """

    def __init__(self, service_url: Optional[str] = None, request: Optional[web.Request] = None):
        """Initialize the checkout client."""
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/gen_printabile/BiletExternare.asp?RelId={id}&RelName=CO"

    async def fetch_and_parse(self, *args, **kwargs):
        """Fetch and parse a checkout, evicting cache if epicrisis is empty.

        An empty epicrisis means the discharge summary has not been written yet.
        Evict so the next request can pick up the filled-in text.
        """
        parsed_data = await super().fetch_and_parse(*args, **kwargs)
        if parsed_data.get("status") != "error":
            epicrisis = parsed_data.get("checkout.epicrisis")
            if not epicrisis:
                url = _format_request_url(self.request_url, **kwargs)
                await self.cache_remove(self.get_full_url(url))
                logger.debug(f"Evicted empty checkout epicrisis from cache: {url}")
            else:
                # Single choke point for both /api/checkout/{id} and
                # /fhir/Encounter/{id}?type=checkout (the route the frontend
                # actually uses) — both construct this same client. See search.py.
                search.schedule_index(
                    "epicrisis", str(kwargs.get("id", "")),
                    parsed_data.get("patient.cnp"), parsed_data.get("patient.name"), epicrisis,
                    search_meta_checkout(parsed_data))
        return parsed_data

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        """Parse a Hipocrate BiletExternare (printable discharge form) into HippoData."""
        data = HippoData(status="success", message="")

        try:
            soup = BeautifulSoup(html_content, 'html.parser')

            if not self.is_expected_page(soup, 'Imprimare Fisa'):
                data.set_error("Page is not a discharge summary")
                logger.warning("Page is not a discharge summary")
                return data

            rows = soup.find_all('tr')

            def row_text(r):
                return [c.get_text(strip=True) for c in r.find_all('td')]

            # Row 2: 6-cell — "Data eliberarii:" (the date this letter was *printed*,
            #        i.e. today — not stored), date, "Sectie / Compartiment:", ward, "FO n", "Urgenta DA"
            # Row 3: 4-cell — "Perioada internarii:", "DD/MM/YYYY HH:MM - DD/MM/YYYY HH:MM", "Medic:", name
            # Row 4: 2-cell — "NUME:SURNAME", "PRENUME:FIRSTNAME"
            # Row 5: 2-cell — "DIAGNOSTIC PRINCIPAL (DRG Cod 1):code desc", "DIAGNOSTIC PRINCIPAL (DRG Cod 2):-"
            # Row 6: 2-cell — "VARSTA:...", "CNP:..."
            # Row 10: 2-cell — "STAREA LA EXTERNARE:..."
            # Row 11: 2-cell headers "DIAGNOSTICE SECUNDARE (DRG):" / "DIAGNOSTIC FORMULARE LIBERA:";
            #        Row 12: <br>-separated secondary diagnoses / free-text discharge diagnosis
            # Row 13: 1-cell "EPICRIZA" header; Row 14: 1-cell epicrisis text
            # Row 15: 1-cell "TRATAMENT RECOMANDAT" (+ text row only when filled in);
            #        next 1-cell "RECOMANDARI..." header; then recommendations

            for i, row in enumerate(rows):
                cells = row_text(row)
                nc = len(cells)

                if nc == 6 and cells[0] == 'Data eliberarii:':
                    data.store("checkout.ward", cells[3])
                    fo_m = re.search(r'FO\s*(\d+)', cells[4])
                    if fo_m:
                        data.store("checkout.fo_number", fo_m.group(1))
                    data.store("checkout.is_urgent", 'UrgentaDA' in cells[5] or 'Urgenta DA' in cells[5])

                elif nc == 4 and cells[0] == 'Perioada internarii:':
                    period = cells[1]
                    data.store("checkout.medic", re.sub(r'^Dr\.', '', cells[3]).strip())
                    # "DD/MM/YYYY HH:MM - DD/MM/YYYY HH:MM"
                    m = re.match(r'(\S+\s+\S+)\s*-\s*(\S+\s+\S+)', period)
                    if m:
                        data.store("checkin.date_time", m.group(1))
                        data.store("checkout.date_time", m.group(2))

                elif nc == 2 and cells[0].startswith('NUME:'):
                    surname = cells[0][len('NUME:'):]
                    firstname = cells[1][len('PRENUME:'):] if cells[1].startswith('PRENUME:') else cells[1]
                    data.store("patient.name", f"{surname} {firstname}".strip())

                elif nc == 2 and cells[0].startswith('DIAGNOSTIC PRINCIPAL (DRG Cod 1):'):
                    data.store("checkout.diagnosis", cells[0][len('DIAGNOSTIC PRINCIPAL (DRG Cod 1):'):].strip())

                elif nc == 2 and cells[1].startswith('CNP:'):
                    cnp = cells[1][len('CNP:'):]
                    data.store("patient.cnp", cnp)
                    parsed = parse_cnp(cnp)
                    if parsed.get("valid"):
                        data.store("patient.gender", parsed.get("gender"))
                        data.store("patient.date", parsed.get("birth_date"))
                        data.store("patient.age", parsed.get("age"))

                elif nc == 2 and 'CASA ASIGURARE:' in cells[0]:
                    data.store("patient.insurance_house", cells[0].split('CASA ASIGURARE:',1)[1].strip())
                    if 'CATEGORIA DE ASIGURAT:' in cells[1]:
                        data.store("patient.insurance_category", cells[1].split('CATEGORIA DE ASIGURAT:',1)[1].strip())

                elif nc == 2 and 'NUMAR DE ASIGURAT:' in cells[0]:
                    data.store("patient.insurance_number", cells[0].split('NUMAR DE ASIGURAT:',1)[1].strip())
                    if 'ADRESA:' in cells[1]:
                        data.store("patient.address", cells[1].split('ADRESA:',1)[1].strip())

                elif nc == 2 and 'TELEFON:' in cells[0]:
                    data.store("patient.phone", cells[0].split('TELEFON:',1)[1].strip())

                elif nc == 2 and cells[0].startswith('STAREA LA EXTERNARE:'):
                    data.store("checkout.discharge_status", cells[0][len('STAREA LA EXTERNARE:'):].strip())

                elif nc == 1 and cells[0] == 'EPICRIZA':
                    # Next non-empty 1-cell row is the epicrisis text.
                    # Use inner HTML + html_to_markdown so paragraph structure is preserved;
                    # get_text(strip=True) would collapse all formatting to a single line.
                    for j in range(i + 1, min(i + 5, len(rows))):
                        nxt = row_text(rows[j])
                        if len(nxt) == 1 and nxt[0] and nxt[0] not in ('TRATAMENT RECOMANDAT', 'RECOMANDARI / REGIM / MEDICATIE'):
                            cell = rows[j].find('td')
                            cell_html = cell.decode_contents() if cell else nxt[0]
                            data.store("checkout.epicrisis", html_to_markdown(cell_html))
                            break

                elif nc == 1 and cells[0] == 'TRATAMENT RECOMANDAT':
                    for j in range(i + 1, min(i + 5, len(rows))):
                        nxt = row_text(rows[j])
                        # The next section header means the treatment is empty.
                        if len(nxt) == 1 and nxt[0] == 'RECOMANDARI / REGIM / MEDICATIE':
                            break
                        if len(nxt) == 1 and nxt[0]:
                            cell = rows[j].find('td')
                            cell_html = cell.decode_contents() if cell else nxt[0]
                            data.store("checkout.treatment", html_to_markdown(cell_html))
                            break

                elif nc == 1 and cells[0] == 'RECOMANDARI / REGIM / MEDICATIE':
                    for j in range(i + 1, min(i + 5, len(rows))):
                        nxt = row_text(rows[j])
                        if len(nxt) == 1 and nxt[0] and not nxt[0].startswith('EXAMENE'):
                            cell = rows[j].find('td')
                            cell_html = cell.decode_contents() if cell else nxt[0]
                            data.store("checkout.recommendations", html_to_markdown(cell_html))
                            break

                elif nc == 2 and cells[0].startswith('DIAGNOSTICE SECUNDARE'):
                    # Next row: <br>-separated secondary diagnoses | free-text discharge diagnosis
                    tds = rows[i + 1].find_all('td') if i + 1 < len(rows) else []
                    if len(tds) >= 1:
                        secondary = [t for t in tds[0].stripped_strings if t != '-']
                        if secondary:
                            data.store_list("checkout.secondary_diagnoses", secondary)
                    if len(tds) >= 2:
                        free_text = tds[1].get_text(' ', strip=True)
                        if free_text and free_text != '-':
                            data.store("checkout.diagnosis_text", free_text)

            # Extract 2-cell lab/imaging investigation rows under section headers
            investigations = []
            current_section = ""
            for row in rows:
                cells = [c.get_text(' ', strip=True) for c in row.find_all('td')]
                if len(cells) == 1:
                    # Any other one-cell header (e.g. "PROCEDURI DRG", followed by
                    # procedure, medication and cost tables) ends the exams list.
                    txt = cells[0]
                    current_section = txt if txt.startswith('EXAMENE') else ""
                elif len(cells) == 2 and cells[0] not in ('COD CERERE / DATA',) and current_section:
                    code_date = cells[0]
                    detail = cells[1]
                    if code_date and detail:
                        investigations.append({
                            "section": current_section,
                            "code_date": code_date,
                            "detail": detail
                        })
            if investigations:
                data.store_list("investigations", investigations)

            if 'id' in kwargs:
                data.store("checkout.id", kwargs["id"])

            return data

        except Exception as e:
            logger.error(f"Error parsing checkout data: {e}")
            data.set_error(str(e))
            return data

    def fhir_response(self, parsed_data: HippoData, **kwargs) -> Union[FHIREncounter, FHIROperationOutcome]:
        """Convert parsed checkout HippoData to a FHIR Encounter resource.
        """
        try:
            if parsed_data.get("status") == "error":
                return FHIROperationOutcome.from_error(
                    message=parsed_data.get("message", "Error in parsed checkout data"),
                    code="processing",
                    severity="error"
                )

            encounter_id = parsed_data.get('checkout.id', '')
            fhir_encounter = FHIREncounter(
                id=encounter_id,
                status="finished",
                type=[
                    {
                        "coding": [
                            {
                                "system": "http://snomed.info/sct",
                                "code": "305056002",
                                "display": "Admission to hospital"
                            }
                        ]
                    }
                ],
                subject={
                    "reference": f"Patient/{parsed_data.get('patient.id', '')}"
                }
            )
            
            # Add performer if available (from checkout medic)
            checkout_medic = parsed_data.get("checkout.medic")
            if checkout_medic:
                fhir_encounter["participant"] = [{
                    "type": [
                        {
                            "coding": [
                                {
                                    "system": "http://terminology.hl7.org/CodeSystem/v3-ParticipationType",
                                    "code": "ATND",
                                    "display": "attender"
                                }
                            ]
                        }
                    ],
                    "individual": {
                        "display": checkout_medic
                    }
                }]

            # Reason: the main (DRG) diagnosis — the discharge letter carries no
            # separate admission diagnosis.
            main_diagnosis = parsed_data.get("checkout.diagnosis")
            if main_diagnosis:
                fhir_encounter["reasonCode"] = [{"text": main_diagnosis}]

            # Emergency flag
            if parsed_data.get("checkout.is_urgent"):
                fhir_encounter["priority"] = {
                    "coding": [{"system": "http://terminology.hl7.org/CodeSystem/v3-ActPriority", "code": "EM", "display": "emergency"}]
                }

            # FO number as identifier
            fo_number = parsed_data.get("checkout.fo_number")
            if fo_number:
                fhir_encounter["identifier"] = [{"system": "FO", "value": fo_number}]

            # Insurance
            if parsed_data.get("patient.insurance_house"):
                fhir_encounter["extension"] = fhir_encounter.get("extension", [])
                fhir_encounter["extension"].append({
                    "url": "insurance",
                    "valueString": parsed_data.get("patient.insurance_house")
                })
                if parsed_data.get("patient.insurance_category"):
                    fhir_encounter["extension"].append({
                        "url": "insuranceCategory",
                        "valueString": parsed_data.get("patient.insurance_category")
                    })

            # Patient contact info
            if parsed_data.get("patient.address") or parsed_data.get("patient.phone"):
                fhir_encounter["extension"] = fhir_encounter.get("extension", [])
                if parsed_data.get("patient.address"):
                    fhir_encounter["extension"].append({"url": "patientAddress", "valueString": parsed_data.get("patient.address")})
                if parsed_data.get("patient.phone"):
                    fhir_encounter["extension"].append({"url": "patientPhone", "valueString": parsed_data.get("patient.phone")})

            # Notes: epicrisis text only. Recommended treatment is addressed to
            # the patient directly (dosing instructions, etc.) and is noise in
            # the Epicrisis/Report tabs, which are for clinician reference.
            notes = []
            epicrisis = parsed_data.get("checkout.epicrisis")
            if epicrisis:
                notes.append({"text": epicrisis})
            if parsed_data.get("checkout.diagnosis_text"):
                notes.append({"text": f"**Diagnostic la externare:** {parsed_data.get('checkout.diagnosis_text')}"})
            if notes:
                fhir_encounter["note"] = notes

            # Add discharge diagnosis if available
            discharge_diagnosis = parsed_data.get("checkout.diagnosis")
            if discharge_diagnosis:
                if "diagnosis" not in fhir_encounter:
                    fhir_encounter["diagnosis"] = []
                fhir_encounter["diagnosis"].append(
                    {
                        "condition": {
                            "reference": f"Condition/discharge-{encounter_id}",
                            "display": discharge_diagnosis
                        },
                        "use": {
                            "coding": [
                                {
                                    "system": "http://terminology.hl7.org/CodeSystem/diagnosis-role",
                                    "code": "DD",
                                    "display": "Discharge diagnosis"
                                }
                            ]
                        }
                    }
                )

            # Secondary diagnoses
            secondary = parsed_data.get("checkout.secondary_diagnoses") or []
            if secondary:
                if "diagnosis" not in fhir_encounter:
                    fhir_encounter["diagnosis"] = []
                for idx, diag in enumerate(secondary):
                    fhir_encounter["diagnosis"].append({
                        "condition": {
                            "reference": f"Condition/secondary-{encounter_id}-{idx}",
                            "display": diag
                        },
                        "use": {
                            "coding": [{
                                "system": "http://terminology.hl7.org/CodeSystem/diagnosis-role",
                                "code": "CM",
                                "display": "Comorbidity diagnosis"
                            }]
                        }
                    })

            # Add period for admission and discharge times
            checkin_datetime = parsed_data.get("checkin.date_time")
            checkout_datetime = parsed_data.get("checkout.date_time")
            if checkin_datetime or checkout_datetime:
                period = {}
                if checkin_datetime:
                    dt = parse_date_time(checkin_datetime)
                    period["start"] = dt.isoformat() if dt else checkin_datetime
                if checkout_datetime:
                    dt = parse_date_time(checkout_datetime)
                    period["end"] = dt.isoformat() if dt else checkout_datetime
                fhir_encounter["period"] = period

            # Add location/ward information
            checkin_ward = parsed_data.get("checkin.ward")
            checkout_ward = parsed_data.get("checkout.ward")
            if checkin_ward or checkout_ward:
                location = []
                if checkin_ward:
                    location.append({
                        "location": {
                            "display": checkin_ward
                        },
                        "status": "active"
                    })
                if checkout_ward and checkout_ward != checkin_ward:
                    location.append({
                        "location": {
                            "display": checkout_ward
                        },
                        "status": "completed"
                    })
                if location:
                    fhir_encounter["location"] = location

            return fhir_encounter
        except Exception as e:
            logger.error(f"Error converting checkout data to FHIR: {e}")
            return FHIROperationOutcome.from_exception(e, code="exception")


class HippoClientCheckin(HippoClient):
    """Parses the admission record (/files/checkin.asp?id={id})."""

    def __init__(self, service_url=None, request=None):
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/files/checkin.asp?id={id}"

    async def fetch_and_parse(self, *args, **kwargs):
        """Fetch and parse, evicting the cached page while the admission is
        still open (no "Externare" block): epicrisis, exams and diagnoses keep
        being filled in until discharge, and a cached copy would hide them."""
        parsed_data = await super().fetch_and_parse(*args, **kwargs)
        if parsed_data.get("status") != "error" and not parsed_data.get("checkout.id"):
            url = _format_request_url(self.request_url, **kwargs)
            await self.cache_demote(self.get_full_url(url))
            logger.debug(f"Evicted open admission from cache: {url}")
        return parsed_data

    @staticmethod
    def _rich_text(soup, element_id: str) -> str:
        """Epicrisis/recommendations: hidden input holding percent-encoded HTML
        from the page's rich-text widget, converted to markdown."""
        raw = extract_value_from_input(soup, element_id=element_id)
        return html_to_markdown(unquote(raw)).strip() if raw else ''

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        """Admission record fields, read by element id rather than by table
        row text — the page is a large form with several same-shaped tables
        that positional row matching confuses with one another.

        Deliberately not parsed: "Info Transferuri", "Lista examinari si
        consulturi", companions, billing/co-payment, referral ticket, COVID
        and penal-code sections — not useful downstream."""
        data = HippoData(status="success", message="")
        try:
            soup = BeautifulSoup(html_content, 'html.parser')
            if not self.is_expected_page(soup, 'FISA INTERNARE'):
                data.set_error(f"Unexpected page for Checkin: {self.get_title(soup)}")
                logger.warning(data['message'])
                return data

            def text(element_id):
                el = soup.find(id=element_id)
                return el.get_text(' ', strip=True) if el else ''

            def put(key, value):
                if value:
                    data.store(key, value)

            # Patient header
            patient_id, patient_name, pac = _header_block(soup, 'Pacient [')
            put("patient.id", patient_id)
            put("patient.name", patient_name)
            cnp = pac.get('CNP', '')
            put("patient.cnp", cnp)
            if cnp:
                parsed = parse_cnp(cnp)
                if parsed.get("valid"):
                    data.store("patient.gender", parsed.get("gender"))
                    data.store("patient.date", parsed.get("birth_date"))
                    data.store("patient.age", parsed.get("age"))
            put("patient.allergies", pac.get('Alergii', ''))
            put("patient.blood_group", pac.get('Gr sange / RH', ''))
            put("patient.insurance", pac.get('Asigurat', ''))

            # Emergency presentation that led to this admission
            pres_id, _, pres = _header_block(soup, 'Prezentare [')
            put("presentation.id", pres_id)
            put("presentation.date_time", pres.get('Data', ''))
            if pres.get('Urgenta'):
                data.store("presentation.is_urgent", pres['Urgenta'].upper() == 'DA')
            put("presentation.section", pres.get('Sectie', ''))
            put("presentation.medic", pres.get('Medic', ''))

            # Discharge, only on already-discharged admissions
            out_id, _, out = _header_block(soup, 'Externare [')
            put("checkout.id", out_id)
            put("checkout.date_time", out.get('Data', ''))
            put("checkout.section", out.get('Sectie', ''))
            put("checkout.medic", out.get('Medic', ''))

            # General admission data ("Generalitati internare continua/de zi")
            day_case = extract_value_from_input(soup, element_id='isDayCI')
            if day_case in ('0', '1'):
                data.store("checkin.day_case", day_case == '1')
            put("checkin.number", extract_value_from_input(soup, element_id='Text2'))
            ci_date = extract_value_from_input(soup, element_id='sCIDate')
            ci_time = extract_value_from_input(soup, element_id='sCITime')
            put("checkin.date_time", f"{ci_date} {ci_time}".strip() if ci_date else '')
            put("checkin.section", _select_current(soup, 'sSectionCode'))
            put("checkin.medic", _select_current(soup, 'iCIMedicID'))
            put("checkin.on_call_medic", _select_current(soup, 'MedicGardaID'))
            put("checkin.type", _select_current(soup, 'CIType'))
            put("checkin.criteria", _select_current(soup, 'strCheckinCriteria'))
            put("checkin.criteria_a17", _select_current(soup, 'criteriuA17'))
            put("checkin.transferred_from", _select_current(soup, 'strTransferatDeLa'))
            put("checkin.weight", extract_value_from_input(soup, element_id='strInternmentWeight'))
            put("checkin.room", extract_value_from_input(soup, element_id='Text5'))
            put("checkin.bed", extract_value_from_input(soup, element_id='Text6'))

            # Diagnoses and reason for admission
            put("checkin.diagnosis_text", text('strCITextDiagnosis'))
            put("checkin.admission_reason", text('sObs'))
            put("checkin.diagnosis_type", _select_current(soup, 'strDiagType'))
            put("checkin.diagnosis", text('DiagnosisP'))
            put("checkin.diagnosis_72h", text('DiagnosisH'))
            secondary = [t.get_text(' ', strip=True)
                         for t in soup.find_all('textarea', id=re.compile(r'^DiagnosisS\d+$'))]
            secondary = [s for s in secondary if s]
            if secondary:
                data.store_list("checkin.secondary_diagnoses", secondary)

            # Clinical narrative
            put("checkin.exam_general", text('strGeneralExam'))
            put("checkin.exam_local", text('strLocalExam'))
            put("checkin.epicrisis", self._rich_text(soup, 'sEpicrisys'))
            put("checkin.recommendations", self._rich_text(soup, 'sRecommendations'))

            # Procedures performed during this admission ("Istoric proceduri").
            # The collapsed-view row duplicates every cell in one mega-cell, so
            # only the 6-cell data rows after the column header are read.
            procedures = []
            proc_title = next((d for d in soup.find_all('div', class_='div_sectiunePACFULL_titlu')
                               if d.get_text(' ', strip=True).startswith('Istoric proceduri')), None)
            if proc_title is not None:
                for tr in proc_title.parent.find_all('tr'):
                    cells = [td.get_text(' ', strip=True) for td in tr.find_all('td', recursive=False)]
                    if len(cells) != 6 or cells[0] == 'Cod examinare' or not cells[1]:
                        continue
                    procedures.append({
                        "code": cells[1],
                        "name": cells[2],
                        "quantity": cells[3],
                        "main": cells[4].upper() == 'DA',
                        "date_time": cells[5],
                    })
            if procedures:
                data.store_list("checkin.procedures", procedures)

            # "Inregistrare actualizata de: X Data / Ora actualizarii: Y"
            upd = soup.find(string=re.compile(r'Inregistrare actualizata de'))
            if upd is not None:
                m = re.search(r'actualizata de:\s*(.*?)\s*Data / Ora actualizarii:\s*(\S+\s+\S+)',
                              upd.find_parent('p').get_text(' ', strip=True))
                if m:
                    data.store("checkin.updated_by", m.group(1))
                    data.store("checkin.updated_at", m.group(2))

            if 'id' in kwargs:
                data.store("checkin.id", kwargs["id"])

            return data
        except Exception as e:
            logger.error(f"Error parsing checkin data: {e}")
            data.set_error(str(e))
            return data

    def fhir_response(self, parsed_data: HippoData, **kwargs) -> Union[FHIREncounter, FHIROperationOutcome]:
        """Convert parsed checkin HippoData to a FHIR Encounter resource (in-progress; finished once checkout data is present)."""
        try:
            if parsed_data.get("status") == "error":
                return FHIROperationOutcome.from_error(
                    message=parsed_data.get("message", "Error in parsed checkin data"),
                    code="processing",
                    severity="error"
                )

            encounter_id = parsed_data.get('checkin.id', '')
            fhir_encounter = FHIREncounter(
                id=encounter_id,
                # The checkin page also carries checkout data once discharged.
                status="finished" if (parsed_data.get("checkout.id") or parsed_data.get("checkout.date_time")) else "in-progress",
                type=[{
                    "coding": [{
                        "system": "http://snomed.info/sct",
                        "code": "305056002",
                        "display": "Admission to hospital"
                    }]
                }],
                subject={
                    "reference": f"Patient/{parsed_data.get('patient.id', '')}"
                }
            )

            # Attending physician ("Medicul curant").
            medic = parsed_data.get("checkin.medic")
            if medic:
                fhir_encounter["participant"] = [{
                    "type": [{
                        "coding": [{
                            "system": "http://terminology.hl7.org/CodeSystem/v3-ParticipationType",
                            "code": "ATND",
                            "display": "attender"
                        }]
                    }],
                    "individual": {"display": medic}
                }]

            # Admission period — start only (still in progress). Starts at the
            # emergency presentation, not the formal ward admission: the
            # frontend's current-episode boundary uses this start, and imaging
            # done in the ER before admission belongs to the same episode.
            checkin_datetime = parsed_data.get("presentation.date_time") or parsed_data.get("checkin.date_time")
            if checkin_datetime:
                dt = parse_date_time(checkin_datetime)
                fhir_encounter["period"] = {"start": dt.isoformat() if dt else checkin_datetime}

            # Current ward ("Sectia curenta"); the emergency presentation's
            # section (e.g. UPU) only if the admission form doesn't name one.
            section = parsed_data.get("checkin.section") or parsed_data.get("presentation.section")
            if section:
                fhir_encounter["location"] = [{
                    "location": {"display": section},
                    "status": "active"
                }]

            # Admission diagnosis
            diagnosis = parsed_data.get("checkin.diagnosis")
            if diagnosis:
                fhir_encounter["reasonCode"] = [{"text": diagnosis}]
                fhir_encounter["diagnosis"] = [{
                    "condition": {
                        "reference": f"Condition/admission-{encounter_id}",
                        "display": diagnosis
                    },
                    "use": {
                        "coding": [{
                            "system": "http://terminology.hl7.org/CodeSystem/diagnosis-role",
                            "code": "AD",
                            "display": "Admission diagnosis"
                        }]
                    }
                }]

            # 72-hour diagnosis — revised from the admission diagnosis as the
            # clinical picture clarifies; distinct diagnosis-role so the frontend
            # can label it separately rather than conflating it with admission dx.
            diagnosis_72h = parsed_data.get("checkin.diagnosis_72h")
            if diagnosis_72h:
                fhir_encounter.setdefault("diagnosis", []).append({
                    "condition": {
                        "reference": f"Condition/72h-{encounter_id}",
                        "display": diagnosis_72h
                    },
                    "use": {
                        "coding": [{
                            "system": "http://terminology.hl7.org/CodeSystem/diagnosis-role",
                            "code": "working",
                            "display": "72-hour diagnosis"
                        }]
                    }
                })

            # Secondary diagnoses / comorbidities
            secondary_dx = parsed_data.get("checkin.secondary_diagnoses") or []
            for dx in secondary_dx:
                fhir_encounter.setdefault("diagnosis", []).append({
                    "condition": {
                        "reference": f"Condition/secondary-{encounter_id}-{len(fhir_encounter['diagnosis'])}",
                        "display": dx
                    },
                    "use": {
                        "coding": [{
                            "system": "http://terminology.hl7.org/CodeSystem/diagnosis-role",
                            "code": "CC",
                            "display": "Comorbidity diagnosis"
                        }]
                    }
                })

            # Urgency
            if parsed_data.get("presentation.is_urgent"):
                fhir_encounter["priority"] = {
                    "coding": [{
                        "system": "http://terminology.hl7.org/CodeSystem/v3-ActPriority",
                        "code": "EM",
                        "display": "emergency"
                    }]
                }

            # Notes (Markdown, shown and fed to the AI prompts as-is): epicrisis
            # first, unlabeled; then labeled free-text fields.
            notes = []
            if parsed_data.get("checkin.epicrisis"):
                notes.append({"text": parsed_data.get("checkin.epicrisis")})
            for key, label in (("checkin.diagnosis_text", "Diagnosticul de internare"),
                               ("checkin.admission_reason", "Motivele internării"),
                               ("checkin.exam_general", "Examen general"),
                               ("checkin.exam_local", "Examen local")):
                if parsed_data.get(key):
                    notes.append({"text": f"**{label}:** {parsed_data.get(key)}"})
            if parsed_data.get("checkin.recommendations"):
                notes.append({"text": f"**Recomandări:**\n\n{parsed_data.get('checkin.recommendations')}"})
            if notes:
                fhir_encounter["note"] = notes

            return fhir_encounter
        except Exception as e:
            logger.error(f"Error converting checkin data to FHIR: {e}")
            return FHIROperationOutcome.from_exception(e, code="exception")

    async def fetch_respond_fhir(self, **kwargs) -> Union[FHIREncounter, FHIROperationOutcome]:
        parsed = await self.fetch_and_parse(**kwargs)
        return self.fhir_response(parsed, **kwargs)


class HippoClientCheckup(HippoClient):
    """Parses the emergency/outpatient consultation (/files/checkup.asp?cuid={id})."""

    def __init__(self, service_url=None, request=None):
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/files/checkup.asp?cuid={id}"

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        """Consult fields read by element id (the page is a large form; the
        old row-text matching truncated multi-word wards and missed the
        consult itself)."""
        data = HippoData(status="success", message="")
        try:
            soup = BeautifulSoup(html_content, 'html.parser')
            if not self.is_expected_page(soup, 'Consult'):
                data.set_error(f"Unexpected page for Checkup: {self.get_title(soup)}")
                logger.warning(data['message'])
                return data

            def put(key, value):
                if value:
                    data.store(key, value)

            def text(element_id):
                el = soup.find(id=element_id)
                return el.get_text(' ', strip=True) if el else ''

            def value(element_id):
                return extract_value_from_input(soup, element_id=element_id)

            def date_time(date_id, time_id):
                d, t = value(date_id), value(time_id)
                return f"{d} {t}".strip() if d else ''

            def medic(element_id):
                # "DR. NAME (stamp code)" -> "DR. NAME"
                return re.sub(r'\s*\([^)]*\)\s*$', '', _select_current(soup, element_id))

            def rich(element_id):
                raw = extract_value_from_input(soup, element_id=element_id)
                return html_to_markdown(unquote(raw)).strip() if raw else ''

            # Header blocks: patient, presentation, admission
            patient_id, patient_name, pac = _header_block(soup, 'Pacient [')
            put("patient.id", patient_id)
            put("patient.name", patient_name)
            cnp = pac.get('CNP', '')
            put("patient.cnp", cnp)
            if cnp:
                parsed = parse_cnp(cnp)
                if parsed.get("valid"):
                    data.store("patient.gender", parsed.get("gender"))
                    data.store("patient.date", parsed.get("birth_date"))
                    data.store("patient.age", parsed.get("age"))
            pres_id, _, pres = _header_block(soup, 'Prezentare [')
            put("presentation.id", pres_id)
            put("presentation.date_time", pres.get('Data', ''))
            if pres.get('Urgenta'):
                data.store("presentation.is_urgent", pres['Urgenta'].upper() == 'DA')
            put("presentation.section", pres.get('Sectie', ''))
            put("presentation.medic", pres.get('Medic', ''))
            checkin_id, _, adm = _header_block(soup, 'Internare [')
            put("checkin.id", checkin_id)
            put("checkin.date_time", adm.get('Data', ''))
            put("checkin.section", adm.get('Sectie', ''))
            put("checkin.medic", adm.get('Medic', ''))

            # The consult itself. Emergency consults pick the type from a
            # select; admission consults show it as plain text next to the label.
            consult_type = _select_current(soup, 'sCUType')
            if not consult_type:
                label = next((p for p in soup.find_all('p', class_='p_amb')
                              if p.get_text(strip=True) == 'Tip Consult:'), None)
                control = label.find_next_sibling('div', class_='control') if label else None
                consult_type = control.get_text(' ', strip=True) if control else ''
            put("checkup.type", consult_type)
            put("checkup.registry", value('strRefID'))
            put("checkup.date_time", date_time('sCUDate', 'sCUTime'))
            put("checkup.first_consult", date_time('strDataPrimConsultMedical', 'strOraPrimConsultMedical'))
            put("checkup.section", _select_current(soup, 'sCUSection'))
            put("checkup.medic", medic('iCUMedic'))
            put("checkup.medic_upu", medic('iCUMedic2'))
            put("checkup.medic_2", medic('iCUMedic3'))
            put("checkup.decision", _select_current(soup, 'iCUDecision'))
            put("checkup.left_upu", date_time('sUPUDate', 'sUPUTime'))
            put("checkup.death_time", date_time('sDeceaseDate', 'sDeceaseTime'))

            # Diagnoses
            put("diagnosis.icd10", text('strICD10DiagnosisName'))
            put("diagnosis.text", text('Diagnosis'))
            put("diagnosis.initial", text('sCUInitDiag'))
            put("diagnosis.final", text('sCUFinDiag'))
            put("diagnosis.referral", text('sCUSendDiag'))
            secondary = [t.get_text(' ', strip=True)
                         for t in soup.find_all('textarea', id=re.compile(r'^DiagnosisS\d+$'))]
            if any(secondary):
                data.store_list("diagnosis.secondary", [x for x in secondary if x])

            # Clinical exam, text areas, labs, radiology dose
            put("exam.general", text('strExamenGen'))
            put("exam.local", text('strExamenLoc'))
            put("checkup.details", rich('sCUDetails'))
            put("checkup.epicrisis", rich('sEpicrisys'))
            put("checkup.recommendations", rich('sRecommendations'))
            put("labs.urea", value('strUree'))
            put("labs.creatinine", value('strCreatinina'))
            put("radiology.dlp", value('strDLP'))
            put("radiology.dap", value('strDAP'))
            put("radiology.agd", value('strAGD'))

            if 'id' in kwargs:
                data.store("checkup.id", kwargs["id"])

            return data
        except Exception as e:
            logger.error(f"Error parsing checkup data: {e}")
            data.set_error(str(e))
            return data

    def fhir_response(self, parsed_data: HippoData, id=None, **kwargs) -> Union[FHIREncounter, FHIROperationOutcome]:
        if parsed_data.get("status") == "error":
            return FHIROperationOutcome.from_error(parsed_data.get("message", "Unknown error"), code="not-found")

        encounter = FHIREncounter()
        encounter["id"] = id or parsed_data.get("checkup.id")
        encounter["status"] = "finished"
        encounter["class"] = {
            "system": "http://terminology.hl7.org/CodeSystem/v3-ActCode",
            "code": "AMB",
            "display": "ambulatory",
        }

        if parsed_data.get("patient.name"):
            encounter["subject"] = {"display": parsed_data.get("patient.name")}

        consult_time = parsed_data.get("checkup.date_time") or parsed_data.get("presentation.date_time")
        if consult_time:
            dt = parse_date_time(consult_time)
            encounter["period"] = {"start": dt.isoformat() if dt else consult_time}

        reason_code = {}
        if parsed_data.get("diagnosis.icd10"):
            reason_code["coding"] = [{"code": parsed_data.get("diagnosis.icd10")}]
        if parsed_data.get("diagnosis.text"):
            reason_code["text"] = parsed_data.get("diagnosis.text")
        if reason_code:
            encounter["reasonCode"] = [reason_code]

        notes = []
        for key, label in [
            ("diagnosis.initial",  "initial"),
            ("diagnosis.final",    "final"),
            ("diagnosis.referral", "referral"),
            ("exam.general",       "exam-general"),
            ("exam.local",         "exam-local"),
        ]:
            val = parsed_data.get(key)
            if val:
                notes.append({"text": val, "extension": [{"url": "label", "valueString": label}]})
        if notes:
            encounter["note"] = notes

        if parsed_data.get("presentation.section"):
            encounter["serviceProvider"] = {"display": parsed_data.get("presentation.section")}

        if parsed_data.get("presentation.is_urgent"):
            encounter["priority"] = {"coding": [{"code": "EM", "display": "emergency"}]}

        if parsed_data.get("checkin.id"):
            encounter["partOf"] = {"reference": f"Encounter/{parsed_data.get('checkin.id')}"}

        return encounter

    async def fetch_respond_fhir(self, id=None, **kwargs) -> Union[FHIREncounter, FHIROperationOutcome]:
        parsed = await self.fetch_and_parse(id=id, **kwargs)
        return self.fhir_response(parsed, id=id, **kwargs)


class HippoClientCerere(HippoClient):
    """Fetches a request edit page (cerere.asp) and extracts patient and request metadata."""

    def __init__(self, service_url=None, request=None):
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/PARA/NOM/Listare/cerere.asp?id={id}"

    @staticmethod
    def _select_text(soup, name: str) -> str:
        """Return text of the first <option> in a <select name=…>.

        Hipocrate cerere.asp renders only the selected option per select (no
        selected= attribute), so we just take the first option's text.
        """
        sel = soup.find('select', {'name': name})
        if sel:
            opt = sel.find('option', selected=True) or sel.find('option')
            if opt:
                return opt.get_text(strip=True)
        return ''

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        data = HippoData(status="success", message="")
        try:
            soup = BeautifulSoup(html_content, 'html.parser')

            # Detect redirect to main page (access denied or session expired)
            title = soup.find('title')
            title_text = title.get_text(strip=True) if title else ''
            if 'cerere' not in title_text.lower():
                error_div = soup.find('div', id='divError')
                # divError has two child divs: message text + timing ("0,02 sec.")
                # Take only the first child div's text to exclude the timing suffix
                first_child = error_div.find('div') if error_div else None
                error_msg = (first_child or error_div).get_text(strip=True) if (first_child or error_div) else ''
                data.set_error(error_msg or "Access denied or unexpected page")
                return data

            # Request ID from kwarg
            request_id = kwargs.get('id')
            data.store("request.id", request_id)

            # Patient ID — hidden input is most reliable; link is fallback
            patient_id = extract_value_from_input(soup, name='strPacientId')
            if not patient_id:
                ids = extract_ids_from_links(soup, r'[Pp]acient/edit\.asp\?id=(\d+)')
                patient_id = ids[0] if ids else None
            if patient_id:
                data.store("patient.id", patient_id)
            else:
                data.set_error("Patient ID not found in request page")

            # Patient name — link text inside the patient detail div
            name_link = soup.find('a', href=re.compile(r'[Pp]acient/edit\.asp'))
            if name_link:
                name_text = re.sub(r'\xa0', ' ', name_link.get_text()).strip()
                if name_text:
                    data.store("patient.name", name_text)

            # CNP
            cnp = extract_value_from_input(soup, name='strCNP')
            if cnp:
                data.store("patient.cnp", cnp)
                parsed_cnp = parse_cnp(cnp)
                if parsed_cnp.get('valid'):
                    data.store("patient.gender", parsed_cnp.get("gender"))
                    data.store("patient.date", parsed_cnp.get("birth_date"))
                    data.store("patient.age", parsed_cnp.get("age"))

            # Request date + time (two separate inputs: DD/MM/YYYY and HH:MM)
            date_part = extract_value_from_input(soup, name='strRequestedDate')
            hour_part = extract_value_from_input(soup, name='strRequestedDateHour')
            if date_part:
                dt = parse_date_time(f"{date_part} {hour_part}".strip() if hour_part else date_part)
                data.store("request.date_time", dt.isoformat() if dt else date_part)

            # Priority (Normala / Urgenta)
            data.store("request.priority", self._select_text(soup, 'strPriorityId'))

            # Payment / hospitalization type (Spitalizare de zi / Ambulatoriu / etc.)
            data.store("request.payment_type", self._select_text(soup, 'strPaymentTypeId'))

            # Ordering physician
            data.store("request.physician", self._select_text(soup, 'strMedicId'))

            # Ward/section
            data.store("request.section", self._select_text(soup, 'strSectionCode'))

            # Clinical situation (SIUI field — closest to a diagnosis on this form)
            data.store("request.diagnosis", self._select_text(soup, 'SituatieClinicaId'))

            # Presentation/admission diagnosis (SIUI field, low-priority fallback —
            # like BuletinSolicitare.asp's "Diagnostic de trimitere", often just an
            # ICD billing code rather than real clinical text).
            data.store("request.diagnosis_referral", self._select_text(soup, 'DiagnosticIntPres'))

            # Justification (text input named "Justificare")
            data.store("request.justification", extract_value_from_input(soup, name='Justificare'))

            # Exam performed date (empty until marked as performed)
            performed_at = extract_value_from_input(soup, name='DataEfectuarii')
            if performed_at:
                data.store("performed_at", performed_at)

            # Supplementary info / clinical indication (textarea "strObs", labelled "Info suplimentare")
            ta = soup.find('textarea', {'name': 'strObs'})
            if ta:
                data.store("request.clinical_indication", ta.get_text(strip=True))

            # Reason for request / special indications (textareas under the
            # "Situatie clinica" section) — low-priority fallbacks in
            # resolve_clinical_indication().
            ta = soup.find('textarea', {'name': 'MotivSolicitare'})
            if ta:
                data.store("request.reason", ta.get_text(strip=True))
            ta = soup.find('textarea', {'name': 'IndicatiiSpeciale'})
            if ta:
                data.store("request.special_indications", ta.get_text(strip=True))

            # Request code, laboratory, and status from the header div
            # The div contains nested <p> tags so we use get_text() not string=
            # "Cerere paraclinic ET6987 / Laborator : Ecografie / ... / Status : Terminata"
            # Status wasn't previously extracted here — cancellation used to be
            # tracked purely as a local frontend flag (dataset.cancelled) set
            # right after a successful /cancel call, since nothing on this page
            # was read back to confirm it. Confirmed live (cerere 1743583,
            # 2026-08-10) that this same header div carries "Status : Cerere
            # anulata" for a cancelled request, plus a separate #divError
            # banner reading "CEREREA ESTE ANULATA" — both checked below so a
            # reload (or a different user/tab) now sees the real state instead
            # of trusting only the ephemeral local flag.
            for div in soup.find_all('div', class_='div_sectiunePACFULL_titlu'):
                header_text = div.get_text(' ', strip=True)
                if 'Cerere paraclinic' in header_text:
                    m = re.search(r'Cerere paraclinic\s+(\S+)', header_text)
                    if m:
                        data.store("request.code", m.group(1))
                    m = re.search(r'Laborator\s*:\s*([^/]+)', header_text)
                    if m:
                        data.store("request.laboratory", m.group(1).strip())
                    # Status has nothing bounding it on the right (no trailing
                    # "/" like the fields above) — a regex on header_text would
                    # also swallow the trailing "ISTORIC MODIFICARI" button
                    # label, which lives in a <b> sibling after the last <p>,
                    # not inside it (confirmed live: 4 <p> tags in document
                    # order — code, laboratory, payment type, status — with
                    # nothing else tag-wrapped in this div), so take that last
                    # <p> directly instead of trying to regex-bound it.
                    ps = div.find_all('p')
                    if ps:
                        data.store("request.status_text", ps[-1].get_text(strip=True))
                    break

            status_text = (data.get("request.status_text") or '').strip().lower()
            error_banner = soup.find('font', class_='error')
            banner_text = error_banner.get_text(strip=True).upper() if error_banner else ''
            cancelled = status_text == 'cerere anulata' or 'ANULATA' in banner_text
            data.store("cancelled", cancelled)
            data.store("not_sent", status_text == 'cerere netrimisa')

            # Exam names — four patterns in priority order:
            exams = []
            seen = set()

            def add_exam(text):
                t = text.strip()
                if t and t not in seen:
                    seen.add(t)
                    exams.append(t)

            # Pattern 0: cerere.asp generic rows — <tr class="tr_class_generic_1">
            #   <td class="tdh"><b>EXAM NAME</b>...</td>
            for row in soup.find_all('tr', class_='tr_class_generic_1'):
                td = row.find('td', class_='tdh')
                if td:
                    b = td.find('b')
                    if b:
                        add_exam(b.get_text(strip=True))

            # Pattern 1: numbered rows — cell[0] is digit, cell[1] is name
            for row in soup.find_all('tr'):
                cells = row.find_all('td')
                if len(cells) >= 2 and cells[0].get_text(strip=True).isdigit():
                    add_exam(cells[1].get_text(strip=True))

            # Pattern 2: checked checkboxes with adjacent text or label
            if not exams:
                for cb in soup.find_all('input', {'type': 'checkbox', 'checked': True}):
                    label = cb.find_next_sibling(string=True) or ''
                    if not label:
                        lbl_el = cb.find_next('label') or cb.find_parent('label')
                        label = lbl_el.get_text(strip=True) if lbl_el else ''
                    add_exam(str(label))

            # Pattern 3: <label> elements whose for= matches a checked checkbox id
            if not exams:
                checked_ids = {
                    cb.get('id') for cb in soup.find_all('input', {'type': 'checkbox', 'checked': True})
                    if cb.get('id')
                }
                for lbl in soup.find_all('label'):
                    if lbl.get('for') in checked_ids:
                        add_exam(lbl.get_text(strip=True))

            if exams:
                data.store_list("exams", exams)

            # Patient's recent requests — the link strip cerere.asp renders by
            # default: <a href="Cerere.asp?id=N"><b>EX6451</b>-10/09</a>. Date
            # has no year. The current request is the one with a #d9fad7
            # background; a trailing "*" / red colour marks a flagged one.
            previous = []
            for a in soup.find_all('a', href=re.compile(r'^Cerere\.asp\?id=\d+$', re.I)):
                b = a.find('b')
                m = re.search(r'id=(\d+)', a['href'])
                if not b or not m:
                    continue
                style = (a.get('style') or '').replace(' ', '').lower()
                rest = a.get_text(strip=True)[len(b.get_text(strip=True)):].lstrip('-')
                entry = {
                    'id': m.group(1),
                    'code': b.get_text(strip=True),
                    'day_month': rest.rstrip('*').strip(),
                    'current': 'background-color:#d9fad7' in style,
                    'flagged': rest.endswith('*') or 'color:red' in style,
                }
                previous.append(entry)
            if previous:
                data.store_list("request.previous", previous)

            # Radiology analyses — collect all Tip=1 validate calls and bi=1 edit calls
            # fn_validate_cerere('label', value, anl_id, id_grup, Tip=1)
            #   value=1 → not yet validated; value=0 → already validated
            # fn_EditRezultate('label', req, anl_id, bi=1) → manually editable
            validate_entries = {}  # anl_id -> info dict
            for m in re.finditer(
                r"fn_validate_cerere\s*\(['\"]([^'\"]+)['\"]\s*,\s*([01])\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*1\s*\)",
                html_content):
                anl_id = m.group(3)
                validate_entries[anl_id] = {
                    'anl_id': anl_id,
                    'label': m.group(1),
                    'validated': m.group(2) == '0',
                    'id_grup': m.group(4),
                    'editable': False,
                    'text': '',
                }
            for m in re.finditer(
                r"fn_EditRezultate\s*\(['\"]([^'\"]*)['\"],\s*\d+\s*,\s*['\"]?(\d+)['\"]?\s*,\s*1\s*\)",
                html_content):
                anl_id = m.group(2)
                if anl_id in validate_entries:
                    validate_entries[anl_id]['editable'] = True
                else:
                    validate_entries[anl_id] = {
                        'anl_id': anl_id,
                        'label': m.group(1),
                        'validated': False,
                        'id_grup': '0',
                        'editable': True,
                        'text': '',
                    }

            # Associate result text: walk rows in order, track current anl_id by header proximity
            current_anl_id = None
            for row in soup.find_all('tr', class_=re.compile(r'tr[e]?_class_generic_1')):
                classes = row.get('class', [])
                if 'tr_class_generic_1' in classes:
                    row_html = str(row)
                    for anl_id in validate_entries:
                        if anl_id in row_html:
                            current_anl_id = anl_id
                            break
                elif 'tre_class_generic_1' in classes and current_anl_id:
                    cells = row.find_all('td', class_='tdh')
                    if len(cells) >= 2 and 'Rezultat' in cells[0].get_text():
                        # Convert HTML formatting to markdown, divs to newlines
                        result_cell = cells[1]
                        # <br> first — html.parser nests following elements as
                        # children of an unclosed <br>, so extract them out before
                        # replacing to avoid silently dropping content. Real
                        # Hipocrate-authored reports can use bare <br>-separated
                        # text with no <div>/<p> at all (confirmed on report
                        # #1743482), so this must run even when no div/p exist.
                        for br in result_cell.find_all('br'):
                            for child in list(br.children):
                                br.insert_before(child)
                            br.replace_with('\n')
                        # Convert formatting tags to markdown
                        for tag in result_cell.find_all(['b', 'strong']):
                            if tag.get_text(strip=True):
                                tag.insert_before('**')
                                tag.insert_after('**')
                            tag.unwrap()
                        for tag in result_cell.find_all(['i', 'em']):
                            if tag.get_text(strip=True):
                                tag.insert_before('*')
                                tag.insert_after('*')
                            tag.unwrap()
                        for tag in result_cell.find_all('u'):
                            if tag.get_text(strip=True):
                                tag.insert_before('*')
                                tag.insert_after('*')
                            tag.unwrap()
                        # Convert div/p tags to newlines — legacy shape seen on
                        # reports written through Hipocrate's own editor, which
                        # can wrap every line (including an empty first one) in
                        # <div> rather than use <br> (confirmed on #1743548; we
                        # ourselves write <br>-separated text, see
                        # _text_to_report_html, but must still read this shape).
                        # insert_before (not just after) so the boundary before
                        # the very first div isn't lost — there's no preceding
                        # tag to hang an insert_after('\n') off of for that one.
                        for div in result_cell.find_all('div'):
                            div.insert_before('\n')
                            div.unwrap()
                        for p in result_cell.find_all('p'):
                            p.insert_before('\n')
                            p.unwrap()
                        text = result_cell.get_text(strip=False)
                        text = text.strip()
                        if text:
                            validate_entries[current_anl_id]['text'] = text

            if validate_entries:
                data.store_list("report", list(validate_entries.values()))

            return data
        except Exception as e:
            logger.error(f"Error parsing cerere data: {e}")
            data.set_error(str(e))
            return data

    async def fetch_and_parse(self, *args, **kwargs) -> HippoData:
        """Fetch and parse a request page, evicting it from the cache while the
        exam is still unperformed.

        cerere.asp carries live state (DataEfectuarii, cancellation) that
        changes outside this app too — at the modality or in Hipocrate's own
        UI — and nothing else invalidates the 7-day cache entry, so the
        Imaging tab kept offering Perform on an exam already performed
        (request 1771095). Same remedy as HippoClientImagingStudy: don't keep
        the unfinished version. Once performed_at is set (or the request is
        cancelled) the state is final, so it caches normally from then on.
        The page just parsed is still returned; only the next call refetches.
        """
        parsed_data = await super().fetch_and_parse(*args, **kwargs)
        if (parsed_data.get("status") != "error"
                and not parsed_data.get("performed_at")
                and not parsed_data.get("cancelled")):
            url = _format_request_url(self.request_url, **kwargs)
            await self.cache_demote(self.get_full_url(url))
            logger.debug(f"Evicted unperformed request page from cache: {url}")
        return parsed_data


class HippoClientFUPU(HippoClient):
    """Parses the ER intake/triage sheet (FUPU.asp, "Foaie UPU") — a multi-page
    printable form. Only the triage-priority checkbox group and a handful of
    core identifying fields are captured for now (page 1's header block); the
    free-text anamnesis/exam-findings/GCS/medication pages are not parsed.

    Most fields on this form have no stable id — they're plain disabled
    checkboxes and readonly <input>s laid out next to their (untranslated)
    label text, so lookups here are text-anchored rather than id-anchored,
    except RefID_FUPU_Editabil, which is a fixed id.
    """

    # Romanian triage-level codes → English (the nearest ESI/CTAS-style terms;
    # base FHIR has no dedicated ED-triage-acuity CodeSystem to defer to).
    _TRIAGE_PRIORITY_EN = {
        '30': 'Resuscitation',
        '31': 'Critical',
        '32': 'Urgent',
        '33': 'Non-urgent',
        '34': 'Routine',
    }

    def __init__(self, service_url=None, request=None):
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/gen_printabile/FUPU.asp?id={id}&tip=1"

    @staticmethod
    def _box_time(soup: BeautifulSoup, label: str) -> Optional[str]:
        """The first "HH:MM" input value after the text node holding label;
        None when absent, blank or 00:00 (an empty box prints as 00:00)."""
        node = soup.find(string=lambda s: s and label in s)
        if not node:
            return None
        el = node.find_next('input')
        value = (el.get('value') or '').strip() if el else ''
        if not re.fullmatch(r'\d{1,2}:\d{2}', value) or value in ('0:00', '00:00'):
            return None
        return value

    @staticmethod
    def _checkbox_group_choice(soup: BeautifulSoup, first_option_text: str):
        """Given the group's first option's own label text (e.g. "30-Resuscit."),
        locate that checkbox group's containing <td> and return (code, text)
        for whichever checkbox in it is checked, or (None, None) if none is —
        these are mutually-exclusive radio-style groups implemented as
        disabled checkboxes, one per <td>."""
        marker = soup.find(string=lambda s: s and first_option_text in s)
        td = marker.find_parent('td') if marker else None
        if not td:
            return None, None
        for inp in td.find_all('input', {'type': 'checkbox'}):
            if inp.get('checked') is None:
                continue
            label = inp.find_next_sibling(string=True) or ''
            m = re.match(r'\s*(\d+)-\s*(.+)', label)
            return (m.group(1), m.group(2).strip()) if m else (None, label.strip() or None)
        return None, None

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        data = HippoData(status="success", message="")
        try:
            soup = BeautifulSoup(html_content, 'html.parser')

            if not self.is_expected_page(soup, 'FOAIE UPU'):
                data.set_error(f"Unexpected page for FUPU: {self.get_title(soup)}")
                logger.warning(f"{data['message']}: {self.get_error(soup)}")
                return data

            data.store("fupu.id", kwargs.get('id'))

            ref_input = soup.find(id='RefID_FUPU_Editabil')
            if ref_input:
                data.store("fupu.record_number", (ref_input.get('value') or '').strip())
                # The DATA box's own readonly input is a later sibling of the
                # record-number input, wrapped in the next AliniereDreapta span.
                date_span = ref_input.find_next_sibling('span', class_='AliniereDreapta')
                date_input = date_span.find('input') if date_span else None
                if date_input:
                    data.store("fupu.date", (date_input.get('value') or '').strip())

            # Box 10 "Preluat de: La ora HH:MM" is the ER intake time (the
            # patient's arrival, queuestats.py), box 11 the first medical
            # consult; each has a hidden readonly input carrying "HH:MM".
            data.store("fupu.intake_time", self._box_time(soup, '10-Preluat de'))
            data.store("fupu.first_consult_time", self._box_time(soup, '11-Ora prim consult'))

            code, text = self._checkbox_group_choice(soup, '30-Resuscit.')
            data.store("fupu.triage_priority_code", code)
            data.store("fupu.triage_priority", self._TRIAGE_PRIORITY_EN.get(code, text))

            code, text = self._checkbox_group_choice(soup, '13-SAJ')
            data.store("fupu.arrival_mode_code", code)
            data.store("fupu.arrival_mode", text)

            code, text = self._checkbox_group_choice(soup, '17-Domiciliu')
            data.store("fupu.arrival_source_code", code)
            data.store("fupu.arrival_source", text)

            # "Motivul prezentarii:" prints into a <b class="afisareInPrint">
            # companion (populated at print time); fall back to the live
            # textarea's own text for an unprinted/freshly-saved record.
            motiv_label = soup.find(string=lambda s: s and 'Motivul prezentarii' in s)
            if motiv_label:
                b = motiv_label.find_next('b', class_='afisareInPrint')
                reason = b.get_text(strip=True) if b else ''
                if not reason:
                    ta = soup.find('textarea', id='PG1MotivPR')
                    reason = ta.get_text(strip=True) if ta else ''
                if reason:
                    data.store("fupu.presentation_reason", reason)

            return data
        except Exception as e:
            logger.error(f"Error parsing FUPU data: {e}")
            data.set_error(str(e))
            return data


class HippoClientTriage(HippoClient):
    """Resolves a request's ER presentation/triage data for the Schedule page's
    per-row UPU (ER) section badges.

    Not a single-page scraper: chains cerere.asp (section + patient id) →
    patient page (for the FUPU/presentation id list) → the most recent
    FUPU.asp. Only meaningful for UPU (ER) orders — identified by cerere.asp's
    own "Sectia" department field, more reliable than the payment-type flag
    (an ER patient can still be billed under a non-Urgenta payment type).
    Best-effort — many requests have no saved FUPU sheet yet.
    """

    # fupu.* key -> flat key on this class's own result. triage_priority/
    # triage_priority_code are used for the Schedule page's triage badge.
    _FUPU_FIELDS = {
        "fupu.triage_priority": "triage_priority",
        "fupu.triage_priority_code": "triage_priority_code",
        "fupu.record_number": "record_number",
        "fupu.date": "date",
        "fupu.arrival_mode": "arrival_mode",
        "fupu.arrival_source": "arrival_source",
        "fupu.presentation_reason": "presentation_reason",
    }

    async def fetch_and_parse(self, id=None, **kwargs) -> HippoData:
        data = HippoData(status="success", message="")
        for flat_key in self._FUPU_FIELDS.values():
            data.store(flat_key, None)

        cerere_client = HippoClientCerere(self.service_url, self.request)
        cerere_data = await cerere_client.fetch_and_parse(id=id)
        if cerere_data.get('status') == 'error':
            return cerere_data

        if (cerere_data.get('request.section') or '').strip().upper() != 'UPU':
            return data

        patient_id = cerere_data.get('patient.id')
        if not patient_id:
            return data

        patient_client = HippoClientPatient(self.service_url, self.request)
        patient_data = await patient_client.fetch_and_parse(id=patient_id)
        presentation_ids = patient_data.get('presentation')
        if not presentation_ids:
            return data

        # Most recent presentation — a different id namespace than
        # request_id/patient_id — is the one with the highest numeric id.
        # A non-numeric entry (malformed scrape) degrades to "no triage data"
        # like every other missing-data branch here, rather than a raw
        # ValueError bubbling out of this request as an unhandled 500.
        if isinstance(presentation_ids, list):
            try:
                presentation_id = max(presentation_ids, key=lambda pid: int(pid))
            except (TypeError, ValueError):
                logger.warning("Non-numeric presentation id(s) for patient %s: %r",
                                patient_id, presentation_ids)
                return data
        else:
            presentation_id = presentation_ids
        fupu_client = HippoClientFUPU(self.service_url, self.request)
        fupu_data = await fupu_client.fetch_and_parse(id=presentation_id)
        if fupu_data.get('status') != 'error':
            for fupu_key, flat_key in self._FUPU_FIELDS.items():
                data.store(flat_key, fupu_data.get(fupu_key))
        return data


class HippoClientBuletinSolicitare(HippoClient):
    """Parses the request/order form (BuletinSolicitare.asp) — one lightweight fetch
    (plain table, no <select> reload) that gives region, indication and, crucially,
    the *ordering* physician ("Medic solicitant"), distinct from the patient's
    attending physician ("Medic curant"). cerere.asp's strMedicId only ever exposes
    the latter, which is the wrong referrer whenever the two differ.

    type=63&IdP=70 work for every modality tested (eco/radio/ct), not just ultrasound
    despite the page always being titled "FISA SOLICITARE ECOGRAFIE".
    """

    def __init__(self, service_url=None, request=None):
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/PARA/Printabile/BuletinSolicitare.asp?id={id}&type=63&IdP=70"

    @staticmethod
    def _field(table_html: str, label: str) -> str:
        # [^<] rather than \s* so parenthetical filler between a label and its
        # value (e.g. "Indicatii speciale (denumire detaliata...): <b>...")
        # doesn't need to be spelled out verbatim — it still can't cross a tag
        # boundary, so this remains anchored to the label's own <b>, not a
        # neighbouring field's.
        m = re.search(re.escape(label) + r'[^<]*<b>(.*?)</b>', table_html, re.DOTALL)
        return re.sub(r'<[^>]+>', ' ', m.group(1)).strip() if m else ''

    @staticmethod
    def _input_field(table_html: str, id_suffix: str) -> str:
        """Value for an <input id="...{suffix}" ...> whose id prefix varies by
        exam type (e.g. "EXECO_GR" vs some other department's "..._GR").
        Prefers the printed "afisareInPrint" companion <p> (populated at
        print time) and falls back to the live input's value attribute."""
        m = re.search(r'id="[A-Za-z0-9]*' + re.escape(id_suffix) + r'_text"[^>]*>([^<]*)<', table_html)
        text = m.group(1).strip() if m else ''
        if text:
            return text
        m = re.search(r'id="[A-Za-z0-9]*' + re.escape(id_suffix) + r'"[^>]*\bvalue="([^"]*)"', table_html)
        return m.group(1).strip() if m else ''

    @staticmethod
    def _format_age(age_years: int, birth_date_str: str) -> str:
        if age_years >= 1:
            return f"{age_years}y"
        birth_date = datetime.strptime(birth_date_str, '%Y-%m-%d')
        today = datetime.today()
        months = (today.year - birth_date.year) * 12 + (today.month - birth_date.month)
        if today.day < birth_date.day:
            months -= 1
        return f"{max(months, 0)}m"

    @staticmethod
    def _format_age_from_varsta(varsta_text: str) -> str:
        """Fallback for when CNP is missing/invalid: Hipocrate's own precomputed
        "Varsta" text, e.g. "17 ANI si 4 LUNI si 26 ZILE" -> "17y", or
        "0 ANI si 3 LUNI si 2 ZILE" -> "3m"."""
        years_m = re.search(r'(\d+)\s*ANI', varsta_text, re.IGNORECASE)
        years = int(years_m.group(1)) if years_m else 0
        if years >= 1:
            return f"{years}y"
        months_m = re.search(r'(\d+)\s*LUNI', varsta_text, re.IGNORECASE)
        months = int(months_m.group(1)) if months_m else 0
        return f"{months}m"

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        data = HippoData(status="success", message="")
        try:
            soup = BeautifulSoup(html_content, 'html.parser')

            if not self.is_expected_page(soup, 'FISA DE SOLICITARE'):
                data.set_error(f"Unexpected page for BuletinSolicitare: {self.get_title(soup)}")
                logger.warning(f"{data['message']}: {self.get_error(soup)}")
                return data

            data.store("request.id", kwargs.get('id'))

            table = soup.find('table', class_='Rap_table_class_generic')
            if not table:
                # Valid page whose form body is empty (e.g. "FISA SOLICITARE
                # ECOGRAFIE" for a request created without the SIUI form,
                # cerere 1763334): not an error, just no solicitation data —
                # callers fall back to cerere.asp. Keep the header's fields.
                m = re.search(r'Departamentul:\s*</b>\s*([^<]*)', html_content)
                if m:
                    data.store("request.section", m.group(1).strip())
                m = re.search(r'Cod:\s*<b>\s*([^<\s]+)', html_content)
                if m:
                    data.store("request.code", m.group(1))
                return data
            table_html = str(table)

            data.store("request.organ", self._field(table_html, 'Organ tinta / segment anatomic *'))
            data.store("request.section", self._field(table_html, 'Sectia:'))
            data.store("request.justification", self._field(table_html, 'Justificare:'))
            data.store("request.clinical_situation", self._field(table_html, 'Situatie clinica:'))
            data.store("request.diagnosis_referral", self._field(table_html, 'Diagnostic de trimitere:'))

            # Not every exam type has "Organ tinta / segment anatomic" (e.g. CT/MRI
            # forms use "Investigatii" for the procedure name instead) — capture it
            # separately so callers can fall back to it when request.organ is empty.
            data.store("request.investigation", self._field(table_html, 'Investigatii:'))
            data.store("request.priority", self._field(table_html, 'Prioritate:'))
            data.store("request.admission_number", self._field(table_html, 'Nr. F.O.:'))
            data.store("request.clinical_data", self._field(table_html, 'Date clinico-paraclinice,probleme diagnostice:'))
            data.store("request.special_indications", self._field(table_html, 'Indicatii speciale'))
            data.store("request.chapter", self._field(table_html, 'Capitol:'))
            data.store("request.subchapter", self._field(table_html, 'Subcapitol:'))
            data.store("request.guideline_decision", self._field(table_html, 'Decizie Ghid:'))
            data.store("request.prior_imaging", self._input_field(table_html, '_examen_img'))

            # "Medic curant:" sometimes carries TWO adjacent <b> tags with no
            # separator: the first is the actual attending physician, the second
            # is the ordering physician ("Medic solicitant") whose name got
            # printed here instead of on its own signature line below — that
            # line then prints with nothing in front of it (see the fallback
            # a few lines down). _field() would only ever see the first <b>.
            curant_m = re.search(r'Medic curant:\s*((?:<b>.*?</b>\s*)+)', table_html, re.DOTALL)
            curant_names = [n for n in (re.sub(r'<[^>]+>', '', b).strip()
                                         for b in re.findall(r'<b>(.*?)</b>', curant_m.group(1))) if n] if curant_m else []
            data.store("request.physician_curant", curant_names[0] if curant_names else '')

            data.store("patient.family_name", self._field(table_html, 'Nume:'))
            data.store("patient.given_name", self._field(table_html, 'Prenume:'))
            if data.get("patient.family_name") or data.get("patient.given_name"):
                data.store("patient.name", f"{data.get('patient.family_name', '')} {data.get('patient.given_name', '')}".strip())
            data.store("patient.phone", self._field(table_html, 'Telefon:'))
            data.store("patient.weight", self._input_field(table_html, '_GR'))
            data.store("patient.height", self._input_field(table_html, '_IE'))
            pregnant_m = re.search(r'Sarcina:\s*([^<\s]+)', table_html)
            data.store("patient.pregnant", pregnant_m.group(1).strip() if pregnant_m else '')

            cnp_raw = self._field(table_html, 'CNP:')
            parsed_cnp = parse_cnp(cnp_raw) if cnp_raw else {}
            if parsed_cnp.get("valid"):
                data.store("patient.cnp", cnp_raw)
                data.store("patient.gender", parsed_cnp.get("gender"))
                data.store("patient.date", parsed_cnp.get("birth_date"))
                data.store("patient.age", self._format_age(parsed_cnp["age"], parsed_cnp["birth_date"]))
            else:
                varsta_raw = self._field(table_html, 'Varsta:')
                if varsta_raw:
                    data.store("patient.age", self._format_age_from_varsta(varsta_raw))

            # "Medic solicitant" (the true orderer) is a signature block: the name
            # comes BEFORE its own label, in the last <td colspan="2"> of the table.
            solicitant_m = re.search(
                r'<td colspan="2"><b>(.*?)</b>\s*<br/?>\s*<br/?>\s*Medic solicitant',
                table_html, re.DOTALL)
            physician_solicitant = re.sub(r'<[^>]+>', ' ', solicitant_m.group(1)).strip() if solicitant_m else ''
            if not physician_solicitant and len(curant_names) > 1:
                physician_solicitant = curant_names[1]
            data.store("request.physician_solicitant", physician_solicitant)

            date_raw = self._field(table_html, 'Data solicitarii:')
            if date_raw:
                dt = parse_date_time(date_raw)
                data.store("request.date_time", dt.isoformat() if dt else date_raw)

            self._derive_request_fields(data)
            return data
        except Exception as e:
            logger.error(f"Error parsing BuletinSolicitare data: {e}")
            data.set_error(str(e))
            return data

    async def fetch_and_parse(self, *args, **kwargs) -> HippoData:
        """Parse BuletinSolicitare and attach the request page's workflow state
        (status text, cancellation, performed-at) for ServiceRequest.status."""
        parsed_data = await super().fetch_and_parse(*args, **kwargs)
        if parsed_data.get("status") != "error":
            await _attach_request_state(self, parsed_data, **kwargs)
            _use_requested_date(parsed_data)
            # The request page's status text is unreliable for imaging (can still
            # read "Trimisa in laborator" after validation), so once performed,
            # take the report's own validation state (cached imaging page).
            if parsed_data.get("performed_at") and not parsed_data.get("cancelled"):
                try:
                    study = await HippoClientImagingStudy(self.service_url, self.request).fetch_and_parse(**kwargs)
                    if study.get("status") != "error":
                        flags = _validated_flags(study.get("studies") or [])
                        n_ok = sum(1 for _, ok in flags if ok)
                        parsed_data.store("report.state",
                                          "none" if not flags else "validated" if n_ok == len(flags)
                                          else "partial" if n_ok else "written")
                except Exception as e:
                    logger.warning(f"Could not fetch imaging report for request status: {e}")
        return parsed_data

    @staticmethod
    def _derive_request_fields(data: HippoData) -> None:
        """Store the values consumers want ready-made, so /api/request/{id}
        and the FHIR ServiceRequest agree without repeating the logic:

        request.requester  attending physician ("Medic curant"), falling back
                           to "Medic solicitant" only when none is recorded
                           (the solicitant is often just whoever typed the
                           order in, e.g. a nurse).
        request.region     short region label ("Abdomen") abstracted from the
                           procedure name via regions.cfg — "Organ tinta /
                           segment anatomic" isn't on every exam type's form
                           (CT/MRI forms use "Investigatii"), so falls back to
                           that for the same lookup. Unknown is left unset.
        request.indication resolve_clinical_indication() over this form's
                           clinical fields; unset when none is meaningful.
        """
        requester = data.get("request.physician_curant") or data.get("request.physician_solicitant")
        if requester:
            data.store("request.requester", requester)
        procedure_name = data.get("request.organ") or data.get("request.investigation")
        if procedure_name:
            _, region = identify_study_type_and_region(procedure_name)
            if region and region != "unknown":
                data.store("request.region", region.replace("_", " ").title())
        indication = resolve_clinical_indication(solicitare_data=data)
        if indication:
            data.store("request.indication", indication)

    def fhir_response(self, parsed_data: HippoData, id=None, **kwargs) -> Union[FHIRServiceRequest, FHIROperationOutcome]:
        request_id = id or parsed_data.get("request.id", "")
        try:
            if parsed_data.get("status") == "error":
                return FHIROperationOutcome.from_error(
                    message=parsed_data.get("message", "Error parsing BuletinSolicitare data"),
                    code="processing",
                    severity="error"
                )

            fhir_sr = FHIRServiceRequest(id=request_id, status=_request_status(parsed_data), intent="order")

            identifiers = []
            if request_id:
                identifiers.append({"value": request_id})
            admission_number = parsed_data.get("request.admission_number")
            if admission_number:
                identifiers.append({"type": {"text": "F.O."}, "value": admission_number})
            if identifiers:
                fhir_sr["identifier"] = identifiers

            # Ordering physician takes priority — falls back to the attending
            # physician only when no distinct orderer was recorded.
            referrer = parsed_data.get("request.requester")
            if referrer:
                fhir_sr["requester"] = FHIRReference(display=referrer)

            priority_map = {"normala": "routine", "urgenta": "urgent"}
            priority = priority_map.get((parsed_data.get("request.priority") or "").strip().lower())
            if priority:
                fhir_sr["priority"] = priority

            # Abstract the raw procedure name (e.g. "ULTRASONOGRAFIA ABDOMINALA
            # (INCLUSIV PELVIS)") down to a short region label ("Abdomen"), same
            # as ImagingStudy's series.bodySite — regions.cfg-driven, so this
            # matches what the schedule timeline showed before it was switched
            # to this endpoint. "Organ tinta / segment anatomic" isn't on every
            # exam type's form (CT/MRI forms use "Investigatii" instead), so
            # fall back to that for the same lookup.
            procedure_name = parsed_data.get("request.organ") or parsed_data.get("request.investigation")
            if procedure_name:
                fhir_sr["code"] = FHIRCodeableConcept(text=procedure_name)
            region = parsed_data.get("request.region")
            if region:
                fhir_sr["bodySite"] = [FHIRCodeableConcept(text=region)]

            section = parsed_data.get("request.section")
            if section:
                fhir_sr["note"] = [{"text": section}]

            indication = parsed_data.get("request.indication")
            if indication:
                fhir_sr["note"] = (fhir_sr.get("note") or []) + [
                    {"text": indication, "category": [{"text": "clinical-indication"}]}
                ]

            guideline_bits = [t for t in (
                parsed_data.get("request.chapter"),
                parsed_data.get("request.subchapter"),
                parsed_data.get("request.guideline_decision"),
            ) if is_meaningful_text(t)]
            if guideline_bits:
                fhir_sr["note"] = (fhir_sr.get("note") or []) + [
                    {"text": " / ".join(guideline_bits), "category": [{"text": "guideline-decision"}]}
                ]

            prior_imaging = parsed_data.get("request.prior_imaging")
            if is_meaningful_text(prior_imaging):
                fhir_sr["note"] = (fhir_sr.get("note") or []) + [
                    {"text": prior_imaging, "category": [{"text": "prior-imaging"}]}
                ]

            # `subject.display` stays age-only — the schedule frontend composes
            # "NAME, N ani" itself from a name it already has plus this display
            # text (see 4f66cb0), so changing the format here would break that.
            # Everything else this form exposes about the patient goes on
            # `subject.identifier`/`extension` instead, for consumers hitting
            # this endpoint directly without a schedule row's name in hand.
            age = parsed_data.get("patient.age")
            if age:
                fhir_sr["subject"] = FHIRReference(display=age)

            cnp = parsed_data.get("patient.cnp")
            if cnp and self.request:
                # Same NamingSystem convention as HippoClientPatient's CNP identifier.
                fhir_sr.setdefault("subject", FHIRReference())["identifier"] = {
                    "use": "official",
                    "system": f"{self.request.scheme}://{self.request.host}/fhir/NamingSystem/patient-cnp",
                    "value": cnp,
                }

            extensions = []
            for url, value in (
                ("patientName", parsed_data.get("patient.name")),
                ("patientGender", parsed_data.get("patient.gender")),
                ("patientBirthDate", parsed_data.get("patient.date")),
                ("patientPhone", parsed_data.get("patient.phone")),
                ("patientWeight", parsed_data.get("patient.weight")),
                ("patientHeight", parsed_data.get("patient.height")),
                ("patientPregnant", parsed_data.get("patient.pregnant")),
            ):
                if value:
                    extensions.append({"url": url, "valueString": value})
            if extensions:
                fhir_sr["extension"] = extensions

            date_time = parsed_data.get("request.date_time")
            if date_time:
                fhir_sr["authoredOn"] = date_time
            # When the exam was performed (cerere.asp DataEfectuarii), as the
            # schedule's ServiceRequest gives it; omitted until performed.
            performed_at = parsed_data.get("performed_at")
            if performed_at:
                fhir_sr["occurrenceDateTime"] = _iso_minutes(performed_at)

            return fhir_sr
        except Exception as e:
            logger.error(f"Error converting BuletinSolicitare data to FHIR: {e}")
            return FHIROperationOutcome.from_exception(e, code="exception")


class HippoClientPresentation(HippoClient):
    """Parses an outpatient/ER presentation printable form (/gen_printabile/FisaPrezentare.asp)."""

    def __init__(self, service_url=None, request=None):
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/gen_printabile/FisaPrezentare.asp?relname=PR&id={id}"
        self.form_url = "/files/presentation.asp?id={id}"

    async def fetch_and_parse(self, *args, **kwargs):
        """The printable sheet (treatment, transport, outcome) merged with the
        editable visit form (triage, reason, history, consults, linked
        admission) — each page carries fields the other lacks. Both pages are
        cached; a form failure leaves the printable data intact."""
        data = await super().fetch_and_parse(*args, **kwargs)
        if data.get("status") == "error":
            return data
        try:
            html, error = await self.get_page(_format_request_url(self.form_url, **kwargs))
            if html and not error:
                self._merge_form(BeautifulSoup(html, 'html.parser'), data)
            elif error:
                logger.warning(f"Presentation form page failed for {kwargs.get('id')}: {error}")
        except Exception as e:
            logger.warning(f"Presentation form parse failed for {kwargs.get('id')}: {e}")
        return data

    @staticmethod
    def _merge_form(soup, data: HippoData) -> None:
        def value(element_id):
            return extract_value_from_input(soup, element_id=element_id)

        # "cod N" matches the UPU sheet's triage code 30+N (verified on 12 visits)
        triage_code = _select_current(soup, 'EmergencyStatusCode')
        m = re.match(r'cod\s*(\d)$', triage_code)
        if m:
            data.store("presentation.triage_code", triage_code)
            level = HippoClientFUPU._TRIAGE_PRIORITY_EN.get(str(30 + int(m.group(1))))
            if level:
                data.store("presentation.triage", level)
        data.store("presentation.triage_nurse", _select_current(soup, 'selAsistTriaj') or None)
        triage_time = " ".join(v for v in (value('strDateTriaj'), value('strTimeTriaj')) if v)
        data.store("presentation.triage_time", triage_time or None)
        data.store("presentation.consult_type", _select_current(soup, 'sCUType') or None)
        data.store("presentation.antecedents", value('strAntecedente') or None)
        if not data.get("presentation.reason"):
            data.store("presentation.reason", extract_text_from_element(soup, element_id='strPresReason') or None)
        if not data.get("presentation.diagnosis"):
            data.store("presentation.diagnosis", value('Diagnosis') or None)

        # "Lista examinari / consulturi": Cod | Sectie | Medic | Data/Ora | Decizie
        title = next((d for d in soup.find_all('div', class_=re.compile(r'_titlu$'))
                      if 'Lista examinari' in d.get_text(' ', strip=True)), None)
        consults = []
        if title is not None:
            for tr in title.parent.find_all('tr'):
                cells = [td.get_text(' ', strip=True) for td in tr.find_all('td', recursive=False)]
                if len(cells) >= 5 and cells[0].isdigit():
                    consults.append({"code": cells[0], "section": cells[1], "medic": cells[2],
                                     "date_time": cells[3], "decision": cells[4]})
        if consults:
            data.store_list("presentation.consults", consults)

        # Admission this visit led to, if any
        checkin_id, record_number, adm = _header_block(soup, 'Internare [')
        if adm:
            data.store("admission.checkin_id", checkin_id or None)
            data.store("admission.number", record_number.strip('[] ') or None)
            for key, label in (("date_time", "Data"), ("section", "Sectie"), ("medic", "Medic"),
                               ("type", "Tip"), ("criteria", "Criteriu")):
                data.store(f"admission.{key}", adm.get(label) or None)

    # Maps decision display text → (fhir_code, is_final)
    # fhir_code maps to hospitalization.dischargeDisposition coding
    _DECISION = {
        'preluat upu':                    ('in-progress',  False),
        'alta unitate sanitara':          ('other-hcf',    True),
        'decedat (upu)':                  ('exp',          True),
        'internare':                      (None,           True),   # → inpatient encounter begins
        'internat la decizia medic upu':  (None,           True),   # → inpatient encounter begins
        'plecat din upu la domiciliu':    ('home',         True),
        'plecat fara aviz':               ('aadvice',      True),
        'plecat fara consult':            ('aadvice',      True),
        'plecat in asezaminte sociale':   ('long',         True),
    }

    @staticmethod
    def _v(cell: str, prefix: str) -> str:
        """Strip a label prefix from a table cell and return the value, or '' if absent."""
        s = cell.strip()
        if s.startswith(prefix):
            return s[len(prefix):].strip()
        return ''

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        data = HippoData(status="success", message="")
        try:
            soup = BeautifulSoup(html_content, 'html.parser')
            title = self.get_title(soup)
            if not title or 'prezentare' not in title.lower():
                data.set_error(f"Unexpected page for Presentation: {title}")
                logger.warning(data['message'])
                return data

            if 'id' in kwargs:
                data.store("presentation.id", kwargs["id"])

            # Header div: "FISA PREZENTARE\nCod prezentare:{id}\nData prezentare:{date}"
            header_div = soup.find('div', string=re.compile(r'FISA PREZENTARE'))
            if not header_div:
                # fallback: find by partial text
                for div in soup.find_all('div'):
                    if 'FISA PREZENTARE' in div.get_text():
                        header_div = div
                        break
            if header_div:
                lines = [t.strip() for t in header_div.get_text('\n').split('\n') if t.strip()]
                for line in lines:
                    if line.startswith('Cod prezentare:'):
                        data.store("presentation.id", line[len('Cod prezentare:'):].strip())
                    elif line.startswith('Data prezentare:'):
                        raw_dt = line[len('Data prezentare:'):].strip()
                        dt = parse_date_time(raw_dt)
                        if dt:
                            data.store("presentation.date_time", dt.strftime("%d/%m/%Y %H:%M"))

            # Table rows — fixed positions in the printable layout
            rows = []
            for tr in soup.find_all('tr'):
                cells = [td.get_text(' ', strip=True) for td in tr.find_all('td')]
                if any(c.strip() for c in cells):
                    rows.append(cells)

            # Row: [name, gender, age, registry_nr/year] — the row right before
            # "Data nasterii:" (the rows above it are the page's close links).
            dob_idx = next((i for i, c in enumerate(rows) if c[0].startswith('Data nasterii:')), None)
            if dob_idx:
                name_row = rows[dob_idx - 1]
                data.store("patient.name", name_row[0])
                if len(name_row) >= 2 and name_row[1] in ('M', 'F'):
                    data.store("patient.gender", 'male' if name_row[1] == 'M' else 'female')
                if len(name_row) >= 3:
                    data.store("patient.age", name_row[2])

            for cells in rows:
                n = len(cells)

                # Row: [Data nasterii: {dob}, Act: {}, CNP: {cnp}]
                if n >= 1 and cells[0].startswith('Data nasterii:'):
                    data.store("patient.birth_date", self._v(cells[0], 'Data nasterii:'))
                    if n >= 3:
                        cnp_raw = self._v(cells[2], 'CNP:')
                        if cnp_raw:
                            parsed = parse_cnp(cnp_raw)
                            if parsed.get("valid"):
                                data.store("patient.cnp", cnp_raw)
                                if not data.get("patient.gender"):
                                    data.store("patient.gender", parsed["gender"])
                                data.store("patient.birth_date", parsed["birth_date"])
                                data.store("patient.age", parsed["age"])

                # Row: [Prenume mama: {}, Prenume tata: {}, Adresa: {addr}, Mediu: {rural/urban}]
                elif n >= 1 and cells[0].startswith('Prenume mama:'):
                    if n >= 3:
                        data.store("patient.address", self._v(cells[2], 'Adresa:'))
                    if n >= 4:
                        data.store("patient.mediu", self._v(cells[3], 'Mediu:'))

                # Row: [Telefon: {}, Sector/Judet: {}, Localitate: {}, Tara: {}]
                elif n >= 1 and cells[0].startswith('Telefon:'):
                    data.store("patient.phone",  self._v(cells[0], 'Telefon:'))
                    if n >= 2:
                        data.store("patient.county", self._v(cells[1], 'Sector/Judet:'))
                    if n >= 3:
                        data.store("patient.city",   self._v(cells[2], 'Localitate:'))

                # Row: [Alte asigurari medicale: {}, Observatii medicale: {}]
                elif n >= 2 and cells[0].startswith('Alte asigurari medicale:'):
                    data.store("patient.observations", self._v(cells[1], 'Observatii medicale:') or None)

                # Row: [Casa de asigurari: {}, Judetul casei: {}, Nr.carnet: {}, Reducere: {}]
                elif n >= 1 and cells[0].startswith('Casa de asigurari:'):
                    data.store("patient.insurance", self._v(cells[0], 'Casa de asigurari:'))

                # Row: [Tip venire: {}, Judet venire: {}, Tip vehicul: {}, Nr.vehicul: {}]
                elif n >= 1 and cells[0].startswith('Tip venire:'):
                    data.store("presentation.transport_type",   self._v(cells[0], 'Tip venire:'))
                    if n >= 3:
                        data.store("presentation.transport_vehicle", self._v(cells[2], 'Tip vehicul:'))
                    if n >= 4:
                        data.store("presentation.transport_number",  self._v(cells[3], 'Nr.vehicul:'))

                # Row: [Sectie prezentare: {}, Medic prezentare: {}, Motiv: {}, Decizie: {}]
                elif n >= 1 and cells[0].startswith('Sectie prezentare:'):
                    data.store("presentation.section", self._v(cells[0], 'Sectie prezentare:'))
                    if n >= 2:
                        data.store("presentation.medic",    self._v(cells[1], 'Medic prezentare:'))
                    if n >= 3:
                        data.store("presentation.reason",   self._v(cells[2], 'Motiv:'))
                    if n >= 4:
                        data.store("presentation.decision", self._v(cells[3], 'Decizie:'))

            # Consult div: "Consult de specialitate in: {section}\nNr.reg: {nr}"
            for div in soup.find_all('div'):
                txt = div.get_text(' ', strip=True)
                if txt.startswith('Consult de specialitate in:'):
                    lines = [l.strip() for l in div.get_text('\n').split('\n') if l.strip()]
                    for line in lines:
                        if line.startswith('Consult de specialitate in:'):
                            data.store("presentation.consult_section",
                                       line[len('Consult de specialitate in:'):].strip())
                        elif line.startswith('Nr.reg:'):
                            data.store("presentation.registry",
                                       line[len('Nr.reg:'):].strip().split()[0])

            # Clinical block after the consult: "Cod OMS:", "diagnostic:",
            # "Tratament:" (one line per drug), "Detalii:", "Recomandari:" —
            # each in its own innermost div/p — plus the initial/final
            # diagnosis textareas.
            labels = {'Cod OMS:': 'icd_code', 'diagnostic:': 'diagnosis',
                      'Detalii:': 'details', 'Recomandari:': 'recommendations'}
            for el in soup.find_all(['div', 'p']):
                if el.find(['div', 'p']):
                    continue
                own = el.get_text(' ', strip=True)
                for label, key in labels.items():
                    if own.startswith(label) and own[len(label):].strip():
                        data.store(f"presentation.{key}", own[len(label):].strip())
                if own.startswith('Tratament:'):
                    drugs = [l.strip() for l in el.get_text('\n').split('\n') if l.strip()][1:]
                    if drugs:
                        data.store_list("presentation.treatment", drugs)
            data.store("presentation.diagnosis_initial", extract_text_from_element(soup, element_id='DiagInitial') or None)
            data.store("presentation.diagnosis_final", extract_text_from_element(soup, element_id='DiagFinal') or None)

            return data
        except Exception as e:
            logger.error(f"Error parsing presentation data: {e}")
            data.set_error(str(e))
            return data

    def fhir_response(self, parsed_data: HippoData, **kwargs) -> Union[FHIREncounter, FHIROperationOutcome]:
        """Convert parsed presentation HippoData to a FHIR R4 Encounter (ambulatory/emergency)."""
        try:
            if parsed_data.get("status") == "error":
                return FHIROperationOutcome.from_error(
                    message=parsed_data.get("message", "Presentation not found"),
                    code="not-found",
                    severity="error"
                )

            presentation_id = parsed_data.get("presentation.id", "")
            section = parsed_data.get("presentation.section", "")
            decision_text = (parsed_data.get("presentation.decision") or "").strip()
            decision_key  = re.sub(r'\s*\(F\)\s*$', '', decision_text).strip().lower()
            disp_code, is_final = self._DECISION.get(decision_key, (None, True))
            enc_status = "finished" if is_final else "in-progress"

            # UPU = emergency department → EMER class; otherwise ambulatory
            is_emer = section.upper() in ("UPU", "CPU", "URGENTA", "URGENTE")
            encounter_class = "EMER" if is_emer else "AMB"
            encounter_class_display = "emergency" if is_emer else "ambulatory"
            encounter_type_display = "Emergency presentation" if is_emer else "Outpatient presentation"

            fhir_encounter = FHIREncounter(
                id=presentation_id,
                status=enc_status,
                class_={
                    "system": "http://terminology.hl7.org/CodeSystem/v3-ActCode",
                    "code": encounter_class,
                    "display": encounter_class_display
                },
                type=[{
                    "coding": [{
                        "system": "http://snomed.info/sct",
                        "code": "11429006" if not is_emer else "50849002",
                        "display": encounter_type_display
                    }]
                }],
                subject={"display": parsed_data.get("patient.name", "")}
            )

            # Identifier: registry number
            registry = parsed_data.get("presentation.registry")
            if registry:
                fhir_encounter["identifier"] = [{"system": "NrRegistru", "value": registry}]

            # Period: presentation date/time (start only — no discharge time on this page)
            date_time = parsed_data.get("presentation.date_time")
            if date_time:
                dt = parse_date_time(date_time)
                if dt:
                    fhir_encounter["period"] = {"start": dt.isoformat()}

            # Attending physician
            medic = parsed_data.get("presentation.medic")
            if medic:
                fhir_encounter["participant"] = [{
                    "type": [{"coding": [{
                        "system": "http://terminology.hl7.org/CodeSystem/v3-ParticipationType",
                        "code": "ATND",
                        "display": "attender"
                    }]}],
                    "individual": {"display": medic}
                }]

            # Location / ward
            if section:
                fhir_encounter["location"] = [{
                    "location": {"display": section},
                    "status": "completed"
                }]

            # Reason for visit / chief complaint
            reason = parsed_data.get("presentation.reason")
            if reason:
                fhir_encounter["reasonCode"] = [{"text": reason}]

            # Transport details as extension
            transport_type   = parsed_data.get("presentation.transport_type")
            transport_vehicle = parsed_data.get("presentation.transport_vehicle")
            transport_number = parsed_data.get("presentation.transport_number")
            transport_exts = []
            if transport_type:
                transport_exts.append({"url": "type",    "valueString": transport_type})
            if transport_vehicle:
                transport_exts.append({"url": "vehicle", "valueString": transport_vehicle})
            if transport_number:
                transport_exts.append({"url": "number",  "valueString": transport_number})
            if transport_exts:
                fhir_encounter.setdefault("extension", []).append({
                    "url": f"{fhir_encounter.get('id', '')}/transport",
                    "extension": transport_exts
                })

            # Patient address + insurance as extensions (richer than what /api/patient returns)
            pat_exts = []
            if parsed_data.get("patient.address"):
                pat_exts.append({"url": "patientAddress",  "valueString": parsed_data.get("patient.address")})
            if parsed_data.get("patient.city"):
                pat_exts.append({"url": "patientCity",     "valueString": parsed_data.get("patient.city")})
            if parsed_data.get("patient.county"):
                pat_exts.append({"url": "patientCounty",   "valueString": parsed_data.get("patient.county")})
            if parsed_data.get("patient.insurance"):
                pat_exts.append({"url": "patientInsurance","valueString": parsed_data.get("patient.insurance")})
            if pat_exts:
                fhir_encounter.setdefault("extension", []).extend(pat_exts)

            # Discharge decision + consult section as notes
            consult_section = parsed_data.get("presentation.consult_section")
            notes = []
            if decision_text:
                notes.append({"text": decision_text})
            if consult_section:
                notes.append({"text": f"Consult: {consult_section}"})
            if notes:
                fhir_encounter["note"] = notes

            # Discharge disposition
            if disp_code and is_final:
                fhir_encounter["hospitalization"] = {
                    "dischargeDisposition": {
                        "coding": [{
                            "system": "http://terminology.hl7.org/CodeSystem/discharge-disposition",
                            "code": disp_code,
                            "display": decision_text,
                        }]
                    }
                }

            return fhir_encounter
        except Exception as e:
            import traceback
            logger.error(f"Error converting presentation data to FHIR: {e}\n{traceback.format_exc()}")
            return FHIROperationOutcome.from_exception(e, code="exception")

    async def fetch_respond_fhir(self, **kwargs) -> Union[FHIREncounter, FHIROperationOutcome]:
        parsed_data = await self.fetch_and_parse(**kwargs)
        return self.fhir_response(parsed_data, **kwargs)


def _filter_observations_by_date(items, start_date=None, end_date=None, date_key="date"):
    """Filter a list of dicts by date range. date_key is the dict key holding a YYYY-MM-DD... string."""
    if not start_date and not end_date:
        return items
    sd = datetime.strptime(start_date, '%Y-%m-%d') if start_date else None
    ed = datetime.strptime(end_date,   '%Y-%m-%d') if end_date   else None
    out = []
    for item in items:
        dt_str = (item.get(date_key) or "")[:10]
        if dt_str:
            try:
                dt = datetime.fromisoformat(dt_str)
                if sd and dt < sd:
                    continue
                if ed and dt > ed:
                    continue
            except ValueError:
                pass
        out.append(item)
    return out


def _parse_observation_value(result_text: str, reference_text: str):
    """Extract numeric value, unit, reference range, and H/L/N flag from result + reference strings.

    Returns (value_float, unit_str, low_float, high_float, flag_str).
    Any field may be None if not parseable.
    """
    result_text  = (result_text  or '').strip()
    reference_text = (reference_text or '').strip()

    # Numeric value from result (handle leading < / > qualifiers and comma decimals)
    value = None
    val_m = re.match(r'^[<>]?\s*([\d]+(?:[.,][\d]+)?)', result_text)
    if val_m:
        try:
            raw = val_m.group(1).replace(',', '.')
            if raw not in ('.', ''):
                value = float(raw)
        except ValueError:
            pass

    # Unit: text following the numeric range in reference_text
    # Patterns: "12.0-16.0 g/dL", "4.0-10.0 x10^9/L", "< 5.0 mg/L", "> 35 %"
    unit = None
    range_m = re.match(r'^([\d.,]+)\s*[-–]\s*([\d.,]+)\s*(.*)', reference_text)
    lt_m    = re.match(r'^[<≤]\s*[\d.,]+\s+(.*)',              reference_text)
    gt_m    = re.match(r'^[>≥]\s*[\d.,]+\s+(.*)',              reference_text)
    if range_m:
        unit = range_m.group(3).strip() or None
    elif lt_m:
        unit = lt_m.group(1).strip() or None
    elif gt_m:
        unit = gt_m.group(1).strip() or None

    # Low / high bounds
    low = high = None
    if range_m:
        try:
            low  = float(range_m.group(1).replace(',', '.'))
            high = float(range_m.group(2).replace(',', '.'))
        except ValueError:
            pass
    elif lt_m:
        lt_val_m = re.search(r'[\d.,]+', reference_text)
        if lt_val_m:
            try:
                high = float(lt_val_m.group(0).replace(',', '.'))
            except ValueError:
                pass
    elif gt_m:
        gt_val_m = re.search(r'[\d.,]+', reference_text)
        if gt_val_m:
            try:
                low = float(gt_val_m.group(0).replace(',', '.'))
            except ValueError:
                pass

    # H / L / N flag
    flag = None
    if value is not None:
        if low is not None and high is not None:
            flag = 'N' if low <= value <= high else ('H' if value > high else 'L')
        elif high is not None:
            flag = 'N' if value <= high else 'H'
        elif low is not None:
            flag = 'N' if value >= low else 'L'

    return value, unit, low, high, flag


class HippoClientObservationBundle(HippoClient):
    """Aggregates lab analyte Observations for a patient across all DiagnosticReports.

    Fetches all lab service requests for the patient, then fetches each DiagnosticReport
    in parallel and emits one FHIR Observation per analyte measurement.
    Route: GET /fhir/Observation?patient={id}
    """

    MAX_CONCURRENT = 5

    # The assembled bundle costs 15+N upstream fetches to rebuild, so it gets
    # its own small, dedicated LRU rather than sharing the 500-entry url_cache
    # — otherwise an unrelated ServiceRequestSearch/ObservationBundle fan-out
    # for a different patient can evict it before it's ever reused.
    _BUNDLE_CACHE_MAX = 100
    _BUNDLE_CACHE_TTL = 1800.0
    _bundle_cache: "OrderedDict[str, Tuple[str, float]]" = OrderedDict()

    def __init__(self, service_url=None, request=None):
        super().__init__(service_url=service_url, request=request)

    @classmethod
    def _bundle_cache_get(cls, key: str) -> Optional[str]:
        entry = cls._bundle_cache.get(key)
        if entry is None:
            return None
        value, ts = entry
        if (time.monotonic() - ts) >= cls._BUNDLE_CACHE_TTL:
            cls._bundle_cache.pop(key, None)
            return None
        cls._bundle_cache.move_to_end(key)
        return value

    @classmethod
    def _bundle_cache_put(cls, key: str, value: str) -> None:
        cls._bundle_cache[key] = (value, time.monotonic())
        cls._bundle_cache.move_to_end(key)
        while len(cls._bundle_cache) > cls._BUNDLE_CACHE_MAX:
            cls._bundle_cache.popitem(last=False)

    @classmethod
    def invalidate_cache(cls, patient_id: str) -> None:
        """Drop a patient's cached bundle, e.g. after a report write/validate/perform."""
        cls._bundle_cache.pop(f"__obs_bundle__:{patient_id}", None)

    async def fetch_and_parse(self, patient_id=None, start_date=None, end_date=None, **kwargs) -> HippoData:
        data = HippoData(status="success", message="")
        if not patient_id:
            data.set_error("patient_id is required")
            return data

        bundle_key = f"__obs_bundle__:{patient_id}"

        # Serve from cache if available (date filters applied below after lookup)
        cached_json = self._bundle_cache_get(bundle_key)
        if cached_json is not None:
            observations = json.loads(cached_json)
            observations = _filter_observations_by_date(observations, start_date, end_date)
            data.store_list("observations", observations)
            data.store("patient.id", patient_id)
            return data

        # In-flight deduplication
        if self.url_cache.is_inflight(bundle_key):
            await self.url_cache.wait_inflight(bundle_key)
            cached_json = self._bundle_cache_get(bundle_key)
            if cached_json is not None:
                observations = json.loads(cached_json)
                observations = _filter_observations_by_date(observations, start_date, end_date)
                data.store_list("observations", observations)
                data.store("patient.id", patient_id)
                return data

        self.url_cache.mark_inflight(bundle_key)
        try:
            # 1. Fetch historical lab results per domain. NrPePag=100 matches
            # HippoClientServiceRequestSearch's unfiltered fan-out so both paths
            # hit the same cache key and don't double-scrape the same domains.
            sr_client = HippoClientServiceRequestSearch(self.service_url, self.request)
            episode_url = sr_client.request_url_episode  # "/Pacient/analysesEpisod.asp?pacid={pacid}"
            lab_fetch_tasks = []
            for domain_id in LAB_DOMAINS:
                url = _format_request_url(episode_url + f"&strDomeniu={domain_id}&NrPePag=100", pacid=patient_id)
                lab_fetch_tasks.append(self.get_page(url))
            domain_results = await asyncio.gather(*lab_fetch_tasks)

            # 2. Collect all candidate lab requests, deduplicated by result_id
            seen_ids: set = set()
            candidates = []
            for html, err in domain_results:
                if err or not html:
                    continue
                parsed = sr_client.parse_data(html)
                for req in parsed.get("requests") or []:
                    req['type'] = 'lab'
                    rid = req.get("result_id")
                    if rid and rid not in seen_ids:
                        seen_ids.add(rid)
                        candidates.append(req)

            # 3. Default to 90-day window from most recent result when no explicit range given
            default_start = None
            if candidates:
                most_recent = max(
                    (r.get("date_time", "") for r in candidates if r.get("date_time")),
                    default=""
                )
                if most_recent:
                    try:
                        anchor = date.fromisoformat(most_recent[:10])
                        default_start = (anchor - timedelta(days=90)).isoformat()
                    except ValueError:
                        pass

            # Apply 90-day window before fetching reports (avoids unnecessary report fetches)
            window_start = start_date or default_start
            window_end   = end_date
            lab_requests = _filter_observations_by_date(candidates, window_start, window_end, date_key="date_time")

            # 4. Fetch DiagnosticReports in parallel (capped concurrency)
            sem = asyncio.Semaphore(self.MAX_CONCURRENT)

            async def fetch_report(req):
                async with sem:
                    dr_client = HippoClientDiagnosticReport(self.service_url, self.request)
                    try:
                        return req, await dr_client.fetch_and_parse(id=req["result_id"])
                    except Exception as e:
                        logger.warning(f"Failed to fetch DiagnosticReport {req['result_id']}: {e}")
                        return req, None

            fetch_tasks = [fetch_report(req) for req in lab_requests]
            results = await asyncio.gather(*fetch_tasks)

            # 5. Build flat observations list
            observations = []
            for req, parsed in results:
                if parsed is None or parsed.get("status") == "error":
                    continue
                if parsed.get("cancelled") or (parsed.get("request.status_text") or "").strip().lower() == "fara analize":
                    continue
                studies = parsed.get("studies") or []
                validated_ids = {id(st) for st, ok in _validated_flags(studies) if ok}
                performed = (parsed.get("performed_at") or "").replace(" ", "T")
                date_time = performed or parsed.get("request.date_time") or parsed.get("study.date_time") or req.get("date_time", "")
                effective = date_time[:10] if date_time else None   # YYYY-MM-DD
                report_id = req.get("result_id", "")
                for study in studies:
                    if not isinstance(study, dict):
                        continue
                    if study.get("type") not in ("lab", "other", "unknown", None):
                        continue
                    title      = study.get("title", "")
                    result_txt = study.get("result", "")
                    ref_txt    = study.get("reference", "")
                    if not title or not result_txt:
                        continue
                    val, unit, low, high, flag = _parse_observation_value(result_txt, ref_txt)
                    observations.append({
                        "report_id":   report_id,
                        "date":        effective,
                        "status":      "final" if id(study) in validated_ids else "preliminary",
                        "analyte":     title,
                        "value":       val,
                        "value_text":  result_txt if val is None else None,
                        "unit":        unit,
                        "reference":   ref_txt,
                        "low":         low,
                        "high":        high,
                        "flag":        flag,
                        "section":     study.get("section", ""),
                    })

            # Cache the assembled bundle in its own dedicated LRU (see class docstring).
            self._bundle_cache_put(bundle_key, json.dumps(observations))
            self.url_cache.resolve_inflight(bundle_key)

        except Exception as e:
            self.url_cache.resolve_inflight(bundle_key)
            logger.error(f"HippoClientObservationBundle.fetch_and_parse failed: {e}")
            data.set_error(str(e))
            return data

        data.store_list("observations", observations)
        data.store("patient.id", patient_id)
        return data

    def fhir_response(self, parsed_data: HippoData, patient_id=None, **kwargs) -> Union[FHIRBundle, FHIROperationOutcome]:
        if parsed_data.get("status") == "error":
            return FHIROperationOutcome.from_error(
                message=parsed_data.get("message", "Unknown error"),
                code="processing", severity="error"
            )
        try:
            bundle = FHIRBundle(type="searchset", total=0)
            pid = patient_id or parsed_data.get("patient.id", "")
            for obs in (parsed_data.get("observations") or []):
                slug = re.sub(r'\W+', '-', obs["analyte"].lower()).strip('-')
                obs_id = f"{obs['report_id']}-{slug}"

                value_quantity = None
                value_string   = None
                if obs["value"] is not None:
                    vq = {"value": obs["value"]}
                    if obs["unit"]:
                        vq["unit"] = obs["unit"]
                    value_quantity = vq
                elif obs.get("value_text"):
                    value_string = obs["value_text"]

                ref_range = None
                if obs.get("reference"):
                    rr = {"text": obs["reference"]}
                    if obs["low"]  is not None: rr["low"]  = {"value": obs["low"],  "unit": obs["unit"] or ""}
                    if obs["high"] is not None: rr["high"] = {"value": obs["high"], "unit": obs["unit"] or ""}
                    ref_range = [rr]

                interp = [{"text": obs["flag"]}] if obs.get("flag") else None
                category = [{"text": obs["section"]}] if obs.get("section") else None

                observation = FHIRObservation(
                    id=obs_id,
                    status=obs.get("status") or "final",
                    code={"text": obs["analyte"]},
                    subject={"reference": f"Patient/{pid}"} if pid else None,
                    effectiveDateTime=obs.get("date"),
                    valueQuantity=value_quantity,
                    valueString=value_string,
                    referenceRange=ref_range,
                    interpretation=interp,
                    category=category,
                    basedOn=[{"reference": f"ServiceRequest/{obs['report_id']}"}] if obs.get("report_id") else None,
                )
                bundle.append_entry(resource=observation)
            return bundle
        except Exception as e:
            logger.error(f"HippoClientObservationBundle.fhir_response failed: {e}")
            return FHIROperationOutcome.from_exception(e, code="exception")

    async def fetch_respond_fhir(self, patient_id=None, **kwargs) -> Union[FHIRBundle, FHIROperationOutcome]:
        parsed = await self.fetch_and_parse(patient_id=patient_id, **kwargs)
        return self.fhir_response(parsed, patient_id=patient_id, **kwargs)


class HippoClientWhoami(HippoClient):
    """Extracts the logged-in user identity from the sidebar menu iframe
    (Template/menu.asp), CONTUL MEU / Informatii personale section."""

    # Keyed by username (not URL, since menu.asp's URL is shared across users).
    # Short TTL: identity/display-name data changes rarely, but this must not
    # mask a logout/re-login, so it's invalidated explicitly on session close
    # rather than relying on a long TTL alone.
    _CACHE_TTL = 60.0
    _cache: Dict[str, Tuple[HippoData, float]] = {}

    def __init__(self, service_url=None, request=None):
        super().__init__(service_url=service_url, request=request)
        self.request_url = "Template/menu.asp"

    @classmethod
    def invalidate_cache(cls, username: str) -> None:
        # Conservatively drops every cached entry for this username regardless
        # of which password variant it was keyed under (see _session_key) —
        # logout should never leave a stale identity behind for any of them.
        for key in [k for k in cls._cache if k.startswith(f"{username}:")]:
            cls._cache.pop(key, None)

    async def fetch_and_parse(self, *args, **kwargs):
        # Authenticate *before* consulting the cache below — this must not
        # short-circuit on a cached entry for a caller who hasn't actually
        # proven they know this username's password (see make_authenticated_
        # request's identical fix for why cache-before-auth is unsafe here).
        # menu.asp's logged-out rendering is HTTP 200 with a normal "HIPOCRATE - MENU"
        # title (just a blank CONTUL MEU name) — it doesn't match is_login_page(), so
        # make_authenticated_request's reactive re-login never fires here the way it
        # does for other pages, hence the proactive login below.
        if not self.session:
            self.session = self.get_user_session()
        if not await self.login_if_needed(self.session, self.username, self.password):
            data = HippoData(status="error", message="")
            data.set_error("Authentication failed: invalid Hipocrate username or password")
            return data

        cache_key = _session_key(self.username, self.password)
        cached = self._cache.get(cache_key)
        if cached is not None:
            parsed_data, ts = cached
            if (time.monotonic() - ts) < self._CACHE_TTL:
                return parsed_data

        # The menu page is the same URL for every user but its content is
        # user-specific — it must never be served from or left in the shared URL cache.
        menu_url = self.get_full_url(self.request_url)
        await self.cache_remove(menu_url)
        parsed_data = await super().fetch_and_parse(*args, **kwargs)
        await self.cache_remove(menu_url)

        if parsed_data.get("status") != "error":
            self._cache[cache_key] = (parsed_data, time.monotonic())
        return parsed_data

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        """Parse the CONTUL MEU section of the menu iframe.

        It carries the display name in a <small> tag ("[ DR. STROIE COSTIN ]")
        and a cont.asp?id= link ("Informatii personale") with the user ID.
        """
        data = HippoData(status="success", message="")
        try:
            soup = BeautifulSoup(html_content, 'html.parser')
            found = False
            for small in soup.find_all('small'):
                td = small.find_parent('td', class_='menu_caps')
                if td and 'CONTUL MEU' in td.get_text():
                    name = small.get_text(' ', strip=True).replace('\xa0', ' ')
                    name = re.sub(r'\s+', ' ', name).strip('[] ').strip()
                    # Blank name means the anonymous (logged-out) menu variant
                    if name:
                        found = True
                        data.store("user.display_name", name)
                    break
            ids = extract_ids_from_links(soup, r'cont\.asp\?id=(\d+)')
            if ids:
                found = True
                data.store("user.id", ids[0])
            if not found:
                data.set_error("User identity not found on Hipocrate menu page")
                return data
            # The login username is the authoritative account name; the menu
            # page does not repeat it anywhere parseable.
            if self.username:
                data.store("user.username", self.username)
            return data
        except Exception as e:
            logger.error(f"Error parsing whoami data: {e}")
            data.set_error(str(e))
            return data


class HippoClientSchedule(HippoClient):
    """Parses the daily imaging/lab request worklist (/PARA/NOM/Listare/?id=44)."""

    _MODALITY_DISPLAY = {
        'eco':   'Ultrasound',
        'fluoro': 'Fluoroscopy',
        'rads':  'Interventional Radiology',
        'radio': 'X-Ray',
        'ct':    'CT',
        'irm':   'MRI',
        'lab':   'Laboratory',
    }

    # IDs from /gen_lib/filtre_ajax_dropdown.asp — do not guess. Used to filter
    # a fetch by modality (frontend's lab dropdown) and as a fallback modality
    # source when a row's own Laborator text (below) is missing/unrecognized.
    _LAB_ID_TO_MODALITY = {
        '26': 'ct',
        '28': 'eco',
        '32': 'irm',
        '49': 'radio',
        '35': 'rads',
        '50': 'fluoro',
    }

    # Hipocrate's own "Laborator" column text (row detail cell, restored
    # 2026-08-14 after being dropped 2026-07-28 — see docs/ARCHITECTURE.md)
    # → internal modality slug. Confirmed live against one populated row per
    # lab_id. Lowercased keys, matched against lowercased+stripped cell text.
    _LABORATORY_LABEL_TO_MODALITY = {
        'computer tomograf':                                 'ct',
        'ecografie':                                          'eco',
        'imagistica rezonanta magnetica':                     'irm',
        'radiografie':                                         'radio',
        'radiologie interventionala':                         'rads',
        'radioscopii si radiografii/ecografii cu contrast':   'fluoro',
    }

    def __init__(self, service_url=None, request=None):
        super().__init__(service_url=service_url, request=request)
        self.request_url = "/PARA/NOM/Listare/"

    def _build_url(self, start_date=None, end_date=None, lab_id=None, patient_text=None, limit=None):
        def _fmt(date_str):
            if date_str:
                return datetime.strptime(date_str, '%Y-%m-%d').strftime('%d/%m/%Y')
            return datetime.now().strftime('%d/%m/%Y')
        sd = _fmt(start_date)
        ed = _fmt(end_date or start_date)
        per_page = int(limit) if limit and str(limit).isdigit() else 200
        url = (self.request_url +
               f"?id=44&NrPePag={per_page}"
               f"&LR_requesteddateSD={sd}"
               f"&LR_requesteddateED={ed}"
               f"&PARA_ID_Laborator={lab_id or ''}"
               f"&PARA_TextCautare={patient_text or ''}"
               f"&PARA_ID_TipCautare={'2' if patient_text else ''}"
               f"&PARA_Ordonare=2")
        return url

    async def fetch_and_parse(self, **kwargs) -> HippoData:
        # Before 2026-08-14, Hipocrate's row detail table didn't state a
        # request's modality at all — an unfiltered fetch had to fan out to
        # each known PARA_ID_Laborator and merge, six concurrent fetches per
        # "show everything" call. That column (Laborator) is back (see
        # _LABORATORY_LABEL_TO_MODALITY / docs/ARCHITECTURE.md), so a single
        # unfiltered fetch now returns every modality with a per-row label to
        # derive it from — confirmed live to return the exact same rows as
        # the union of all 6 filtered fetches. lab_id stays supported below
        # purely as an optional server-side filter (the frontend's lab
        # dropdown), not as a requirement for getting modality data back.
        data = HippoData(status="success", message="")
        url = self._build_url(
            kwargs.get('start_date') or kwargs.get('date'),
            kwargs.get('end_date'),
            lab_id=kwargs.get('lab_id'),
            patient_text=kwargs.get('patient_text'),
            limit=kwargs.get('limit'),
        )
        if kwargs.get('force'):
            # Coalesce: several callers force-refresh the same listing within
            # seconds (worklist, queue, PACS); a copy under 30 s old is fresh enough.
            age = self.url_cache.l1_age(self.get_full_url(url))
            if age is None or age >= 30:
                await self.cache_remove(self.get_full_url(url))
        try:
            response_text, error_message = await self.get_page(url)
            if error_message:
                data.set_error(error_message)
                return data
            parsed = await self._parse_data_cached(response_text, url, **kwargs)
            if parsed.get("status") == "error":
                # get_page() caches the raw HTML unconditionally, before parsing
                # ever runs — a transient bad response (e.g. missing tbl_listare,
                # likely a session/permission hiccup) would otherwise sit cached
                # and keep failing on every normal request until someone
                # manually force-refreshes. Evict it now so the next request
                # (no force needed) gets a fresh fetch instead of repeating the
                # same failure for the rest of the cache TTL.
                await self.cache_remove(self.get_full_url(url))
            parsed.store_list("requests", self._apply_filters(
                parsed.get("requests") or [],
                section_name=kwargs.get('section_name'),
                status=kwargs.get('status'),
            ))
            parsed.store("total", len(parsed.get("requests") or []))
            return parsed
        except Exception as e:
            logger.error(f"fetch_and_parse (schedule) failed: {e}")
            data.set_error(f"Data retrieval failed: {e}")
            return data

    @classmethod
    def _fhir_status(cls, text: str, performed: bool) -> str:
        """Map Hipocrate's raw status text to a FHIR ServiceRequest status,
        with one refinement: staff only flip the request's own status text to
        something completion-flavored once they get around to it, which can
        lag well behind reality. 'Data Efectuarii' (performed_at) tells us the
        exam was actually performed even while the request still just says
        'Trimisa in laborator' (→ 'draft'). Promote that case to 'active' —
        already a valid FHIR ServiceRequest status, and already labeled 'In
        progress' in the frontend (SCHEDULE_STATUS_LABEL) — so a
        performed-but-not-yet-marked-complete request doesn't look identical
        to one nobody has touched yet.
        """
        status = cls._FHIR_STATUS.get((text or '').strip().lower(), 'unknown')
        if status == 'draft' and performed:
            status = 'active'
        return status

    @staticmethod
    def _priority(text: str) -> str:
        """FHIR ServiceRequest priority: 'urgent' unless Hipocrate's priority
        text is blank/normal ('routine')."""
        return 'urgent' if (text or '').strip().lower() not in ('normala', 'normal', '') else 'routine'

    @classmethod
    def _payment_slug(cls, text: str) -> str:
        """English payment-type slug from Hipocrate's 'tip plata' text ('' stays '')."""
        text = (text or '').strip().lower()
        return cls._PAYMENT_SLUG.get(text, 'other') if text else ''

    @staticmethod
    def _ward_family(section: str) -> str:
        """Ward family = first word of the ward name ('PEDIATRIE NEUROLOGIE' ->
        'PEDIATRIE', 'CHIRURGIE I' -> 'CHIRURGIE', 'UPU' -> 'UPU'). Lets the
        Schedule ward filter offer one entry covering every ward that shares
        a first word.
        """
        parts = section.split(None, 1)
        return parts[0] if parts else section

    def _apply_filters(self, requests: list, section_name=None, status=None) -> list:
        """Server-side filtering shared by /api/schedule and /fhir/Schedule so both
        endpoints behave identically regardless of output format.

        status accepts a comma-separated list (e.g. "draft,active") so the
        frontend's multi-select status chips (any combination of "In lab" +
        "In progress" + ...) can be expressed as one request — a bare single
        status still works unchanged, since splitting it on ',' is a no-op.

        section_name can be an exact ward name (e.g. 'CHIRURGIE I') matching only
        that ward, or a ward family name (e.g. 'CHIRURGIE') synthesized by the
        frontend when 2+ variants exist, which matches all variants.
        """
        section_name = (section_name or '').strip().upper()
        if section_name:
            requests = [r for r in requests if (
                (r.get('section') or '') == section_name or
                self._ward_family(r.get('section') or '') == section_name
            )]
        statuses = {s.strip() for s in (status or '').split(',') if s.strip()}
        if statuses:
            requests = [r for r in requests if r.get('status') in statuses]
        return requests

    async def debug_page(self, **kwargs):
        url = self._build_url(
            kwargs.get('start_date') or kwargs.get('date'),
            kwargs.get('end_date'),
            lab_id=kwargs.get('lab_id'),
            patient_text=kwargs.get('patient_text'),
            limit=kwargs.get('limit'),
        )
        try:
            response_text, error_message = await self.get_page(url)
            if error_message:
                return f"Page error: {error_message}"
            return response_text
        except Exception as e:
            return f"Page retrieval failed: {str(e)}"

    def parse_data(self, html_content: str, **kwargs) -> HippoData:
        data = HippoData(status="success", message="")
        try:
            soup = BeautifulSoup(html_content, 'html.parser')
            table = soup.find('table', class_='tbl_listare')
            if not table:
                data.set_error("Unexpected page: tbl_listare table not found")
                return data

            requests = []
            for row in table.find_all('tr'):
                cells = row.find_all('td', class_='tdn')
                if len(cells) < 3:
                    continue
                patient_name = cells[0].get_text(strip=True)
                code_link = cells[1].find('a')
                if not code_link:
                    continue
                request_code = code_link.get_text(strip=True)
                id_match = re.search(r'id=(\d+)', code_link.get('href', ''))
                request_id = id_match.group(1) if id_match else None

                # Inner table has a header row then a data row; take the last tr
                detail_rows = cells[2].select('div.div_detalii table tr')
                detail_cells = detail_rows[-1].find_all('td') if detail_rows else []
                if len(detail_cells) >= 5:
                    raw_dt = detail_cells[0].get_text(strip=True)
                    parsed_dt = parse_date_time(raw_dt)
                    iso_dt = parsed_dt.strftime('%Y-%m-%d %H:%M') if parsed_dt else raw_dt

                    # Columns 5-8 (Data Efectuarii / Cerut de / Laborator /
                    # Numar analize) were dropped by Hipocrate on 2026-07-28
                    # and restored 2026-08-14 (see docs/ARCHITECTURE.md) —
                    # read them defensively (index-guarded) in case they
                    # vanish again; the first 5 columns alone are still
                    # enough for a usable row.
                    performed_raw = detail_cells[5].get_text(strip=True) if len(detail_cells) > 5 else ''
                    performed_dt = parse_date_time(performed_raw) if performed_raw and performed_raw != '-' else None
                    requested_by = detail_cells[6].get_text(strip=True) if len(detail_cells) > 6 else ''
                    laboratory_raw = detail_cells[7].get_text(strip=True) if len(detail_cells) > 7 else ''
                    analysis_count_raw = detail_cells[8].get_text(strip=True) if len(detail_cells) > 8 else ''

                    # Prefer the row's own Laborator text (now the primary
                    # modality source); fall back to the fetch's lab_id filter
                    # when it's blank/unrecognized or the column disappears
                    # again — that was the *only* source before 2026-08-14.
                    modality = self._LABORATORY_LABEL_TO_MODALITY.get(laboratory_raw.strip().lower())
                    if not modality:
                        lab_id = kwargs.get('lab_id')
                        modality = self._LAB_ID_TO_MODALITY.get(str(lab_id)) if lab_id else None

                    requests.append({
                        'patient_name': patient_name,
                        'request_code': request_code,
                        'request_id': request_id,
                        'date_time': iso_dt,
                        'status': self._fhir_status(detail_cells[1].get_text(strip=True),
                                                    bool(performed_dt)),
                        'payment_type': self._payment_slug(detail_cells[2].get_text(strip=True)),
                        'priority': self._priority(detail_cells[3].get_text(strip=True)),
                        'section': detail_cells[4].get_text(strip=True).upper(),
                        'performed_at': performed_dt.strftime('%Y-%m-%d %H:%M') if performed_dt else '',
                        'requested_by': requested_by,
                        'laboratory': self._MODALITY_DISPLAY.get(modality) or laboratory_raw,
                        'modality': modality,
                        'analysis_count': int(analysis_count_raw) if analysis_count_raw.isdigit() else None,
                    })

            data.store_list("requests", requests)
            data.store("total", len(requests))
            return data
        except Exception as e:
            logger.error(f"Error parsing schedule data: {e}")
            data.set_error(str(e))
            return data

    # Maps Hipocrate "tip plata" display text → English slug (also the FHIR coding code)
    _PAYMENT_SLUG = {
        'ambulator':            'ambulatory',
        'chitanta':             'receipt',
        'gratuitate':           'free',
        'personal angajat':     'staff',
        'spitalizare continua': 'inpatient',
        'spitalizare de zi':    'day-care',
        'urgenta':              'emergency',
    }

    _PAYMENT_DISPLAY = {
        'ambulatory': 'Outpatient',
        'receipt':    'Self-pay',
        'free':       'Exempt',
        'staff':      'Staff',
        'inpatient':  'Inpatient',
        'day-care':   'Day case',
        'emergency':  'Emergency',
        'other':      'Other',
    }

    # Maps Hipocrate status text → FHIR ServiceRequest.status
    _FHIR_STATUS = {
        'cerere netrimisa':                   'on-hold',
        'trimisa in laborator':               'draft',
        'primita in laborator':               'draft',
        'in lucru(nv)':                       'active',
        'in lucru(pv)':                       'active',
        'fara analize':                       'entered-in-error',
        'cerere completata':                  'completed',
        'cerere completata/partial validata': 'completed',
        'terminata':                          'ended',
        'terminata!':                         'ended',
        'cerere anulata':                     'revoked',
    }

    def fhir_response(self, parsed_data: HippoData, **kwargs) -> Union[FHIRBundle, FHIROperationOutcome]:
        """Convert parsed schedule HippoData to a FHIR Bundle of ServiceRequest resources."""
        http_request = kwargs.get('http_request', self.request)
        try:
            if parsed_data.get("status") == "error":
                return FHIROperationOutcome.from_error(
                    message=parsed_data.get("message", "Error retrieving schedule"),
                    code="processing",
                    severity="error"
                )

            # section/status filtering already applied upstream in fetch_and_parse
            # via _apply_filters, so both /api/schedule and /fhir/Schedule see
            # identical, already-filtered rows here.
            requests = parsed_data.get("requests") or []

            bundle = FHIRBundle(type="searchset", total=len(requests))

            system_base = (
                f"{http_request.scheme}://{http_request.host}"
                if http_request else "http://localhost"
            )

            for req in requests:
                sr = FHIRServiceRequest(
                    id=req.get('request_id'),
                    status=req.get('status'),
                    intent="order",
                    priority=req.get('priority'),
                    identifier=[{
                        "system": f"{system_base}/fhir/NamingSystem/request-code",
                        "value": req.get('request_code'),
                    }] if req.get('request_code') else None,
                    subject=FHIRReference(display=req.get('patient_name')),
                    code=FHIRCodeableConcept(text=req.get('laboratory')),
                    category=[c for c in [
                        FHIRCodeableConcept(coding=[{"code": req.get('modality')}]) if req.get('modality') else None,
                        FHIRCodeableConcept(
                            coding=[{"system": f"{system_base}/fhir/NamingSystem/payment-type",
                                     "code": req.get('payment_type'),
                                     "display": self._PAYMENT_DISPLAY.get(req.get('payment_type'), req.get('payment_type'))}],
                        ) if req.get('payment_type') else None,
                    ] if c] or None,
                    quantityQuantity={"value": req.get('analysis_count')} if req.get('analysis_count') else None,
                    authoredOn=req.get('date_time'),
                    # ServiceRequest has no "performed" element; occurrenceDateTime
                    # carries Hipocrate's 'Data Efectuarii' (only set once performed).
                    occurrenceDateTime=req.get('performed_at', '').replace(' ', 'T') or None,
                    requester=FHIRReference(display=req.get('requested_by')) if req.get('requested_by') else None,
                    note=[{"text": req.get('section')}] if req.get('section') else None,
                )
                bundle.append_entry(resource=sr)

            return bundle
        except Exception as e:
            logger.error(f"Error building FHIR schedule bundle: {e}")
            return FHIROperationOutcome.from_exception(e, code="exception")

    async def fetch_respond_fhir(self, **kwargs) -> Union[FHIRBundle, FHIROperationOutcome]:
        parsed = await self.fetch_and_parse(**kwargs)
        if parsed.get("status") == "error":
            return FHIROperationOutcome.from_error(
                message=parsed.get("message", "Unknown error"),
                code="processing",
                severity="error"
            )
        return self.fhir_response(parsed, **kwargs)


async def _invalidate_observation_bundle_from_cerere_cache(client: 'HippoClient', cerere_id: str) -> None:
    """Best-effort: if cerere.asp for this request is already cached, use it to
    find the patient ID and drop their ObservationBundle cache entry, so
    /fhir/Observation doesn't keep serving pre-write data after a report is
    written/validated. Cache-only lookup — never issues a live Hipocrate call,
    so a cache miss here just means the bundle keeps its normal TTL."""
    cerere_url = client.get_full_url(f"/PARA/NOM/Listare/cerere.asp?id={cerere_id}")
    cached_html = await client.url_cache.get_async(cerere_url)
    if not cached_html:
        return
    parsed = HippoClientCerere().parse_data(cached_html, id=cerere_id)
    patient_id = parsed.get("patient.id")
    if patient_id:
        HippoClientObservationBundle.invalidate_cache(patient_id)


def _markdown_to_html(text: str) -> str:
    """Convert markdown/DokuWiki bold+italic to HTML tags.

    **bold** → <b>bold</b>      (markdown and DokuWiki share this syntax)
    *italic* → <i>italic</i>    (markdown)
    //italic// → <i>italic</i>  (DokuWiki)
    Properly handles escaping of HTML special characters in text.
    """
    import html as html_module

    def replace_markdown(match):
        markup = match.group(1)
        content = match.group(2)
        tag = 'b' if markup == '**' else 'i'
        return f'<{tag}>{html_module.escape(content)}</{tag}>'

    # Replace **bold** and *italic* patterns
    # Use non-greedy matching and word boundaries to avoid false matches.
    # Both patterns capture the markup itself (group 1) so replace_markdown's
    # group(1)/group(2) lookup works for either — the italic pattern previously
    # had no markup group, so group(2) raised IndexError on any *italic*-only text.
    text = re.sub(r'(\*\*)(.+?)\1', replace_markdown, text)
    text = re.sub(r'(?<!\*)(\*)(?!\*)(.+?)(?<!\*)\*(?!\*)', replace_markdown, text)
    # DokuWiki italic: //text// — the asterisk patterns above never touch
    # '/', so there's no ambiguity running this after them.
    text = re.sub(r'//(.+?)//', lambda m: f'<i>{html_module.escape(m.group(1))}</i>', text)

    # Escape remaining unescaped text (for < > & etc that aren't in tags)
    return text


def _dokuwiki_heading_to_bold(line: str) -> str:
    """A whole-line DokuWiki heading (`==== Heading ====`, 2-6 '=' on each
    side, any of the 6 levels) becomes a bold line — this HTML sink has no
    structural heading tag of its own (see _text_to_report_html), so a
    heading is rendered as emphasis rather than dropped or left as literal
    '=' characters. Non-heading lines pass through unchanged.
    """
    m = re.match(r'^\s*(={2,6})\s*(.+?)\s*\1\s*$', line)
    return f'**{m.group(2)}**' if m else line


def _text_to_report_html(text: str) -> str:
    """Convert markdown/DokuWiki report text to HTML for Hipocrate's
    Rezultate.asp result field.

    Confirmed 2026-08-09 (report #1729398): the field is a literal HTML
    sink — whatever string is posted is stored verbatim in the Rezultat
    <td>, with no interpretation of its own (raw '\\n' is stripped entirely
    with no substitute whitespace, and markdown/DokuWiki syntax is stored as
    literal text). So real HTML must be sent for line breaks and emphasis to
    render at all.

    There's no single canonical "Hipocrate format" to mimic — real
    human-authored reports checked the same day show two different shapes
    (#1743548: every line, including an empty first one, wrapped in <div>;
    #1743482: plain text with no <div> at all, lines separated by <br/>),
    almost certainly just artifacts of the browser's contenteditable
    behavior (a <div> per Enter, a <br> per Shift+Enter) rather than a rule
    Hipocrate enforces. Since the field stores whatever we send verbatim
    either way, <br> is used here as the simpler of the two: no asymmetric
    "first paragraph" special case, and the read side must already handle
    <br>-only reports since real ones use that shape.

    DokuWiki headings are converted to bold rather than a heading tag —
    same "no structural heading in this sink" reasoning as the <br> choice
    above.
    Input:  "First **bold**\\nSecond //italic//\\n==== Findings ===="
    Output: "First <b>bold</b><br>Second <i>italic</i><br><b>Findings</b>"
    """
    text = text.strip()
    if not text:
        return ''
    lines = text.split('\n')
    return '<br>'.join(_markdown_to_html(_dokuwiki_heading_to_bold(line)) for line in lines)


class HippoClientReportWrite(HippoClient):
    """Write a radiology report result via Hipocrate Rezultate.asp.

    Flow:
      1. GET cerere.asp to find the anlId embedded in fn_EditRezultate() calls (Tip=1).
      2. GET Rezultate.asp to discover the dynamic form field code (e.g. v3760).
      3. POST to Rezultate.asp with the report text.
      4. Evict BuletinAnalize and cerere caches so the next read is fresh.
    """

    request_url = "/PARA/NOM/Listare/cerere.asp?id={id}"

    async def write(self, cerere_id: str, anl_id: str, text: str) -> HippoData:
        data = HippoData()

        if not self.session:
            self.session = self.get_user_session()

        guid = str(uuid.uuid4())
        logger.info(f"ReportWrite: cerere={cerere_id} anl={anl_id} guid={guid}")

        # Step 2 — GET Rezultate.asp to discover the form field code
        rez_qs = f"from=Popup&req={cerere_id}&anl={anl_id}&Tip=1&guid={guid}"
        rez_path = f"/PARA/NOM/Listare/Rezultate.asp?{rez_qs}"
        rez_url = self.get_full_url(rez_path)
        rez_html, err = await self.make_authenticated_request(
            rez_url, "GET", None, self.username, self.password)
        if err or not rez_html:
            data.set_error(err or "Empty response from Rezultate.asp")
            return data

        soup = BeautifulSoup(rez_html, "html.parser")
        field_el = soup.find(["textarea", "input"],
                             attrs={"name": re.compile(r"^v\d+$")})
        if not field_el:
            data.set_error("Could not locate result field in Rezultate form")
            return data
        field_code = field_el["name"][1:]  # strip leading 'v'
        logger.info(f"ReportWrite: field_code={field_code} url={rez_url}")

        # Step 3 — POST the report text as HTML. The result field stores
        # whatever it's given verbatim (see _text_to_report_html) — posting
        # raw markdown text left literal '**'/'*' and no paragraph breaks at
        # all (confirmed via report #1729398), so markdown must be converted
        # to real HTML here first.
        report_html = _text_to_report_html(text)
        post_data = {
            f"v{field_code}": report_html,
            f"v{field_code}HtmlArea": report_html,
            "intCodeIDJ": anl_id,
            f"h{field_code}": "",
            "hdnAction": "S",
            "hdnDebug": "",
            "strAnalyseID": anl_id,
            "strRequestID": cerere_id,
        }
        post_resp, err = await self.make_authenticated_request(
            rez_url, "POST", post_data, self.username, self.password)
        logger.info(f"ReportWrite POST result: err={err!r} resp_len={len(post_resp) if post_resp else 0} resp={post_resp!r:.200}")
        if err:
            data.set_error(err)
            return data

        # Step 3 — evict caches so next read reflects the new text
        cerere_path = f"/PARA/NOM/Listare/cerere.asp?id={cerere_id}"
        await _invalidate_observation_bundle_from_cerere_cache(self, cerere_id)
        for suffix in ["&type=3&IdP=1", "&type=1&IdP=1"]:
            await self.cache_remove(
                self.get_full_url(f"/PARA/Printabile/BuletinAnalize.asp?id={cerere_id}{suffix}"))
        await self.cache_remove(self.get_full_url(cerere_path))

        data.set_success()
        return data


class HippoClientReportValidate(HippoClient):
    """Validate or devalidate a radiology report result via Ajax_Cerere.asp."""

    async def validate(self, cerere_id: str, anl_id: str, id_grup: str, validated: bool) -> HippoData:
        data = HippoData()

        if not self.session:
            self.session = self.get_user_session()

        logger.info(f"ReportValidate: cerere={cerere_id} anl={anl_id} validated={validated} id_grup={id_grup}")

        qs = (f"action=VDV&IdRequest={cerere_id}&IdText={anl_id}"
              f"&IdGrup={id_grup}&Tip=1&Validare={'1' if validated else '0'}&guid={uuid.uuid4()}")
        resp, err = await self.make_authenticated_request(
            self.get_full_url(f"/PARA/NOM/LISTARE/Ajax_Cerere.asp?{qs}"),
            "GET", None, self.username, self.password)
        if err:
            data.set_error(err)
            return data
        if resp and resp.strip():
            data.set_error(resp.strip())
            return data

        cerere_path = f"/PARA/NOM/Listare/cerere.asp?id={cerere_id}"
        await _invalidate_observation_bundle_from_cerere_cache(self, cerere_id)
        for suffix in ["&type=3&IdP=1", "&type=1&IdP=1"]:
            await self.cache_remove(
                self.get_full_url(f"/PARA/Printabile/BuletinAnalize.asp?id={cerere_id}{suffix}"))
        await self.cache_remove(self.get_full_url(cerere_path))

        data.set_success()
        return data


class HippoClientCererePerform(HippoClient):
    """Mark a request performed, or cancel it, by replaying the cerere.asp form.

    Flow:
      1. GET cerere.asp to extract all current form field values.
      2. Apply overrides (e.g. DataEfectuarii for perform; none for cancel).
      3. POST to cerere.asp with hdnAction=S (perform) or hdnAction=A (cancel,
         mirrors the "Anulează" button).
      4. Evict cerere and BuletinAnalize caches.
    """

    @staticmethod
    def _extract_form_fields(soup) -> dict:
        """Return a dict of all submittable fields from the first form containing hdnAction."""
        form = None
        for f in soup.find_all('form'):
            if f.find('input', {'name': 'hdnAction'}):
                form = f
                break
        if not form:
            form = soup.find('form')
        if not form:
            return {}

        fields = {}
        for inp in form.find_all('input'):
            name = inp.get('name')
            if not name:
                continue
            inp_type = (inp.get('type') or 'text').lower()
            if inp_type in ('submit', 'button', 'image', 'reset'):
                continue
            if inp_type == 'checkbox':
                if inp.get('checked') is not None:
                    fields[name] = inp.get('value', 'on')
            elif inp_type == 'radio':
                if inp.get('checked') is not None:
                    fields[name] = inp.get('value', 'on')
            else:
                fields[name] = inp.get('value', '')

        for sel in form.find_all('select'):
            name = sel.get('name')
            if not name:
                continue
            opt = sel.find('option', selected=True) or sel.find('option')
            fields[name] = opt.get('value', '') if opt else ''

        for ta in form.find_all('textarea'):
            name = ta.get('name')
            if not name:
                continue
            fields[name] = ta.get_text()

        return fields

    async def _replay_form(self, cerere_id: str, hdn_action: str, overrides: dict, log_label: str) -> HippoData:
        """GET cerere.asp, apply field overrides + hdnAction, POST it back."""
        data = HippoData()

        if not self.session:
            self.session = self.get_user_session()

        cerere_path = f"/PARA/NOM/Listare/cerere.asp?id={cerere_id}"
        cerere_url = self.get_full_url(cerere_path)

        html, err = await self.make_authenticated_request(
            cerere_url, "GET", None, self.username, self.password)
        if err or not html:
            data.set_error(err or "Empty response from cerere.asp")
            return data

        soup = BeautifulSoup(html, 'html.parser')
        form_data = self._extract_form_fields(soup)
        if not form_data:
            data.set_error("No form found in cerere.asp")
            return data

        form_data.update(overrides)
        form_data['hdnAction'] = hdn_action

        logger.info(f"{log_label}: cerere={cerere_id} overrides={overrides}")
        post_resp, err = await self.make_authenticated_request(
            cerere_url, "POST", form_data, self.username, self.password)
        logger.info(f"{log_label} POST result: err={err!r} resp_len={len(post_resp) if post_resp else 0}")
        if err:
            data.set_error(err)
            return data

        patient_id = form_data.get('strPacientId')
        if patient_id:
            HippoClientObservationBundle.invalidate_cache(patient_id)

        await self.cache_remove(cerere_url)
        for suffix in ["&type=3&IdP=1", "&type=1&IdP=1"]:
            await self.cache_remove(
                self.get_full_url(f"/PARA/Printabile/BuletinAnalize.asp?id={cerere_id}{suffix}"))

        data.set_success()
        return data

    async def perform(self, cerere_id: str, performed_at: str = None) -> HippoData:
        if performed_at is None:
            performed_at = datetime.now().strftime('%Y-%m-%d %H:%M')
        return await self._replay_form(
            cerere_id, hdn_action='S',
            overrides={'DataEfectuarii': performed_at},
            log_label='CererePerform')

    async def cancel(self, cerere_id: str) -> HippoData:
        """Cancel a request by replaying cerere.asp with hdnAction=A (the Anulează button)."""
        return await self._replay_form(
            cerere_id, hdn_action='A',
            overrides={},
            log_label='CerereCancel')

    async def uncancel(self, cerere_id: str) -> HippoData:
        """Restore a cancelled request by replaying cerere.asp with hdnAction=DA
        (the Dezanulează button, EditLink('DA'))."""
        return await self._replay_form(
            cerere_id, hdn_action='DA',
            overrides={},
            log_label='CerereUncancel')

    async def send(self, cerere_id: str) -> HippoData:
        """Send a 'not sent' request to the lab by fetching buletinRecoltari.asp with close=true."""
        data = HippoData()
        if not self.session:
            self.session = self.get_user_session()

        path = f"/PARA/Printabile/buletinRecoltari.asp?id={cerere_id}&close=true&trimitereInterop="
        html, err = await self.make_authenticated_request(
            self.get_full_url(path), "GET", None, self.username, self.password)
        logger.info(f"CerereSend: cerere={cerere_id} err={err!r} resp_len={len(html) if html else 0}")
        if err:
            data.set_error(err)
            return data

        # Evict the stale (unsent) pages so the new status is re-read.
        for p in (f"/PARA/NOM/Listare/cerere.asp?id={cerere_id}",
                  f"/PARA/Printabile/buletinRecoltari.asp?id={cerere_id}"):
            await self.cache_remove(self.get_full_url(p))

        data.set_success()
        return data
