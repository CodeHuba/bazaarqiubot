"""Exercise the stage rollup without importing the QQ runtime."""
from collections import defaultdict
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3
import zlib

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('stage_board', ROOT/'plugins/bazaar_plugin/stage_board.py')
sb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sb)
CARDS = {'a': dict(name='管风琴', type='Item', heroes=['Hero8']),
         'b': dict(name='其他', type='Item', heroes=['Vanessa']),
         'c': dict(name='中立', type='Item', heroes=['Common'])}


def test_days_ownership_duplicates_and_prior_record():
    assert [sb.stage(i) for i in (1,3,4,7,8,12,13,18)] == [0,0,1,1,2,2,3,3]
    allowed = sb.owned(CARDS, 'The Dragons')
    assert allowed == {'a'}
    counts = defaultdict(lambda: [0,0,0])
    rows = [[d,6,None,'win' if d == 1 else 'loss',None,None,None,None,
             [['a'],['a'],['b'],['c']]] for d in range(1,5)]
    sb.accumulate(counts, rows, allowed)
    assert counts[1,0,'a']==[1,1,1] and counts[2,1,'a']==[1,0,0]
    assert counts[4,1,'a']==[1,0,1] and len(counts)==8
    with pytest.raises(ValueError):
        sb.accumulate(counts, rows[1:], allowed)


def test_weighting_and_sample_thresholds():
    counts = {(2,0,''):[100,64,0], (2,0,'a'):[80,64,80],
              (2,1,''):[1000,990,0], (2,1,'a'):[20,10,20]}
    result = sb.summarize(counts,CARDS)
    stat = result['cards']['a']['stages'][0]
    assert stat['rate']==74 and stat['baseline']==20 and stat['delta']==54
    assert result['top']==[['a'], [], [], []]
    for key, value in [((2,0,''),[99,64,0]), ((2,1,'a'),[20,10,19]), ((2,1,''),[10000,990,0])]:
        assert not sb.summarize({**counts,key:value},CARDS)['top'][0]
    counts[2,0,'']=[100,84,0]
    assert sb.summarize(counts,CARDS)['cards']['a']['stages'][0]['delta']==-26
    assert not sb.summarize(counts,CARDS)['top'][0]


def test_incremental_pending_phase_and_rollback(tmp_path):
    catalog = tmp_path/'items.json'
    catalog.write_text(json.dumps({'cards':CARDS}),encoding='utf8')
    src, idx = tmp_path/'day_cards.db', tmp_path/'daywin_paired.db'
    blob = zlib.compress(json.dumps([[1,6,None,'win',None,None,None,None,[['a']]]]).encode())
    with closing(sqlite3.connect(src)) as db, db:
        db.executescript("CREATE TABLE runs(run_id,payload); CREATE TABLE sync_info(id,snapshot); INSERT INTO sync_info VALUES(1,'v1');")
        db.executemany('INSERT INTO runs VALUES(?,?)', [('late',blob),('first',blob),('old',blob)])
    with closing(sqlite3.connect(idx)) as db, db:
        db.executescript("""CREATE TABLE snapshot(version,received,source_id,last_row);
            INSERT INTO snapshot VALUES('v1','2026-12-28T01:00:00+00:00','a',3);
            CREATE TABLE runs(run_num,run_id,season,phase,hero);
            INSERT INTO runs VALUES(2,'first',21,'21.0','The Dragons'),(3,'old',20,'20.3','The Dragons');""")
    def update():
        return sb.refresh(tmp_path,catalog,21,'21.0',{'The Dragons':'双龙'})
    def count():
        return sb.read_reports(tmp_path,21,'21.0')[0]['runs']
    assert update() and count()==1 and not update()
    with closing(sqlite3.connect(src)) as db, db:
        db.execute("UPDATE sync_info SET snapshot='v2'")
    assert not update() and count()==1
    with closing(sqlite3.connect(idx)) as db, db:
        db.execute("UPDATE snapshot SET version='v2'")
        db.execute("INSERT INTO runs VALUES(1,'wrong',21,'21.0','The Dragons')")
    with pytest.raises(ValueError):
        update()
    assert count()==1
    with closing(sqlite3.connect(idx)) as db, db:
        db.execute("UPDATE runs SET run_id='late' WHERE run_num=1")
    assert update() and count()==2 and not update()
    assert not sb.read_reports(tmp_path,22,'22.0')


