"""Shared chart layout for terminal results and daily PvP battles."""
from io import BytesIO
from math import ceil
from pathlib import Path
import uuid

from PIL import Image, ImageDraw, ImageFont

from .winrate_stats import MIN_TERMINAL_DAY, highlights


def render(result, output, *, queried_at, preview=False):
    from . import winrate_image as base
    daily = 'day_battles' in result
    min_day = 1 if daily else MIN_TERMINAL_DAY
    wins_key = 'wins' if daily else 'ten_win'
    rows = [dict(row) for row in result['day_battles' if daily else 'day_distribution']]
    if daily:
        rows = [row for row in rows if row['total'] or row['wins']]
    total, wins = int(result['total']), int(result[wins_key])
    unknown = {'total': 0, 'ten_win': 0} if daily else result['unknown_day']
    valid_total = sum(r['total'] for r in rows)
    valid_wins = sum(r[wins_key] for r in rows)
    earlier_total = total-valid_total-unknown['total']
    earlier_wins = wins-valid_wins-unknown['ten_win']
    if ((daily and earlier_total != 0) or not 0 <= earlier_wins <= earlier_total or
            any(type(r['day']) is not int or r['day'] < min_day or r['total'] <= 0
                or not 0 <= r[wins_key] <= r['total'] for r in rows) or
            not 0 <= unknown['ten_win'] <= unknown['total'] or not 0 <= wins <= total):
        raise ValueError('终局天数统计计数不合法')
    if len({r['day'] for r in rows}) != len(rows):
        raise ValueError('终局天数重复')
    rows.sort(key=lambda r: r['day'])
    fonts = {}
    def font(n, bold=False):
        key = n, bold
        if key not in fonts:
            fonts[key] = ImageFont.truetype(base._font_path(bold), n)
        return fonts[key]
    def wrap(s, width, n):
        parts, line = [], ''
        for char in s:
            if line and font(n, True).getlength(line+char) > width:
                parts.append(line); line = ''
            line += char
        return parts+[line]
    if daily:
        return _save(_daily(result, rows, base, font, wrap, queried_at, preview), output)
    unit = '局'
    rate_label = '10 胜率'
    peaks, bests = highlights(rows, min_day=min_day, wins_key=wins_key)
    last_day = rows[-1]['day'] if rows else None
    if last_day is not None and last_day-min_day <= 40:
        by_day = {r['day']: r for r in rows}
        rows = [by_day.get(day, dict(day=day, total=0, **{wins_key: 0}))
                for day in range(min_day, last_day+1)]
    names = result['card_names']
    title_lines = wrap(' + '.join(names), 984, 48)
    scope_text, time_text = base.scope_label(result.get('scope')), base.time_range_label(result.get('scope'))
    hero_top = 127+len(title_lines)*60+(44 if scope_text else 0)+(40 if time_text else 0)
    # Wrap wider combinations while retaining each card's native aspect ratio.
    details = result.get('card_details') or []
    art_rows, current, used = [], [], 0
    art_height = 250 if len(names) == 1 else 210
    for i, name in enumerate(names):
        detail = details[i] if i < len(details) else {}
        size = detail.get('size') or 'Small'
        width = round(art_height*{'Small': .5, 'Medium': 1, 'Large': 1.5}.get(size, 1))
        if current and used+width+40 > 888:
            art_rows.append(current); current, used = [], 0
        current.append((name, detail, size, width)); used += width+40
    if current:
        art_rows.append(current)
    # Single card uses the compact side-by-side summary from the preview.
    single = len(names) == 1
    art_bottom = hero_top+(319 if single else 48+len(art_rows)*(art_height+30))
    summary_bottom = art_bottom if single else art_bottom+204
    cards_top = summary_bottom+24
    chart_top = cards_top+192
    chart_bottom = chart_top+222+max(1, len(rows))*50
    height = chart_bottom+182
    if height > 6000:
        raise ValueError('终局天数过多，使用文字结果')
    im = Image.new('RGB', (1080, height), base.BG)
    draw = ImageDraw.Draw(im)
    def text(x, y, s, n=26, c=base.TEXT, bold=False, align='left'):
        s = str(s)
        width = draw.textlength(s, font=font(n, bold))
        if align == 'right': x -= width
        if align == 'center': x -= width/2
        draw.text((round(x), round(y)), s, font=font(n, bold), fill=c)
    def panel(box, fill=base.PANEL, outline=base.LINE, radius=22):
        draw.rounded_rectangle(box, fill=fill, outline=outline, radius=radius, width=1)
    def days_label(selected):
        days = [str(r['day']) for r in selected]
        if not days: return '暂无已知天数'
        return '第 '+'、'.join(days[:3])+(' 等'+str(len(days))+'天' if len(days)>3 else ' 天')

    draw.rounded_rectangle((48, 43, 54, 68), fill=base.GOLD, radius=3)
    text(70, 37, '巴扎丘Bot  /  卡牌胜率', 25, base.GOLD, True)
    if preview:
        panel((866, 32, 1032, 79), '#26303b', radius=13)
        text(949, 40, '效果预览', 23, base.GOLD, align='center')
    for i, line in enumerate(title_lines): text(48, 95+i*60, line, 48, bold=True)
    y = 110+len(title_lines)*60
    if scope_text: text(50, y, scope_text, 25, base.GOLD, True); y += 44
    if time_text: text(50, y, time_text, 21, base.MUTED)
    panel((48, hero_top, 1032, art_bottom))
    for ri, row in enumerate(art_rows):
        x = 78 if single else (1080-sum(it[3] for it in row)-40*(len(row)-1))/2
        for ci, (name, detail, size, width) in enumerate(row):
            y = hero_top+24+ri*(art_height+30)
            if ci: text(x-20, y+art_height/2-20, '+', 30, base.GOLD, True, 'center')
            art = base.load_art(detail.get('img', ''), size, cache=base.CACHE)
            if art is not None:
                art = art.convert('RGBA')
                art.thumbnail((min(width, 290) if single else width, art_height), Image.Resampling.LANCZOS)
                slot_width = 290 if single else width
                im.paste(art, (round(x+(slot_width-art.width)/2), round(y+(art_height-art.height)/2)), art)
            else:
                placeholder_width = min(width, 290) if single else width
                left = x+(290-placeholder_width)/2 if single else x
                panel((left, y, left+placeholder_width, y+art_height), '#233044')
                text(left+placeholder_width/2, y+art_height/2, '卡图暂缺', 20, base.MUTED, align='center')
            x += width+40
    sy = hero_top+25 if single else art_bottom+18
    sx = 404 if single else 76
    text(sx, sy, ('整体 ' if single else '组合整体 ') + rate_label, 27, base.MUTED, True)
    text(sx, sy+36, f'{wins/total:.1%}' if total else '—', 88, base.GREEN, True)
    cx = 407 if single else 585
    cy = sy+175 if single else sy+18
    text(cx, cy, '出场数', 23, base.MUTED)
    text(cx, cy+33, f'{total:,} {unit}', 38, bold=True)
    text(cx+293 if single else cx+235, cy, '胜场数 · 达到10胜', 23, base.MUTED)
    text(cx+293 if single else cx+235, cy+33, f'{wins:,} {unit}', 38, base.GOLD, True)

    panel((48, cards_top, 528, cards_top+165), '#302b23', '#6a5940')
    text(76, cards_top+20, '最集中的结束天数', 24, base.GOLD, True)
    label = days_label(peaks)
    text(76, cards_top+64, label, 36 if font(36, True).getlength(label)<425 else 26, base.GOLD, True)
    prefix = '各 ' if len(peaks)>1 else ''
    peak_text = f"{prefix}{peaks[0]['total']} {unit}" if peaks else '暂无出场记录'
    if peaks:
        peak_text += f" · 占有效样本 {peaks[0]['total']/valid_total:.1%}"
    text(76, cards_top+119, peak_text, 23)
    panel((552, cards_top, 1032, cards_top+165), '#1b302f', '#3c665e')
    text(580, cards_top+20, '最高 '+rate_label+(' · 并列' if len(bests)>1 else ''), 24, base.GREEN, True)
    label = days_label(bests)
    text(580, cards_top+65, label, 34 if font(34, True).getlength(label)<280 else 23, base.GREEN, True)
    if bests:
        text(1004, cards_top+66, f"{bests[0][wins_key]/bests[0]['total']:.1%}", 34, base.GREEN, True, 'right')
        samples = ' / '.join(str(r['total']) for r in bests[:3])+(' 等' if len(bests)>3 else '')
        text(580, cards_top+119, '样本 '+samples+' '+unit+(' *' if any(r['total']<30 for r in bests) else ''), 23)

    panel((48, chart_top, 1032, chart_bottom))
    text(76, chart_top+24, '终局结束天数分布', 31, bold=True)
    first_day = rows[0]['day'] if rows else min_day
    span = f'第 {first_day} 天'
    if last_day is not None and last_day > first_day:
        span = f'第 {first_day}–{last_day} 天'
    sample_label = '有效样本'
    text(76, chart_top+74, f'{span} · {sample_label} {valid_total:,} {unit}', 23, base.MUTED)
    legends = ('达到10胜', '未达10胜')
    for x, color, label in [(730, base.GREEN, legends[0]), (880, '#42536a', legends[1])]:
        draw.rounded_rectangle((x, chart_top+83, x+16, chart_top+99), fill=color, radius=3)
        text(x+26, chart_top+75, label, 20, base.MUTED)
    columns = ('结束天数', '10胜数', '10胜率')
    games_x, wins_x, bar_width = (585, 845, 260)
    headers = [(76, columns[0], 'left'), (238, '出场分布', 'left'),
               (games_x, '出场数', 'right'), (wins_x, columns[1], 'right'),
               (1004, columns[2], 'right')]
    headers.append((710, '占比', 'right'))
    for x, label, align in headers:
        text(x, chart_top+127, label, 22, base.MUTED, align=align)
    draw.line((76, chart_top+168, 1004, chart_top+168), fill=base.LINE)
    max_count = max((r['total'] for r in rows), default=1)
    for i, row in enumerate(rows):
        y = chart_top+180+i*50
        peak, best = row in peaks, row in bests
        if peak: panel((65, y-2, 1016, y+47), '#302b23', '#6a5940', 10)
        text(79, y+8, f"第 {row['day']} 天", 24, base.GOLD if peak else base.TEXT, peak)
        n, w = row['total'], row[wins_key]
        if 0<n<30: text(205,y+8,'*',23,base.MUTED)
        if n:
            length = max(3, round(bar_width*n/max_count))
            draw.rounded_rectangle((237,y+20,237+length,y+31),radius=5,fill='#42536a')
            good = round(length*w/n)
            if good: draw.rounded_rectangle((237,y+20,237+good,y+31),radius=5,fill=base.GREEN)
        text(games_x,y+8,n,24,base.GOLD if peak else base.TEXT,peak,'right')
        text(710,y+8,f'{n/valid_total:.1%}',24,base.GOLD if peak else base.MUTED,peak,'right')
        text(wins_x,y+8,w,24,align='right')
        if best: panel((881,y+3,1011,y+43),'#23443d','#426f60',9)
        text(1000,y+8,f'{w/n:.1%}' if n else '—',24,base.GREEN if best else base.TEXT,best,'right')
    if not rows: text(540,chart_top+182,'暂无有效天数样本',26,base.MUTED,align='center')
    text(76, chart_bottom-34, f'金色：出场最集中    绿色：{columns[2]}最高（并列均展示）', 20, base.MUTED)
    text(50,chart_bottom+26,'10胜率 = 达到10胜的对局数 ÷ 对应分组的出场数',23,base.MUTED)
    text(50,chart_bottom+66,'分布占比按第 10 天起结束的对局计算，顶部整体统计纳入全部样本。',22,base.MUTED)
    detail = '* 少于 30 局，样本较少。'
    if unknown['total']:
        detail += f" {unknown['total']:,} 局天数未知，计入顶部整体统计。"
    text(50,chart_bottom+106,detail,22,base.MUTED)
    text(50,chart_bottom+147,'统计于 '+queried_at.strftime('%Y-%m-%d %H:%M'),20,base.MUTED)
    text(1032,chart_bottom+147,'#bz winrate',20,base.GOLD,align='right')
    return _save(im, output)


