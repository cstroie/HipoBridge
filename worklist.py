#!/usr/bin/env python3
"""DICOM Modality Worklist (MWL) SCP server.

Serves Scheduled Procedure Steps from the Hipocrate schedule to imaging
devices via the DICOM C-FIND protocol (MWL SOP Class 1.2.840.10008.5.1.4.31).

Architecture:
- An asyncio background task (WorklistRefresher) polls HippoClientSchedule
  and enriches each entry with patient demographics.
- The refresher builds a list of pydicom Datasets and stores them in a
  thread-safe WorklistCache.
- A pynetdicom AE (WorklistServer) runs in a daemon thread, reads from the
  cache, and responds to C-FIND requests.

Configuration: worklist.cfg (alongside hippobridge.cfg).

Copyright (C) 2025 Costin Stroie <costinstroie@eridu.eu.org>
"""

import asyncio
import configparser
import logging
import os
import threading
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from typing import Dict, List, Optional, Tuple

try:
    from pydicom import Dataset
    from pydicom.sequence import Sequence
    from pydicom.uid import generate_uid
    from pynetdicom import AE, evt
    from pynetdicom.sop_class import (ModalityWorklistInformationFind, Verification,
                                       ModalityPerformedProcedureStep)
    DICOM_AVAILABLE = True
except ImportError:
    DICOM_AVAILABLE = False

from hippoclient import (HippoClientSchedule, HippoClientCerere,
                          HippoClientPatient, identify_study_type_and_region,
                          resolve_clinical_indication)
from extractors import parse_cnp

logger = logging.getLogger('Worklist')

_LOG_FORMAT = '%(asctime)s | %(levelname)8s | %(message)s'

# Maps modality slugs → Hipocrate lab IDs used by the schedule page filter
# (PARA_ID_Laborator). Used to do modality-specific on-demand refreshes.
# IDs come from /gen_lib/filtre_ajax_dropdown.asp — do not guess them.
# LAB is intentionally absent: lab requests don't use a DICOM worklist.
_MODALITY_SLUG_TO_LAB_ID: Dict[str, str] = {
    'ct':     '26',
    'eco':    '28',
    'irm':    '32',
    'radio':  '49',
    'rads':   '35',   # interventional radiology
    'fluoro': '50',
}

# How many days ahead to fetch per modality slug.
# X-Ray / Ultrasound / Fluoroscopy: 3 days.
# CT / MRI: 7 days (slots booked well in advance; MRI prep needs lead time).
_MODALITY_FETCH_DAYS: Dict[str, int] = {
    'radio':  3,
    'eco':    3,
    'fluoro': 3,
    'rads':   3,
    'ct':     7,
    'irm':    7,
}
_DEFAULT_FETCH_DAYS = 3   # default when no modality is specified

# Reverse lookup: lab_id → days ahead, derived from the two maps above.
_LAB_ID_FETCH_DAYS: Dict[str, int] = {
    lab_id: _MODALITY_FETCH_DAYS[slug]
    for slug, lab_id in _MODALITY_SLUG_TO_LAB_ID.items()
    if slug in _MODALITY_FETCH_DAYS
}

# Maps schedule modality slugs → DICOM modality codes.
# 'irm' is the slug HippoClientSchedule uses for MRI (from _LAB_ID_TO_MODALITY).
_MODALITY_CODE: Dict[str, str] = {
    'radio':  'CR',
    'eco':    'US',
    'ct':     'CT',
    'irm':    'MR',
    'mri':    'MR',
    'fluoro': 'RF',
    'rads':   'RF',
}

# Reverse map: DICOM code → list of Hipocrate lab IDs.
# RF maps to two labs (Fluoroscopy=50, Interventional Radiology=35).
_DICOM_CODE_TO_LAB_IDS: Dict[str, List[str]] = {}
for _slug, _lab_id in _MODALITY_SLUG_TO_LAB_ID.items():
    _code = _MODALITY_CODE.get(_slug)
    if _code:
        _DICOM_CODE_TO_LAB_IDS.setdefault(_code, []).append(_lab_id)

# HippoClientSchedule._FHIR_STATUS values that mean the study is still pending.
# Entries with any other status (completed, ended, entered-in-error) are excluded.
_ACTIVE_FHIR_STATUSES = frozenset({'on-hold', 'draft', 'active'})


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _load_config(config_path: str) -> Tuple[dict, List[dict]]:
    """Parse worklist.cfg.

    Returns (server_cfg, device_profiles).

    server_cfg keys: ae_title, port, on_demand_refresh_seconds, username, password, log_file.
    device_profiles: list of dicts with keys name, ae_title, modality,
                     wards (list), time_window_hours, day_care ('yes'/'no'/'any').
    """
    config = configparser.ConfigParser()
    config.read(config_path)

    server = {
        'ae_title':                   config.get('worklist', 'ae_title', fallback='HIPPOBRIDGE'),
        'port':                       config.getint('worklist', 'port', fallback=11112),
        'on_demand_refresh_seconds':  config.getfloat('worklist', 'on_demand_refresh_seconds', fallback=60.0),
        'accession_prefix':           config.get('worklist', 'accession_prefix', fallback=''),
        'log_file':                   config.get('worklist', 'log_file', fallback='log/worklist.log'),
        'username':                   config.get('worklist', 'username',
                                                 fallback=os.getenv('HYP_USER', '')),
        'password':                   config.get('worklist', 'password',
                                                 fallback=os.getenv('HYP_PASS', '')),
    }

    profiles = []
    for section in config.sections():
        if section.lower() == 'worklist':
            continue
        ae = config.get(section, 'ae_title', fallback='').strip()
        if not ae:
            continue
        modality_raw = config.get(section, 'modality', fallback='').strip()
        if modality_raw.upper() in _DICOM_CODE_TO_LAB_IDS:
            modality = modality_raw.upper()               # already a DICOM code
        else:
            modality = _MODALITY_CODE.get(modality_raw.lower())  # slug → DICOM code
        wards_raw = config.get(section, 'wards', fallback='').strip()
        wards = [w.strip() for w in wards_raw.split(',') if w.strip()]
        time_window = config.getfloat(section, 'time_window_hours', fallback=0.0)
        day_care_raw = config.get(section, 'day_care', fallback='any').strip().lower()
        day_care = day_care_raw if day_care_raw in ('yes', 'no', 'any') else 'any'
        profiles.append({
            'name':              section,
            'ae_title':          ae.upper(),
            'modality':          modality,
            'wards':             wards,
            'time_window_hours': time_window,
            'day_care':          day_care,
            'test':              config.getboolean(section, 'test', fallback=False),
        })

    return server, profiles


# ---------------------------------------------------------------------------
# DICOM Dataset helpers
# ---------------------------------------------------------------------------

# Academic / medical title stems that belong in the DICOM PN Prefix component (4th).
# Each entry is the normalised form WITHOUT a trailing dot, uppercased.
# Matching accepts the stem with or without a trailing dot (standalone),
# and the stem followed by '.' then letters (glued to the family name).
# Internal dots (S.L, A.S) are preserved as-is so S.L. round-trips correctly.
_PREFIX_STEMS: frozenset = frozenset({
    'DR',                           # Doctor
    'PROF',                         # Profesor
    'CONF',                         # Conferentiar
    'SL', 'S.L',                    # Sef Lucrari
    'AS', 'A.S', 'ASIST',           # Asistent
    'UNIV',                         # Universitar (used in PROF. UNIV. DR.)
    'ACAD',                         # Academician
    'ING',                          # Inginer
    'EC',                           # Economist
})

# Sorted longest-first so that greedy matching tries 'S.L' before 'S', etc.
_PREFIX_STEMS_SORTED: list = sorted(_PREFIX_STEMS, key=len, reverse=True)


def _is_standalone_prefix(tok: str) -> bool:
    """True if tok is a known title token (with or without trailing dot)."""
    return tok.upper().rstrip('.') in _PREFIX_STEMS


def _split_glued_prefix(tok: str) -> tuple:
    """If tok begins with 'STEM.' followed by at least one letter, return
    (prefix_with_dot, remainder); otherwise return (None, None).

    Works with internal-dot stems: 'S.L.POPESCU' → ('S.L.', 'POPESCU').
    Tries longest stems first to avoid partial matches.
    """
    upper = tok.upper()
    for stem in _PREFIX_STEMS_SORTED:
        candidate = stem + '.'
        if upper.startswith(candidate) and len(tok) > len(candidate) and tok[len(candidate)].isalpha():
            return tok[:len(candidate)], tok[len(candidate):]
    return None, None


