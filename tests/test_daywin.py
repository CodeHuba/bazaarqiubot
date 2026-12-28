import asyncio
import base64
from datetime import datetime, timezone
import importlib
from io import BytesIO
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock
import zlib

from PIL import Image, ImageDraw
import pytest

from test_bz_db_command import load_plugin_module


@pytest.fixture
def daily(monkeypatch, tmp_path):
    plugin = load_plugin_module(monkeypatch)
    store = importlib.import_module('plugins.bazaar_plugin.daywin_store')
    command = importlib.import_module('plugins.bazaar_plugin.daywin')
    store.STATS.clear()
    store.BASELINES.clear()
    command.IMAGES.clear()
    command.RESOLVED.clear()
    source, finals, index = (tmp_path/name for name in ('daily.db', 'finals.db', 'index.db'))
    src = sqlite3.connect(source)
    end = sqlite3.connect(finals)
    src.executescript('''
        CREATE TABLE runs(run_id TEXT PRIMARY KEY,days,payload);
        CREATE TABLE cards(id TEXT,key INTEGER);
        INSERT INTO cards VALUES('a',1),('b',2),('a2',3);
        CREATE TABLE sync_info(id,snapshot,received);
        INSERT INTO sync_info VALUES(1,'one','2026-12-25T00:15:00+00:00');
    ''')
    end.execute('''CREATE TABLE runs(id TEXT PRIMARY KEY,season,phase,hero,player_rank,
                   created_at,stat_wins,stat_losses)''')

    def add(run, boards, outcomes, *, enemy=None, hero='Vanessa', rank='Legendary', phase='21.0', missing=False):
        enemy = enemy or [['b'] for _ in boards]
        rows = [[day, 6, str(day), outcome, hero, 1, None, None, [[item] for item in board],
                 None, [[item] for item in other]]
                for day, (board, outcome, other) in enumerate(zip(boards, outcomes, enemy), 1)]
        src.execute('INSERT INTO runs VALUES(?,?,?)', (run, len(rows), zlib.compress(json.dumps(rows).encode())))
        src.commit()
        if not missing:
            end.execute('INSERT INTO runs VALUES(?,?,?,?,?,?,?,?)',
                        (run, 21, phase, hero, rank, datetime.now(timezone.utc).isoformat(),
                         outcomes.count('win'), outcomes.count('loss')))
            end.commit()

    def sync(version='one'):
        src.execute('UPDATE sync_info SET snapshot=?', (version,))
        src.commit()
        return store.refresh(source, finals, index)

    db = store.DaywinStore(index)
    yield SimpleNamespace(add=add, sync=sync, db=db, command=command, module=plugin,
                          store=store, source=src, finals=end)
    src.close()
    end.close()


def test_counts_same_day_copies_variants_and_filters(daily):
    daily.add('one', [['a', 'b'], ['a', 'a'], ['a', 'a2', 'b']], ['loss', 'win', 'win'])
    daily.add('two', [['a', 'a', 'a'], ['b']], ['win', 'loss'], hero='Dooley', rank='Gold')
    daily.add('older', [['a', 'a']], ['win'], phase='20.3')
    daily.sync()
    a, b = ['a', 'a2'], ['b']
    result = daily.db.query([a, a], 21, '21.0')
    assert (result['total'], result['wins']) == (3, 3)
    assert [row['day'] for row in result['day_battles']] == [1, 2, 3]
    assert daily.db.query([a, a, a], 21, '21.0')['total'] == 1
    assert daily.db.query([a, b, a], 21, '21.0')['day_battles'] == [dict(day=3, total=1, wins=1, delta=None)]
    assert daily.db.query([a], 21, '21.0')['total'] == 4
    assert daily.db.query([a], 21, '21.0', rank_filter='legendary')['total'] == 3
    assert daily.db.query([a], 21, '21.0', hero='Dooley', days=1)['total'] == 1


def test_excludes_opponent_and_incomplete_boards(daily):
    daily.add('one', [['a'], ['a'], ['a'], ['b']], ['win', 'win', 'win', 'loss'],
              enemy=[['a'], ['b'], [], ['a', 'a2']])
    daily.sync()
    a = ['a', 'a2']
    result = daily.db.query([a], 21, '21.0')
    assert result['total'] == 2
    assert result['recommended'] is None
    assert daily.db.query([a, ['b']], 21, '21.0')['total'] == 0
    double = daily.db.query([a, a], 21, '21.0')
    assert double['total'] == 0


def test_recommended_period_requires_consecutive_days_and_sufficient_samples(daily):
    def period(values):
        return daily.store._recommended_days([dict(day=d, delta=delta) for d, delta in values])
    assert period([(1, 20), (2, 6), (4, 9), (5, 5)]) is None
    assert period([(1, 20), (2, 6), (3, None), (4, 9), (5, 5)]) is None
    assert period([(1, 20), (2, 6), (3, -0.1), (4, 9), (5, 5)]) is None
    assert period([(1, 5), (2, 6), (3, 7), (5, 6), (6, 9), (7, 7)]) == dict(start=5, end=7, mean_delta=22/3)
    assert period([(1, 9), (2, 1.5), (3, 1), (4, 2.3), (5, 2), (6, -5.5)]) == dict(start=1, end=5, mean_delta=3.16)
    dog = [5.8, 12.2, 13.7, 15.4, 12.3, 10.9, 5.1, 8.5, 8, 4.6, 5.6, -0.1]
    result = period(enumerate(dog, 4))
    assert (result['start'], result['end']) == (5, 12)
    assert round(result['mean_delta'], 1) == 10.8


