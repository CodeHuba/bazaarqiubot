import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_bz_db_command import FakeEvent, load_plugin_module


@pytest.mark.parametrize('private', [True, False])
def test_history_sends_every_page_with_actual_season(private, monkeypatch, tmp_path):
    module = load_plugin_module(monkeypatch)
    plugin = module.BazaarPlugin()
    plugin.client = SimpleNamespace(get_player_stat=AsyncMock(return_value={'ratingHistory': [{}]}))
    plugin.api = SimpleNamespace(post_private_msg=AsyncMock(), post_group_msg=AsyncMock())
    event = FakeEvent()
    event.message_type = 'private' if private else 'group'
    event.group_id = 20002
    images = []
    for number in range(3):
        image = tmp_path / f'{number}.png'
        from PIL import Image
        Image.new('RGB',(32,32),(number*60,100,150)).save(image)
        images.append(str(image))
    calls = []

    def generate(*args):
        calls.append(args)
        return images

    monkeypatch.setattr(module.hist_chart_mod, 'generate_history_charts', generate)
    result = asyncio.run(plugin._cmd_player_history('Example', event, 21, colorblind=True))
    assert result is None
    assert calls == [('Example', [{}], True, 20, None)]
    plugin.client.get_player_stat.assert_awaited_once_with('Example', season_id=21)
    target = plugin.api.post_private_msg if private else plugin.api.post_group_msg
    other = plugin.api.post_group_msg if private else plugin.api.post_private_msg
    assert target.await_count == 3
    other.assert_not_awaited()
    # Production may add the shared footer watermark before upload. Decode the
    # delivered PNG and verify each page's source color/order, not byte identity.
    import base64
    import io
    for number, call in enumerate(target.await_args_list):
        with Image.open(io.BytesIO(base64.b64decode(call.kwargs['image'][9:]))) as sent:
            colors={color for _,color in sent.convert('RGB').getcolors(maxcolors=1_000_000)}
            assert (number*60,100,150) in colors


@pytest.mark.parametrize('api_season,actual_season', [(None, None), (19, 18)])
def test_stat_header_receives_actual_season(api_season, actual_season, monkeypatch, tmp_path):
    module = load_plugin_module(monkeypatch)
    plugin = module.BazaarPlugin()
    plugin.client = SimpleNamespace(get_player_stat=AsyncMock(return_value={'ratingHistory': [{}]}))
    plugin.api = SimpleNamespace(post_private_msg=AsyncMock())
    image = tmp_path / 'stat.png'
    from PIL import Image
    Image.new('RGB',(32,32),'white').save(image)
    calls = []

    def generate(*args):
        calls.append(args)
        return str(image)

    monkeypatch.setattr(module.chart_mod, 'generate_stat_chart', generate)
    assert asyncio.run(plugin._cmd_player_stat('Example', FakeEvent(), api_season)) is None
    expected_season = module.CURRENT_SEASON_ID if api_season is None else actual_season
    assert calls == [('Example', [{}], expected_season, None)]
    plugin.api.post_private_msg.assert_awaited_once()


def test_history_without_rating_changes_has_clear_reply(monkeypatch):
    module = load_plugin_module(monkeypatch)
    plugin = module.BazaarPlugin()
    plugin.client = SimpleNamespace(get_player_stat=AsyncMock(return_value={'ratingHistory': [{}]}))
    monkeypatch.setattr(module.hist_chart_mod, 'generate_history_charts', lambda *args: [])
    result = asyncio.run(plugin._cmd_player_history('Example', FakeEvent()))
    assert result == '📊 Example · 暂无积分变化记录'


@pytest.mark.parametrize('command,private', [('stat', True), ('history', False)])
def test_command_delivers_real_png_with_goal_context(command, private, monkeypatch, tmp_path):
    import importlib
    import base64
    import io
    from PIL import Image
    module = load_plugin_module(monkeypatch)
    goals = importlib.import_module('plugins.bazaar_plugin.player_goals')
    rows = [dict(type=tier,rating=score,timestamp='2026-10-28 09:55:00') for tier,score in
            [('top1000',964),('top100',1057),('top10',1088)]]
    goal = goals.build_goal('Example',962,19,rows,'2026-10-28 10:00:00')
    loader = AsyncMock(return_value=goal)
    monkeypatch.setattr(goals,'goal_for_history',loader)
    monkeypatch.setattr(module.chart_mod,'_CHART_DIR',tmp_path)
    monkeypatch.setattr(module.hist_chart_mod,'_CHART_DIR',tmp_path)
    raw = [dict(timestamp='2026-10-27 09:55:00',rating=966,position=921),
           dict(timestamp='2026-10-27 22:05:00',rating=962,position=1022)]
    plugin = module.BazaarPlugin()
    plugin.client = SimpleNamespace(get_player_stat=AsyncMock(return_value={'ratingHistory':raw}))
    plugin.api = SimpleNamespace(post_private_msg=AsyncMock(),post_group_msg=AsyncMock())
    event = FakeEvent()
    event.message_type, event.group_id = ('private' if private else 'group'), 20002
    handler = plugin._cmd_player_stat if command == 'stat' else plugin._cmd_player_history
    assert asyncio.run(handler('Example',event,20)) is None
    loader.assert_awaited_once_with('Example',raw,19)
    target = plugin.api.post_private_msg if private else plugin.api.post_group_msg
    assert target.await_count == 1
    with Image.open(io.BytesIO(base64.b64decode(target.await_args.kwargs['image'][9:]))) as image:
        assert image.width == 1080