def _name_to_dicom(name: str) -> str:
    """Convert a name string to DICOM PN 'Family^Given^Middle^Prefix'.

    Middle name tokens are folded into the Given component (space-separated)
    rather than the Middle component: some modality worklist displays render
    'Family^Given^Middle' as 'Family Middle, Given', which reorders the name
    on screen. Keeping the Middle component empty avoids that.

    When a title/prefix is present, the Middle component sits empty between
    Given and Prefix.

    Handles:
    - Standalone titles:      'DR. OSSEBI GUY BLANCHARD'   → 'OSSEBI^GUY BLANCHARD^^DR.'
    - Multiple titles:        'CONF. UNIV. DR. STAN MIHAI'  → 'STAN^MIHAI^^CONF. UNIV. DR.'
    - Glued to family name:   'DR.STEFAN ELENA ELIS'        → 'STEFAN^ELENA ELIS^^DR.'
    - Internal-dot title:     'S.L. POPA ION'               → 'POPA^ION^^S.L.'
    - No title:               'IONESCU MARIA'               → 'IONESCU^MARIA'
    """
    if not name:
        return ''
    parts = name.strip().split()
    if not parts:
        return ''

    # Peel off consecutive standalone prefix tokens.
    prefix_tokens = []
    while parts and _is_standalone_prefix(parts[0]):
        prefix_tokens.append(parts[0])
        parts = parts[1:]

    # No standalone prefix? Check for a prefix glued to the first token.
    if not prefix_tokens and parts:
        glued_prefix, remainder = _split_glued_prefix(parts[0])
        if glued_prefix:
            prefix_tokens.append(glued_prefix)
            parts[0] = remainder

    prefix = ' '.join(prefix_tokens)

    if not parts:
        return prefix

    if prefix:
        family = parts[0]
        given  = ' '.join(parts[1:]) if len(parts) > 1 else ''
        return f'{family}^{given}^^{prefix}'

    family = parts[0]
    given  = ' '.join(parts[1:]) if len(parts) > 1 else ''
    return f'{family}^{given}' if given else family


def _physician_name_plain(name: str) -> str:
    """Format a physician name as plain space-separated text ('Dr. Lastname Firstname')
    instead of DICOM PN caret encoding.

    GE Logiq's worklist console renders the PN caret syntax (e.g.
    'OSSEBI^GUY BLANCHARD^^DR.') literally instead of reformatting it, so
    ReferringPhysicianName/RequestingPhysician are sent as plain text here.
    Source names are already 'Prefix Family Given' order (see _name_to_dicom),
    so no reordering is needed — just normalise whitespace and title-case.
    """
    if not name:
        return ''
    return ' '.join(name.split()).title()


def _name_parts_to_dicom(family_name: str, given_name: str) -> str:
    """Build DICOM PN 'Family^Given' from Hipocrate's own separate strNume/
    strPrenume fields, with no whitespace-splitting heuristics.

    Unlike _name_to_dicom, the family name is never re-split on spaces, so
    compound last names ('POPESCU IONESCU') stay intact as a single Family
    component instead of bleeding into Given.
    """
    family_name = (family_name or '').strip()
    given_name = (given_name or '').strip()
    if not family_name:
        return ''
    return f'{family_name}^{given_name}' if given_name else family_name


def _date_to_dicom(date_str: str) -> str:
    """Convert 'YYYY-MM-DD' to DICOM DA 'YYYYMMDD'."""
    return date_str.replace('-', '')[:8] if date_str else ''


def _dicom_date_to_iso(dicom_date: str) -> Optional[str]:
    """Convert DICOM DA 'YYYYMMDD' to 'YYYY-MM-DD'. Returns None if malformed."""
    if not dicom_date or len(dicom_date) != 8 or not dicom_date.isdigit():
        return None
    return f"{dicom_date[0:4]}-{dicom_date[4:6]}-{dicom_date[6:8]}"


def _parse_requested_date_range(req_date: str) -> Tuple[Optional[str], Optional[str]]:
    """Parse a DICOM DA query value ('YYYYMMDD' or 'YYYYMMDD-YYYYMMDD') into
    ('YYYY-MM-DD', 'YYYY-MM-DD') bounds. Either bound may be None (open-ended
    range) or both may be None if the value can't be parsed."""
    if not req_date:
        return None, None
    if '-' in req_date:
        lo, hi = req_date.split('-', 1)
        return _dicom_date_to_iso(lo), _dicom_date_to_iso(hi)
    d = _dicom_date_to_iso(req_date)
    return d, d


def _time_to_dicom(dt_str: str) -> str:
    """Extract HH:MM from 'YYYY-MM-DD HH:MM' and return DICOM TM 'HHMM00'."""
    if not dt_str or ' ' not in dt_str:
        return ''
    return dt_str.split(' ', 1)[1].replace(':', '') + '00'


def _sex_to_dicom(sex: str) -> str:
    """Convert 'male'/'female' to DICOM CS 'M'/'F'/'O'."""
    s = (sex or '').lower()
    return {'male': 'M', 'female': 'F'}.get(s, 'O')


def _height_to_meters(height: str) -> str:
    """Convert a Hipocrate height value (recorded in cm) to DICOM PatientSize (m)."""
    try:
        return f'{float(str(height).replace(",", ".")) / 100:.2f}'
    except (TypeError, ValueError):
        return ''


def _weight_to_kg(weight: str) -> str:
    """Normalize a Hipocrate weight value (recorded in kg) for DICOM PatientWeight."""
    try:
        return f'{float(str(weight).replace(",", ".")):g}'
    except (TypeError, ValueError):
        return ''


def _age_to_dicom(birth_date_iso: str) -> str:
    """Convert 'YYYY-MM-DD' to DICOM AS 'nnnY' (age in years as of today).

    Some worklist displays (e.g. the age column on Canon/Toshiba US
    scanners) read PatientAge (0010,1010) directly rather than computing
    it from PatientBirthDate — leave PatientBirthDate authoritative but
    also populate this Type 3 attribute so those displays aren't blank.
    """
    if not birth_date_iso:
        return ''
    try:
        born = datetime.strptime(birth_date_iso[:10], '%Y-%m-%d').date()
    except ValueError:
        return ''
    today = datetime.now().date()
    years = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    if years < 0:
        return ''
    return f'{years:03d}Y'


