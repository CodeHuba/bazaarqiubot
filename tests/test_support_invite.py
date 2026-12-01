import asyncio
import base64
from collections import defaultdict
from datetime import date
import importlib
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image
import pytest

from test_bz_db_command import FakeEvent, load_plugin_module


@pytest.fixture
def support(monkeypatch, tmp_path):
    module = load_plugin_module(monkeypatch)
    claims = importlib.import_module('plugins.bazaar_plugin.support_claims')
    invites = importlib.import_module('plugins.bazaar_plugin.support_invite')
    monkeypatch.setattr(claims, 'DATABASE', tmp_path / 'claims.sqlite3')
    monkeypatch.setattr(module, 'ADMIN_QQ', '20002')

    async def member_info(endpoint, args):
        assert endpoint == '/get_group_member_info' and args['no_cache']
        if args['group_id'] != 30003:
            return {'retcode': 100, 'data': None}
        return {'retcode': 0, 'data': {'group_id': args['group_id'], 'user_id': args['user_id']}}

    plugin = module.BazaarPlugin()
    plugin._cooldown = defaultdict(float)
    plugin.api = SimpleNamespace(
        post_group_msg=AsyncMock(return_value='501'),
        post_private_msg=AsyncMock(return_value='502'),
        async_callback=AsyncMock(side_effect=member_info),
    )
    return plugin, claims, invites


def delivered_image(payload):
    return Image.open(BytesIO(base64.b64decode(payload['image'].removeprefix('base64://'))))


def test_full_npc_pool_fits_invite_card(support):
    _, _, invites = support
    dialogue = importlib.import_module('plugins.bazaar_plugin.npc_dialogue')
    thanks = importlib.import_module('plugins.bazaar_plugin.support_thanks')
    entries = invites.invite_entries()
    assert len(entries) == len(thanks.thanks_lines()) == len({entry['quote'] for entry in entries.values()}) == 237
    for npc in dialogue.NPCS:
        quote = entries[npc['id']]['quote']
        _, lines = invites.fit_quote(quote)
        assert len(lines) == 3
        assert all(value in quote for value in ('赞赏备注', 'ID', '私聊', '丘Bot', '群', '专属感谢海报'))
    with Image.open(invites.QR) as source, Image.open(
        BytesIO(invites.render_card(dialogue.NPCS[0], today=date(2026, 11, 30)))
    ) as card:
        assert card.size == (880, 1124)
        box = (297, 275, 297 + source.width, 275 + source.height)
        assert card.crop(box).tobytes() == source.convert('RGB').tobytes()


def test_support_command_sends_only_an_image_in_group(support):
    plugin, _, _ = support
    group, private = FakeEvent('#bz 支持'), FakeEvent('#bz 支持')
    group.message_type, group.group_id = 'group', 30003
    private.user_id = 10002

    async def exercise():
        await plugin.handle(group)
        await plugin.handle(private)

    asyncio.run(exercise())
    assert group.replies == private.replies == []
    group_payload = plugin.api.post_group_msg.await_args.kwargs
    assert group_payload.keys() == {'group_id', 'image'} and group_payload['group_id'] == 30003
    with delivered_image(group_payload) as image:
        assert image.width == 880 and image.info['qiubot_watermark']
    private_payload = plugin.api.post_private_msg.await_args.kwargs
    assert private_payload['user_id'] == 10002 and '#bz 支持 登记' in private_payload['text']


def test_claim_requires_review_and_sends_to_verified_group_once(support):
    plugin, claims, _ = support
    private, admin = FakeEvent(), FakeEvent()
    admin.user_id = 20002

    async def dispatch(arg, event=private):
        return await plugin._dispatch('支持', arg, event)

    async def exercise():
        assert '无法确认' in await dispatch('登记 40004 00123')
        assert '待核对' in await dispatch('登记 30003 00123')
        assert '#1' in await dispatch('登记 30003 00123')
        assert '私聊' in await dispatch('确认 1')
        plugin.api.post_group_msg.assert_not_awaited()
        assert await dispatch('待核对', admin) is None and '00123' in admin.replies[-1]

        results = await asyncio.gather(dispatch('确认 1', admin), dispatch('确认 1', admin))
        assert sum('已发送' in result for result in results) == 1
        assert claims.claim(1)['status'] == 'sent'

    asyncio.run(exercise())
    plugin.api.post_group_msg.assert_awaited_once()
    payload = plugin.api.post_group_msg.await_args.kwargs
    assert payload['group_id'] == 30003 and payload['at'] == private.user_id
    with delivered_image(payload) as image:
        assert image.width == 1080 and image.info['qiubot_watermark']


def test_admin_help_is_only_available_to_bot_admin(support):
    plugin, _, _ = support
    private, admin = FakeEvent(), FakeEvent()
    admin.user_id = 20002
    plugin._help_image_busy = True
    assert '#bz 支持 确认' not in asyncio.run(plugin._dispatch('help', '-admin', private))
    help_text = asyncio.run(plugin._dispatch('help', '-admin', admin))
    assert '#bz 支持 确认' in help_text and '#bz thanks' in help_text
