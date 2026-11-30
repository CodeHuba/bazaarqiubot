import asyncio
from datetime import datetime, timedelta
import importlib
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

from PIL import Image
import pytest


@pytest.fixture
def modules(monkeypatch, tmp_path):
    source = Path(__file__).parents[1]/'plugins/bazaar_plugin'
    package = ModuleType('goal_tests')
    package.__path__ = [str(source)]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    for name in list(sys.modules):
        if name.startswith('goal_tests.'):
            monkeypatch.delitem(sys.modules, name)
    goals = importlib.import_module('goal_tests.player_goals')
    monkeypatch.setattr(goals, 'CACHE', tmp_path/'cache')
    chart = importlib.import_module('goal_tests.chart')
    history = importlib.import_module('goal_tests.history_chart')
    cards = importlib.import_module('goal_tests.watch_cards')
    monkeypatch.setattr(chart, '_CHART_DIR', tmp_path/'charts')
    monkeypatch.setattr(history, '_CHART_DIR', tmp_path/'charts')
    return SimpleNamespace(goals=goals, chart=chart, history=history, cards=cards, tmp=tmp_path)


def cutoff_rows():
    return [dict(type=tier, rating=rating, timestamp='2026-10-28 09:55:00')
            for tier, rating in [('top1000',964),('top100',1057),('top10',1088)]]


def context(modules, rating=962):
    return modules.goals.build_goal('Example', rating, 19, cutoff_rows(), '2026-10-28 10:00:00')


@pytest.mark.parametrize('rating,tier,target', [(962,'top1000',965),(964,'top1000',965),
                                               (965,'top100',1058),(1057,'top100',1058),
                                               (1058,'top10',1089),(1088,'top10',1089),(1089,'top10',None)])
def test_next_target_requires_exceeding_own_cutoff(modules, rating, tier, target):
    goal = context(modules, rating)
    assert goal['tier'] == tier and goal['target'] == target
    if target is not None:
        assert goal['gap'] == target-rating


@pytest.mark.parametrize('rating,gain', [(962,7),(1000,5),(1056,2),(1080,1),(1200,1)])
def test_complete_ten_win_formula_and_high_rating_cap(modules, rating, gain):
    assert modules.goals.ten_win_gain(rating) == gain


def test_estimate_recalculates_gain_each_game_and_has_no_old_rating_cap(modules):
    expected, current = 0, 962
    while current < 1101:
        current += modules.goals.ten_win_gain(current)
        expected += 1
    result = modules.goals.estimate_ten_wins(962, 1101)
    assert result == dict(count=expected, final_rating=current, next_rating=969)
    assert expected > (1101-962+6)//7


def test_daily_cutoff_excludes_future_lines_and_uses_each_tiers_last_sample(modules):
    rows = cutoff_rows()+[dict(type='top1000', rating=999, timestamp='2026-10-28 10:05:00')]
    goal = modules.goals.build_goal('Example',962,19,rows,'2026-10-28 10:00:00')
    assert goal['cutoff'] == 964
    assert goal['target'] == 965
    assert goal['estimate']['count'] == 1


def test_missing_or_old_cutoffs_do_not_publish_a_false_next_target(modules):
    for rows in [cutoff_rows()[:2], []]:
        goal = modules.goals.build_goal('Example',962,19,rows,'2026-10-28 10:00:00')
        assert not goal['available'] and goal['target'] is None and goal['estimate'] is None
    goal = modules.goals.build_goal('Example',962,19,cutoff_rows(),'2026-10-30 10:00:00')
    assert not goal['available']


def test_season_cache_ttl_failures_and_disk_recovery(modules, monkeypatch):
    goals = modules.goals
    calls = []
    def get(url, **kwargs):
        calls.append(kwargs['params']['seasonId'])
        return SimpleNamespace(raise_for_status=lambda: None, json=cutoff_rows)
    monkeypatch.setattr(goals.httpx, 'get', get)
    first = goals.cutoff_history(20)
    assert goals.cutoff_history(20) == first
    goals.cutoff_history(19)
    assert calls == [20,19]
    goals._cache.clear()
    def fail(*args, **kwargs):
        raise OSError('offline')
    monkeypatch.setattr(goals.httpx, 'get', fail)
    recovered = goals.cutoff_history(20)
    assert recovered['rows'] == first['rows'] and recovered['stale']
    assert goals.cutoff_history(21)['rows'] == []


def test_actual_season_plus_one_and_no_future_player_points(modules, monkeypatch):
    captured = []
    def fetch(season):
        captured.append(season)
        return dict(rows=cutoff_rows(),stale=False)
    monkeypatch.setattr(modules.goals, 'cutoff_history', fetch)
    goal = asyncio.run(modules.goals.goal_for_history('Example',[
        dict(timestamp='2026-10-28 09:55:00', rating=962),
        dict(timestamp='2026-10-28 10:05:00', rating=1200)],19,'2026-10-28 10:00:00'))
    assert captured == [20] and goal['rating'] == 962


