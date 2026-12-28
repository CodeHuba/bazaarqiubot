import asyncio
from copy import deepcopy
import importlib
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image
import pytest
from test_monster_db import setup_monsters


@pytest.fixture
def cards(setup_monsters):
    s = setup_monsters
    s.sheet = importlib.import_module('plugins.bazaar_plugin.card_sheet')
    with sqlite3.connect(s.db) as db:
        raw = json.loads(db.execute('SELECT Data FROM cards WHERE Id="item"').fetchone()[0])
        raw['Tiers']['Silver']['Attributes']['FreezeAmount'] = 1000
        raw['Enchantments'] = {'Icy': {'Auras': {'double': {'Action': {
            '$type': 'TAuraActionCardModifyAttribute', 'AttributeType': 'FreezeAmount',
            'Operation': 'Multiply', 'Target': {'$type': 'TTargetCardSelf'},
            'Value': {'$type': 'TFixedValue', 'Value': 2}}}},
            'Localization': {'Tooltips': [{'Content': {'Text': '冻结时长翻倍'}}]}}}
        db.execute('UPDATE cards SET Data=? WHERE Id="item"', (json.dumps(raw),))
    s.raw = raw
    return s


def test_all_qualities_and_enchant_self_modifiers_use_consistent_attributes(cards):
    doc = cards.sheet.build_document(cards.raw, cards.db, repository=cards.repo.preview)
    assert [v['quality'] for v in doc['variants']] == ['Silver', 'Gold']
    assert next(r for r in doc['comparison'] if r['label'] == '伤害')['values'] == ['10', '20']
    selected = cards.sheet.build_document(cards.raw, cards.db, quality='黄金', enchantment='Icy', repository=cards.repo.preview)
    assert [v['quality'] for v in selected['variants']] == ['Gold']
    assert next(r for r in selected['comparison'] if r['label'] == '冻结时长')['values'] == ['2秒']


@pytest.mark.parametrize('kind', ['Item', 'Skill'])
def test_native_footer_only_shows_heroes_and_hidden_tags(cards, kind):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    doc = cards.sheet.build_document(cards.raw, cards.db, quality='黄金', enchantment='Icy',
                                     repository=cards.repo.preview)
    doc.update(type=kind, heroes=['马克', '瓦内莎'], allHeroes=False, hiddenTags=['护盾', '护盾相关'])
    tabs, _, (page,) = native.plan(doc, native.Canvas(1), cards.sheet)
    assert doc['selectedEnchantment']+'附魔' in [tag[-1] for tag in tabs]
    assert [(b['label'], ''.join(r.text for row in b['rows'] for r in row))
            for b in page if b['area'] == 'meta'] == [('适用英雄', '马克、瓦内莎'), ('隐藏标签', '护盾 · 护盾相关')]


def test_native_wrap_keeps_fractional_seconds_together(cards):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    measure = native.Canvas(1)
    chunks = native.runs([('充能左侧物品0.5秒', native.TEXT)])
    width = sum(measure.run_width(r, 39) for r in chunks)-10
    lines = native.wrap(measure, chunks, width, 39)
    assert [''.join(r.text for r in row) for row in lines] == ['充能左侧物品', '0.5秒']


def test_native_short_attack_fits_four_quality_values_and_keeps_colors(cards):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    measure = native.Canvas(1)
    effects = [[{'type': 'Active', 'text': f'造成{n}伤害'}] for n in (50, 100, 200, 400)]
    _, chunks = cards.sheet._segments(effects, ['Bronze', 'Silver', 'Gold', 'Diamond'])[0]
    original = native.runs(chunks, ['Damage'])
    fitted, size = native.fit_active_line(measure, original, 39, 497)
    assert sum(measure.run_width(r, size) for r in fitted) <= 497
    assert ''.join(r.text for r in fitted).replace(' ', '') == '造成50/100/200/400伤害'
    assert [c for r in fitted for _, c in r.parts] == [c for r in original for _, c in r.parts]


