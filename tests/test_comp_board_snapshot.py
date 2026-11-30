"""Check that the public composition board needs no live query on a cache hit."""

import ast
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from flask import Flask, g, jsonify, request
import pytest

from test_query_resource_guard import QueryController, guard
from web_runs import comp_board_snapshot as boards


HEROES = ('Mak', 'The Dragons')


class Query:
    def __init__(self, db_path, *, fail=False):
        self.db_path = db_path
        self.fail = fail

    def load(self):
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            self.conn.execute("UPDATE runs SET phase = 'wrong'")

    def comp(self, *, hero, use_cache):
        assert use_cache is False
        if self.fail and hero == HEROES[-1]:
            return {'error': 'synthetic refresh failure'}
        count = self.conn.execute('SELECT COUNT(*) FROM runs WHERE season=20 AND phase=? AND hero=?',
                                  ('20.2', hero)).fetchone()[0]
        return dict(hero=hero, season=20, phase='20.2', layers=[], recommendations=[], total_runs=count)


@pytest.fixture
def board_store(monkeypatch, tmp_path):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(boards, 'time', SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now))
    path = tmp_path / 'runs.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE runs (season INTEGER, phase TEXT, hero TEXT)')
        conn.executemany('INSERT INTO runs VALUES (?, ?, ?)',
                         [(20, '20.2', hero) for hero in HEROES] + [(20, '20.1', 'Mak')])
    snapshot = boards.CompBoardSnapshot(tmp_path / 'board.json', 20, '20.2', 'algorithm', HEROES)
    return snapshot, path, clock


def test_snapshot_keeps_last_good_file_and_expires_at_thirty_minutes(board_store):
    snapshot, db_path, clock = board_store
    assert snapshot.get('Mak') is None
    original = snapshot.build(Query(db_path))
    assert original['source_rows'] == 2
    assert boards.CompBoardSnapshot(snapshot.path, 20, '20.3', 'algorithm', HEROES).get('Mak') is None
    assert boards.CompBoardSnapshot(snapshot.path, 20, '20.2', 'another', HEROES).get('Mak') is None
    clock.now += 2
    assert snapshot.get('Mak') == (original['boards']['Mak'], 2)
    before = snapshot.path.read_bytes()
    with pytest.raises(ValueError, match='Invalid composition board'):
        snapshot.build(Query(db_path, fail=True))
    assert snapshot.path.read_bytes() == before

    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO runs VALUES (20, '20.2', 'Mak')")
    newer = snapshot.build(Query(db_path))
    clock.now += 2
    assert snapshot.get('Mak') == (newer['boards']['Mak'], 2)
    assert newer['boards']['Mak']['total_runs'] == 2

    snapshot.path.write_text('invalid json', encoding='ascii')
    clock.now += 2
    assert snapshot.get('Mak') == (newer['boards']['Mak'], 4)
    clock.now = newer['captured_at'] + boards.MAX_AGE_SECONDS
    assert snapshot.get('Mak') is None


def test_web_board_uses_snapshot_when_shared_query_slots_are_full(board_store):
    snapshot, db_path, clock = board_store
    expected = snapshot.build(Query(db_path))['boards']['Mak']

    class NoLiveQuery:
        def resolve_hero(self, name):
            return 'Mak' if name.lower() in ('mak', '马克') else None

        def comp(self, **kwargs):
            pytest.fail('Precomputed requests must not calculate a live board')

    app = Flask(__name__)
    available = [2048]
    admission = QueryController(memory=lambda: available[0])
    guard.install_resource_guard(app, admission, comp_board_snapshot=snapshot)
    app.add_url_rule('/api/runs', view_func=lambda: jsonify(ok=True))
    app_file = Path(__file__).resolve().parents[1] / 'web_runs' / 'app.py'
    route = next(node for node in ast.parse(app_file.read_text(encoding='utf-8')).body
                 if isinstance(node, ast.FunctionDef) and node.name == 'api_comp')
    route.decorator_list = []
    namespace = dict(app=app, g=g, request=request, jsonify=jsonify, RunsQuery=NoLiveQuery,
                     _mask_ip=lambda ip: ip, _log_query=lambda *args: None)
    exec(compile(ast.Module(body=[route], type_ignores=[]), str(app_file), 'exec'), namespace)
    app.add_url_rule('/api/comp', view_func=namespace['api_comp'])
    client = app.test_client()

    with admission.acquire(), admission.acquire():
        assert client.get('/api/runs').status_code == 503
        available[0] = 168
        for rank in ('all', 'legendary'):
            response = client.get('/api/comp', query_string={'hero': '马克', 'rank': rank})
            assert response.status_code == 200 and response.json == expected
            assert response.cache_control.no_store and response.headers['X-QiuBot-Result-Age'] == '0'
        assert client.head('/api/comp?hero=Mak').status_code == 200
        assert client.get('/api/comp?hero=unknown').status_code == 400
        assert client.get('/api/comp?hero=Mak&top=invalid').status_code == 400
        clock.now += boards.MAX_AGE_SECONDS
        response = client.get('/api/comp?hero=Mak')
        assert response.status_code == 503 and response.json['code'] == 'query_board_unavailable'
        assert response.cache_control.no_store and response.headers['Retry-After'] == '30'
    assert admission.status()['peak'] == 2 and admission.status()['active'] == 0
