# HippoBridge API & Hipocrate URL Reference

Base URL (HippoBridge): `http://<host>:44660`  
Base URL (Hipocrate): `http://192.168.3.230/hipocrate`

All endpoints require HTTP Basic Auth (`Authorization: Basic ...`).  
Append `?debug=page` to any `/api/*` single-resource endpoint to get the raw Hipocrate HTML.

---

## Patient

| HippoBridge endpoint | Hipocrate URL |
|---|---|
| `GET /api/patient?name={name}` | `POST /files/search.asp?what=PA` |
| `GET /api/patient?q={cnp\|name}` | `POST /files/search.asp?what=PA` (CNP search) |
| `GET /api/patient/{id}` | `/Pacient/edit.asp?id={id}` |
| `GET /fhir/Patient?name={name}` | same |
| `GET /fhir/Patient?q={cnp\|name}` | same |
| `GET /fhir/Patient?content={words}[&snippet_length=N]` | none — local FTS index, same as `/api/search/text` |
| `GET /fhir/DocumentReference?content={words}[&match=any&min-match=&kind=&modality=&date=&status=&_count=&max-chars=&context=]` | none — local FTS index; ranked passages, one per document |
| `GET /fhir/ImagingStudy?content={words}[&match=any&modality=&date=&_count=…]` | none — local FTS index; imaging studies matching the text |
| `GET /fhir/DocumentReference/$stats` | none — index counts |
| `GET /fhir/Patient/{id}` | `/Pacient/edit.asp?id={id}` |

Patient IDs are 15-digit numbers (e.g. `421200000683090`).

---

## Service Requests (analyses list per patient)

| HippoBridge endpoint | Hipocrate URL |
|---|---|
| `GET /api/request?patient={id}` | `/Pacient/analysesEpisod.asp?pacid={id}&strDomeniu={domain}&NrPePag=100` — parallel fetch for all imaging domains |
| `GET /api/request?patient={id}&type={type}` | `/Pacient/analysesEpisod.asp?pacid={id}&strDomeniu={domain}&NrPePag=100` |
| `GET /api/request?patient={id}&dt={datetime}` | `/Pacient/analysesEpisod.asp?pacid={id}&strAN={year}&NrPePag=100` |
| `GET /fhir/ServiceRequest?patient={id}` | same as above |
| `GET /fhir/ServiceRequest?patient={id}&type={type}` | same |
| `GET /fhir/ServiceRequest?patient={id}&dt={datetime}` | same |

Domain codes: `radio=36`, `eco=33`, `ct=32`, `irm=34`, `rads=37`.

Type codes: `radio`, `eco`, `ct`, `irm`, `rads`, `lab`, `rads`, `apa`.

---

## Study ↔ request matching