def test_missing_art_cards_do_not_share_rendered_cache_paths(cards, tmp_path, monkeypatch):
    other = deepcopy(cards.raw)
    other['Id'] = 'second-item'
    other['Localization']['Title'] = {'Text': 'Second Item'}
    with sqlite3.connect(cards.db) as db:
        db.execute('INSERT INTO cards VALUES (?, ?)', (other['Id'], json.dumps(other)))
    docs = [cards.sheet.build_document(raw, cards.db, repository=cards.repo.preview)
            for raw in (cards.raw, other)]
    assert docs[0]['art'] == docs[1]['art'] == ''
    monkeypatch.setattr(cards.sheet, 'load_art', lambda *_args, **_kwargs: None)
    first = cards.sheet.render_document(docs[0], output=tmp_path/'sheets')
    second = cards.sheet.render_document(docs[1], output=tmp_path/'sheets')
    assert set(first).isdisjoint(second)


def test_hidden_tags_reach_image_text_and_enchant_summary_without_mixing_base(cards):
    raw = deepcopy(cards.raw)
    raw['HiddenTags'] = ['Shield', 'ShieldReference']
    raw['Enchantments']['Icy']['HiddenTags'] = ['Freeze', 'FreezeReference', 'Shield']
    with sqlite3.connect(cards.db) as db:
        db.execute('UPDATE cards SET Data=? WHERE Id="item"', (json.dumps(raw),))
    doc = cards.sheet.build_document(raw, cards.db, show_enchants=True, repository=cards.repo.preview)
    assert doc['hiddenTags'] == ['护盾', '护盾相关']
    assert doc['enchants'][0]['hiddenTags'] == ['冻结', '冻结相关']
    text = cards.sheet.format_document_text(doc)
    assert '隐藏标签：护盾、护盾相关' in text
    assert '新增隐藏标签：冻结、冻结相关' in text
    blocks = cards.sheet._blocks(doc)
    assert blocks[0]['kind'] == 'tags' and blocks[0]['rows'] == [['护盾', '护盾相关']]
    enchant_text = ''.join(t for b in blocks if b['kind'] == 'enchant' for line in b['lines'] for t, _ in line)
    assert '新增隐藏标签：冻结 · 冻结相关' in enchant_text
    selected = cards.sheet.build_document(raw, cards.db, enchantment='Icy', repository=cards.repo.preview)
    assert selected['hiddenTags'] == ['护盾', '护盾相关', '冻结', '冻结相关']


def test_empty_hidden_tags_are_explicit_and_many_tags_wrap_and_paginate(cards):
    doc = cards.sheet.build_document(cards.raw, cards.db, repository=cards.repo.preview)
    assert '隐藏标签：无' in cards.sheet.format_document_text(doc)
    doc['hiddenTags'] = [f'测试关联标签{i}' for i in range(180)]
    pages = cards.sheet.paginate(doc)
    assert len(pages) > 1
    assert all(p['end']+120 <= 2400 for p in pages)
    tags = [tag for p in pages for b in p['blocks'] if b['kind'] == 'tags' for row in b['rows'] for tag in row]
    assert tags == doc['hiddenTags']
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    _, _, (card,) = native.plan(doc, native.Canvas(1), cards.sheet)
    hidden, = [b for b in card if b.get('label') == '隐藏标签']
    assert ''.join(r.text for row in hidden['rows'] for r in row) == ' · '.join(doc['hiddenTags'])


def test_legacy_text_fallback_includes_native_tags_and_enchant_additions(cards, monkeypatch):
    trans = importlib.import_module('plugins.bazaar_plugin.translations')
    monkeypatch.setattr(trans, 'get_zh_by_text_key', lambda tag: {'Shield': '护盾', 'Poison': '剧毒'}.get(tag))
    raw = deepcopy(cards.raw)
    raw['HiddenTags'] = ['Shield', 'ShieldReference', 'Shield']
    raw['Enchantments']['Icy']['HiddenTags'] = ['PoisonReference', 'Shield']
    text = cards.sheet.game.format_card_from_raw(raw, show_enchants=True)
    assert '隐藏标签: 护盾、护盾相关' in text
    assert '新增隐藏标签: 剧毒相关' in text