def _save(im, output):
    if output is None:
        image = BytesIO()
        im.save(image, format='PNG')
        return image.getvalue()
    folder = Path(output); folder.mkdir(parents=True, exist_ok=True)
    target = folder/('winrate-'+uuid.uuid4().hex+'.png')
    im.save(target)
    return str(target.resolve())


def _daily(result, rows, base, font, wrap, queried_at, preview):
    names = result['card_names']
    title = ' + '.join(names)
    scope = result['scope']
    label = f"S{scope['season']} · {scope['phase']} 赛段"
    filters = list(result.get('filters', []))
    if scope.get('days'):
        filters.append(f"最近 {scope['days']} 天")
    if filters:
        label += ' · ' + ' · '.join(filters)
    title_lines = wrap(title, 984, 48)
    inline = font(48, True).getlength(title) + font(25, True).getlength(label) <= 940
    art_top = 213 + (len(title_lines)-1)*60 + (0 if inline else 39)
    top = art_top + 271
    bottom = top + 169 + max(1, len(rows))*49
    if bottom > 5850:
        raise ValueError('逐日天数过多，使用文字结果')
    im = Image.new('RGB', (1080, bottom+148), base.BG)
    draw = ImageDraw.Draw(im)

    def text(x, y, value, size=24, color=base.TEXT, bold=False, align='left'):
        draw.text((x, y), value, fill=color, font=font(size, bold),
                  anchor={'left': 'la', 'center': 'ma', 'right': 'ra'}[align])

    def panel(box, fill=base.PANEL, outline=base.LINE, radius=20):
        draw.rounded_rectangle(box, fill=fill, outline=outline, radius=radius)

    draw.rounded_rectangle((48, 39, 54, 65), radius=3, fill=base.GOLD)
    text(70, 34, '巴扎丘Bot  /  逐日胜率', 25, base.GOLD, True)
    text(1032, 36, '#bz winrate', 23, base.GOLD, align='right')
    for i, line in enumerate(title_lines):
        text(48, 83+i*60, line, 48, bold=True)
    text(1032, 101 if inline else art_top-92, label, 25, base.GOLD, True, 'right')
    times = base.time_range_label(scope).replace('数据时间：', '样本对局时间  ')
    text(50, art_top-51, times, 22, base.MUTED)
    panel((48, art_top, 1032, art_top+246))
    details = result.get('card_details', [])
    slot = min(275, 310//len(names)-12)
    for i, name in enumerate(names):
        info = details[i] if i < len(details) else {}
        x = 217 + (i-(len(names)-1)/2)*(slot+12)
        art = base.load_art(info.get('img', ''), info.get('size'), cache=base.CACHE)
        if art is None:
            text(x, art_top+110, '缺图' if slot < 100 else '卡图暂缺', 19, base.MUTED, align='center')
            continue
        art = art.convert('RGBA')
        art.thumbnail((slot, 190), Image.Resampling.LANCZOS)
        im.paste(art, (round(x-art.width/2), art_top+123-art.height//2), art)
    for x in (385, 704):
        draw.line((x, art_top+42, x, art_top+204), fill=base.LINE)
    n, w = result['total'], result['wins']
    text(545, art_top+41, '我方胜率', 26, base.MUTED, True, 'center')
    text(545, art_top+77, f'{w/n:.1%}' if n else '—', 64, bold=True, align='center')
    counts = f'{w:,} 胜 / {n:,} 场'
    text(545, art_top+172, counts, 22 if font(22).getlength(counts) < 300 else 19, align='center')
    text(863, art_top+41, '相对强势期', 26, base.MUTED, True, 'center')
    period = result.get('recommended')
    if period:
        span = f"第 {period['start']}–{period['end']} 天"
        text(863, art_top+86, span, 44 if font(44, True).getlength(span) < 294 else 34, base.GOLD, True, 'center')
        text(863, art_top+172, f"日均领先 {period['mean_delta']:.1f} 个百分点", 22, align='center')
    else:
        text(863, art_top+100, '暂无连续优势', 26, base.MUTED, align='center')

    panel((48, top, 1032, bottom))
    text(76, top+22, '我方逐日表现', 31, bold=True)
    valid = [row for row in rows if row.get('delta') is not None]
    best = max(valid, key=lambda row: row['delta'], default=None)
    if best and best['delta'] >= .05:
        caption = f"第 {best['day']} 天领先最多  +{best['delta']:.1f} 个百分点"
        text(1004, top+26, caption, 24, base.GREEN, True, 'right')
    else:
        best = None
    if not rows:
        text(540, top+120, '我方暂无出场记录', 25, base.MUTED, align='center')
    else:
        _daily_chart(draw, text, rows, best, top, base, len(names) > 1, period)
    text(50, bottom+22, '胜率差（百分点）按同一天、同英雄、同段位的未携带阵容对照。', 22, base.MUTED)
    text(50, bottom+60, '金线标出动态强势期，至少连续 3 天领先。* 样本不足', 21, base.MUTED)
    coverage = result['coverage']
    count = coverage['checked']
    summary = f'筛选范围内已校验 {count:,} 局' if filters else f"赛段覆盖 {count:,} / {coverage['phase_total']:,} 局"
    text(50, bottom+102, f"同步于 {queried_at:%Y-%m-%d %H:%M}  ·  {summary}", 20, base.MUTED)
    text(1032, bottom+102, '效果预览' if preview else '北京时间', 20, base.GOLD, align='right')
    return im


def _daily_chart(draw, text, rows, best, top, base, combo, period):
    bound = max(abs(row.get('delta') or 0) for row in rows)
    scale = max(20, 5*ceil(bound/5))
    comparison = '较同条件未带该组合' if combo else '较同条件未带该牌'
    for x, label, align in [(76, '游戏日', 'left'), (407, comparison, 'center'),
                            (675, '胜率差', 'right'), (856, '胜场 / 出场', 'right'), (1004, '胜率', 'right')]:
        text(x, top+80, label, 22, base.MUTED, align=align)
    for x, label in [(237, f'−{scale}'), (407, '0'), (577, f'+{scale}')]:
        text(x, top+115, label, 17, base.MUTED, align='center')
    draw.line((76, top+143, 1004, top+143), fill=base.LINE)
    for i, row in enumerate(rows):
        y = top+151+49*i
        n, w = row['total'], row['wins']
        if row is best:
            draw.rounded_rectangle((65, y-2, 1016, y+44), 10, fill='#1b3532', outline='#3c665e')
        if period and period['start'] <= row['day'] <= period['end']:
            draw.line((69, y, 69, y+43), fill=base.GOLD, width=4)
        text(79, y+5, f"第 {row['day']} 天", 24, bold=row is best)
        draw.line((237, y+22, 577, y+22), fill=base.LINE, width=2)
        draw.line((407, y+6, 407, y+38), fill='#647589', width=2)
        diff = row.get('delta')
        if diff is None:
            text(200, y+5, '*', 22, base.MUTED)
            text(675, y+5, '—', 24, base.MUTED, align='right')
        else:
            color = base.GREEN if diff > 0 else '#ff9f91'
            end = 407+round(diff*170/scale)
            if end != 407:
                draw.rounded_rectangle((min(407, end), y+14, max(407, end), y+30), 4, fill=color)
            text(675, y+5, f'{diff:+.1f}', 25, color, True, 'right')
        text(856, y+5, f'{w:,} / {n:,}', 22, align='right')
        text(1004, y+5, f'{w/n:.1%}', 24, align='right')