| HippoBridge endpoint | Reads |
|---|---|
| `POST /fhir/ServiceRequest/$match` (FHIR `Parameters` body) | `/files/search.asp` (patient by CNP, or by name), `/Pacient/analysesEpisod.asp?pacid={id}&strDomeniu={domain}&strAN={year}&NrPePag=100` (each type and year the window touches), `/PARA/NOM/Listare/cerere.asp?id={id}` (up to `[match] max_open` forms); the PACS (C-FIND STUDY: the study by UID, the patient's studies that day) |
| `POST /api/match` | same, plain JSON |
| `DELETE /api/match/{study_uid}` | the match store only |
| `GET /api/request?patient={id}&type={type}&year={year}` | `/Pacient/analysesEpisod.asp?pacid={id}&strDomeniu={domain}&strAN={year}&NrPePag=100`, no `dt` narrowing |

The schedule listing (`/PARA/NOM/Listare/?id=44`) would give status and performed time for many requests at once, but its text search (`PARA_TextCautare`) does not find a patient by CNP (checked live 2026-12-12: no table) nor reliably by name, and its dates filter on the request date; so the matcher opens the forms instead.

---

## Single Service Request

| HippoBridge endpoint | Hipocrate URL |
|---|---|
| `GET /api/request/{id}` | `/PARA/Printabile/BuletinSolicitare.asp?id={id}&type=63&IdP=70` (plus `request.previous` from `cerere.asp`, `id`, `code`, `day_month` only; full entries on `/patient` below) |
| `GET /fhir/ServiceRequest/{id}` | same |

Region, indication, and the true ordering physician ("Medic solicitant"). `/api/request/{id}` returns them ready-made as `request.region` (short label, e.g. "Abdomen"), `request.indication` (`resolve_clinical_indication`, placeholder text filtered) and `request.requester`; the FHIR resource maps the same values to `bodySite`, the `clinical-indication` note and `requester`. `GET /api/request?patient=` rows carry `type_display` (e.g. "Ultrasound").

**Dates.** `request.date_time` / `authoredOn` is the date the request was made: cerere.asp's `strRequestedDate` + `strRequestedDateHour`, the same date the patient's request list (`GET /api/request?patient=`, FHIR `authoredOn`) shows. The form's own "Data solicitarii" is not used for it: it moves to about the performed time once the exam is done (request 1803321: requested 04/12 08:47, performed 11/12 11:06, form 11/12 11:07; in the cache the form date was within 10 min of the performed date for 2856 of 3299 performed requests). `/api/request/{id}` keeps it as `request.form_date_time` when it differs. When cerere.asp can't be read, `request.date_time` stays the form date. `performed_at` (cerere.asp `DataEfectuarii`) is the FHIR `occurrenceDateTime`, absent until the exam is performed — as on the schedule's ServiceRequests. The patient's request list has no performed date (its columns: Actiune, COD CERERE, Fisa, Data, Prioritate, Sectia, Ceruta de, Tiparire cod bare).

---

## Imaging Study (type=3: radio, eco, ct, irm, rads)

| HippoBridge endpoint | Hipocrate URL |
|---|---|
| `GET /api/study/{id}` | `/PARA/Printabile/BuletinAnalize.asp?id={id}&type=3&IdP=1` (plus up to 3 cached pages to merge the clinical indication into `request.justification`; `?justification=0` skips them) |
| `GET /fhir/ImagingStudy/{id}` | `/PARA/Printabile/BuletinAnalize.asp?id={id}&type=3&IdP=1` |

Result text is in `studies[].result` (raw API) or `note[].text` (FHIR).  
Validator doctor is in `studies[].validator` (raw API) or `performer[].actor.display` (FHIR).  
Patient ID (`COD PACIENT`) is present on this page and parsed into `subject.reference` in FHIR — source for patient navigation from schedule/analysis cards.  
Clinical indication (`INFO SUPLIMENTAR`) is parsed as `note[category=clinical-indication]` in FHIR.

---

## Diagnostic Report (type=1: lab)

| HippoBridge endpoint | Hipocrate URL |
|---|---|
| `GET /api/report/{id}` | `/PARA/Printabile/BuletinAnalize.asp?id={id}&type=1&IdP=1` (each `studies[]` row carries its H/L/N `flag` when numeric) |
| `GET /fhir/DiagnosticReport/{id}` | `/PARA/Printabile/BuletinAnalize.asp?id={id}&type=1&IdP=1` |

---

## Encounter / Discharge Summary

| HippoBridge endpoint | Hipocrate URL |
|---|---|
| `GET /api/checkout/{id}` | `/gen_printabile/BiletExternare.asp?RelId={id}&RelName=CO` (response also carries an `encounter` summary — status, start/end, wards, medic, attender, diagnosis/working/secondary, reason, notes, disposition — derived from the FHIR mapping) |
| `GET /fhir/Encounter/{id}` | `/gen_printabile/BiletExternare.asp?RelId={id}&RelName=CO` |

Encounter IDs are 15-digit numbers (e.g. `260100000619759`).

---

## Utilities

| HippoBridge endpoint | Description |
|---|---|
| `GET /fhir/Metadata` | FHIR CapabilityStatement |
| `GET /fhir/spec` | OpenAPI spec (spec.json) |
| `GET /api/search/text?q={words}[&snippet_length=N]` | Local full-text search over indexed epicrisis/imaging report text (no Hipocrate URL — served from `search.db`, see `search.py`) |
| `GET /fhir/CodeSystem/analysis-types` | Analysis type codes and domain mappings |
| `GET /fhir/ValueSet/cnp?id={cnp}` / `GET /api/cnp?id={cnp}` | Validate and parse a Romanian CNP (same handler, mounted on both paths) |

---

## Debug

Two complementary debug mechanisms:

**1. Raw HTML for a proxied endpoint** — append `?debug=page` to any `/api/*` single-resource endpoint:

```
GET /api/patient/421200000683090?debug=page
GET /api/study/1667755?debug=page
GET /api/report/1667755?debug=page
GET /api/checkout/260100000619759?debug=page
GET /api/checkin/652001?debug=page
GET /api/checkup/421200002270746?debug=page
```

---

## Admission Record (Checkin)

| HippoBridge endpoint | Hipocrate URL |
|---|---|
| `GET /api/checkin/{id}` | `/files/checkin.asp?id={id}` (response also carries an `encounter` summary — status, start/end, wards, medic, attender, diagnosis/working/secondary, reason, notes, disposition — derived from the FHIR mapping) |

Returns: patient name/CNP, presentation date/urgency/section, diagnosis, DRG/72H diagnoses, secondary diagnoses, ward transfers, exam (general/local).

---

## Emergency Consultation (Checkup)

| HippoBridge endpoint | Hipocrate URL |
|---|---|
| `GET /api/checkup/{id}` | `/files/checkup.asp?cuid={id}` |

Returns: patient name/CNP, presentation date/urgency/section, admission info, ICD-10, initial/final/referral diagnoses, discharge status, exam (general/local).

---

## Outpatient / ER Presentation

| HippoBridge endpoint | Hipocrate URL |
|---|---|
| `GET /api/presentation/{id}` | `/gen_printabile/FisaPrezentare.asp?relname=PR&id={id}` (response also carries an `encounter` summary — status, start/end, wards, medic, attender, diagnosis/working/secondary, reason, notes, disposition — derived from the FHIR mapping) |
| `GET /fhir/Encounter/{id}?type=presentation` | same |

Printable outpatient/ER presentation form (decision, section, reason, notes). Also part of the `Encounter` auto-detect fallback chain (Checkout → Checkin → Presentation) when `?type=` is omitted.

---

## Schedule (worklist)

| HippoBridge endpoint | Hipocrate URL |
|---|---|
| `GET /api/schedule` | `/PARA/NOM/Listare/?id=44&NrPePag=200&LR_requesteddateSD=…&LR_requesteddateED=…&PARA_ID_Laborator=…&PARA_TextCautare=…` |
| `GET /fhir/Schedule` | same |

Query params (both endpoints):

| Param | Type | Description |
|---|---|---|
| `start_date` | `YYYY-MM-DD` | Range start (default: today) |
| `end_date` | `YYYY-MM-DD` | Range end (default: same as start) |
| `lab_id` | integer | Hipocrate lab ID — native filter via `PARA_ID_Laborator` |
| `patient_text` | string | Patient name free-text search via `PARA_TextCautare` |
| `section_name` | string | Exact ward name — server-side Python filter |
| `refresh` | `1` | Evict URL from LRU cache before fetching |

Lab IDs (from `/gen_lib/filtre_ajax_dropdown.asp?N=PARA_ID_Laborator&P1=44`):

| ID | Name |
|---|---|
| 26 | Computer Tomograf |
| 28 | Ultrasound (Ecografie) |
| 32 | Imagistica Rezonanta Magnetica |
| 49 | X-Ray (Radiografie) |
| 35 | Radiologie Interventionala |
| 50 | Radioscopii si Radiografii/Ecografii cu contrast |

FHIR ServiceRequest status mapping:

| Hipocrate | FHIR status |
|---|---|
| Cerere netrimisa | `on-hold` |
| Trimisa in laborator | `draft` |
| Primita in laborator | `draft` |
| In lucru(NV) | `active` |
| Cerere completata | `completed` |
| Cerere completata/partial validata | `completed` |
| Terminata | `ended` (R6) |
| Fara analize | `entered-in-error` |

---

## Request Details (cerere)

| HippoBridge endpoint | Hipocrate URL |
|---|---|
| `GET /api/request/{id}/patient` | `/PARA/NOM/Listare/cerere.asp?id={id}` |

Full request edit form. Returns patient name, CNP, demographics (derived from CNP), request date/time, priority, payment type, ordering physician, ward/section, clinical diagnosis, clinical indication, justification, request code, laboratory name, exam list (when present), and `request.previous` (the patient's recent-request link strip: `id`, `code`, `day_month` without year, `current`, `flagged`). Also resolves the numeric `patient.id` — used by the Schedule tab to load a patient record. Returns an access-denied error for labs the authenticated user cannot view (e.g. Ecografie); use `/api/request/{id}` (BuletinSolicitare) as fallback for patient demographics in that case.

---

## Request Write Actions (radiologists only, restricted to `[radiology] allowed_radiologists`)

All three replay the `cerere.asp` form: GET it, patch specific fields, POST it back.

| HippoBridge endpoint | Hipocrate URL | Field patched |
|---|---|---|
| `POST /api/request/{id}/perform` | `/PARA/NOM/Listare/cerere.asp?id={id}` (POST) | `DataEfectuarii` = now (or given timestamp), `hdnAction=S` |
| `POST /api/request/{id}/cancel` | `/PARA/NOM/Listare/cerere.asp?id={id}` (POST) | `hdnAction=A` — mirrors Hipocrate's own "Anulează" button, no field override |
| `POST /api/request/{id}/uncancel` | `/PARA/NOM/Listare/cerere.asp?id={id}` (POST) | `hdnAction=DA` — mirrors the "Dezanulează" button (`EditLink('DA')`), no field override |
| `POST /api/request/{id}/report` | `/PARA/NOM/Listare/Rezultate.asp` (GET then POST) | report text for one analysis |
| `POST /api/request/{id}/validate` | `/PARA/NOM/Listare/Ajax_Cerere.asp?action=VDV` (POST) | validation toggle for one analysis |

Perform/cancel evict `cerere.asp` and `BuletinAnalize.asp` caches for that request, plus that patient's `/fhir/Observation` bundle cache, on success.

---

## Known Hipocrate URLs (not yet proxied)

| Purpose | URL |
|---|---|
| Patient history (all analyses) | `/Pacient/analysesALL.asp?type=PA&pacid={id}` |
| Patient admission history | `/Pacient/history.asp?pacid={id}` |
| Appointments list | `/gen_apps/` |
| User info | `/gen_administrare/listare/cont.asp?id={id}&ses=1` |
| Emergency Department Sheet (FUPU / Foaie UPU) | `/gen_printabile/FUPU.asp?id={presentation_id}#pg={page}` — full ED clinical record: triage, vitals, anamnesis, systematic exam, meds, discharge; up to 8 pages + medications page |
| Presentation (live/editable form) | `/files/presentation.asp?id={presentation_id}` — editable ER presentation form; carries `EmergencyStatusCode` ("Stare pacient" triage cod 0-4) not present in `FisaPrezentare.asp`; only its URL pattern is currently mined (for presentation IDs), page content itself is unparsed |
| Medical Letter (ScrisoareMedicala / Anexa 43) | `/gen_printabile/ScrisoareMedicala.asp?relname=PR&id={presentation_id}` — referral/discharge letter to GP or outpatient specialist; includes diagnosis, labs, imaging, treatment, prescriptions, follow-up; valid 6 months |
| Checkup from presentation (back-link) | `/files/checkup.asp?presid={presentation_id}&cuid={checkup_id}` — same as `/files/checkup.asp?cuid={id}`; `presid` is navigation context only, no extra data |
| Procedures per consultation | `/files/procedures.asp?cuid={checkup_id}` — section procedure groups + procedures recorded against a specific checkup; appears empty if none added |