def test_effect_merge_retains_each_quality_even_when_values_repeat(cards):
    effects = [[{'text': f'冻结{n}件物品1秒', 'type': 'Active', 'source': 'base'}] for n in [1, 1, 2]]
    result = cards.sheet._segments(effects, ['Silver', 'Gold', 'Diamond'])
    line = ''.join(text for text, _ in result[0][1])
    assert line == '冻结1 / 1 / 2件物品1秒'
    effects[2][0]['condition'] = '冰冻时'
    assert cards.sheet._segments(effects, ['Silver', 'Gold', 'Diamond']) is None


def test_inherent_lifesteal_is_shown_without_mutating_shared_preview_cache(cards):
    with sqlite3.connect(cards.db) as db:
        raw = deepcopy(cards.raw)
        raw['Tiers']['Silver']['Attributes']['Lifesteal'] = 100
        db.execute('UPDATE cards SET Data=? WHERE Id="item"', (json.dumps(raw),))
    doc = cards.sheet.build_document(raw, cards.db, repository=cards.repo.preview)
    assert all(any(e['text'] == '吸血' for e in v['effects']) for v in doc['variants'])
    cached = cards.repo.preview.get('item', 'Silver')
    assert not any(e['text'] == '吸血' for e in cached['effects'])


@pytest.mark.parametrize('heroes,expected', [(['Vanessa', 'Mak', 'Karnok'], '瓦内莎、马克、卡诺克'),
                                           (['Common'], '全部英雄（通用）'), ([], '资料暂缺')])
def test_skill_applicable_heroes_are_explicit_including_text_fallback(cards, heroes, expected):
    with sqlite3.connect(cards.db) as db:
        skill = json.loads(db.execute('SELECT Data FROM cards WHERE Id="skill"').fetchone()[0])
        skill['Heroes'] = heroes
        db.execute('UPDATE cards SET Data=? WHERE Id="skill"', (json.dumps(skill),))
    doc = cards.sheet.build_document(skill, cards.db, repository=cards.repo.preview)
    assert cards.sheet.hero_label(doc) == expected
    assert '适用英雄：'+expected in cards.sheet.format_document_text(doc)


def test_enchant_total_includes_base_effect_changes(cards):
    with sqlite3.connect(cards.db) as db:
        raw = deepcopy(cards.raw)
        raw['Enchantments']['Icy']['Attributes'] = {'DamageAmount': 25}
        db.execute('UPDATE cards SET Data=? WHERE Id="item"', (json.dumps(raw),))
    doc = cards.sheet.build_document(raw, cards.db, show_enchants=True, repository=cards.repo.preview)
    assert len(doc['enchants']) == 1
    groups = doc['enchants'][0]['groups']
    assert len(groups) == 2
    assert all(g['changes'][0]['text'] == '造成25伤害' for g in groups)
    assert '原有效果变更' in cards.sheet.format_document_text(doc)
    with pytest.raises(ValueError):
        cards.sheet.build_document(raw, cards.db, quality='不存在', repository=cards.repo.preview)


