"""Single-image-first daily records with readable tiles and bounded pagination."""
from __future__ import annotations

from collections import defaultdict
import math
from pathlib import Path

from .chart import ordered_history
from .player_goals import draw_goal, cutoff_stamp
from .player_report import (
    Report, WIDTH, PAD, MUTED, GAIN, LOSS, GAIN_BG, LOSS_BG,
    CB_GAIN, CB_LOSS, CB_GAIN_BG, CB_LOSS_BG, actual_season, save_report,
)

_CHART_DIR = Path(__file__).resolve().parents[2] / 'data' / 'charts'
COLUMNS, GAP, TILE_HEIGHT = 4, 16, 146
MAX_PAGE_HEIGHT = 3600
BODY_START, FOOTER_SPACE, DAY_HEADING, DAY_GAP = 420, 150, 80, 26


def _infer_wins(prev_r: int, delta: int) -> int:
    """Estimate S16+ wins using the same rating cap as the forward formula."""
    effective_rating = min(prev_r, 1080)
    if delta > 0:
        for bonus in (5, 0):
            if delta < bonus:
                continue
            w = round((delta-bonus)/5+effective_rating/100)
            if bonus == 5 and w >= 9:
                return 10
            if bonus == 0 and w < 10:
                return max(0, w)
        return min(10, max(0, round(delta/5+effective_rating/100)))
    if delta < 0:
        wins = round(effective_rating / 100 - abs(delta) ** 1.5 / 5)
        # A ten-win finish always gains rating, even above the cap.
        return min(9, max(0, wins))
    return 0


def parse_history(rh: list[dict], days: int = 3) -> list[dict]:
    """Use consecutive samples, including the prior-day baseline, for active days."""
    if not rh or days <= 0:
        return []
    by_date = defaultdict(list)
    points = ordered_history(rh)
    for previous, current in zip(points, points[1:]):
        delta = current['rating']-previous['rating']
        if delta == 0:
            continue
        by_date[current['timestamp'][:10]].append({
            'prev_r': previous['rating'], 'cur_r': current['rating'], 'delta': delta,
            'wins': _infer_wins(previous['rating'], delta),
            'end_time': current['timestamp'][11:16],
        })
    return [
        {'date': date, 'games': by_date[date], 'day_delta': sum(game['delta'] for game in by_date[date])}
        for date in sorted(by_date)[-days:]
    ]


def _chunk_height(count, columns=COLUMNS):
    return DAY_HEADING+math.ceil(count/columns)*(TILE_HEIGHT+GAP)+DAY_GAP


def choose_columns(history, body_start=BODY_START):
    """Prefer four columns; use five only if that keeps the entire report together."""
    for columns in (COLUMNS, 5):
        height = body_start+FOOTER_SPACE+sum(_chunk_height(len(day['games']), columns) for day in history)
        if height <= MAX_PAGE_HEIGHT:
            return columns
    return COLUMNS


