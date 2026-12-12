#!/usr/bin/env python3
"""The study ↔ request links that matching.py settled (certain/probable).

A small sqlite file of its own ([match] db in hippobridge.cfg), not a table
in the page cache: cache.db evicts and lives under /var/tmp, and these links
are records, not copies of pages. No TTL. Back the file up with the rest of
the server's state (INSTALL.md).

Holds no patient data: StudyInstanceUID, request id, grade, the evidence
codes, who asked and when.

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

import json
import os
import sqlite3
import threading
from datetime import datetime
from typing import Dict, List, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS study_match (
    study_uid  TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    grade      TEXT NOT NULL,
    evidence   TEXT NOT NULL DEFAULT '[]',
    matched_by TEXT NOT NULL DEFAULT '',
    matched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS study_match_request ON study_match(request_id);
"""


class MatchStore:
    def __init__(self, path: str) -> None:
        if path != ':memory:':
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        if path != ':memory:':
            self._db.execute('PRAGMA journal_mode=WAL')
        self._db.executescript(_SCHEMA)
        self._lock = threading.Lock()

    def lookup(self, study_uid: str) -> Optional[dict]:
        with self._lock:
            row = self._db.execute('SELECT * FROM study_match WHERE study_uid = ?', (study_uid,)).fetchone()
        return _row(row) if row else None

    def claims(self, request_ids: List[str]) -> Dict[str, List[str]]:
        """request id → the study UIDs linked to it."""
        if not request_ids:
            return {}
        marks = ','.join('?' * len(request_ids))
        with self._lock:
            rows = self._db.execute(
                f'SELECT request_id, study_uid FROM study_match WHERE request_id IN ({marks})',
                list(request_ids)).fetchall()
        out: Dict[str, List[str]] = {}
        for r in rows:
            out.setdefault(r['request_id'], []).append(r['study_uid'])
        return out

    def claim(self, study_uid: str, request_id: str, grade: str, evidence: List[str],
              user: str, capacity: int = 1, now: Optional[datetime] = None) -> bool:
        """Link a study to a request, unless the request already has
        `capacity` other studies. One transaction, so two concurrent matches
        cannot both take the last place. Re-linking a study replaces its row."""
        now = now or datetime.now()
        with self._lock:
            cur = self._db.cursor()
            cur.execute('BEGIN IMMEDIATE')
            try:
                taken = cur.execute(
                    'SELECT COUNT(*) FROM study_match WHERE request_id = ? AND study_uid != ?',
                    (request_id, study_uid)).fetchone()[0]
                if taken >= max(1, capacity):
                    cur.execute('ROLLBACK')
                    return False
                cur.execute(
                    'INSERT OR REPLACE INTO study_match '
                    '(study_uid, request_id, grade, evidence, matched_by, matched_at) VALUES (?, ?, ?, ?, ?, ?)',
                    (study_uid, request_id, grade, json.dumps(evidence), user,
                     now.isoformat(timespec='seconds')))
                cur.execute('COMMIT')
                return True
            except Exception:
                cur.execute('ROLLBACK')
                raise

    def forget(self, study_uid: str) -> Optional[dict]:
        with self._lock:
            row = self._db.execute('SELECT * FROM study_match WHERE study_uid = ?', (study_uid,)).fetchone()
            if row:
                self._db.execute('DELETE FROM study_match WHERE study_uid = ?', (study_uid,))
        return _row(row) if row else None

    def close(self) -> None:
        with self._lock:
            self._db.close()


def _row(row: sqlite3.Row) -> dict:
    d = dict(row)
    try:
        d['evidence'] = json.loads(d.get('evidence') or '[]')
    except ValueError:
        d['evidence'] = []
    return d
