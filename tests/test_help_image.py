import ast
import asyncio
import base64
from collections import defaultdict
from io import BytesIO
import importlib
import importlib.util
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from PIL import Image
import pytest

from test_bz_db_command import FakeEvent, load_plugin_module

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cards(tmp_path):
    spec = importlib.util.spec_from_file_location('isolated_help_image', ROOT/'plugins/bazaar_plugin/help_image.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    voices = json.loads((ROOT/'plugins/bazaar_plugin/npc_help_lines.json').read_text(encoding='utf-8'))
    identities = list(voices['entries'])[:3]
    entries = {identity: voices['entries'][identity] for identity in identities}
    catalog = [dict(id=i, name=entries[i]['name'], art=i+'.png') for i in identities]
    for n in catalog:
        Image.new('RGBA', (180, 240), '#a97535').save(tmp_path/n['art'])
    (tmp_path/'catalog.json').write_text(json.dumps(dict(npcs=catalog)), encoding='utf-8')
    (tmp_path/'voices.json').write_text(json.dumps(dict(schema=1,entries=entries)), encoding='utf-8')
    module.CATALOG, module.VOICES, module.ART = tmp_path/'catalog.json', tmp_path/'voices.json', tmp_path
    return module


def test_every_npc_has_three_distinct_query_lines(cards):
    data = json.loads((ROOT/'plugins/bazaar_plugin/npc_help_lines.json').read_text(encoding='utf-8'))
    assert len(data['entries']) == 237
    for entry in data['entries'].values():
        assert len(entry['quotes']) == len(set(entry['quotes'])) == 3
        assert entry['traits']
        for quote in entry['quotes']:
            assert any(trait in quote for trait in entry['traits'])
            assert '#bz ' in quote and len(quote) <= 100
            size, lines = cards.fit_quote(quote)
            assert len(lines) <= 4
            assert all(cards.font(size).getlength(line) <= 620 for line in lines)
            assert all(line[0] not in cards.CLOSING for line in lines)
            assert all('#bz' not in line or '#bz ' in line for line in lines)


def test_rotation_visits_all_characters_and_never_repeats_boundary_or_line(cards):
    first = [cards.choose_npc('one') for _ in range(3)]
    second = [cards.choose_npc('one') for _ in range(3)]
    assert len({n['id'] for n in first}) == len({n['id'] for n in second}) == 3
    assert first[-1]['id'] != second[0]['id']
    assert all(next(n for n in first if n['id']==new['id'])['quote'] != new['quote'] for new in second)
    assert len({cards.choose_npc('other')['id'] for _ in range(3)}) == 3


def test_missing_voice_or_art_rejected(cards):
    path = cards.ART/next(iter(cards.resources().values()))['art']
    path.unlink()
    cards.resources.cache_clear()
    with pytest.raises(ValueError, match='形象缺失'):
        cards.resources()


def test_background_preserves_all_commands_and_is_not_mutated(cards):
    source = (ROOT/'plugins/bazaar_plugin/formatter.py').read_text(encoding='utf-8')
    node = next(n for n in ast.parse(source).body if isinstance(n,ast.FunctionDef) and n.name=='format_help')
    scope = {}
    exec(compile(ast.Module(body=[node],type_ignores=[]),'help','exec'),scope)
    for admin in (False, True):
        text = scope['format_help'](is_admin=admin)
        expected = cards.parse_commands(text)
        sections = cards.groups(text, admin)
        assert sorted(expected) == sorted(pair for _, commands in sections for pair in commands)
        if not admin:
            (command, description), = dict(sections)['群聊互动']
            assert command == '抽老婆' and '直接发' in description
        image, _ = cards.body(text,admin)
        before = image.tobytes()
        with Image.open(BytesIO(cards.render_help(text,'test',is_admin=admin))) as rendered:
            assert rendered.width == 1080 and rendered.height < 3600
        assert before == image.tobytes()
    assert cards.body.cache_info().currsize == 2


@pytest.mark.parametrize('is_admin', [False, True])
@pytest.mark.parametrize('body', ['', 'help', 'help -admin', 'help -admin extra', '帮助 -admin', '?', 'unknown'])
@pytest.mark.parametrize('channel', ['group', 'private'])
def test_help_sends_complete_image_with_authorized_content(body,is_admin,channel,monkeypatch):
    module = load_plugin_module(monkeypatch)
    renderer = importlib.import_module('plugins.bazaar_plugin.help_image')
    from plugins.bazaar_plugin.qq_images import MARKER, MARKER_KEY
    output = BytesIO()
    Image.effect_noise((1080,100),80).convert('RGB').save(output,format='PNG')
    render = Mock(return_value=output.getvalue())
    monkeypatch.setattr(renderer,'render_help',render)
    plugin = module.BazaarPlugin()
    plugin._cooldown = defaultdict(float)
    event = FakeEvent('#bz '+body)
    event.message_type, event.group_id = channel, 123
    event.reply = AsyncMock(wraps=event.reply) if channel == 'private' else AsyncMock()
    monkeypatch.setattr(module,'ADMIN_QQ',str(event.user_id) if is_admin else '999999')
    asyncio.run(plugin.handle(event))
    event.reply.assert_awaited_once()
    args, options = event.reply.await_args
    assert options == ({'at': False} if channel == 'group' and body != 'unknown' else {})
    reply = args[0]
    assert len(reply) > module.MAX_REPLY_LEN
    value = reply.split('[CQ:image,file=base64://',1)[1].removesuffix(']')
    with Image.open(BytesIO(base64.b64decode(value))) as image:
        assert image.info[MARKER_KEY] == MARKER
        assert image.height == 176  # Only one standard QQ footer.
    args,kwargs = render.call_args
    allowed = is_admin and body=='help -admin'
    assert kwargs['is_admin'] == allowed
    assert ('#bz refresh' in args[0]) == allowed
    assert ('#bz me' in args[0]) != allowed
    assert args[1].startswith(channel+':')
    assert ('未知子命令' in reply) == (body=='unknown')


@pytest.mark.parametrize('failure', ['render','raise','response'])
@pytest.mark.parametrize('is_admin',[False,True])
def test_failure_returns_same_authorized_text(failure,is_admin,monkeypatch):
    module = load_plugin_module(monkeypatch)
    renderer = importlib.import_module('plugins.bazaar_plugin.help_image')
    plugin = module.BazaarPlugin()
    event = FakeEvent('#bz help -admin')
    event.reply = AsyncMock(side_effect=OSError('unavailable') if failure=='raise' else None,
                            return_value={'status':'failed','retcode':100})
    output=BytesIO();Image.new('RGB',(1080,20)).save(output,format='PNG')
    monkeypatch.setattr(renderer,'render_help',Mock(side_effect=OSError('font') if failure=='render' else None,
                                                  return_value=output.getvalue()))
    monkeypatch.setattr(module,'ADMIN_QQ',str(event.user_id) if is_admin else '999999')
    reply = asyncio.run(plugin._dispatch('help','-admin',event))
    assert reply == module.fmt.format_help(is_admin=is_admin)


def test_help_cooldown_does_not_render_twice(monkeypatch):
    module=load_plugin_module(monkeypatch)
    plugin=module.BazaarPlugin();plugin._cooldown=defaultdict(float)
    plugin._cmd_help=AsyncMock(return_value='help')
    event=FakeEvent('#bz')
    event.message_type, event.group_id = 'group', 123
    event.reply = AsyncMock()
    asyncio.run(plugin.handle(event));asyncio.run(plugin.handle(event))
    plugin._cmd_help.assert_awaited_once()
    assert event.reply.await_args_list[0].kwargs == {'at': False}
    assert event.reply.await_args.kwargs == {'at': False}
    assert '冷却中' in event.reply.await_args.args[0]


def test_failed_group_help_image_falls_back_without_mentioning_sender(monkeypatch):
    module = load_plugin_module(monkeypatch)
    renderer = importlib.import_module('plugins.bazaar_plugin.help_image')
    output = BytesIO()
    Image.new('RGB', (1080, 20)).save(output, format='PNG')
    monkeypatch.setattr(renderer, 'render_help', Mock(return_value=output.getvalue()))
    plugin = module.BazaarPlugin()
    plugin._cooldown = defaultdict(float)
    event = FakeEvent('#bz help')
    event.message_type, event.group_id = 'group', 123
    event.reply = AsyncMock(side_effect=[{'status': 'failed', 'retcode': 100}, {'status': 'ok'}])

    asyncio.run(plugin.handle(event))

    assert event.reply.await_count == 2
    assert event.reply.await_args_list[0].kwargs == {'at': False}
    event.reply.assert_awaited_with(module.fmt.format_help(), at=False)


def test_busy_renderer_uses_authorized_text_without_queuing(monkeypatch):
    module=load_plugin_module(monkeypatch)
    renderer=importlib.import_module('plugins.bazaar_plugin.help_image')
    render=Mock(side_effect=AssertionError('should not render'))
    monkeypatch.setattr(renderer,'render_help',render)
    plugin=module.BazaarPlugin();plugin._help_image_busy=True
    event=FakeEvent()
    monkeypatch.setattr(module,'ADMIN_QQ','999999')
    result=asyncio.run(plugin._cmd_help(event,is_admin=True))
    assert result==module.fmt.format_help()
    assert not event.replies
    render.assert_not_called()
