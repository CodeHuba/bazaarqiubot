"""QQ command for PvP results at the start of each game day."""
import asyncio
from datetime import datetime
import hashlib
import json
import logging
import time

from . import daywin_store
from .data_client import CURRENT_PHASE, RUNS_SEASON_ID
from .query_budget import BoundedTTLCache, singleflight
from .runs_query import HERO_EN_TO_ZH, RunsQuery
from .winrate_command import WinrateInputError, parse_winrate_args, resolve_cards

IMAGES = BoundedTTLCache(24)
RESOLVED = BoundedTTLCache(64)


async def maintain_index():
    """Run on the client loop. SQLite writes stay off the event loop and query path."""
    while True:
        try:
            await asyncio.to_thread(daywin_store.refresh)
        except Exception:
            logging.exception('逐日胜率索引更新失败')
        await asyncio.sleep(60)


@singleflight
def _resolve(rq, version, names, space_mode, hero_name):
    key = (rq.db_path, version, names, space_mode, hero_name)
    cached = RESOLVED.get(key)
    if cached:
        return cached[0]
    cards = resolve_cards(rq, names, space_mode=space_mode)
    hero = rq.resolve_hero(hero_name) if hero_name else None
    if hero_name and not hero:
        raise WinrateInputError('无法识别英雄: '+hero_name)
    groups = [rq.find_card_ids(name) for name in cards]
    if not all(groups):
        raise WinrateInputError('未识别完整物品组合，请核对物品名。')
    details = [rq.card_display_info(group[0]) for group in groups]
    result = groups, details, hero
    RESOLVED[key] = (result, time.time()+60)
    return result


def query(arg):
    parsed = parse_winrate_args(arg)
    rq = RunsQuery()
    try:
        groups, details, hero = _resolve(rq, rq.metadata_version(), tuple(parsed['cards']),
                                         parsed['space_mode'], parsed['hero'])
    finally:
        if rq.conn is not None:
            rq.conn.close()
    rank = parsed['rank_filter']
    store = daywin_store.DaywinStore()
    stats = store.query(groups, RUNS_SEASON_ID, CURRENT_PHASE,
                        hero=hero, days=parsed['days'], rank_filter=rank)
    filters = [HERO_EN_TO_ZH.get(hero, hero)] if hero else []
    if rank == 'legendary':
        filters.append('传奇段位')
    return {**stats, 'card_names': [card['name'] for card in details],
            'card_details': details, 'filters': filters, 'hero': hero, 'rank_filter': rank}


def format_text(result):
    from .winrate_image import CST, scope_label
    names = ' + '.join(result['card_names'])
    scope = scope_label(result['scope'])
    lines = [f'📊 {names} 逐日 PvP 胜率', ' · '.join([scope, *result['filters']])]
    total, wins = result['total'], result['wins']
    if not total:
        lines.append('暂无符合条件的逐日 PvP 记录。')
    else:
        lines.append(f'我方 {wins/total:.1%}（{wins} 胜 / {total} 场）')
        period = result.get('recommended')
        if period:
            lines.append(f"相对强势期 第 {period['start']}–{period['end']} 天（日均领先 {period['mean_delta']:.1f} 个百分点）")
        else:
            lines.append('暂无连续 3 天领先的区间')
        for row in result['day_battles']:
            day = row['day']
            if not row['total']:
                continue
            games, victories = row['total'], row['wins']
            delta = row.get('delta')
            mark = f' · {delta:+.1f} 个百分点' if delta is not None else ' *'
            lines.append(f'第 {day} 天  {victories} 胜 / {games} 场 · {victories/games:.1%}{mark}')
        lines.append('对照同日、同英雄、同段位未携带的阵容。* 对照样本不足')
    synced = datetime.fromisoformat(result['received']).astimezone(CST)
    lines.append('同步于 '+synced.strftime('%Y-%m-%d %H:%M')+'（北京时间）')
    return '\n'.join(lines)


class ReportImages:
    db_path = daywin_store.INDEX

    def prepare(self, result):
        # Include the snapshot, filters, item order, artwork and all displayed counts.
        data = json.dumps(result, ensure_ascii=False, sort_keys=True)
        return self._render(hashlib.sha256(data.encode()).hexdigest(), data)

    @singleflight
    def _render(self, key, data):
        cached = IMAGES.get(key)
        if cached:
            return cached[0]
        from .winrate_day_image import render
        from .winrate_image import CST
        result = json.loads(data)
        received = datetime.fromisoformat(result['received']).astimezone(CST)
        image = render(result, None, queried_at=received)
        IMAGES[key] = (image, time.time() + (60 if result['scope'].get('days') else 7200))
        return image


async def handle(plugin, arg, event, *, on_result=None):
    try:
        result = await asyncio.to_thread(query, arg)
    except (WinrateInputError, ValueError) as error:
        return str(error)
    except Exception:
        logging.exception('逐日胜率读取失败')
        return '[巴扎] 逐日数据暂时无法读取，请稍后再试。'
    if on_result:
        on_result(result)
    fallback = format_text(result)
    if event is None or not result['total']:
        return fallback
    try:
        import base64
        if not hasattr(plugin, '_winrate_render_slots'):
            plugin._winrate_render_slots = asyncio.Semaphore(2)
        async with plugin._winrate_render_slots:
            image = await asyncio.to_thread(ReportImages().prepare, result)
            upload = 'base64://' + base64.b64encode(image).decode('ascii')
        api = plugin._image_api()
        if getattr(event, 'message_type', None) == 'private':
            response = await api.post_private_msg(user_id=event.user_id, image=upload)
        else:
            response = await api.post_group_msg(group_id=event.group_id, image=upload)
        if isinstance(response, dict) and (response.get('status') in {'failed', 'error'}
                                           or response.get('retcode', 0) not in (0, '0', None)):
            return fallback
    except Exception:
        logging.exception('逐日胜率图片回复失败')
        return fallback
    return None
