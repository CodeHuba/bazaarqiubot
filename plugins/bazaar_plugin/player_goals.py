"""Season-specific title cutoffs, sequential ten-win estimates and NPC messages."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time

import httpx
from PIL import Image, ImageDraw
from .npc_dialogue import NPCS, choose_npc

CST = timezone(timedelta(hours=8))
BASE = Path(__file__).resolve().parent
CACHE = BASE / 'cache'
ART = BASE / 'assets' / 'goal-npcs'
TIERS = ('top1000', 'top100', 'top10')
LABELS = {'top1000': 'Top 1000', 'top100': 'Top 100', 'top10': 'Top 10'}
LOG = logging.getLogger(__name__)
_cache = {}
_cache_lock = threading.Lock()


def parse_time(value):
    result = datetime.fromisoformat(str(value)) if not isinstance(value, datetime) else value
    return result.replace(tzinfo=CST) if result.tzinfo is None else result.astimezone(CST)


def normalize_cutoffs(rows):
    if not isinstance(rows, list):
        raise ValueError('分数线接口未返回记录列表')
    result = []
    for row in rows:
        try:
            kind = row['type'].lower()
            rating = row['rating']
            if kind not in TIERS or isinstance(rating, bool) or int(rating) != float(rating):
                continue
            rating = int(rating)
            if not 0 <= rating <= 1_000_000:
                continue
            result.append(dict(type=kind, rating=rating, timestamp=parse_time(row['timestamp']).isoformat()))
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            continue
    if not result:
        raise ValueError('分数线接口没有有效记录')
    return sorted(result, key=lambda row: row['timestamp'])


def cutoff_history(api_season):
    """One refresh per minute/season; a failed refresh never breaks player queries."""
    api_season = int(api_season)
    now = time.monotonic()
    with _cache_lock:
        saved = _cache.get(api_season)
        if saved and now < saved['retry_at']:
            return deepcopy(saved)
        path = CACHE / f'title-rating-history-{api_season}.json'
        if saved is None:
            try:
                disk = json.loads(path.read_text(encoding='utf-8'))
                if disk['api_season'] == api_season:
                    saved = dict(rows=normalize_cutoffs(disk['rows']), fetched_at=disk['fetched_at'], stale=True)
            except (OSError, ValueError, KeyError, TypeError):
                pass
        try:
            response = httpx.get('https://bazaarapi.mrmao.life/api/title-rating-history',
                                 params={'seasonId': api_season}, timeout=6,
                                 headers={'User-Agent': 'BazaarQiuBot/1.0'})
            response.raise_for_status()
            rows = normalize_cutoffs(response.json())
            saved = dict(rows=rows, fetched_at=datetime.now(CST).isoformat(), stale=False)
            CACHE.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix='.title-rating-', dir=CACHE)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as output:
                    json.dump(dict(api_season=api_season, **saved), output, ensure_ascii=False)
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)
        except Exception as error:
            LOG.warning('分数线 S%s 更新失败: %s', api_season-1, str(error)[:180])
            saved = dict(saved or dict(rows=[], fetched_at=None), stale=True)
        saved['retry_at'] = now + (30 if saved['stale'] else 60)
        _cache[api_season] = saved
        return deepcopy(saved)


def snapshot(rows, as_of):
    """Each tier uses only its most recent observation at/before the cutoff."""
    end = parse_time(as_of)
    result = {}
    for row in rows:
        stamp = parse_time(row['timestamp'])
        if stamp <= end and (row['type'] not in result or stamp >= parse_time(result[row['type']]['timestamp'])):
            result[row['type']] = dict(row)
    return result


def ten_win_gain(rating, season=19):
    # Published formula: (10 - rating/100)*5 + 5. Patch 10.0 caps the
    # rating input at 1080. Round the complete change, including the bonus;
    # do not clamp the base term before adding the bonus (which overstates it).
    effective = min(int(rating), 1080) if season >= 10 else int(rating)
    return max(1, int((Decimal(55)-Decimal(effective)/20).quantize(Decimal(1), rounding=ROUND_HALF_UP)))


def estimate_ten_wins(rating, target, season=19):
    current, count = int(rating), 0
    while current < target:
        gain = ten_win_gain(current, season)
        if season >= 10 and current >= 1080:
            count += (target-current+gain-1)//gain
            current += ((target-current+gain-1)//gain)*gain
            break
        current += gain
        count += 1
        if count > 100_000:
            return None
    return dict(count=count, final_rating=current, next_rating=int(rating)+ten_win_gain(rating, season))


def build_goal(username, rating, season, rows, as_of, *, delta=0, stale=False):
    cutoffs = snapshot(rows, as_of)
    goal = dict(rating=int(rating), season=season, cutoffs=cutoffs, stale=stale,
                tier=None, estimate=None, cutoff=None, target=None, gap=None)
    # Missing a lower tier must not falsely promote the player to the next one.
    if all(tier in cutoffs for tier in TIERS):
        for tier in TIERS:
            if rating <= cutoffs[tier]['rating']:
                goal.update(tier=tier, cutoff=cutoffs[tier]['rating'], target=cutoffs[tier]['rating']+1)
                goal['gap'] = goal['target']-int(rating)
                goal['estimate'] = estimate_ten_wins(rating, goal['target'], season)
                break
        if goal['tier'] is None:
            goal.update(tier='top10', cutoff=cutoffs['top10']['rating'], target=None)
    # Avoid publishing an old cached score as the current target after an outage.
    newest = min((parse_time(row['timestamp']) for row in cutoffs.values()), default=None)
    goal['available'] = len(cutoffs) == 3 and newest is not None and parse_time(as_of)-newest <= timedelta(hours=24)
    if not goal['available']:
        goal.update(tier=None, estimate=None, target=None, gap=None)
    mood = ('loss' if delta < 0 else 'close' if goal['estimate'] and goal['estimate']['count'] <= 2
            else 'gain' if delta > 0 else 'flat')
    goal['npc'] = choose_npc(username, mood)
    return goal


async def load_goal(username, rating, season, as_of=None, delta=0):
    end = parse_time(as_of or datetime.now(CST))
    cached = await asyncio.to_thread(cutoff_history, int(season)+1)
    return build_goal(username, rating, season, cached['rows'], end, delta=delta, stale=cached['stale'])


async def goal_for_history(username, history, season, as_of=None, delta=None):
    end = parse_time(as_of or datetime.now(CST))
    points = []
    for row in history:
        try:
            stamp, rating = parse_time(row['timestamp']), int(row['rating'])
            if stamp <= end:
                points.append((stamp, rating))
        except (KeyError, ValueError, TypeError):
            continue
    if not points:
        return None
    points.sort()
    rating = points[-1][1]
    if delta is None:
        delta = next((current[1]-previous[1] for previous, current in
                      reversed(list(zip(points, points[1:]))) if current[1] != previous[1]), 0)
    try:
        return await load_goal(username, rating, season, end, delta)
    except Exception as error:
        LOG.warning('玩家目标暂不可用: %s', str(error)[:180])
        return build_goal(username, rating, season, [], end, delta=delta, stale=True)


def goal_text(goal):
    if not goal or not goal['available']:
        return '目标分数线暂不可用'
    label = LABELS[goal['tier']]
    if goal['target'] is None:
        return f"已超过 {label} 分数线 {goal['cutoff']} 分，继续保持"
    return (f"下一目标 {label}：分数线 {goal['cutoff']}，目标 {goal['target']}，"
            f"还差 {goal['gap']} 分，预计 {goal['estimate']['count']} 场十胜")


def _text(canvas, x, y, value, size, color, bold=False, align='left'):
    canvas.draw.text((round(x), round(y)), str(value), font=canvas.font(size, bold), fill=color,
                     anchor={'left':'lt', 'center':'mt', 'right':'rt'}[align])


def _wrap(canvas, value, width, size):
    lines, line = [], ''
    for char in value:
        if line and canvas.draw.textlength(line+char, font=canvas.font(size)) > width:
            lines.append(line)
            line = ''
        line += char
    return lines+[line]


def draw_thresholds(canvas, goal, y):
    for index, tier in enumerate(TIERS):
        x = 52+(1080-104)*(index+.5)/3
        _text(canvas, x, y, LABELS[tier], 24, '#5f6a6e', align='center')
        row = (goal or {}).get('cutoffs', {}).get(tier)
        _text(canvas, x, y+34, str(row['rating']) if row else '—', 34, '#252e32', True, 'center')
        if index:
            border = 52+(1080-104)*index/3
            canvas.draw.line((border,y+3,border,y+72), fill='#dedfd7', width=2)
    return 94


def draw_goal(canvas, goal, y, *, dark=False, colorblind=False):
    if not goal:
        return 0
    ink, muted, gold, fill = ('#f2f0e9','#a6b3c5','#e9c27b','#1d2935') if dark else ('#252e32','#5f6a6e','#966322','#f2eee3')
    if colorblind:
        gold = '#075f91'
    npc = goal['npc']
    x, width, content = 52, 976, 228
    quote = f"{npc['name']}：“{npc['quote']}”"
    lines = _wrap(canvas, quote, 770, 26)
    height = 154+len(lines)*34
    canvas.draw.rounded_rectangle((x,y,x+width,y+height), radius=20, fill=fill)
    try:
        with Image.open(ART/npc['art']) as source:
            image = source.convert('RGBA')
        box = image.getbbox()
        if box:
            image = image.crop(box)
        image.thumbnail((142,height-40), Image.Resampling.LANCZOS)
        canvas.image.paste(image, (x+14+(142-image.width)//2, int(y+height-20-image.height)), image)
    except OSError:
        LOG.warning('NPC 形象不可用: %s', npc['id'])
    if goal['available']:
        label = LABELS[goal['tier']]
        _text(canvas, content, y+18, ('下一目标 · ' if goal['target'] is not None else '继续保持 · ')+label, 32, ink, True)
        _text(canvas, content, y+64, f"分数线 {goal['cutoff']}"+(f" · 目标 {goal['target']}" if goal['target'] is not None else ' · 已超过当前线'), 25, muted)
        message = (f"还差 {goal['gap']} 分 · 预计 {goal['estimate']['count']} 场十胜" if goal['target'] is not None else '保持节奏，向更高积分出发')
        _text(canvas, content, y+104, message, 30, gold, True)
    else:
        _text(canvas, content, y+28, '下一目标', 32, ink, True)
        _text(canvas, content, y+86, '分数线暂不可用，稍后再来看看', 27, muted)
    for index, line in enumerate(lines):
        _text(canvas, content, y+150+index*34, line, 26, muted)
    return height+22


def cutoff_stamp(goal):
    if not goal or not goal.get('cutoffs'):
        return '分数线暂不可用'
    stamp = min(parse_time(row['timestamp']) for row in goal['cutoffs'].values())
    return f"分数线{'缓存' if goal['stale'] else ''} {stamp:%m/%d %H:%M}"