def paginate_history(history, body_start=BODY_START, columns=COLUMNS):
    """Keep every record; split large days on row boundaries without shrinking tiles."""
    pages, page, y = [], [], body_start
    for day in reversed(history):
        start = 0
        games = day['games']
        while start < len(games):
            available = MAX_PAGE_HEIGHT-FOOTER_SPACE-y-DAY_HEADING-DAY_GAP
            capacity = max(0, available//(TILE_HEIGHT+GAP))*columns
            if capacity == 0:
                if not page:
                    raise ValueError('Page header leaves no room for records')
                pages.append(page)
                page, y = [], body_start
                continue
            remaining = len(games)-start
            # A day that fits on an empty page starts there instead of splitting.
            if page and remaining > capacity and _chunk_height(remaining, columns) <= MAX_PAGE_HEIGHT-FOOTER_SPACE-body_start:
                pages.append(page)
                page, y = [], body_start
                continue
            count = min(remaining, capacity)
            chunk = {**day, 'games': games[start:start+count], 'start': start, 'total': len(games)}
            page.append(chunk)
            y += _chunk_height(count, columns)
            start += count
    if page:
        pages.append(page)
    return pages


def generate_history_charts(username, rh, colorblind=False, season_id=None, goal=None):
    """Return all PNG pages. season_id is the actual season displayed in the header."""
    history = parse_history(rh)
    if not history:
        return []
    points = ordered_history(rh)
    season = actual_season(season_id)
    header_probe = Report(1000)
    base = header_probe.header(username, '近期记录', season)
    goal_height = draw_goal(header_probe, goal, base+210, colorblind=colorblind) if goal else 0
    body_start = BODY_START+(base-180)+goal_height
    columns = choose_columns(history, body_start)
    pages = paginate_history(history, body_start, columns)
    total_delta = sum(day['day_delta'] for day in history)
    total_games = sum(len(day['games']) for day in history)
    positive, negative, positive_bg, negative_bg = (
        (CB_GAIN, CB_LOSS, CB_GAIN_BG, CB_LOSS_BG) if colorblind else
        (GAIN, LOSS, GAIN_BG, LOSS_BG)
    )
    tile_width = (WIDTH-2*PAD-(columns-1)*GAP)//columns
    paths = []
    for page_index, chunks in enumerate(pages):
        report = Report(MAX_PAGE_HEIGHT)
        subtitle = '近期记录 · 色盲模式' if colorblind else '近期记录'
        report.header(username, subtitle, season)
        report.text(PAD, base+35, '当前积分', 27, MUTED)
        report.text(PAD, base+85, f"{points[-1]['rating']:,}", 76, bold=True)
        report.text(WIDTH-PAD, base+35, '当前排名', 27, MUTED, align='right')
        rank = f"#{points[-1]['position']:,}" if points[-1]['position'] else '暂无排名'
        report.text(WIDTH-PAD, base+90, rank, 50, bold=True, align='right')
        if goal:
            draw_goal(report, goal, base+210, colorblind=colorblind)
        report.text(PAD, body_start-42, f'最近 {len(history)} 个活跃日', 25, MUTED)
        report.text(WIDTH-PAD, body_start-42, f'{total_games} 条变分 · 净变化 {total_delta:+}', 25, MUTED, align='right')
        y = body_start
        for chunk in chunks:
            report.rule(y)
            report.text(PAD, y+24, chunk['date'][5:].replace('-', '/'), 32, bold=True)
            end = chunk['start']+len(chunk['games'])
            label = f"{chunk['total']} 条记录" if len(chunk['games']) == chunk['total'] else f"第 {chunk['start']+1}—{end} 条 / 共 {chunk['total']} 条"
            report.text(PAD+120, y+30, label, 24, MUTED)
            value = chunk['day_delta']
            report.text(WIDTH-PAD, y+24, f'全日 {value:+} 分', 30, positive if value >= 0 else negative, align='right')
            for index, game in enumerate(chunk['games']):
                x = PAD+(index%columns)*(tile_width+GAP)
                top = y+DAY_HEADING+(index//columns)*(TILE_HEIGHT+GAP)
                is_gain = game['delta'] >= 0
                foreground = positive if is_gain else negative
                background = positive_bg if is_gain else negative_bg
                report.draw.rounded_rectangle((x, top, x+tile_width, top+TILE_HEIGHT), radius=15, fill=background)
                center = x+tile_width/2
                report.text(center, top+17, f"{game['delta']:+}", 43, foreground, True, align='center')
                report.text(center, top+74, f"{game['wins']}胜", 29, foreground, align='center')
                report.text(center, top+114, game['end_time'], 24, MUTED, align='center')
            y += _chunk_height(len(chunk['games']), columns)
        page_label = f'第 {page_index+1}/{len(pages)} 张' if len(pages) > 1 else None
        hint = '胜场由积分变化反推 · 同日记录按时间排列'
        if goal:
            hint += ' · '+cutoff_stamp(goal)
        height = report.footer(y+10, points[-1]['timestamp'], page_label, hint)
        assert height <= MAX_PAGE_HEIGHT
        paths.append(save_report(report, height, _CHART_DIR, 'history', username, ['goals-v1', season, points, colorblind, page_index, columns, goal]))
    return paths


def generate_history_chart(username, rh, colorblind=False, season_id=None, goal=None):
    """Compatibility wrapper for callers that expect a single image path."""
    pages = generate_history_charts(username, rh, colorblind, season_id, goal)
    return pages[0] if pages else ''