def test_long_tooltips_and_enchants_keep_all_content(cards):
    doc = cards.sheet.build_document(cards.raw, cards.db, show_enchants=True, repository=cards.repo.preview)
    for v in doc['variants']:
        v['effects'] = [{'text': '很长的官方说明。'*600, 'type': 'Passive', 'source': 'quest', 'condition': '任务目标'}]
    pages = cards.sheet.paginate(doc)
    assert len(pages) >= 3
    assert all(p['end']+120 <= 2400 for p in pages)
    rendered = ''.join(t for p in pages for b in p['blocks'] if b['kind'] == 'effect' for line in b['lines'] for t, _ in line)
    assert rendered.count('很长的官方说明。') == 600
    assert any(b['kind'] == 'enchant' for p in pages for b in p['blocks'])
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    measure = native.Canvas(1, cards.sheet._font_path(True))
    _, _, (card, enchants) = native.plan(doc, measure, cards.sheet)
    native_text = ''.join(t for block in card for row in block['rows'] for t, _ in row)
    assert native_text.count('很长的官方说明。') == 600
    assert sum(b['area'] == 'body' for b in card) == 1
    assert [b['area'] for b in enchants] == ['enchant']


def test_native_empty_enchants_keep_the_notice_on_page_two(cards):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    doc = cards.sheet.build_document(cards.raw, cards.db, repository=cards.repo.preview)
    doc['showEnchants'] = True
    _, _, (card, enchants) = native.plan(doc, native.Canvas(1), cards.sheet)
    assert all(b['area'] != 'enchant' for b in card)
    notice, = enchants
    assert notice['x'] == native.ENCHANT_TEXT_X
    assert notice['rows'][0][0].text == '该卡牌没有可用附魔'


def test_native_wide_enchant_keeps_quality_values_with_their_icon(cards):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    measure = native.Canvas(1)
    chunks = [('长'*24, native.TEXT), ('300', '#cccccc'), (' / ', native.MUTED),
              ('600', native.GOLD), (' / ', native.MUTED), ('900', '#eeeeee')]
    runs = native.runs(chunks, ['Health'])
    first, second = native.wrap(measure, runs, native.ENCHANT_TEXT_WIDTH, 34, keep_quality_groups=True)
    assert ''.join(r.text for r in first) == '长'*24
    assert second == [runs[-1]]
    assert second[0].text == '300 / 600 / 900' and second[0].icon == 'Health'


def test_native_long_card_and_all_enchants_each_fit_one_image(cards, monkeypatch, tmp_path):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    measure = native.Canvas(1)
    doc = cards.sheet.build_document(cards.raw, cards.db, show_enchants=True, repository=cards.repo.preview)
    for variant in doc['variants']:
        variant['effects'] = [{'text': '很长的官方说明。'*90, 'type': 'Active', 'source': 'base'}]
    doc['enchants'] = [dict(doc['enchants'][0], label=f'测试{i}') for i in range(13)]
    doc['enchants'][0]['hiddenTags'] = ['附魔标签']*125
    _, _, (card, enchants) = native.plan(doc, measure, cards.sheet)
    assert {b['area'] for b in card} == {'body', 'meta'}
    assert sum(bool(b.get('clock')) for b in card) == 1
    assert all(b['area'] == 'enchant' for b in enchants)
    assert [b['label'] for b in enchants] == [e['label']+'附魔' for e in doc['enchants']]
    assert len(enchants[0]['rows']) > 20
    assert ''.join(r.text for row in enchants[0]['rows'] for r in row).count('附魔标签') == 125
    assert all(b['x'] == 88 and b['size'] == 34 for b in enchants)
    widths = [sum(measure.run_width(r, b['size']) for r in row) for b in enchants for row in b['rows']]
    assert 1000 < max(widths) <= native.WIDTH-2*enchants[0]['x']
    _, _, plain = native.plan(dict(doc, showEnchants=False, enchants=[]), measure, cards.sheet)
    assert plain == [card]
    monkeypatch.setattr(cards.sheet, 'load_art', lambda *a, **k: None)
    images = cards.sheet.render_document(doc, tmp_path/'render', tmp_path/'cache')
    assert len(images) == 2
    for path, blocks in zip(images, [card, enchants]):
        with Image.open(path) as image:
            assert image.width == 1200 and image.height > 2300
            assert image.height >= blocks[-1]['y']+blocks[-1]['height']+80
            assert image.info[native.MARKER_KEY] == native.MARKER


