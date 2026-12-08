"""
Exam appropriateness against the national imaging-indications guide (GIRI /
IRIS, beta): which clinical situation does a request's indication describe, and
how does the guide rate the requested exam for it?

Keyword matching only, deterministic, no LLM at runtime. The guide snapshot
(data/iris.json, tools/build_iris_snapshot.py) lists situations, each with its
recommended exams (status tier, evidence grade, dose band, comments). Keywords
per situation (data/iris_keywords.json, tools/enrich_iris_keywords.py, optional)
are merged in on top of the situation names and the guide's synonym table.

A hint for the radiologist, never a verdict: with no confident situation, or no
guide row for the requested exam, nothing is returned.
"""
import json
import math
import os
import re
import unicodedata

MIN_SCORE = 3.0      # best situation must reach this score ...
MARGIN = 1.25        # ... and beat the runner-up by this factor
PEDIATRIC = 'Pediatrie'
# therapeutic procedures, not diagnostic exams: never a situation for these hints
SKIP_CHAPTERS = frozenset(('Radiologie intervențională',))

# request type (hippoclient.ANALYSIS_TYPES) -> guide modality code (`tip`)
TIP_BY_TYPE = {'radio': 'G', 'ct': 'T', 'irm': 'M', 'eco': 'E', 'rads': 'X'}

_STOP = frozenset((
    'cu', 'fara', 'si', 'sau', 'la', 'de', 'in', 'din', 'pe', 'al', 'ale', 'ai', 'a',
    'o', 'un', 'pentru', 'dupa', 'prin', 'sub', 'este', 'sunt', 'nu', 'se', 'spre',
    'inainte', 'ca', 'cat', 'care', 'mai', 'intre', 'fara', 'suspiciune', 'suspect',
    'examen', 'examinare', 'evaluare', 'pacient', 'pacienta', 'copil',
))
# words that name the technique, not the body part: ignored when comparing exams
_TECHNIQUE = frozenset((
    'ct', 'irm', 'rm', 'rmn', 'eco', 'ecografie', 'ecografia', 'ultrasonografie',
    'ultrasonografia', 'radiografie', 'radiografia', 'radiografii', 'tomografie',
    'tomografia', 'computerizata', 'rezonanta', 'magnetica', 'nucleara', 'doppler',
    'angio', 'standard', 'simpla', 'nativ', 'nativa', 'contrast', 'substanta',
    'cu', 'fara', 'si', 'de', 'al', 'a', 'la', 'in', 'pe', 'regiunea', 'regiune',
    'examen', 'examenul', 'pet', 'scintigrafie', 'dublu', 'sau', 'cu',
))


def canon(s):
    """Lower-case, no diacritics, punctuation to spaces (as GIRI's canon())."""
    s = (s or '').translate(str.maketrans({'ş': 'ș', 'Ş': 'Ș', 'ţ': 'ț', 'Ţ': 'Ț'})).lower()
    s = ''.join(c for c in unicodedata.normalize('NFD', s) if unicodedata.category(c) != 'Mn')
    s = re.sub(r'[^a-z0-9]+', ' ', s)
    return s.strip()


def stem(tok):
    """Crude Romanian stem: the first 5 letters of a word, short words as is."""
    return tok[:5]


def stems(text, drop=_STOP):
    return [stem(t) for t in canon(text).split() if t not in drop and (len(t) > 2 or t.isdigit())]