def _build_datasets(entry: dict, patient_info: Optional[dict],
                    accession_prefix: str = '') -> List['Dataset']:
    """Build one pydicom Dataset per exam in the request.

    A single Hipocrate request can contain multiple exams.  Each becomes an
    independent MWL entry with a unique ScheduledProcedureStepID suffix
    (request_id-1, request_id-2, …) so devices treat them as separate steps.
    If there is only one exam (or no enriched exam list), a single entry is
    returned with no suffix.
    """
    # Patient demographics
    if patient_info:
        if patient_info.get('family_name') and patient_info.get('given_name'):
            patient_name = _name_parts_to_dicom(patient_info.get('family_name'), patient_info.get('given_name'))
        else:
            patient_name  = _name_to_dicom(patient_info.get('name') or entry.get('patient_name', ''))
        cnp           = patient_info.get('cnp', '')
        patient_id    = cnp or patient_info.get('id', '')
        birth_date_iso = patient_info.get('birth_date', '')
        sex           = _sex_to_dicom(patient_info.get('sex', ''))
        # Derive birth date and sex from CNP when the patient record lacks them
        if (not birth_date_iso or sex == 'O') and cnp:
            parsed = parse_cnp(cnp)
            if parsed.get('valid'):
                if not birth_date_iso:
                    birth_date_iso = parsed.get('birth_date', '')
                if sex == 'O':
                    sex = _sex_to_dicom(parsed.get('gender', ''))
    else:
        patient_name   = _name_to_dicom(entry.get('patient_name', ''))
        patient_id     = entry.get('request_id', '')
        birth_date_iso = ''
        sex            = 'O'

    birth_date = _date_to_dicom(birth_date_iso)

    request_id   = entry.get('request_id', '')
    request_code = entry.get('request_code', '')
    lab_display  = entry.get('laboratory', '')
    exams        = (patient_info or {}).get('exams') or []
    dt_str       = entry.get('date_time', '')
    modality     = _MODALITY_CODE.get(entry.get('modality') or '', 'OT')
    # Hipocrate's schedule page no longer lists the requester per row (2026-07);
    # 'physician' is populated during enrichment from cerere.asp's "Medic
    # curant" (attending physician) first — confirmed live that
    # BuletinSolicitare.asp's "Medic solicitant" can be whichever staff
    # member registered the order, not a clinically meaningful referrer.
    referrer     = _physician_name_plain((patient_info or {}).get('physician') or entry.get('requested_by', ''))
    study_uid    = f'1.2.840.99999999.1.{request_id}' if request_id else generate_uid()
    accession    = f"{accession_prefix}{request_id}" if request_id else request_code

    # Alergii (allergies) and Atentie (attention/caution) are both safety
    # warnings on the Hipocrate patient chart — combined so GE's console
    # surfaces them together in the MedicalAlerts field.
    medical_alerts = ' | '.join(p for p in [
        (patient_info or {}).get('allergies') or '',
        (patient_info or {}).get('attention') or '',
    ] if p)[:64]
    # Allergies (0010,2110) is a separate displayed field on some consoles
    # (e.g. the Aplio a550) — allergies alone, not combined with Atentie like
    # MedicalAlerts above.
    allergies     = ((patient_info or {}).get('allergies') or '')[:64]
    justification = ((patient_info or {}).get('justification') or '')[:64]
    diagnosis     = ((patient_info or {}).get('diagnosis') or '')[:64]
    attention     = ((patient_info or {}).get('attention') or '')[:64]
    section       = ((patient_info or {}).get('section') or '')[:64]
    phone         = ((patient_info or {}).get('phone') or '')[:64]
    address       = ((patient_info or {}).get('address') or '')[:64]
    hippo_id       = (patient_info or {}).get('id') or ''
    priority      = 'STAT' if entry.get('priority') == 'urgent' else 'ROUTINE'
    size          = _height_to_meters((patient_info or {}).get('height') or '')
    weight        = _weight_to_kg((patient_info or {}).get('weight') or '')
    email         = (patient_info or {}).get('email') or ''
    comments      = (patient_info or {}).get('comment') or ''
    if email:
        comments = f'Email: {email}' + (f'\n{comments}' if comments else '')
    # diagnosis, observations and anamnesis go to AdditionalPatientHistory (0010,21B0)
    # instead of being folded into PatientComments — a separate displayed
    # field on the a550, so the clinical indication in PatientComments stays
    # uncluttered.
    additional_history = '\n'.join(p for p in (
        (patient_info or {}).get('diagnosis'),
        (patient_info or {}).get('observations'),
        (patient_info or {}).get('anamnesis'),
    ) if p)
    admission_id  = (patient_info or {}).get('admission_id') or hippo_id or request_id

    # Per the Aplio a550's DICOM conformance statement (2G985-039EN*A, MWM SCU
    # AE Worklist Request Identifier table): PatientInsurancePlanCodeSequence
    # (0010,0050) is a Return key only, never a Displayed key on that table —
    # confirmed empty on the real console regardless of format tried (coded
    # sequence, forced plain-text VR). InsurancePlanIdentification (0010,1050)
    # isn't in the device's supported-attribute table at all. The one
    # DICOM-driven categorical status the console actually displays is
    # PatientInstitutionResidence (0038,0400), documented there as showing
    # "In Patient"/"Out Patient" on an *exact* match against the literal
    # strings "Inpatient"/"Outpatient" — no third state, so Day care and
    # Emergency both fold into Outpatient (ambulatory/non-admitted), leaving
    # Inpatient for genuine admissions. UPU checked directly, same as FUPU
    # triage lookup — more reliable than payment_type's "Urgenta", since an
    # ER patient can still be billed under a different payment type.
    payment_type = entry.get('payment_type') or ''
    is_upu = (entry.get('section') or '').upper() == 'UPU'
    is_day_care = payment_type == 'day-care'
    institution_residence = 'Outpatient' if (is_upu or is_day_care) else 'Inpatient'
    # The a550 splits PatientComments into [Insurance] / [Patient Comment]
    # (conformance Table 8.1-7: "Insurance=<info><LF><comment>"), so the
    # Insurance field is used to show the admission type.
    admission_type = 'Emergency' if is_upu else 'Day care' if is_day_care else 'Inpatient'

    other_ids = None
    if hippo_id:
        other_id = Dataset()
        other_id.PatientID = hippo_id
        other_id.IssuerOfPatientID = 'Hipocrate'
        other_ids = Sequence([other_id])

    # One entry per exam; fall back to lab_display when no exams were scraped.
    exam_list = exams if exams else [lab_display]
    multi = len(exam_list) > 1
    datasets = []

    for idx, exam_name in enumerate(exam_list, start=1):
        _, region = identify_study_type_and_region(exam_name)
        exam_name = region.replace('_', ' ').title() if region != 'unknown' else exam_name[:64]
        ds = Dataset()
        ds.PatientName      = patient_name
        ds.PatientID        = patient_id
        ds.PatientBirthDate = birth_date
        ds.PatientSex       = sex
        ds.PatientAge       = _age_to_dicom(birth_date_iso)
        ds.PatientAddress            = address
        ds.PatientTelephoneNumbers   = phone
        if size:
            ds.PatientSize = size
        if weight:
            ds.PatientWeight = weight
        ds.PatientComments = f'Insurance={admission_type}\n{comments}'.rstrip('\n')
        ds.PatientInstitutionResidence = institution_residence
        ds.MedicalAlerts = medical_alerts
        ds.Allergies = allergies
        ds.AdditionalPatientHistory = additional_history
        # Other displayed free-text fields (a550 conformance, Table 4.2-44):
        # the diagnosis also goes in AdmittingDiagnosesDescription, and the
        # Atentie (attention) note in SpecialNeeds.
        if diagnosis:
            ds.AdmittingDiagnosesDescription = diagnosis
        if attention:
            ds.SpecialNeeds = attention
        ds.AdmissionID = admission_id
        if other_ids is not None:
            ds.OtherPatientIDsSequence = other_ids
        if hippo_id:
            # Plain OtherPatientIDs (0010,1000) alongside the sequence form
            # above — the Aplio a550's conformance statement lists this one,
            # not OtherPatientIDsSequence (0010,1002), as a displayed field.
            ds.OtherPatientIDs = hippo_id

        ds.AccessionNumber               = accession
        ds.ReferringPhysicianName        = referrer
        ds.RequestingPhysician           = referrer
        ds.RequestedProcedureDescription = exam_name
        ds.RequestedProcedureID          = f'{request_id}-{idx}' if multi else request_id
        ds.StudyInstanceUID              = study_uid
        ds.StudyDescription              = exam_name
        ds.RequestedProcedurePriority    = priority
        ds.ReasonForTheRequestedProcedure = justification
        ds.InstitutionalDepartmentName   = section

        sps = Dataset()
        sps.ScheduledProcedureStepStartDate  = _date_to_dicom(dt_str.split(' ')[0] if dt_str else '')
        sps.ScheduledProcedureStepStartTime  = _time_to_dicom(dt_str)
        sps.Modality                          = modality
        sps.ScheduledProcedureStepDescription = exam_name
        sps.ScheduledProcedureStepID          = f'{request_id}-{idx}' if multi else request_id
        sps.ScheduledStationAETitle           = ''
        sps.ScheduledProcedureStepStatus      = 'SCHEDULED'
        sps.CommentsOnTheScheduledProcedureStep = comments or justification
        ds.ScheduledProcedureStepSequence = Sequence([sps])
        datasets.append(ds)

    return datasets


# ---------------------------------------------------------------------------
# TEMPORARY: fake worklist for the "TEST" device profile (AE title TEST).
# Every displayed/known field carries a value naming itself, so it's obvious on
# the device screen which DICOM tag lands in which UI field. Remove after use.
# ---------------------------------------------------------------------------