@pytest.mark.parametrize('message_type', ['private', 'group'])
def test_card_command_uploads_all_pages_and_falls_back_when_later_page_fails(cards, monkeypatch, tmp_path, message_type):
    s = cards
    plugin = s.plugin.BazaarPlugin()
    plugin._card_sheet_repository = s.repo.preview
    plugin.api = SimpleNamespace(post_private_msg=AsyncMock(), post_group_msg=AsyncMock())
    monkeypatch.setattr(s.plugin.card_data_paths, 'get_gamedata_db_path', lambda *a, **k: s.db)
    monkeypatch.setattr(s.sheet, 'render_document', lambda *a: [str(tmp_path/'1.png'), str(tmp_path/'2.png')])
    for name in ['1.png', '2.png']:
        Image.new('RGB', (20, 40)).save(tmp_path/name)
    event = SimpleNamespace(message_type=message_type, user_id=1, group_id=2)
    assert asyncio.run(plugin._cmd_db('Ice Blade -e', event)) is None
    sender = plugin.api.post_private_msg if message_type == 'private' else plugin.api.post_group_msg
    assert sender.await_count == 2
    assert all(call.kwargs['image'].startswith('base64://') for call in sender.call_args_list)
    sender.side_effect = [None, ValueError('image rejected')]
    result = asyncio.run(plugin._cmd_db('Ice Blade -e', event))
    assert '冰刃' in result and '附魔' in result


def test_explicit_quality_and_enchant_are_parsed_and_removed_from_card_name(cards, monkeypatch):
    s = cards
    plugin = s.plugin.BazaarPlugin()
    monkeypatch.setattr(s.plugin.card_data_paths, 'get_gamedata_db_path', lambda *a, **k: s.db)
    plugin._cmd_card_db = AsyncMock(return_value='rendered')
    event = SimpleNamespace()
    assert asyncio.run(plugin._cmd_db('物品 Ice Blade --品质 黄金 --附魔 寒冰', event)) == 'rendered'
    kwargs = plugin._cmd_card_db.call_args.kwargs
    assert kwargs == {'quality': '黄金', 'enchantment': '寒冰'}
    assert plugin._cmd_card_db.call_args.args[2] == 'Ice Blade'
    assert '指定一次' in asyncio.run(plugin._cmd_db('Ice Blade --品质 黄金 --品质 白银', event))
    assert '请用 -e' in asyncio.run(plugin._cmd_db('Ice Blade -e --附魔 寒冰', event))


def test_native_short_passive_and_multiline_calculation_preserve_art_and_notes(cards):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    doc = cards.sheet.build_document(cards.raw, cards.db, repository=cards.repo.preview)
    doc['comparison'] = []
    for variant in doc['variants']:
        variant['effects'] = [{'text': '生命再生提高。\n计算说明：你的最大生命值 × 5%；按游戏规则取整',
                               'type': 'Passive', 'source': 'base'}]
    measure = native.Canvas(1, cards.sheet._font_path(True))
    _, _, pages = native.plan(doc, measure, cards.sheet)
    body = [b for page in pages for b in page if b['area'] == 'body']
    metadata = [b for page in pages for b in page if b['area'] == 'meta']
    assert not any(b.get('clock') for b in body)
    assert metadata[0]['y'] >= 610
    contents = ''.join(t for b in body for row in b['rows'] for t, _ in row)
    assert '计算说明：你的最大生命值 × 5%；按游戏规则取整' in contents


def test_native_different_quality_effect_structures_remain_complete(cards):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    doc = cards.sheet.build_document(cards.raw, cards.db, repository=cards.repo.preview)
    doc['variants'][1]['effects'].append({'text': '新解锁效果', 'type': 'Passive', 'source': 'base'})
    measure = native.Canvas(1, cards.sheet._font_path(True))
    blocks = native.content_blocks(doc, measure, cards.sheet)
    contents = ''.join(t for b in blocks for row in b['rows'] for t, _ in row)
    for variant in doc['variants']:
        for effect in variant['effects']:
            assert variant['qualityLabel']+'：'+cards.sheet.effect_text(effect) in contents