class Guide:
    """The guide snapshot plus the per-stem and per-keyword indexes."""

    def __init__(self, snapshot, keywords=None):
        self.meta = snapshot.get('meta', {})
        self.legend = snapshot.get('legend', {})
        self.situations = {s['id']: s for s in snapshot['situations']}
        keywords = keywords or {}
        syn = snapshot.get('synonyms') or []
        # synonym entries: indication text containing a term gains the expansion stems
        self._syn = [([canon(t) for t in e.get('terms', [])], stems(' '.join(e.get('expand', []))))
                     for e in syn]
        self._name = {}      # situation id -> set of stems from its name
        self._kw = {}        # situation id -> list of keyword stem tuples
        df = {}
        for sid, s in self.situations.items():
            st = set(stems(s['name']))
            self._name[sid] = st
            self._kw[sid] = [tuple(k) for k in (stems(w) for w in keywords.get(sid, [])) if k]
            for t in st | {t for k in self._kw[sid] for t in k}:
                df[t] = df.get(t, 0) + 1
        n = max(len(self.situations), 1)
        self._idf = {t: math.log(1 + n / c) for t, c in df.items()}

    def _indication_stems(self, text):
        have = set(stems(text))
        c = ' ' + canon(text) + ' '
        for terms, expand in self._syn:
            if any(t and (' ' + t + ' ') in c for t in terms):
                have.update(expand)
        return have

    def candidates(self, indication, age=None):
        """[(score, situation id)], best first, over the situations with any hit."""
        have = self._indication_stems(indication)
        if not have:
            return []
        out = []
        for sid, name_st in self._name.items():
            if self.situations[sid]['chapter'] in SKIP_CHAPTERS:
                continue
            score = sum(self._idf.get(t, 0) for t in name_st & have)
            # keywords: the best hit counts in full, further hits a quarter each,
            # so a broad situation with a long keyword list cannot outscore a
            # specific one on volume alone
            hits = sorted((sum(self._idf.get(t, 0) for t in kw) for kw in self._kw[sid]
                           if all(t in have for t in kw)), reverse=True)
            if hits:
                score += hits[0] + 0.25 * sum(hits[1:])
            if score <= 0:
                continue
            if age is not None:
                paediatric = self.situations[sid]['chapter'] == PEDIATRIC
                score *= 1.25 if (age < 18) == paediatric else 0.7
            out.append((score, sid))
        out.sort(reverse=True)
        return out

    def match(self, indication, age=None, min_score=None, margin=None):
        """The situation the indication describes, or None when not confident."""
        min_score = MIN_SCORE if min_score is None else min_score
        margin = MARGIN if margin is None else margin
        c = self.candidates(indication, age)
        if not c or c[0][0] < min_score:
            return None
        # a runner-up with the same name (the same situation under another
        # subchapter) is not a competitor
        rival = next((sc for sc, sid in c[1:]
                      if self.situations[sid]['name'] != self.situations[c[0][1]]['name']), 0)
        if c[0][0] < margin * rival:
            return None
        return self.situations[c[0][1]]

    def rate(self, situation, exam_type, exam_name=''):
        """The guide's row for the requested exam in `situation`, or None.

        `exam_type` is the request type (radio, ct, irm, eco, rads); `exam_name`
        the investigation text, used to tell regions apart. Rows of the same
        modality are preferred when their exam names share a body-part word with
        the request, then the generic ones ("CT", "Ecografie")."""
        tip = TIP_BY_TYPE.get(exam_type)
        if not tip or not situation:
            return None
        rows = [r for r in situation['recommendations'] if r['tip'] == tip]
        if not rows:
            return None
        want = {stem(t) for t in canon(exam_name).split() if t not in _TECHNIQUE and t not in _STOP and len(t) > 2}
        best, best_hit = None, 0
        generic = []
        for r in rows:
            part = {stem(t) for t in canon(r['exam']).split() if t not in _TECHNIQUE and t not in _STOP and len(t) > 2}
            if not part:
                generic.append(r)
                continue
            hit = len(part & want)
            if hit > best_hit:
                best, best_hit = r, hit
        row = best or (generic[0] if generic else None)
        if row is None:
            return None
        return self._describe(situation, row)

    def _describe(self, situation, row):
        ind = self.legend.get('indication', {}).get('values', {}).get(row['indication'], {})
        bands = {b['level']: b for b in self.legend.get('dose', {}).get('scale', [])}
        return {
            'status': row['indication'], 'tier': ind.get('tier', 0), 'tone': ind.get('tone', 'info'),
            'grade': row['grade'], 'exam': row['exam'], 'comments': row['comments'],
            'dose': row['doseMax'], 'dose_band': bands.get(row['doseMax'], {}).get('band', ''),
            'situation': situation['name'], 'situation_id': situation['id'],
            'chapter': situation['chapter'],
            'alternatives': [r['exam'] for r in situation['recommendations']
                             if r['indication'] == 'Indicat' and r is not row][:4],
        }

    def detail(self, situation, requested=None):
        """Everything the detail panel shows for `situation`, rows by tier."""
        tiers = self.legend.get('indication', {}).get('values', {})
        rows = sorted(situation['recommendations'],
                      key=lambda r: (tiers.get(r['indication'], {}).get('tier', 9) or 9, r['nr']))
        return {'situation': situation['name'], 'chapter': situation['chapter'],
                'subchapter': situation['subchapter'], 'guide': self.meta,
                'requested': requested,
                'recommendations': [dict(r, tone=tiers.get(r['indication'], {}).get('tone', 'info'))
                                    for r in rows]}


def load(snapshot_path, keywords_path=None):
    with open(snapshot_path, encoding='utf-8') as f:
        snap = json.load(f)
    kw = {}
    keywords_path = keywords_path or os.path.join(os.path.dirname(snapshot_path), 'iris_keywords.json')
    if os.path.exists(keywords_path):
        with open(keywords_path, encoding='utf-8') as f:
            kw = json.load(f)
    return Guide(snap, kw)
