#!/usr/bin/env python3
"""Build data/iris.json, the snapshot of the national imaging-indications guide
(GIRI / IRIS) that appropriateness.py reads, from IRIS's iris-data.js.

    python3 tools/build_iris_snapshot.py /path/to/GIRI/iris/iris-data.js

The snapshot keeps the real (non-placeholder) situations and their
recommendations, the legend (status tiers, modality codes, dose scale) and a
`meta` block naming the source, so a badge can be traced back to a guide
version. Keywords live in data/iris_keywords.json (tools/enrich_iris_keywords.py)
and are merged at load time, so refreshing the snapshot never loses them.
Re-run when GIRI/IRIS is updated.
"""
import argparse
import datetime
import json
import os
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(HERE, '..', 'data', 'iris.json')
PREFIX = 'window.IRIS='


def load_iris(path):
    text = open(path, encoding='utf-8').read()
    i = text.index(PREFIX) + len(PREFIX)
    return json.loads(text[i:].rstrip().rstrip(';'))


def git_commit(path):
    try:
        return subprocess.check_output(
            ['git', '-C', os.path.dirname(os.path.abspath(path)), 'rev-parse', '--short', 'HEAD'],
            text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return ''


def build(iris, commit=''):
    chapters = {c['id']: c['name'] for c in iris['chapters']}
    subs = {s['id']: s['name'] for s in iris['subchapters']}
    situations = []
    by_sit = {}
    for r in iris['recommendations']:
        if r.get('placeholder'):
            continue
        by_sit.setdefault(r['situationId'], []).append({
            'nr': r['nr'], 'tip': r['tip'], 'exam': r['exam'], 'indication': r['indication'],
            'grade': r['grade'], 'comments': r['comments'],
            'doseMin': r['doseMin'], 'doseMax': r['doseMax'],
        })
    seen = set()
    for s in iris['situations']:
        recs = by_sit.get(s['id'])
        # ids are slugs cut at 60 chars and can collide: keep the first of each
        if s.get('placeholder') or not recs or s['id'] in seen:
            continue
        seen.add(s['id'])
        situations.append({'id': s['id'], 'name': s['name'],
                           'chapter': chapters.get(s['chapterId'], ''),
                           'subchapter': subs.get(s['subchapterId'], ''),
                           'recommendations': recs})
    meta = dict(iris.get('meta') or {})
    meta.pop('counts', None)
    meta.update(giri_commit=commit, snapshot_built=datetime.date.today().isoformat(),
                situations=len(situations),
                recommendations=sum(len(s['recommendations']) for s in situations))
    return {'meta': meta, 'legend': iris['legend'], 'synonyms': iris.get('synonyms', []),
            'situations': situations}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('iris_data', help='path to IRIS iris-data.js')
    ap.add_argument('--out', default=DEFAULT_OUT)
    a = ap.parse_args()
    snap = build(load_iris(a.iris_data), git_commit(a.iris_data))
    with open(a.out, 'w', encoding='utf-8') as f:
        json.dump(snap, f, ensure_ascii=False, indent=1)
        f.write('\n')
    print(f"{a.out}: {snap['meta']['situations']} situations, "
          f"{snap['meta']['recommendations']} recommendations")


if __name__ == '__main__':
    main()
