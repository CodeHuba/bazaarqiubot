import asyncio
import base64
from collections import OrderedDict
import importlib
from io import BytesIO
import json
from unittest.mock import AsyncMock, Mock

from PIL import Image
import pytest

from test_bz_db_command import FakeEvent, load_plugin_module


def test_npc_pool_has_distinct_portraits_and_renderable_lines(monkeypatch):
    load_plugin_module(monkeypatch)
    cards = importlib.import_module('plugins.bazaar_plugin.npc_spouse')
    pool = cards.npc_pool()
    assert len({npc['name'] for npc in pool}) == len({npc['art'] for npc in pool}) == len(pool)
    for npc in pool:
        with Image.open(cards.ART / npc['art']) as art:
            assert art.convert('RGBA').getbbox()
        assert len(npc['quotes']) == len(set(npc['quotes'])) == 4
        for quote in npc['quotes']:
            size, lines = cards.layout_quote(quote)
            assert len(lines) <= 3
            assert ''.join(lines) == f'「{quote}」'
            assert all(cards.font(size).getlength(line) <= 620 for line in lines)
            assert all(line[0] not in cards.CLOSING for line in lines)


def test_draw_pool_covers_the_base_catalog_and_additional_encounters(monkeypatch):
    load_plugin_module(monkeypatch)
    from plugins.bazaar_plugin import npc_spouse as cards

    catalog_path = cards.VOICES.with_name('npc_catalog.json')
    catalog = json.loads(catalog_path.read_text(encoding='utf-8'))['npcs']
    pool = {npc['art']: npc['name'] for npc in cards.npc_pool()}
    assert len(catalog) >= 237
    assert all(pool.get(npc['art']) == npc['name'] for npc in catalog)
    additional = {'食蕉首领', '藤壶大亨', '小芽', '布罗林大厨', '烈焰尔',
                  '格斗训练搭档', '斯黛尔的姐姐', '古奇'}
    assert additional <= set(pool.values())


def test_draw_rotates_characters_and_unseen_quotes_per_user(monkeypatch):
    load_plugin_module(monkeypatch)
    from plugins.bazaar_plugin import npc_spouse as cards

    first, second = cards.npc_pool()[:2]
    monkeypatch.setattr(cards, 'npc_pool', lambda: (first, second))
    monkeypatch.setattr(cards, '_history', OrderedDict())
    monkeypatch.setattr(cards.random, 'choice', lambda choices: choices[0])

    draws = [cards.draw_npc('alice') for _ in range(9)]
    assert [name for name, _, _ in draws] == [first['name'], second['name']] * 4 + [first['name']]
    assert [quote for _, _, quote in draws[:8:2]] == first['quotes']
    assert draws[8][2] != draws[6][2]
    assert cards.draw_npc('bob') == draws[0]


def test_quote_wrap_prefers_a_pause_over_splitting_a_word(monkeypatch):
    load_plugin_module(monkeypatch)
    from plugins.bazaar_plugin.npc_spouse import layout_quote

    _, lines = layout_quote('今天最后一件包裹送完了，剩下的路，我想慢下来陪你走。')
    assert lines == ['「今天最后一件包裹送完了，', '剩下的路，我想慢下来陪你走。」']


def test_group_command_replies_with_one_watermarked_image(monkeypatch):
    module = load_plugin_module(monkeypatch)
    from plugins.bazaar_plugin import npc_spouse
    from plugins.bazaar_plugin.qq_images import MARKER, MARKER_KEY

    draw = Mock(wraps=npc_spouse.draw_npc)
    monkeypatch.setattr(npc_spouse, 'draw_npc', draw)
    event = FakeEvent('抽老婆')
    event.message_type = 'group'
    event.reply = AsyncMock(return_value={'status': 'ok', 'retcode': 0})
    asyncio.run(module.BazaarPlugin().handle(event))

    draw.assert_called_once_with(event.user_id)
    event.reply.assert_awaited_once()
    args, options = event.reply.await_args
    assert options == {'at': False}
    prefix = '[CQ:image,file=base64://'
    assert args[0].startswith(prefix) and args[0].endswith(']')
    with Image.open(BytesIO(base64.b64decode(args[0][len(prefix):-1], validate=True))) as image:
        assert image.format == 'PNG'
        assert image.info[MARKER_KEY] == MARKER
        width, height = npc_spouse.CARD_SIZE
        assert image.size == (width, height + round(76 * width / 1080))


@pytest.mark.parametrize(('channel', 'message'), [
    ('private', '抽老婆'),
    ('group', '今天来抽老婆'),
    ('group', '抽老婆[CQ:image,file=x]'),
])
def test_spouse_command_ignores_private_and_partial_messages(monkeypatch, channel, message):
    module = load_plugin_module(monkeypatch)
    event = FakeEvent(message)
    event.message_type = channel
    event.reply = AsyncMock()
    asyncio.run(module.BazaarPlugin().handle(event))
    event.reply.assert_not_awaited()


def test_spouse_replies_with_fallback_if_image_is_rejected(monkeypatch):
    module = load_plugin_module(monkeypatch)
    event = FakeEvent('抽老婆')
    event.message_type = 'group'
    event.reply = AsyncMock(side_effect=[{'status': 'failed', 'retcode': 100}, {'status': 'ok'}])
    asyncio.run(module.BazaarPlugin().handle(event))
    assert event.reply.await_count == 2
    event.reply.assert_awaited_with('[巴扎] 图片暂时发不出来，请稍后再抽。', at=False)