# Every other worklist-relevant standard attribute (MWL IOD modules: patient,
# visit, requested procedure, imaging service request, scheduled step), filled
# by VR so a device's support can be discovered blindly.
_TEST_EXTRA_KEYWORDS = (
    'IssuerOfPatientID', 'TypeOfPatientID', 'PatientBodyMassIndex', 'ResponsiblePerson',
    'ResponsibleOrganization', 'PatientSpeciesDescription', 'IssuerOfAdmissionID',
    'ServiceEpisodeID', 'ServiceEpisodeDescription', 'VisitStatusID', 'StudyStatusID',
    'StudyPriorityID', 'ScheduledStudyLocation', 'ScheduledStudyLocationAETitle',
    'RequestedProcedureLocation', 'PatientTransportArrangements', 'ConfidentialityCode',
    'ReportingPriority', 'NamesOfIntendedRecipientsOfResults',
    'PlacerOrderNumberImagingServiceRequest', 'FillerOrderNumberImagingServiceRequest',
    'OrderEnteredBy', 'OrderEntererLocation', 'OrderCallbackPhoneNumber',
    'IssueDateOfImagingServiceRequest', 'IssueTimeOfImagingServiceRequest',
    'ReasonForTheImagingServiceRequest', 'InstitutionName', 'InstitutionAddress', 'StationName',
    'PerformingPhysicianName', 'NameOfPhysiciansReadingStudy', 'PhysiciansOfRecord',
    'StudyID', 'StudyDate', 'StudyTime', 'PatientInsurancePlanCodeSequence',
    'PatientPrimaryLanguageCodeSequence', 'AdmittingDiagnosesCodeSequence',
    'RequestedProcedureCodeSequence', 'PatientSizeCodeSequence',
)
_TEST_EXTRA_SPS_KEYWORDS = (
    'ScheduledProcedureStepEndDate', 'ScheduledProcedureStepEndTime', 'ScheduledStationName',
    'ScheduledProcedureStepLocation', 'PreMedication', 'ScheduledProtocolCodeSequence',
)
_TEST_CS_VALUES = {'TypeOfPatientID': 'TEXT', 'VisitStatusID': 'CREATED',
                   'StudyStatusID': 'CREATED', 'StudyPriorityID': 'MED'}
_TEST_VR_MAX = {'LO': 64, 'SH': 16, 'ST': 1024, 'LT': 10240, 'PN': 64, 'AE': 16}


def _test_fill(ds: 'Dataset', keywords, n: int) -> None:
    """Set each keyword not already present, with a value derived from its VR."""
    from pydicom.datadict import dictionary_VR, tag_for_keyword
    for kw in keywords:
        tag = tag_for_keyword(kw)
        if tag is None or tag in ds:
            continue
        vr = dictionary_VR(tag)
        label = f'T{n}-{kw.upper()}'
        if vr == 'SQ':
            item = Dataset()
            item.CodeValue = label[:16]
            item.CodingSchemeDesignator = 'TEST'
            item.CodeMeaning = f'{label}-MEANING'[:64]
            setattr(ds, kw, Sequence([item]))
        elif vr == 'CS':
            setattr(ds, kw, _TEST_CS_VALUES.get(kw, 'TEST'))
        elif vr == 'DA':
            setattr(ds, kw, f'2026010{n}')
        elif vr == 'TM':
            setattr(ds, kw, f'1{n}3000')
        elif vr in ('DS', 'IS'):
            setattr(ds, kw, str(20 + n))
        elif vr == 'PN':
            setattr(ds, kw, f'T{n}^{kw.upper()}'[:64])
        elif vr in _TEST_VR_MAX:
            setattr(ds, kw, label[:_TEST_VR_MAX[vr]])


def _build_test_datasets(modality: str) -> List['Dataset']:
    """Three fake patients with every known worklist field filled in."""
    now = datetime.now()
    modality = (modality or 'US').upper()
    residences = ('Inpatient', 'Outpatient', 'Inpatient')
    priorities = ('ROUTINE', 'STAT', 'ROUTINE')
    names = ('TEST^ALPHA^ONE', 'TEST^BRAVO^TWO', 'TEST^CHARLIE^THREE')
    datasets = []
    for n in (1, 2, 3):
        t = lambda label: f'T{n}-{label}'
        ds = Dataset()
        ds.SpecificCharacterSet = 'ISO_IR 100'
        ds.PatientName = names[n - 1]
        ds.PatientID = f'TESTID00{n}'
        ds.PatientBirthDate = f'{1960 + n * 10}0{n}1{n}'
        ds.PatientBirthTime = f'0{n}3000'
        ds.PatientSex = ('F', 'M', 'O')[n - 1]
        ds.PatientAge = f'0{20 + n * 10}Y'
        ds.PatientSize = str(1.5 + n / 10)
        ds.PatientWeight = str(50 + n * 10)
        ds.PatientAddress = t('ADDRESS')
        ds.PatientTelephoneNumbers = t('PHONE')
        ds.OtherPatientIDs = t('OTHERIDS')
        ds.OtherPatientNames = t('OTHER^NAME')
        ds.PatientBirthName = t('BIRTH^NAME')
        ds.PatientMotherBirthName = t('MOTHER^NAME')
        ds.MedicalRecordLocator = t('MEDRECLOC')
        ds.MilitaryRank = t('MILRANK')
        ds.BranchOfService = t('BRANCH')
        ds.CountryOfResidence = t('COUNTRY')
        ds.RegionOfResidence = t('REGION')
        ds.EthnicGroup = t('ETHNIC')
        ds.Occupation = t('OCCUPATION')
        ds.PatientReligiousPreference = t('RELIGION')
        # Aplio a550 splits PatientComments into [Insurance] / [Patient Comment]
        # (conformance Table 8.1-7): "Insurance=<info><LF><comment>".
        ds.PatientComments = f"Insurance={t('INSURANCE')}\n" + t('PATIENT-COMMENTS') + '\n' + t('COMMENTS-LINE2')
        # Blind guesses for the console's "Additional Information" / "Insurance".
        ds.VisitComments = t('VISIT-COMMENTS')
        ds.StudyComments = t('STUDY-COMMENTS')
        ds.ReasonForStudy = t('REASON-FOR-STUDY')
        ds.RequestingService = t('REQ-SERVICE')
        ds.CurrentPatientLocation = t('CURRENT-LOCATION')
        ds.RouteOfAdmissions = t('ROUTE-OF-ADM')
        ds.AdmittingDate = '2026010' + str(n)
        ds.ReferringPhysicianAddress = t('REFERRER-ADDRESS')
        ds.ReferringPhysicianTelephoneNumbers = f'T{n}-REFPHONE'
        ds.InsurancePlanIdentification = t('INSURANCE-PLAN-ID')
        ds.RequestedContrastAgent = t('CONTRAST')
        ds.ConfidentialityConstraintOnPatientDataDescription = t('CONFIDENTIAL')
        ds.PatientInstitutionResidence = residences[n - 1]
        ds.MedicalAlerts = t('MEDICAL-ALERTS')
        ds.Allergies = t('ALLERGIES')
        ds.SmokingStatus = ('YES', 'NO', 'UNKNOWN')[n - 1]
        ds.AdditionalPatientHistory = t('ADDITIONAL-HISTORY') + '\n' + t('HISTORY-LINE2')
        ds.PregnancyStatus = n
        ds.LastMenstrualDate = f'2026010{n}'
        ds.SpecialNeeds = t('SPECIAL-NEEDS')
        ds.PatientState = t('PATIENT-STATE')
        ds.AdmissionID = f'T{n}-ADMID'
        ds.AdmittingDiagnosesDescription = t('ADMITTING-DIAG')
        ds.AccessionNumber = f'TEST{n}'
        ds.ReferringPhysicianName = f'REFERRING^T{n}'
        ds.RequestingPhysician = f'REQUESTING^T{n}'
        ds.RequestedProcedureDescription = t('REQ-PROC-DESC')
        ds.RequestedProcedureID = f'TESTRP{n}'
        ds.RequestedProcedureComments = t('REQ-PROC-COMMENTS')
        ds.ImagingServiceRequestComments = t('IMG-SVC-COMMENTS')
        ds.StudyInstanceUID = f'1.2.840.99999999.9.{n}'
        ds.StudyDescription = t('STUDY-DESC')
        ds.RequestedProcedurePriority = priorities[n - 1]
        ds.ReasonForTheRequestedProcedure = t('REASON')
        ds.InstitutionalDepartmentName = t('DEPARTMENT')
        ds.OperatorsName = f'OPERATOR^T{n}'
        sps = Dataset()
        start = now + timedelta(minutes=15 * n)
        sps.ScheduledProcedureStepStartDate = start.strftime('%Y%m%d')
        sps.ScheduledProcedureStepStartTime = start.strftime('%H%M%S')
        sps.Modality = modality
        sps.ScheduledPerformingPhysicianName = f'PERFORMING^T{n}'
        sps.ScheduledProcedureStepDescription = f'T{n}-SPS-DESC-{modality}'
        sps.ScheduledProcedureStepID = f'TESTSPS{n}'
        sps.ScheduledStationAETitle = ''
        sps.ScheduledProcedureStepStatus = 'SCHEDULED'
        sps.CommentsOnTheScheduledProcedureStep = t('SPS-COMMENTS')
        _test_fill(sps, _TEST_EXTRA_SPS_KEYWORDS, n)
        _test_fill(ds, _TEST_EXTRA_KEYWORDS, n)
        other = Dataset()
        other.PatientID = f'T{n}-OTHERIDSEQ'
        other.IssuerOfPatientID = 'TEST'
        ds.OtherPatientIDsSequence = Sequence([other])
        ds.ScheduledProcedureStepSequence = Sequence([sps])
        datasets.append(ds)
    return datasets