def test_native_numeric_icons_follow_placeholder_identity_and_quality_groups(cards):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    styles = importlib.import_module('plugins.bazaar_plugin.native_styles')
    preview = importlib.import_module('plugins.bazaar_plugin.card_preview')
    abilities = {'0': {'Action': {'$type': 'TActionCardFreeze'}}}
    metadata = styles.number_styles('冻结{ability.0.targets}件物品{ability.0}秒', abilities, {},
                                   {'FreezeTargets': 2, 'FreezeAmount': 3000}, preview._plain)
    assert metadata == [None, 'Freeze']
    chunks = [('冻结2件物品', cards.sheet.TEXT), ('3', '#cccccc'), (' / ', '#aaaaaa'), ('5', '#eeeeee'), ('秒', cards.sheet.TEXT)]
    rendered = native.runs(chunks, metadata)
    assert ''.join(r.text for r in rendered) == '冻结2件物品3 / 5秒'
    assert [r.text for r in rendered if r.icon == 'Freeze'] == ['3 / 5']
    assert next(r for r in rendered if r.text == '2').numeric is False


def test_native_tempo_spend_and_balance_use_distinct_keyword_icons(cards):
    ui = importlib.import_module('plugins.bazaar_plugin.native_ui')
    vocoder = ui.runs([('消耗节奏时，加速一件物品1秒', cards.sheet.TEXT)], ['Haste'])
    assert [(r.text, r.icon) for r in vocoder if r.icon] == [('消耗节奏', 'TempoSpend'), ('1', 'Haste')]
    assert vocoder[0].color == ui.config()['attributes']['TempoRemoveAmount']['color']
    mixed = ui.runs([('消耗节奏时，造成伤害，等量于你的节奏的6倍', cards.sheet.TEXT)])
    assert [(r.text, r.icon) for r in mixed if '节奏' in r.text] == [('消耗节奏', 'TempoSpend'), ('节奏', 'Joy')]
    cost = ui.runs([('消耗4节奏以再次使用它。', cards.sheet.TEXT)], ['Joy'])
    assert [(r.text, r.icon) for r in cost if r.icon] == [('4', 'Joy')]


def test_native_legendary_uses_real_bronze_divider_and_all_sizes_have_frames(cards):
    ui = importlib.import_module('plugins.bazaar_plugin.native_ui')
    canvas = ui.Canvas(100)
    canvas.quality = 'Legendary'
    canvas.line([(0, 20), (500, 20)])
    for quality in ('Bronze', 'Silver', 'Gold', 'Diamond', 'Legendary'):
        for size in ('Small', 'Medium', 'Large', 'Skill'):
            assert ui.sprite(f'Card_PreviewFrame_{quality}_{size}_TUI').getbbox()


@pytest.mark.parametrize('values', [['7秒'], ['7秒','6秒','5秒','4秒'], ['12.5秒','10秒','7.5秒','5秒']])
def test_cooldown_ink_stays_centered_when_quality_count_and_font_size_change(cards, monkeypatch, values):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    ui = importlib.import_module('plugins.bazaar_plugin.native_ui')
    canvas = ui.Canvas(600, background=None)
    monkeypatch.setattr(canvas, 'asset', lambda *a, **k: None)
    native.draw_clock(canvas, {'values':values}, 100, height=300)
    left, top, right, bottom = canvas.image.getbbox()
    clock = ui.config()['layout']['clock']
    assert abs((left+right)/4-(360+clock['centerX']+clock['discX'])) <= .5
    assert abs((top+bottom)/4-(100+150+clock['centerY']+clock['discY'])) <= .5
    assert (right-left)/2 <= clock['safeWidth']+.5
    assert (bottom-top)/2 <= clock['safeHeight']+.5