@pytest.mark.parametrize('cmd,arg,single', [('阶段榜','双龙',False), ('stage','The Dragons',False), ('阶段','管风琴',True)])
def test_chat_entry_and_help(cmd,arg,single,monkeypatch):
    import asyncio
    from collections import defaultdict
    from unittest.mock import ANY, AsyncMock
    from test_bz_db_command import FakeEvent, load_plugin_module
    module = load_plugin_module(monkeypatch)
    from plugins.bazaar_plugin import stage_board, formatter
    handler = AsyncMock(return_value='ok')
    monkeypatch.setattr(stage_board,'handle',handler)
    plugin=module.BazaarPlugin()
    plugin._cooldown=defaultdict(float)
    event=FakeEvent('#bz '+cmd+' '+arg)
    asyncio.run(plugin.handle(event))
    handler.assert_awaited_once_with(plugin,arg,ANY,single=single)
    assert event.replies==['ok']
    assert '查各阶段本家卡 TOP 5' in formatter.format_help()
    assert '#bz 阶段榜 <职业>' in formatter.format_help()
    assert '#bz 阶段 <卡名>' in formatter.format_help()
    assert '#bz 阶段' not in formatter.format_help(is_admin=True)



def test_five_ranks_from_legacy_snapshot(tmp_path):
    cards = {}
    for key, delta, n in [('a',9,150),('b',8,150),('c',7,150),('d',6,150),('e',6,200),
                          ('f',5,250),('g',0,400),('h',-1,300)]:
        cards[key] = dict(name=key, stages=[dict(delta=delta,n=n),None,None,None])
    assert sb.rank_cards(cards) == [['a','b','c','e','d'],[],[],[]]
    old = dict(phase='21.0',season=21,runs=500,hero='Vanessa',zh='瓦内莎',
               received='2026-12-28T04:00:00+00:00',cards=cards,top=[['a','b','c'],[],[],[]])
    with closing(sqlite3.connect(tmp_path/sb.DB)) as db, db:
        db.execute('CREATE TABLE reports(hero TEXT,report TEXT)')
        db.execute('INSERT INTO reports VALUES(?,?)',('Vanessa',json.dumps(old)))
    report, = sb.read_reports(tmp_path,21,'21.0','Vanessa')
    assert report['top_limit']==5 and report['top']==sb.rank_cards(cards)
    text = sb.format_text(report)
    assert 'TOP 5' in text and 'e +6.0%、d +6.0%' in text and 'f +5.0%' not in text
    assert text.count('暂无达标数据')==3


def test_stage_replies_without_optional_analytics(monkeypatch, tmp_path):
    import asyncio
    import sys
    from io import BytesIO
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from PIL import Image
    from test_bz_db_command import load_plugin_module

    load_plugin_module(monkeypatch)
    from plugins.bazaar_plugin import stage_board, stage_image, data_client
    monkeypatch.setitem(sys.modules, 'bot_query_analytics', None)
    monkeypatch.setattr(stage_board, 'DATA', tmp_path)
    monkeypatch.setattr(stage_image, 'BASE', tmp_path)
    monkeypatch.setattr(stage_image, 'ART', tmp_path)
    stats = dict(rate=72.5, baseline=65.0, delta=7.5, used=200, n=200, runs=120)
    cards = {str(i): dict(name=f'物品{i}', stages=[stats] * 4) for i in range(5)}
    report = dict(phase=data_client.CURRENT_PHASE, season=data_client.RUNS_SEASON_ID,
                  runs=500, hero='The Dragons', zh='双龙', games=[1500, 2000, 2100, 400],
                  received='2026-12-28T04:00:00+00:00', cards=cards, top=sb.rank_cards(cards))
    with closing(sqlite3.connect(tmp_path/sb.DB)) as db, db:
        db.execute('CREATE TABLE reports(hero TEXT,report TEXT)')
        db.execute('INSERT INTO reports VALUES(?,?)', ('The Dragons', json.dumps(report)))

    api = SimpleNamespace(post_group_msg=AsyncMock(return_value={'retcode': 0}),
                          post_private_msg=AsyncMock(return_value={'retcode': 0}))
    bot = SimpleNamespace(_image_api=lambda: api)
    group = SimpleNamespace(message_type='group', group_id=123)
    private = SimpleNamespace(message_type='private', user_id=456)

    async def run():
        assert await stage_board.handle(bot, '龙', group) is None
        assert await stage_board.handle(bot, '物品0', private, single=True) is None
        api.post_group_msg.return_value = {'retcode': 1}
        fallback = await stage_board.handle(bot, '双龙', group)
        assert 'TOP 5' in fallback and fallback.count('物品4 +7.5%') == 4
        assert '用法' in await stage_board.handle(bot, '', group)

    asyncio.run(run())
    for send, key, target, height in [(api.post_group_msg, 'group_id', 123, 2670),
                                      (api.post_private_msg, 'user_id', 456, 1320)]:
        assert send.await_args.kwargs[key] == target
        with Image.open(BytesIO(send.await_args.kwargs['image'])) as rendered:
            assert rendered.size == (1080, height)
            rendered.verify()
