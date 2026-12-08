"""
Recurring investigation: is this imaging request one of a patient's regular
follow-ups?

Recurring = the same patient had the same modality (request type) and body
region requested at least MIN_PRIOR times before this request, within the
WINDOW_DAYS before its date (so MIN_PRIOR + 1 occurrences in all). The interval
between occurrences is not a criterion; the median gap is only reported, for
the tooltip.

Pure functions over the rows of HippoClientServiceRequestSearch ('id', 'type',
'regions', 'date_time' ISO text); no I/O.
"""
from datetime import datetime
from statistics import median

WINDOW_DAYS = 365
MIN_PRIOR = 2


def _parse(v):
    try:
        return datetime.fromisoformat(str(v).replace('Z', '+00:00').replace(' ', 'T')).replace(tzinfo=None)
    except (ValueError, TypeError):
        return None


def assess(request_id, rows, window_days=None, min_prior=None):
    """Assess request `request_id` against the patient's request rows (the list
    holds the request itself). Returns {'flag': bool} plus, when flagged,
    'type', 'region', 'nth' (this request's rank among the occurrences in the
    window), 'count' and 'median_gap_days' (None when only 2 occurrences)."""
    window_days = WINDOW_DAYS if window_days is None else window_days
    min_prior = MIN_PRIOR if min_prior is None else min_prior
    cur = next((r for r in rows if str(r.get('id')) == str(request_id)), None)
    cur_dt = _parse(cur.get('date_time')) if cur else None
    if not cur_dt or cur.get('type') in (None, '', 'unknown', 'lab'):
        return {'flag': False}
    best = None
    for region in dict.fromkeys(cur.get('regions') or []):
        when = []
        for r in rows:
            if r is cur or r.get('type') != cur['type'] or region not in (r.get('regions') or []):
                continue
            d = _parse(r.get('date_time'))
            if d and 0 < (cur_dt - d).total_seconds() <= window_days * 86400:
                when.append(d)
        if len(when) < min_prior or (best and len(when) <= len(best[1])):
            continue
        best = (region, sorted(when))
    if not best:
        return {'flag': False}
    region, prior = best
    series = prior + [cur_dt]
    gaps = [(b - a).total_seconds() / 86400 for a, b in zip(series, series[1:])]
    return {'flag': True, 'type': cur['type'], 'region': region,
            'nth': len(series), 'count': len(series),
            'median_gap_days': round(median(gaps)) if len(gaps) > 1 else None}
