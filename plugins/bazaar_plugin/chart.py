"""Mobile-readable season reports with separate rating and ranking plots."""
from __future__ import annotations

from datetime import datetime
import math
from pathlib import Path

from .player_report import Report, WIDTH, PAD, MUTED, LINE, GOLD, SCORE, GAIN, LOSS, actual_season, save_report
from .player_goals import draw_goal, draw_thresholds, cutoff_stamp

_CHART_DIR = Path(__file__).resolve().parents[2] / 'data' / 'charts'


def _parse_ts(value):
    return datetime.strptime(value, '%Y-%m-%d %H:%M:%S')


def ordered_history(rh):
    """Copy and sort samples; non-positive positions mean the player is unranked."""
    result = []
    for point in rh:
        _parse_ts(point['timestamp'])
        position = point.get('position')
        result.append({
            'timestamp': point['timestamp'], 'rating': int(point['rating']),
            'position': int(position) if position is not None and int(position) > 0 else None,
        })
    return sorted(result, key=lambda point: point['timestamp'])


def _downsample(rh, max_points=300):
    """Preserve the first/last samples and rating/rank extrema in each bucket."""
    if len(rh) <= max_points:
        return rh
    if max_points < 6:
        raise ValueError('max_points must be at least 6')
    bucket_size = math.ceil((len(rh)-2) / ((max_points-2)//4))
    indices = {0, len(rh)-1}
    for start in range(1, len(rh)-1, bucket_size):
        bucket = list(range(start, min(start+bucket_size, len(rh)-1)))
        for field in ('rating', 'position'):
            valid = [i for i in bucket if rh[i].get(field) is not None]
            if valid:
                indices.add(min(valid, key=lambda i: rh[i][field]))
                indices.add(max(valid, key=lambda i: rh[i][field]))
    return [rh[i] for i in sorted(indices)]


def _plot(report, points, field, top, height, color):
    left, right = 160, WIDTH-PAD-8
    times = [_parse_ts(point['timestamp']) for point in points]
    first, last = times[0], times[-1]
    span = (last-first).total_seconds()
    valid = [point[field] for point in points if point[field] is not None]
    if not valid:
        report.text((left+right)/2, top+height/2, '暂无排名记录', 28, MUTED, align='center')
        return
    low, high = min(valid), max(valid)
    pad = max((high-low)*.12, 2 if field == 'position' else 20)
    low, high = low-pad, high+pad
    if field == 'position':
        low = max(1, low)

    def x(time):
        return left+(right-left)*((time-first).total_seconds()/span if span else .5)

    def y(value):
        fraction = (value-low)/(high-low)
        return top+height*(fraction if field == 'position' else 1-fraction)

    for fraction in (0, .5, 1):
        py = top+height*fraction
        value = low+(high-low)*fraction if field == 'position' else high-(high-low)*fraction
        report.draw.line((left, py, right, py), fill=LINE, width=2)
        report.text(left-18, py-13, f'{round(value):,}', 24, MUTED, align='right')

    coords = [(x(time), y(point[field])) if point[field] is not None else None for time, point in zip(times, points)]
    if field == 'rating' and len(coords) > 1:
        report.draw.polygon([(left, top+height), *coords, (right, top+height)], fill='#e9f0e9')
    segment = []
    for coord in coords+[None]:
        if coord is None:
            if len(segment) > 1:
                report.draw.line(segment, fill=color, width=5, joint='curve')
            segment = []
        else:
            segment.append(coord)
    for coord in [coords[0], coords[-1]]:
        if coord:
            cx, cy = coord
            report.draw.ellipse((cx-6, cy-6, cx+6, cy+6), fill=color)
    if span:
        date_format = '%H:%M' if first.date() == last.date() else '%m/%d'
        for fraction, align in ((0, 'left'), (.5, 'center'), (1, 'right')):
            time = first+(last-first)*fraction
            report.text(left+(right-left)*fraction, top+height+20, time.strftime(date_format), 24, MUTED, align=align)
    else:
        report.text((left+right)/2, top+height+20, first.strftime('%m/%d %H:%M'), 24, MUTED, align='center')


def generate_stat_chart(username, rh, season_id=None, goal=None):
    """Return one PNG path; season_id is the actual game season, not the API ID."""
    if not rh:
        return ''
    points = ordered_history(rh)
    season = actual_season(season_id)
    report = Report(2400)
    base = report.header(username, '赛季走势', season)
    current = points[-1]
    delta = current['rating']-points[0]['rating']
    ranked = [point['position'] for point in points if point['position'] is not None]
    report.text(PAD, base+40, '当前积分', 27, MUTED)
    value = f"{current['rating']:,}"
    size = 86 if report.measure(value, 86, True) <= 490 else 64
    report.text(PAD, base+91, value, size, bold=True)
    report.text(PAD+report.measure(value, size, True)+14, base+143, '分', 27, MUTED)
    report.text(PAD, base+202, f'赛季净变化 {delta:+,}', 28, GAIN if delta >= 0 else LOSS)
    report.text(WIDTH-PAD, base+40, '当前排名', 27, MUTED, align='right')
    rank = f"#{current['position']:,}" if current['position'] else '暂无排名'
    rank_size = 60 if report.measure(rank, 60, True) <= 380 else 44
    report.text(WIDTH-PAD, base+105, rank, rank_size, bold=True, align='right')
    if ranked:
        report.text(WIDTH-PAD, base+202, f'赛季最佳 #{min(ranked):,}', 27, MUTED, align='right')
    extra = 0
    if goal:
        extra = draw_thresholds(report, goal, base+266)
        extra += draw_goal(report, goal, base+266+extra)
    base += extra
    grow = 100 if goal else 0
    report.text(PAD, base+290, '积分走势', 31, bold=True)
    report.text(WIDTH-PAD, base+294, f"赛季峰值 {max(p['rating'] for p in points):,} 分", 26, MUTED, align='right')
    sampled = _downsample(points)
    _plot(report, sampled, 'rating', base+350, 300+grow, SCORE)
    base += grow
    report.text(PAD, base+744, '排名走势', 31, bold=True)
    report.text(WIDTH-PAD, base+748, '越靠上，排名越好', 26, MUTED, align='right')
    _plot(report, sampled, 'position', base+806, 180, GOLD)
    report.text(PAD, base+1065, f"{points[0]['timestamp'][:10]} — {current['timestamp'][:10]}", 24, MUTED)
    height = report.footer(base+1125, current['timestamp'], hint=cutoff_stamp(goal) if goal else None)
    return save_report(report, height, _CHART_DIR, 'stat', username, ['goals-v1', season, points, goal])