# ---------------------------------------------------------------------------
# Thread-safe cache
# ---------------------------------------------------------------------------

class WorklistCache:
    """Thread-safe per-modality store of pre-built DICOM Datasets.

    Each lab_id (Hipocrate modality ID) gets its own independent slot so that
    a CT refresh never touches the Ultrasound entries and vice-versa.
    """

    def __init__(self) -> None:
        self._lock  = threading.Lock()
        # lab_id → (datasets, raw_dicts, updated_at)
        self._slots: Dict[str, Tuple[List[Dataset], List[dict], datetime]] = {}

    def update(self, lab_id: str, entries: List[Dataset], raw: List[dict]) -> None:
        with self._lock:
            self._slots[lab_id] = (list(entries), list(raw), datetime.now())

    @staticmethod
    def _dedup(all_ds: List[Dataset], all_raw: List[dict]) -> Tuple[List[Dataset], List[dict]]:
        """Drop entries whose request_id repeats across merged slots (keep first occurrence)."""
        seen: set = set()
        ds_out:  List[Dataset] = []
        raw_out: List[dict]    = []
        for ds, r in zip(all_ds, all_raw):
            rid = r.get('request_id')
            if rid and rid in seen:
                continue
            if rid:
                seen.add(rid)
            ds_out.append(ds)
            raw_out.append(r)
        return ds_out, raw_out

    def snapshot(self, lab_id: Optional[str] = None) -> Tuple[List[Dataset], List[dict]]:
        """Return entries for one modality, or all modalities merged if lab_id is None."""
        with self._lock:
            if lab_id is not None:
                slot = self._slots.get(lab_id)
                if not slot:
                    return [], []
                return list(slot[0]), list(slot[1])
            all_ds:  List[Dataset] = []
            all_raw: List[dict]    = []
            for ds_list, raw_list, _ in self._slots.values():
                all_ds.extend(ds_list)
                all_raw.extend(raw_list)
            return self._dedup(all_ds, all_raw)

    def snapshot_multi(self, lab_ids: List[str]) -> Tuple[List[Dataset], List[dict]]:
        """Merge entries from a specific set of lab_id slots (e.g. RF = fluoro + rads)."""
        with self._lock:
            all_ds:  List[Dataset] = []
            all_raw: List[dict]    = []
            for lab_id in lab_ids:
                slot = self._slots.get(lab_id)
                if slot:
                    all_ds.extend(slot[0])
                    all_raw.extend(slot[1])
            return self._dedup(all_ds, all_raw)

    def updated_at(self, lab_id: str) -> Optional[datetime]:
        with self._lock:
            slot = self._slots.get(lab_id)
            return slot[2] if slot else None


# ---------------------------------------------------------------------------
# DICOM SCP
# ---------------------------------------------------------------------------