def test_active_effects_share_padding_clock_and_native_spacing(cards):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    doc = cards.sheet.build_document(cards.raw,cards.db,repository=cards.repo.preview)
    for variant in doc['variants']:
        variant['effects'] = [{'text':'造成10伤害','type':'Active','source':'base','nativeNumberStyles':['Damage']},
                              {'text':'造成20伤害','type':'Active','source':'base','nativeNumberStyles':['Damage']}]
    blocks = [b for b in native.content_blocks(doc,native.Canvas(1),cards.sheet) if b['area']=='body']
    assert len(blocks)==1 and blocks[0]['x']==550 and blocks[0]['clock']
    block = blocks[0]
    first, second = block['segments']
    assert second['top']-first['top']-first['height'] == pytest.approx(11)
    assert block['leading'] == pytest.approx(48.75)


def test_ammo_uses_attribute_key_native_badge_and_keeps_quality_differences(cards, monkeypatch, tmp_path):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    doc = cards.sheet.build_document(cards.raw,cards.db,repository=cards.repo.preview)
    for index, variant in enumerate(doc['variants']):
        variant['attributes'].append({'key':'AmmoMax','label':'弹药','value':str(index+1)})
        for effect in variant['effects']:
            effect['type']='Active'
    doc['comparison'].append({'label':'弹药','values':['1','2']})
    canvas = native.Canvas(1)
    blocks = native.content_blocks(doc,canvas,cards.sheet)
    badge = next(b['ammo'] for b in blocks if b.get('ammo'))
    assert badge['text']=='1/2' and badge['values']==['1','2']
    assert not any(b.get('label')=='弹药' for b in blocks)
    monkeypatch.setattr(cards.sheet,'load_art',lambda *a,**k: None)
    paths = cards.sheet.render_document(doc,tmp_path/'ammo')
    assert paths


def test_passive_body_keeps_own_native_font_spacing_and_inner_margins(cards):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    doc = cards.sheet.build_document(cards.raw,cards.db,repository=cards.repo.preview)
    for variant in doc['variants']:
        variant['effects'] = [{'text':'每当你冻结物品时，获得护盾。','type':'Passive','source':'base'}]
    block = next(b for b in native.content_blocks(doc,native.Canvas(1),cards.sheet) if b['area']=='body')
    assert block['x']==410 and not block['clock']
    assert all(run.spacing==-1 for row in block['rows'] for run in row)


@pytest.mark.parametrize('groups', [((6, 6), (3, 3)), ((12,), (24,), (36,)), ((1, 2),)])
def test_catalog_quest_groups_pair_active_rewards_with_their_own_goal(cards, groups, monkeypatch, tmp_path):
    native = importlib.import_module('plugins.bazaar_plugin.card_native')
    raw = deepcopy(cards.raw)
    raw['Quests'] = [{'Entries': [
        {'Target': n, 'IconKeyOverride': 'Damage' if j == 0 else None,
         'Localization': {'Tooltips': [{'Content': {'Text': f'购买{n}件物品'}}]},
         'Reward': {'Localization': {'Tooltips': [{'TooltipType': 'Active',
                    'Content': {'Text': f'效果{j}造成{{ability.0}}伤害'}}]}}}
        for j, n in enumerate(group)]} for group in groups]
    with sqlite3.connect(cards.db) as db:
        db.execute('UPDATE cards SET Data=? WHERE Id="item"', (json.dumps(raw),))
    doc = cards.sheet.build_document(raw, cards.db, repository=cards.repo.preview)
    _, _, (page,) = native.plan(doc, native.Canvas(1), cards.sheet)
    quests = [b['entries'] for b in page if b.get('effect_type') == 'Quest']
    assert tuple(tuple(e['target'] for e in g) for g in quests) == groups
    def text(rows):
        return ''.join(r.text for row in rows for r in row)
    assert all('效果' not in text(b['rows']) for b in page if 'entries' not in b)
    for group in quests:
        for j, entry in enumerate(group):
            assert text(entry['goal']) == f"购买{entry['target']}件物品"
            assert text(entry['reward']) == f'效果{j}造成10 / 20伤害'
    operators = []
    asset = native.Canvas.asset
    def record(canvas, name, *args, **kwargs):
        if name == 'Tooltip_Quest_DividerOperator_TUI':
            operators.append(name)
        return asset(canvas, name, *args, **kwargs)
    monkeypatch.setattr(native.Canvas, 'asset', record)
    monkeypatch.setattr(cards.sheet, 'load_art', lambda *a, **k: None)
    assert len(cards.sheet.render_document(doc, tmp_path)) == 1
    assert len(operators) == sum(len(group)-1 for group in groups)


