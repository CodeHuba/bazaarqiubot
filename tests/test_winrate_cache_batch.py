"""Regression coverage for bulk winrate queries over the Redis run cache."""
import ast
from pathlib import Path
import pickle


def test_bulk_winrate_scans_once_and_matches_independent_queries():
    records = [(frozenset(cards), wins) for cards, wins in
               [('AB', 10), ('BC', 9), ('BD', 12), ('DE', 4), ('A', 11), ('AC', 10)]] * 176

    class Cache:
        reads = 0

        def llen(self, key):
            return len(records) + 1

        def lrange(self, key, first, last):
            self.reads += 1
            rows = [pickle.dumps(row) for row in records[first:last + 1]]
            if last >= len(records):
                rows.append(b'invalid')
            return rows

    cache = Cache()
    path = Path(__file__).resolve().parents[1] / 'web_runs/app.py'
    source = ast.parse(path.read_text(encoding='utf-8'))
    names = {'_iter_cached_winrate_runs', '_winrate_batch_from_cache', '_winrate_from_cache'}
    functions = [node for node in source.body if isinstance(node, ast.FunctionDef) and node.name in names]
    scope = dict(_redis_client=cache, _WINRATE_CACHE_KEY='runs', _pickle=pickle, checkpoint=lambda: None)
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), 'exec'), scope)
    groups = [[{'A'}], [{'A', 'B'}, {'B', 'C'}], [{'Z'}], [], [{'A'}]] * 8
    result = scope['_winrate_batch_from_cache'](groups)
    assert cache.reads == 3
    expected = []
    for group in groups:
        matching = [wins for cards, wins in records if group and all(cards & part for part in group)]
        expected.append([len(matching), sum(wins >= 10 for wins in matching)])
    assert result == expected
    assert scope['_winrate_from_cache']([{'A'}]) == tuple(expected[0])
    assert scope['_winrate_batch_from_cache']([[], []]) == [[0, 0], [0, 0]]
    assert cache.reads == 6
