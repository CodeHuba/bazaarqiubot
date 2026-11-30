import importlib
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from types import ModuleType

from PIL import Image
import pytest


@pytest.fixture
def dialogue(monkeypatch):
    source=Path(__file__).resolve().parents[1]/'plugins/bazaar_plugin'
    package=ModuleType('npc_tests');package.__path__=[str(source)]
    monkeypatch.setitem(sys.modules,package.__name__,package)
    for name in list(sys.modules):
        if name.startswith('npc_tests.'):monkeypatch.delitem(sys.modules,name)
    return importlib.import_module('npc_tests.npc_dialogue')


def test_full_pool_has_character_specific_reactions_and_valid_bundled_portraits(dialogue):
    assert len(dialogue.NPCS)==237
    assert Counter(npc['category'] for npc in dialogue.NPCS)==dict(merchant=53,event=25,trainer=23,monster=136)
    lines=[]
    for npc in dialogue.NPCS:
        assert len(npc['source_ids'])>=1
        assert {'adore','praise','scorn'} <= npc['lines'].keys()
        for group in npc['lines'].values():
            for line in group:
                assert '{' not in line and '}' not in line
                assert '\n' not in line and len(line)<=110
                lines.append(line)
        with Image.open(dialogue.ART/npc['art']) as art:
            assert art.convert('RGBA').getbbox()
    assert len(lines) >= 4 * len(dialogue.NPCS)
    assert {'比约恩','阿根塔','丝塔奇娅','福图拉'} <= {npc['name'] for npc in dialogue.NPCS}
    bjorn=next(npc for npc in dialogue.NPCS if npc['name']=='比约恩')
    assert '比约恩的礼物交换' in bjorn['aliases']
    assert len(set(lines)) == len(lines)
    assert set.union(*(set(npc['lines']) for npc in dialogue.NPCS)) == set(dialogue.EMOTION_LABELS)
    assert not any(npc['name'] in ('QA Test Monster','Stelle Template PVP','图书馆','码头') for npc in dialogue.NPCS)


def test_every_character_is_seen_before_repeat_and_casefold_shares_rotation(dialogue):
    count=len(dialogue.NPCS)
    records=[dialogue.choose_npc('Example' if index%2 else 'EXAMPLE','loss') for index in range(count*2)]
    for index in range(count, len(records)+1,count):
        assert len({npc['id'] for npc in records[index-count:index]})==count
    assert all(a['id']!=b['id'] and a['emotion']!=b['emotion'] for a,b in zip(records,records[1:]))
    assert all(npc['emotion']!='proud' for npc in records)
    assert any(npc['emotion']=='scorn' for npc in records)


def test_flat_and_positive_contexts_do_not_falsely_lament_a_loss(dialogue):
    for mood in ('gain','close','flat'):
        results=[dialogue.choose_npc(mood,mood) for _ in range(100)]
        assert all(npc['emotion']!='regret' for npc in results)
        assert all(npc['emotion']!='scorn' for npc in results)


def test_rotation_is_thread_safe_and_returned_data_cannot_mutate_catalog(dialogue):
    count=len(dialogue.NPCS)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results=list(pool.map(lambda _:dialogue.choose_npc('same','flat'),range(count)))
    assert len({npc['id'] for npc in results})==count
    selected=results[0]
    selected['lines']['praise'].clear()
    assert dialogue._index[selected['id']]['lines']['praise']


def test_every_line_fits_light_and_dark_compact_panels(dialogue,tmp_path):
    goals=importlib.import_module('npc_tests.player_goals')
    shared=importlib.import_module('npc_tests.player_report')
    cards=importlib.import_module('npc_tests.watch_cards')
    # Check the longest name/line for every character and both production fonts.
    for dark in (False,True):
        canvas=cards.Canvas(1000) if dark else shared.Report(1000)
        for npc in dialogue.NPCS:
            quotes = [line for group in npc['lines'].values() for line in group]
            quote = max(quotes, key=lambda line:canvas.draw.textlength(line,font=canvas.font(26)))
            goal=dict(available=True,tier='top1000',target=966,cutoff=965,gap=4,
                      estimate=dict(count=1),npc=dict(npc,quote=quote))
            for text in quotes:
                lines=goals._wrap(canvas,npc['name']+'：“'+text+'”',770,26)
                assert len(lines)<=4
                assert all(canvas.draw.textlength(line,font=canvas.font(26))<=770 for line in lines)
            height=goals.draw_goal(canvas,goal,20,dark=dark)
            assert height<=312