class WorklistServer:
    """pynetdicom AE configured as a C-FIND SCP for the MWL SOP Class."""

    def __init__(self, cache: WorklistCache, profiles: List[dict],
                 server_cfg: dict,
                 refresher: 'WorklistRefresher' = None,
                 loop: 'asyncio.AbstractEventLoop' = None,
                 config_path: str = '') -> None:
        self._cache     = cache
        self._profiles  = {p['ae_title']: p for p in profiles}
        self._ae_title  = server_cfg['ae_title']
        self._port      = server_cfg['port']
        self._unknown_log   = logging.getLogger('Worklist.UnknownAE')
        # On-demand refresh wiring
        self._refresher     = refresher
        self._loop          = loop
        self._on_demand_sec = server_cfg.get('on_demand_refresh_seconds', 60.0)
        self._on_demand_timeout = 30.0  # max seconds to wait for a refresh to complete
        # Config hot-reload
        self._config_path = config_path
        self._config_mtime: float = os.path.getmtime(config_path) if config_path else 0.0
        # Set by serve() once the AE is running; used by shutdown()
        self._ae: Optional['AE'] = None

    def _reload_profiles_if_changed(self) -> None:
        """Re-read device profiles from worklist.cfg if the file has been modified."""
        if not self._config_path:
            return
        try:
            mtime = os.path.getmtime(self._config_path)
            if mtime <= self._config_mtime:
                return
            _, profiles = _load_config(self._config_path)
            self._profiles = {p['ae_title']: p for p in profiles}
            self._config_mtime = mtime
            logger.info("worklist.cfg changed — reloaded %d device profile(s)", len(profiles))
        except Exception as exc:
            logger.warning("Failed to reload worklist.cfg: %s", exc)

    def _profile_for(self, calling_ae: str) -> Optional[dict]:
        self._reload_profiles_if_changed()
        return self._profiles.get(calling_ae.strip().upper())

    @staticmethod
    def _date_in_range(entry_date: str, query_range: str) -> bool:
        """True if entry_date (YYYYMMDD) falls within the DICOM date range string."""
        if not query_range or not entry_date:
            return True
        if '-' in query_range:
            lo, hi = query_range.split('-', 1)
            if lo and entry_date < lo:
                return False
            if hi and entry_date > hi:
                return False
        else:
            if entry_date != query_range:
                return False
        return True

    @staticmethod
    def _matches_cfind(ds: Dataset, identifier: Dataset) -> bool:
        """Apply C-FIND matching keys from the SCU's request identifier."""
        # Patient name: wildcard match (strip *, ? → substring)
        req_pn = str(getattr(identifier, 'PatientName', '') or '')
        if req_pn and req_pn not in ('*', ''):
            pattern = req_pn.replace('*', '').replace('?', '').upper()
            if pattern and pattern not in str(ds.PatientName).upper():
                return False

        # Patient ID: exact match
        req_pid = str(getattr(identifier, 'PatientID', '') or '')
        if req_pid and req_pid not in ('*', ''):
            if str(ds.PatientID) != req_pid:
                return False

        # Accession number: exact match
        req_acc = str(getattr(identifier, 'AccessionNumber', '') or '')
        if req_acc and req_acc not in ('*', ''):
            if str(ds.AccessionNumber) != req_acc:
                return False

        # ScheduledProcedureStepSequence matching keys
        sps_seq = getattr(identifier, 'ScheduledProcedureStepSequence', None)
        if sps_seq and len(sps_seq) > 0:
            req_sps  = sps_seq[0]
            ds_sps   = ds.ScheduledProcedureStepSequence[0]

            # Date (or date range)
            req_date = str(getattr(req_sps, 'ScheduledProcedureStepStartDate', '') or '')
            if req_date:
                entry_date = str(getattr(ds_sps, 'ScheduledProcedureStepStartDate', '') or '')
                if not WorklistServer._date_in_range(entry_date, req_date):
                    return False

            # Modality
            req_mod = str(getattr(req_sps, 'Modality', '') or '')
            if req_mod and req_mod not in ('*', ''):
                if str(ds_sps.Modality) != req_mod:
                    return False

        return True

    def _filter(self, entries: List[Dataset], raw: List[dict],
                profile: Optional[dict], calling_ae: str) -> List[Dataset]:
        """Apply device profile filters and return matching Datasets."""
        now = datetime.now()
        result = []

        for ds, r in zip(entries, raw):
            # Status: exclude completed / ended / error entries
            if r.get('status') not in _ACTIVE_FHIR_STATUSES:
                continue

            if profile:
                # Modality filter: compare DICOM codes
                target_mod = profile.get('modality')
                if target_mod and _MODALITY_CODE.get(r.get('modality') or '') != target_mod:
                    continue

                # Ward filter: case-insensitive substring match; empty list = all wards
                target_wards = profile.get('wards') or []
                section = r.get('section', '').upper()
                if target_wards and not any(w.upper() in section for w in target_wards):
                    continue

                # Day care filter: 'yes' = day-care only, 'no' = exclude it, 'any' = no filter
                day_care = profile.get('day_care', 'any')
                if day_care != 'any':
                    is_day_care = r.get('payment_type') == 'day-care'
                    if day_care == 'yes' and not is_day_care:
                        continue
                    if day_care == 'no' and is_day_care:
                        continue

                # Time window: exclude entries too far in the future
                time_window = profile.get('time_window_hours', 0.0)
                if time_window > 0:
                    dt_str = r.get('date_time', '')
                    if dt_str:
                        try:
                            entry_dt = datetime.strptime(dt_str[:16], '%Y-%m-%d %H:%M')
                            if entry_dt > now + timedelta(hours=time_window):
                                continue
                        except ValueError:
                            pass

            # Stamp the ScheduledStationAETitle with the calling device's AE title.
            # We modify a copy of the SPS so the cached Dataset is not mutated.
            sps_orig = ds.ScheduledProcedureStepSequence[0]
            sps_copy = Dataset()
            sps_copy.update(sps_orig)
            sps_copy.ScheduledStationAETitle = calling_ae
            ds_out = Dataset()
            ds_out.update(ds)
            ds_out.ScheduledProcedureStepSequence = Sequence([sps_copy])

            result.append(ds_out)

        return result

    def _lab_ids_for_profile(self, profile: Optional[dict]) -> List[str]:
        """Return the Hipocrate lab IDs for a device profile's DICOM modality code."""
        code = profile.get('modality') if profile else None
        return _DICOM_CODE_TO_LAB_IDS.get(code, []) if code else []

    def _on_demand_refresh(self, lab_ids: List[str],
                            min_start: Optional[str] = None,
                            max_end: Optional[str] = None) -> None:
        """Trigger modality-specific refreshes from a pynetdicom thread and wait.

        Skipped when lab_ids is empty (unknown device — no modality to refresh).
        min_start/max_end (ISO dates) come from the device's own C-FIND date
        query — if it asks for a wider range than we normally cache, honour it.
        """
        if not self._refresher or not self._loop or not lab_ids:
            return
        for lab_id in lab_ids:
            future = asyncio.run_coroutine_threadsafe(
                self._refresher.refresh_if_stale(
                    lab_id=lab_id, max_age_seconds=self._on_demand_sec,
                    min_start=min_start, max_end=max_end,
                ),
                self._loop,
            )
            try:
                future.result(timeout=self._on_demand_timeout)
            except Exception as exc:
                logger.warning("On-demand refresh failed (lab_id=%s): %s", lab_id, exc)

    def handle_find(self, event):
        """C-FIND SCP handler (called by pynetdicom in its own thread)."""
        calling_ae = (event.assoc.requestor.ae_title or '').strip()
        identifier = event.identifier

        profile = self._profile_for(calling_ae)
        if profile is None:
            self._unknown_log.warning(
                "Rejected C-FIND from unknown AE title '%s'. "
                "Add a [%s] section to worklist.cfg to authorise this device.",
                calling_ae, calling_ae,
            )
            yield 0xA700, Dataset()   # C-FIND Failure — Refused: Out of Resources
            return

        # TEMPORARY: the TEST profile (or any profile with `test = yes`) serves fake patients in whatever
        # modality the device asks for (default US), bypassing Hipocrate.
        if profile['name'].upper() == 'TEST' or profile.get('test'):
            sps_req = getattr(identifier, 'ScheduledProcedureStepSequence', None)
            req_mod = str(getattr(sps_req[0], 'Modality', '') or '').strip() if sps_req else ''
            modality = 'US' if req_mod in ('', '*') else req_mod
            count = 0
            for ds in _build_test_datasets(modality):
                ds.ScheduledProcedureStepSequence[0].ScheduledStationAETitle = calling_ae
                if self._matches_cfind(ds, identifier):
                    yield 0xFF00, ds
                    count += 1
            logger.info("TEST profile: %d entries for modality %s", count, modality)
            return

        lab_ids = self._lab_ids_for_profile(profile)

        # Honour the device's own requested date range and modality, if any,
        # so we don't silently truncate results to our default cache window
        # or skip refreshing a modality the device explicitly asked for.
        min_start = max_end = None
        sps_seq = getattr(identifier, 'ScheduledProcedureStepSequence', None)
        if sps_seq and len(sps_seq) > 0:
            req_sps  = sps_seq[0]
            req_date = str(getattr(req_sps, 'ScheduledProcedureStepStartDate', '') or '')
            min_start, max_end = _parse_requested_date_range(req_date)

            req_mod = str(getattr(req_sps, 'Modality', '') or '').strip()
            if req_mod and req_mod not in ('*', ''):
                req_lab_ids = _DICOM_CODE_TO_LAB_IDS.get(req_mod, [])
                if req_lab_ids:
                    lab_ids = sorted(set(lab_ids) | set(req_lab_ids))
                    logger.debug(
                        "C-FIND from '%s' requested modality '%s' — refreshing lab_ids %s",
                        calling_ae, req_mod, lab_ids,
                    )

        self._on_demand_refresh(lab_ids, min_start=min_start, max_end=max_end)

        entries, raw = self._cache.snapshot_multi(lab_ids) if lab_ids else self._cache.snapshot()
        candidates = self._filter(entries, raw, profile, calling_ae)

        count = 0
        for ds in candidates:
            if self._matches_cfind(ds, identifier):
                yield 0xFF00, ds   # C-FIND Pending
                count += 1
                logger.debug(
                    "C-FIND match: %s | %s | %s",
                    getattr(ds, 'AccessionNumber', ''),
                    getattr(ds, 'PatientName', ''),
                    getattr(ds.ScheduledProcedureStepSequence[0],
                            'ScheduledProcedureStepDescription', ''),
                )

        logger.info(
            "C-FIND from '%s' (profile: %s): %d/%d entries returned",
            calling_ae, profile['name'], count, len(entries),
        )

    def shutdown(self) -> None:
        """Signal the DICOM SCP to stop accepting new associations and close cleanly."""
        if self._ae is not None:
            logger.info("Shutting down DICOM MWL SCP")
            self._ae.shutdown()

    def _handle_mpps_create(self, event):
        """MPPS N-CREATE (exam started). Observation only — logs and accepts,
        takes no action against Hipocrate. See _handle_mpps_set."""
        calling_ae = (event.assoc.requestor.ae_title or '').strip()
        ds = event.attribute_list
        sop_instance_uid = getattr(event.request, 'AffectedSOPInstanceUID', None)
        logger.info(
            "MPPS N-CREATE from '%s' (SOP Instance: %s):\n%s",
            calling_ae, sop_instance_uid, ds,
        )
        return 0x0000, ds

    def _handle_mpps_set(self, event):
        """MPPS N-SET (exam completed/discontinued). Observation only — logs
        and accepts, takes no action against Hipocrate. This is a temporary
        instrumentation pass: run for a few days, then inspect the logs to see
        which devices actually send MPPS and what they report, before deciding
        whether to wire this up to HippoClientCererePerform."""
        calling_ae = (event.assoc.requestor.ae_title or '').strip()
        ds = event.attribute_list
        sop_instance_uid = getattr(event.request, 'RequestedSOPInstanceUID', None)
        logger.info(
            "MPPS N-SET from '%s' (SOP Instance: %s):\n%s",
            calling_ae, sop_instance_uid, ds,
        )
        return 0x0000, ds

    def serve(self) -> None:
        """Start the DICOM SCP. Blocks until shutdown() is called or the process exits."""
        if not DICOM_AVAILABLE:
            logger.error("pynetdicom/pydicom not installed — DICOM MWL disabled")
            return

        self._ae = AE(ae_title=self._ae_title)
        self._ae.add_supported_context(Verification)
        self._ae.add_supported_context(ModalityWorklistInformationFind)
        self._ae.add_supported_context(ModalityPerformedProcedureStep)

        logger.info(
            "DICOM MWL SCP listening on port %d (AE: %s), MPPS logging enabled",
            self._port, self._ae_title,
        )
        self._ae.start_server(('', self._port), block=True,
                              evt_handlers=[(evt.EVT_C_FIND, self.handle_find),
                                            (evt.EVT_N_CREATE, self._handle_mpps_create),
                                            (evt.EVT_N_SET, self._handle_mpps_set)])


# ---------------------------------------------------------------------------
# Async refresher
# ---------------------------------------------------------------------------