def test_multicast_uses_native_icon_at_end_of_active_effects_without_bullet(cards):
    native=importlib.import_module('plugins.bazaar_plugin.card_native')
    doc=cards.sheet.build_document(cards.raw,cards.db,repository=cards.repo.preview)
    for index,variant in enumerate(doc['variants']):
        variant['attributes']=[a for a in variant['attributes'] if a['key']!='Multicast']
        variant['attributes'].append({'key':'Multicast','label':'多重施放','value':str(index+2)})
        variant['effects']=[{'text':'被动效果','type':'Passive','source':'base'},
                            {'text':'造成10伤害','type':'Active','source':'base','nativeNumberStyles':['Damage']}]
    doc['comparison'].append({'label':'多重施放','values':['2','3']})
    snapshot=deepcopy(doc)
    blocks=native.content_blocks(doc,native.Canvas(1),cards.sheet)
    body=[b for b in blocks if b['area']=='body']
    assert [b['effect_type'] for b in body]==['Active','Passive']
    normal,multicast=body[0]['segments']
    assert normal['bullet'] and multicast['bullet'] is False
    assert multicast['attribute']=='Multicast'
    assert ''.join(r.text for row in multicast['rows'] for r in row)=='多重触发: 2 / 3'
    assert sum(r.icon=='Multicast' for row in multicast['rows'] for r in row)==1
    assert any(r.numeric for row in multicast['rows'] for r in row)
    assert not any(b.get('label')=='多重施放' for b in blocks)
    assert doc==snapshot


@pytest.mark.parametrize('value',[None,'0','1'])
def test_multicast_at_one_or_below_has_no_native_intrinsic_row(cards,value):
    native=importlib.import_module('plugins.bazaar_plugin.card_native')
    doc=cards.sheet.build_document(cards.raw,cards.db,repository=cards.repo.preview)
    for variant in doc['variants']:
        variant['attributes']=[a for a in variant['attributes'] if a['key']!='Multicast']
        if value is not None:
            variant['attributes'].append({'key':'Multicast','label':'多重施放','value':value})
    effects,enabled=native.native_effects(doc)
    assert not enabled
    assert effects==[v['effects'] for v in doc['variants']]


def test_multicast_number_style_resolves_keyword_text_lookup(cards):
    styles=importlib.import_module('plugins.bazaar_plugin.native_styles')
    preview=importlib.import_module('plugins.bazaar_plugin.card_preview')
    assert styles.number_styles('多重触发: {Multicast}',{},{},{'Multicast':3},preview._plain)==['Multicast']


def test_removing_multicast_keeps_enchanted_active_effects_before_passives(cards):
    native=importlib.import_module('plugins.bazaar_plugin.card_native')
    doc=cards.sheet.build_document(cards.raw,cards.db,repository=cards.repo.preview)
    for variant in doc['variants']:
        variant['attributes']=[a for a in variant['attributes'] if a['key']!='Multicast']
        variant['effects']=[{'text':'基础被动','type':'Passive','source':'base'},
                            {'text':'附魔主动','type':'Active','source':'enchantment'}]
    effects,enabled=native.native_effects(doc)
    assert not enabled
    assert all([e['type'] for e in group]==['Active','Passive'] for group in effects)
