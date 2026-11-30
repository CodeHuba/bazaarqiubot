"""Atomic, current-phase results for the public composition board."""

from contextlib import closing
from hashlib import sha256
from inspect import getsource
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from threading import Lock
import time

from plugins.bazaar_plugin.query_budget import checkpoint


MAX_AGE_SECONDS = 30 * 60
MAX_BYTES = 8 * 1024 * 1024
FORMAT_VERSION = 1


def algorithm_version(comp):
    return sha256(getsource(comp).encode()).hexdigest()


class CompBoardSnapshot:
    def __init__(self, path, season, phase, algorithm, heroes):
        self.path = Path(path)
        self.scope = season, phase, algorithm
        self.heroes = tuple(heroes)
        self._document = None
        self._file_version = None
        self._next_check = 0
        self._lock = Lock()

    def _validate(self, document, now):
        if (not isinstance(document, dict) or document.get('version') != FORMAT_VERSION
                or (document.get('season'), document.get('phase'), document.get('algorithm')) != self.scope):
            raise ValueError('Composition board version or scope mismatch')
        captured = document.get('captured_at')
        if type(captured) not in (int, float) or not 0 <= now - captured < MAX_AGE_SECONDS:
            raise ValueError('Composition board timestamp is out of range')
        boards = document.get('boards')
        if not isinstance(boards, dict) or set(boards) != set(self.heroes):
            raise ValueError('Incomplete composition board')
        for hero, result in boards.items():
            if (not isinstance(result, dict) or 'error' in result
                    or (result.get('hero'), result.get('season'), result.get('phase')) != (hero, *self.scope[:2])
                    or not isinstance(result.get('layers'), list) or not isinstance(result.get('recommendations'), list)
                    or type(result.get('total_runs')) is not int or result['total_runs'] < 0):
                raise ValueError(f'Invalid composition board for {hero}')
        if not any(result['total_runs'] for result in boards.values()):
            raise ValueError('No usable composition board runs')

    def _reload(self):
        with self.path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            file_version = stat.st_ino, stat.st_mtime_ns, stat.st_size
            if self._file_version == file_version:
                return
            self._file_version = file_version
            if stat.st_size > MAX_BYTES:
                return
            payload = stream.read(MAX_BYTES + 1)
        if len(payload) <= MAX_BYTES:
            document = json.loads(payload)
            self._validate(document, time.time())
            if self._document is None or document['captured_at'] >= self._document['captured_at']:
                self._document = document

    def get(self, hero):
        if (time.monotonic() >= self._next_check
                and self._lock.acquire(blocking=self._document is None)):
            try:
                if time.monotonic() >= self._next_check:
                    try:
                        self._reload()
                    except (OSError, ValueError):
                        pass  # A failed refresh can use the last valid, unexpired snapshot.
                    self._next_check = time.monotonic() + 2
            finally:
                self._lock.release()
        document = self._document
        if document is not None:
            age = time.time() - document['captured_at']
            if 0 <= age < MAX_AGE_SECONDS and hero in document['boards']:
                return document['boards'][hero], int(age)
        return None

    def build(self, query):
        """Use one read-only SQLite snapshot and publish only complete results."""
        season, phase, algorithm = self.scope
        db_uri = Path(query.db_path).resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(db_uri, uri=True, timeout=2, isolation_level=None)) as conn:
            query.conn = conn
            try:
                conn.execute('PRAGMA cache_size=-2048')
                query.load()
                conn.execute('BEGIN')
                captured_at = time.time()
                rows = conn.execute('SELECT COUNT(*) FROM runs WHERE season=? AND phase=?', (season, phase)).fetchone()[0]
                if not rows:
                    raise ValueError('No runs for the current season and phase')
                boards = {}
                for hero in self.heroes:
                    checkpoint()
                    boards[hero] = query.comp(hero=hero, use_cache=False)
            finally:
                query.conn = None

        document = dict(version=FORMAT_VERSION, season=season, phase=phase, algorithm=algorithm,
                        captured_at=captured_at, source_rows=rows, boards=boards)
        self._validate(document, time.time())
        payload = json.dumps(document, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        if len(payload) > MAX_BYTES:
            raise ValueError('Composition board exceeds its file size limit')
        stream = NamedTemporaryFile(dir=self.path.parent, prefix='.comp-board-', delete=False)
        temporary = Path(stream.name)
        try:
            with stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            checkpoint()
            temporary.replace(self.path)
        finally:
            temporary.unlink(missing_ok=True)
        return document