class WorklistRefresher:
    """Asyncio background task: fetches schedule and enriches patient data."""

    def __init__(self, cache: WorklistCache, service_url: str,
                 username: str, password: str,
                 accession_prefix: str = '') -> None:
        self._cache             = cache
        self._svc_url           = service_url
        self._accession_prefix  = accession_prefix
        self._username = username
        self._password = password
        # Per-request_id patient info cache (cleared when entry leaves the schedule)
        self._patient_cache: Dict[str, dict] = {}
        # Throttle: track last on-demand refresh time per lab_id key ('*' = full)
        self._throttle_lock  = threading.Lock()
        self._last_refresh:   Dict[str, datetime] = {}
        # Widest date range actually fetched per lab_id, so we can detect when
        # a device asks for a range wider than what's currently cached.
        self._last_range:     Dict[str, Tuple[str, str]] = {}
        # In-flight refresh per lab_id, so a C-FIND arriving while one runs
        # (e.g. the startup warm-up) waits for it instead of reading an
        # empty/stale slot.
        self._inflight:       Dict[str, 'asyncio.Task'] = {}

    def _client(self, cls):
        """Return a HippoClient subclass instance authenticated with the service account."""
        c = cls(self._svc_url)
        c.set_credentials(self._username, self._password)
        return c

    async def _fetch_patient(self, patient_id: str,
                              patient_data_cache: Optional[Dict[str, Optional[Tuple[dict, Optional[str]]]]] = None,
                              patient_locks: Optional[Dict[str, asyncio.Lock]] = None) -> Optional[Tuple[dict, Optional[str]]]:
        """Fetch patient.asp + derive admission_id for one patient_id, memoized per refresh cycle.

        Repeat/multi-exam requests can put more than one active request_id
        against the same patient on the same day; without this, each one
        would re-enrich the same patient independently. The lock (rather
        than a plain dict check) also dedups two request_ids for the same
        patient landing in the same sem-bounded batch, so only one of them
        actually awaits the fetch.

        patient_data_cache/patient_locks default to a fresh dict per call
        (no cross-call dedup) so callers outside a worklist refresh cycle
        (e.g. pacs.py's per-candidate enrichment) can still call this safely
        without wiring up cycle-scoped state themselves.
        """
        if patient_data_cache is None:
            patient_data_cache = {}
        if patient_locks is None:
            patient_locks = {}
        if patient_id in patient_data_cache:
            return patient_data_cache[patient_id]

        lock = patient_locks.setdefault(patient_id, asyncio.Lock())
        async with lock:
            if patient_id in patient_data_cache:
                return patient_data_cache[patient_id]

            patient_client = self._client(HippoClientPatient)
            patient_data = await patient_client.fetch_and_parse(id=patient_id)
            if patient_data.get('status') == 'error':
                patient_data_cache[patient_id] = None
                return None

            # Use the patient's most recent admission (highest checkin id) as
            # AdmissionID when one exists; falls back to the Hipocrate patient
            # id in _build_datasets otherwise. No separate checkin.asp fetch:
            # the id is all this field needs, and the page is ~180KB — not
            # worth a whole extra round-trip per newly-enriched patient for a
            # low-stakes worklist display field.
            checkin_ids = patient_data.get('checkin') or []
            admission_id = max(checkin_ids, key=lambda cid: int(cid)) if checkin_ids else None

            result = (patient_data, admission_id)
            patient_data_cache[patient_id] = result
            return result

    async def _enrich(self, request_id: str,
                       patient_data_cache: Optional[Dict[str, Optional[Tuple[dict, Optional[str]]]]] = None,
                       patient_locks: Optional[Dict[str, asyncio.Lock]] = None) -> Optional[dict]:
        """Fetch patient demographics for one request_id. Returns cached result if known.

        patient_data_cache/patient_locks are optional so callers outside a
        worklist refresh cycle (pacs.py) can call this directly; pass them
        through explicitly to get cross-request_id patient dedup within a
        batch (see _fetch_patient).
        """
        if request_id in self._patient_cache:
            return self._patient_cache[request_id]

        try:
            # BuletinSolicitare.asp used to be fetched alongside cerere.asp for
            # a distinct "Medic solicitant" (ordering physician) and clinical-
            # indication fallbacks, but cerere.asp's own strMedicId ("Medic
            # curant") is checked first anyway and is virtually always
            # populated, and its Justificare/SituatieClinicaId/MotivSolicitare/
            # DiagnosticIntPres/IndicatiiSpeciale fields cover the same
            # fallback tiers — so the second round-trip was rarely buying
            # anything. The one accepted gap: if Medic curant is ever blank,
            # there's no ordering-physician fallback left.
            cerere = self._client(HippoClientCerere)
            cerere_data = await cerere.fetch_and_parse(id=request_id)
            patient_id = cerere_data.get('patient.id')
            if not patient_id:
                return None

            physician = cerere_data.get('request.physician')

            fetched = await self._fetch_patient(patient_id, patient_data_cache, patient_locks)
            if fetched is None:
                return None
            patient_data, admission_id = fetched

            # Same priority chain feeds both ReasonForTheRequestedProcedure and
            # PatientComments/CommentsOnTheScheduledProcedureStep, and matches
            # what the Schedule page shows (HippoClientBuletinSolicitare.fhir_response) —
            # previously these used two independently-ordered chains, and the
            # PatientComments one ranked BuletinSolicitare's "Diagnostic de
            # trimitere" (often reimbursement/admin boilerplate, e.g. an ICD
            # billing code line) above genuinely useful fields just for being
            # non-empty. prefer_reason: the physician's own "Motiv solicitare"
            # text beats the catalogue "Situatie clinica" label here.
            indication = resolve_clinical_indication(cerere_data, prefer_reason=True)
            justification = indication
            comment = indication

            info = {
                'id':            patient_id,
                'cnp':           patient_data.get('patient.cnp'),
                'name':          patient_data.get('patient.name'),
                'family_name':   patient_data.get('patient.family_name'),
                'given_name':    patient_data.get('patient.given_name'),
                'birth_date':    patient_data.get('patient.birth_date'),
                'sex':           patient_data.get('patient.sex'),
                'exams':         cerere_data.get('exams') or [],
                'physician':     physician,
                'justification': justification,
                'section':       cerere_data.get('request.section'),
                'phone':         patient_data.get('patient.phone'),
                'address':       patient_data.get('patient.address'),
                'email':         patient_data.get('patient.email'),
                'weight':        patient_data.get('patient.weight'),
                'height':        patient_data.get('patient.height'),
                'allergies':     patient_data.get('patient.allergies'),
                'attention':     patient_data.get('patient.attention'),
                'observations':  patient_data.get('patient.observations'),
                'anamnesis':     patient_data.get('patient.anamnesis'),
                'comment':       comment,
                'diagnosis':     cerere_data.get('request.diagnosis') or cerere_data.get('request.diagnosis_referral'),
                'admission_id':  admission_id,
            }
            self._patient_cache[request_id] = info
            return info

        except Exception as exc:
            logger.warning("Patient enrichment failed for request %s: %s", request_id, exc)
            return None

    async def _fetch_schedule(self, lab_id: Optional[str] = None,
                               min_start: Optional[str] = None,
                               max_end: Optional[str] = None) -> Tuple[List[dict], str, str]:
        """Pull the schedule from Hipocrate.

        Lookback is always 1 day.  Lookahead depends on modality:
          - X-Ray / Ultrasound / Fluoroscopy: 3 days
          - CT / MRI: 7 days (slots booked well in advance)
          - No modality (full refresh): 2 days (_DEFAULT_FETCH_DAYS)
        Pass lab_id to restrict to one modality (Hipocrate PARA_ID_Laborator).

        min_start/max_end (ISO 'YYYY-MM-DD') widen the default window when a
        querying device asks for a broader date range than we normally cache —
        we honour the device's requested range rather than silently truncating it.
        """
        start = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')
        days_ahead = _LAB_ID_FETCH_DAYS.get(lab_id, _DEFAULT_FETCH_DAYS) if lab_id else _DEFAULT_FETCH_DAYS
        end   = (datetime.now() + timedelta(days=days_ahead)).strftime('%Y-%m-%d')

        if min_start and min_start < start:
            start = min_start
        if max_end and max_end > end:
            end = max_end

        # refresh_if_stale throttles how often this runs (default 60s), but
        # HippoClientSchedule's own URLCache TTL is 30 minutes — without force=True
        # a "refresh" just replays the same stale HTML and status changes on
        # Hipocrate (e.g. a study finishing) never reach the worklist cache.
        client = self._client(HippoClientSchedule)
        data = await client.fetch_and_parse(
            start_date=start, end_date=end, lab_id=lab_id, force=True
        )

        if data.get('status') == 'error':
            logger.error("Schedule fetch failed: %s", data.get('message'))
            return [], start, end

        entries = data.get('requests') or []
        return entries, start, end

    async def refresh(self, lab_id: str,
                       min_start: Optional[str] = None,
                       max_end: Optional[str] = None) -> None:
        """One refresh cycle for a single modality: fetch → enrich → update cache slot."""
        logger.debug("Worklist refresh starting (lab_id=%s)", lab_id)
        entries, start, end = await self._fetch_schedule(lab_id=lab_id, min_start=min_start, max_end=max_end)
        if not entries:
            logger.warning("Empty schedule for lab_id=%s — keeping previous cache", lab_id)
            return

        # Deduplicate by request_id (keep first occurrence) then sort numerically.
        seen: set = set()
        deduped = []
        for e in entries:
            rid = e.get('request_id')
            if rid and rid not in seen:
                seen.add(rid)
                deduped.append(e)
        entries = sorted(deduped, key=lambda e: int(e['request_id']) if str(e.get('request_id', '')).isdigit() else 0)

        # Evict patient cache entries that left this modality's schedule.
        current_ids = {e['request_id'] for e in entries if e.get('request_id')}
        for stale in [k for k in self._patient_cache if k not in current_ids]:
            del self._patient_cache[stale]

        # Only enrich active entries.
        active = [e for e in entries if e.get('status') in _ACTIVE_FHIR_STATUSES]

        # Bounded concurrency: 3 patients at a time in flight, each a
        # cerere.asp call plus (on cache miss) a patient.asp call — well under
        # the global per-process cap on concurrent Hipocrate requests
        # (_hipocrate_semaphore in hippoclient.py), which still queues
        # anything beyond it, so this just avoids an unbounded burst.
        sem = asyncio.Semaphore(3)

        # Per-cycle memo so two active request_ids for the same patient (e.g.
        # repeat/multi-exam same day) only fetch+parse patient.asp once.
        patient_data_cache: Dict[str, Optional[Tuple[dict, Optional[str]]]] = {}
        patient_locks: Dict[str, asyncio.Lock] = {}

        async def _bounded(entry):
            async with sem:
                return await self._enrich(entry.get('request_id', ''), patient_data_cache, patient_locks)

        infos = await asyncio.gather(*[_bounded(e) for e in active], return_exceptions=True)
        patient_map = {}
        for entry, info in zip(active, infos):
            if isinstance(info, dict):
                patient_map[entry.get('request_id')] = info

        if not DICOM_AVAILABLE:
            logger.warning("pynetdicom not available — skipping Dataset build")
            return

        datasets: List[Dataset] = []
        raw_out:  List[dict]    = []
        for entry in entries:
            rid = entry.get('request_id')
            try:
                ds_list = _build_datasets(entry, patient_map.get(rid), self._accession_prefix)
                datasets.extend(ds_list)
                raw_out.extend([entry] * len(ds_list))
            except Exception as exc:
                logger.warning("Dataset build failed for request %s: %s", rid, exc)

        self._cache.update(lab_id, datasets, raw_out)
        self._last_range[lab_id] = (start, end)

        logger.info(
            "Worklist refreshed (lab_id=%s): %d entries, %d active, range=%s..%s",
            lab_id, len(datasets), len(active), start, end,
        )

    async def refresh_if_stale(self, lab_id: str,
                               max_age_seconds: float = 60.0,
                               min_start: Optional[str] = None,
                               max_end: Optional[str] = None) -> None:
        """Refresh a modality's cache slot only if older than max_age_seconds,
        or if min_start/max_end asks for a date range not already covered by
        the last fetch — a querying device's requested range always wins even
        if the cache is otherwise fresh.

        Safe to call from a non-async thread via asyncio.run_coroutine_threadsafe().
        The throttle check-and-set is protected by a threading.Lock so concurrent
        C-FIND handlers cannot both slip through simultaneously.
        """
        # A refresh already running for this slot (startup warm-up, another
        # device's C-FIND) is joined, then freshness is judged against what
        # it fetched — never a second parallel fetch of the same slot.
        pending = self._inflight.get(lab_id)
        if pending and not pending.done():
            logger.debug("On-demand refresh joining the one in flight (lab_id=%s)", lab_id)
            try:
                await asyncio.shield(pending)
            except Exception:
                pass   # its own caller logs the failure; fall through and re-evaluate
        now = datetime.now()
        with self._throttle_lock:
            last = self._last_refresh.get(lab_id)
            cached_start, cached_end = self._last_range.get(lab_id, (None, None))
            range_covered = (
                (not min_start or (cached_start and min_start >= cached_start)) and
                (not max_end   or (cached_end   and max_end   <= cached_end))
            )
            if last and range_covered and (now - last).total_seconds() < max_age_seconds:
                logger.debug(
                    "On-demand refresh skipped (lab_id=%s, %.0fs old < %.0fs threshold)",
                    lab_id, (now - last).total_seconds(), max_age_seconds,
                )
                return
            self._last_refresh[lab_id] = now   # claim the slot before releasing the lock
        task = asyncio.ensure_future(self.refresh(lab_id, min_start=min_start, max_end=max_end))
        self._inflight[lab_id] = task
        try:
            await task
        finally:
            if self._inflight.get(lab_id) is task:
                del self._inflight[lab_id]

    async def warm_up(self, lab_ids: List[str]) -> None:
        """Fill the cache slots once at startup, one modality at a time, so the
        first device query doesn't pay for the schedule fetch + enrichment."""
        for lab_id in lab_ids:
            try:
                await self.refresh_if_stale(lab_id=lab_id)
            except Exception as exc:
                logger.warning("Startup warm-up failed (lab_id=%s): %s", lab_id, exc)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def start_worklist(service_url: str,
                   config_path: str = 'worklist.cfg') -> Optional['asyncio.Task']:
    """Start the DICOM MWL server if worklist.cfg exists and is properly configured.

    Returns the asyncio Task for the WorklistRefresher, or None if the server
    was not started (config missing, credentials absent, or pynetdicom not installed).

    Must be called from inside a running asyncio event loop (e.g. inside init_app).
    """
    config_path = os.path.join(os.path.dirname(__file__), config_path) \
        if not os.path.isabs(config_path) else config_path

    if not os.path.exists(config_path):
        logger.info("worklist.cfg not found — DICOM MWL server disabled")
        return None

    if not DICOM_AVAILABLE:
        logger.warning("pynetdicom/pydicom not installed — DICOM MWL server disabled. "
                       "Run: pip install pynetdicom pydicom")
        return None

    server_cfg, profiles = _load_config(config_path)

    if not server_cfg.get('username') or not server_cfg.get('password'):
        logger.warning(
            "Worklist credentials not configured (set username/password in "
            "[worklist] section of worklist.cfg, or export HYP_USER / HYP_PASS) "
            "— DICOM MWL server disabled"
        )
        return None

    log_file = server_cfg.get('log_file', '').strip()
    if log_file:
        log_path = log_file if os.path.isabs(log_file) else \
            os.path.join(os.path.dirname(config_path), log_file)
        log_dir = os.path.dirname(log_path)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        file_handler = RotatingFileHandler(log_path, maxBytes=10485760, backupCount=5)
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        logger.addHandler(file_handler)
        logger.propagate = False

        # pynetdicom emits its own association/protocol log records under a
        # separate 'pynetdicom' logger (not a child of 'Worklist') — route
        # those to the same dedicated file instead of letting them leak into
        # the main hippobridge.log via the root logger.
        pynetdicom_logger = logging.getLogger('pynetdicom')
        pynetdicom_logger.addHandler(file_handler)
        pynetdicom_logger.propagate = False

        logger.info("Worklist logging (including pynetdicom) routed to %s only (DEBUG level)", log_path)

    cache = WorklistCache()

    refresher = WorklistRefresher(
        cache=cache,
        service_url=service_url,
        username=server_cfg['username'],
        password=server_cfg['password'],
        accession_prefix=server_cfg.get('accession_prefix', ''),
    )

    loop = asyncio.get_event_loop()
    server = WorklistServer(cache=cache, profiles=profiles, server_cfg=server_cfg,
                            refresher=refresher, loop=loop, config_path=config_path)

    # pynetdicom's start_server() is blocking — run it in a daemon thread.
    t = threading.Thread(target=server.serve, daemon=True, name='DicomMWL')
    t.start()

    # Warm the cache for every modality a (non-test) profile serves, so the
    # first device query is as fast as the later ones.
    warm_ids = sorted({lid for p in profiles
                       if p['name'].upper() != 'TEST' and not p.get('test')
                       for lid in server._lab_ids_for_profile(p)})
    if warm_ids:
        loop.create_task(refresher.warm_up(warm_ids))
        logger.info("Worklist startup warm-up scheduled for lab_ids %s", warm_ids)

    logger.info(
        "DICOM MWL server started: AE=%s port=%d on-demand=%.0fs profiles=%d",
        server_cfg['ae_title'], server_cfg['port'],
        server_cfg['on_demand_refresh_seconds'], len(profiles),
    )
    return server