def test_npc_selection_does_not_repeat_and_art_is_bundled(modules):
    previous = None
    seen = set()
    for i in range(30):
        npc = modules.goals.choose_npc('Example' if i%2 else 'EXAMPLE','close')
        assert npc['id'] != previous
        previous = npc['id']
        seen.add(npc['id'])
        with Image.open(modules.goals.ART/npc['art']) as art:
            assert art.convert('RGBA').getbbox()
    assert len(seen) >= 2
    mittel=next(npc for npc in modules.goals.NPCS if npc['name']=='米透')
    agent=next(npc for npc in modules.goals.NPCS if npc['name']=='旅行代理人')
    assert '两格' in mittel['gain'] and '中型' in mittel['loss']
    assert '探险券' in agent['lines']['adore'][0] and '探险券' in agent['loss']


def test_window_records_share_summary_boundaries_and_cross_midnight(modules):
    cards = modules.cards
    start = datetime(2026,10,27,10,tzinfo=cards.CST)
    end = start+timedelta(days=1)
    raw = [dict(timestamp=stamp, rating=rating, position=1000) for stamp,rating in [
        ('2026-10-27 09:55:00',940),('2026-10-27 10:00:00',948),
        ('2026-10-27 10:40:00',956),('2026-10-28 01:00:00',964),
        ('2026-10-28 10:00:00',972),('2026-10-28 10:05:00',999)]]
    details = cards.window_history(raw[::-1]+[raw[2]],start,end,modules.history._infer_wins)
    summary = cards.summarize(raw,start,end)
    assert [game['timestamp'].strftime('%m/%d %H:%M') for game in details['games']] == ['10/27 10:40','10/28 01:00','10/28 10:00']
    assert details['total_delta'] == summary['rating_delta'] == 24
    assert details['covered']


def test_anon02_four_point_loss_in_history_and_daily_report(modules):
    raw = [
        dict(timestamp='2026-11-22 06:35:08', rating=1147, position=1),
        dict(timestamp='2026-11-22 07:05:08', rating=1143, position=1),
    ]
    history = modules.history.parse_history(raw)
    start = datetime(2026, 11, 21, 10, tzinfo=modules.cards.CST)
    daily = modules.cards.window_history(raw, start, start + timedelta(days=1), modules.history._infer_wins)
    for games in (history[0]['games'], daily['games']):
        assert [(game['delta'], game['wins']) for game in games] == [(-4, 9)]
    assert daily['ten_wins'] == 0


@pytest.mark.parametrize('rating,delta,wins', [
    (950, -4, 8), (1080, -4, 9), (1300, -6, 8), (1147, -1, 9), (1147, 1, 10),
])
def test_infer_wins_at_rating_boundaries(modules, rating, delta, wins):
    assert modules.history._infer_wins(rating, delta) == wins


def test_three_active_days_skip_idle_days_and_keep_all_games(modules):
    raw = [dict(timestamp=f'2026-10-{day:02d} 12:00:00',rating=rating,position=1000)
           for day,rating in [(20,900),(21,908),(22,916),(23,916),(24,924),(25,932),(26,932),(27,940)]]
    days = modules.history.parse_history(raw)
    assert [day['date'] for day in days] == ['2026-10-24','2026-10-25','2026-10-27']


def test_native_renderers_retain_twelve_games_and_three_npc_images(modules, monkeypatch):
    cards = modules.cards
    start = datetime(2026,10,27,10,tzinfo=cards.CST)
    end = start+timedelta(days=1)
    raw = [dict(timestamp='2026-10-27 09:55:00',rating=940,position=1420)]
    rating = 940
    for index,delta in enumerate([8,-5,8,-2,8,-7,8,-4,7,-2,7,-4]):
        rating += delta
        raw.append(dict(timestamp=(start+timedelta(minutes=40+index*55)).strftime('%Y-%m-%d %H:%M:%S'),rating=rating,position=1022))
    raw.append(dict(timestamp='2026-10-28 10:00:00',rating=rating,position=1022))
    summary = cards.summarize(raw,start,end)
    details = cards.window_history(raw,start,end,modules.history._infer_wins)
    assert len(details['games']) == 12 and details['total_delta'] == 22 and details['ten_wins'] == 6
    texts = []
    original = cards.Canvas.text
    def capture(self,x,y,value,*args,**kwargs):
        texts.append(str(value))
        return original(self,x,y,value,*args,**kwargs)
    monkeypatch.setattr(cards.Canvas,'text',capture)
    for npc in [n for n in modules.goals.NPCS if n['name'] in ('米透','杰杰','旅行代理人')]:
        goal = context(modules)
        goal['npc'] = dict(npc,quote=npc['close'])
        target = modules.tmp/f"daily-{npc['id']}.png"
        cards.daily_card([dict(username='Example',summary=summary,history=details,goal=goal)],start,end,end,target,preview=False)
        with Image.open(target) as image:
            assert image.width == 1080 and 1500 <= image.height < 2100
    assert sum(text.startswith('第 ') and text.endswith(' 局') for text in texts) == 36
    goal = context(modules)
    stat = modules.chart.generate_stat_chart('Example',raw,19,goal)
    history = modules.history.generate_history_charts('Example',raw,False,19,goal)
    with Image.open(stat) as image:
        assert image.width == 1080 and image.height > 1600
    assert len(history) == 1