def test_relative_rate_weights_controls_by_matching_appearances(daily):
    for i in range(100):
        item = 'a' if i < 40 else 'b'
        daily.add(str(i), [[item]], ['win' if i < 20 else 'loss'])
    for i in range(40):
        daily.add('g'+str(i), [['a' if i < 10 else 'b']], ['win'], rank='Gold')
    daily.sync()
    row = daily.db.query([['a']], 21, '21.0')['day_battles'][0]
    assert row['delta'] == pytest.approx(40)
    assert daily.db.query([['a']], 21, '21.0', rank_filter='legendary')['day_battles'][0]['delta'] == 50
    daily.add('insufficient', [['a']], ['win'], rank='Silver')
    daily.sync('two')
    assert daily.db.query([['a']], 21, '21.0')['day_battles'][0]['delta'] == pytest.approx(40)
    for i in range(5):
        daily.add('s'+str(i), [['a']], ['win'], rank='Silver')
    daily.sync('three')
    assert daily.db.query([['a']], 21, '21.0')['day_battles'][0]['delta'] is None


def test_incremental_sync_refreshes_cache_and_retries_missing_finals(daily, monkeypatch):
    daily.add('first', [['a']], ['win'])
    daily.add('late', [['a']], ['loss'], missing=True)
    assert daily.sync()
    assert daily.db.query([['a']], 21, '21.0')['total'] == 1
    assert not daily.sync()
    daily.finals.execute("INSERT INTO runs VALUES('late',21,'21.0','Vanessa','Gold','2026-12-24',0,1)")
    daily.finals.commit()
    daily.add('third', [['a']], ['win'])
    calls = []
    original = daily.store._index_run
    def record(db, row, keys):
        calls.append(row[1])
        return original(db, row, keys)
    monkeypatch.setattr(daily.store, '_index_run', record)
    assert daily.sync('two')
    assert calls == ['late', 'third']
    result = daily.db.query([['a']], 21, '21.0')
    assert (result['total'], result['wins'], result['snapshot']) == (3, 2, 'two')
    daily.add('bad', [['a']], ['win'])
    daily.source.execute("UPDATE runs SET payload=x'00' WHERE run_id='bad'")
    daily.source.commit()
    with pytest.raises(zlib.error):
        daily.sync('three')
    assert daily.db.query([['a']], 21, '21.0')['snapshot'] == 'two'


@pytest.mark.parametrize('channel', ['private', 'group'])
def test_command_sends_image_and_preserves_zero_sample_days(daily, monkeypatch, channel):
    daily.add('one', [['b'], ['a', 'a'], ['a'], ['a', 'a', 'a']], ['win', 'loss', 'win', 'win'])
    daily.sync()
    command = daily.command
    monkeypatch.setattr(command, 'RUNS_SEASON_ID', 21)
    monkeypatch.setattr(command, 'CURRENT_PHASE', '21.0')
    monkeypatch.setattr(daily.store, 'DaywinStore', lambda: daily.db)
    monkeypatch.setattr(command, 'RunsQuery', lambda: SimpleNamespace(
        conn=None, db_path='test.db', metadata_version=lambda: ('test',),
        find_card_ids=lambda name: ['a'], card_display_info=lambda cid: dict(name='食人鱼', size='Small')))
    monkeypatch.setattr(command, 'resolve_cards', lambda rq, names, **kw: names)
    render = importlib.import_module('plugins.bazaar_plugin.winrate_image')
    monkeypatch.setattr(render, 'load_art', lambda *a, **kw: Image.new('RGBA', (200, 400), 'orange'))
    labels = []
    original = ImageDraw.ImageDraw.text
    def capture(self, xy, text, *args, **kwargs):
        labels.append(str(text))
        return original(self, xy, text, *args, **kwargs)
    monkeypatch.setattr(ImageDraw.ImageDraw, 'text', capture)
    bot = daily.module.BazaarPlugin()
    bot.api = SimpleNamespace(post_group_msg=AsyncMock(), post_private_msg=AsyncMock())
    event = SimpleNamespace(message_type=channel, group_id=123, user_id=456)
    assert asyncio.run(bot._dispatch('winrate', '食人鱼+食人鱼', event)) is None
    packet = getattr(bot.api, f'post_{channel}_msg').call_args.kwargs['image']
    with Image.open(BytesIO(base64.b64decode(packet.split('://')[1]))) as image:
        assert image.width == 1080
        image.verify()
    assert {'第 2 天', '第 4 天', '0.0%', '50.0%', '100.0%', '#bz winrate',
            '我方胜率', '相对强势期', '暂无连续优势', '胜率差', '*'} <= set(labels)
    assert not any('首次上场' in label for label in labels)
    assert not {'第 1 天', '第 3 天', '占比', '#bz daywin'} & set(labels)
    assert all('10胜' not in label and '10 胜' not in label for label in labels)
    fallback = asyncio.run(bot._dispatch('winrate', '食人鱼+食人鱼', None))
    assert '第 1 天' not in fallback and '第 3 天' not in fallback
    assert '第 2 天  0 胜 / 1 场 · 0.0%' in fallback
    assert '暂无连续 3 天' in fallback
    assert '#bz daywin' not in daily.module.fmt.format_help()
    assert '#bz winrate' in daily.module.fmt.format_help()
    bot._cmd_help = AsyncMock(return_value='help')
    assert asyncio.run(bot._dispatch('daywin', '食人鱼', event)) == 'help'
    bot._cmd_help.assert_awaited_once_with(event, prefix='未知子命令: daywin')
    assert len(command.IMAGES) == 1
