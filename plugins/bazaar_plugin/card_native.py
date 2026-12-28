"""Native-style encyclopedia cards, with measured text and lossless pagination."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import math
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from PIL import Image, ImageChops, ImageDraw, ImageOps, PngImagePlugin
from .qq_images import LABEL, MARKER, MARKER_KEY
from .native_ui import (Canvas, Run, runs, config, TEXT, rich_metrics, line_extents,
                        number_image, text_image, nine_slice, sprite, tint_image, ROOT)

VERSION = 'native-atlas-1'
WIDTH, SCALE = 1200, 2
CARD_LEFT, CARD_RIGHT = 360, 1107
ENCHANT_LEFT, ENCHANT_RIGHT = 48, WIDTH-48
ENCHANT_TEXT_X = ENCHANT_LEFT+40
ENCHANT_TEXT_WIDTH = WIDTH-2*ENCHANT_TEXT_X
CREAM, MUTED, GOLD = TEXT, '#d4b884', '#fbe1b7'


def wrap(canvas, chunks, width, size, *, keep_quality_groups=False):
    """Keep icons, their values, and slash-separated quality values together."""
    if chunks and not isinstance(chunks[0], Run):
        chunks = [Run(text, color) for text, color in chunks]
    groups = []
    for run in chunks:
        if run.parts and keep_quality_groups and canvas.run_width(run, size) <= width:
            groups.append(run)
        elif run.parts:
            for index in range(0, len(run.parts), 2):
                part = run.parts[index:index+2]
                groups.append(replace(run, text=''.join(t for t, _ in part), parts=part,
                                      icon=run.icon if index == 0 else ''))
        elif run.icon or run.numeric or run.text in config()['keywords']:
            groups.append(run)
        else:
            groups.extend(replace(run, text=token) for token in re.findall(r'[-+]?\d+(?:\.\d+)?%?|[^\d]', run.text))
    rows, current, used = [], [], 0
    for index, run in enumerate(groups):
        if run.text == '\n':
            rows.append(current)
            current, used = [], 0
            continue
        length = canvas.run_width(run, size)
        reserve = 0
        if index+1 < len(groups) and groups[index+1].text == '秒' and re.search(r'\d$', run.text):
            reserve = canvas.run_width(groups[index+1], size)
        if current and used+length+reserve > width:
            rows.append(current)
            current, used = [], 0
        current.append(run)
        used += length
    if current or not rows:
        rows.append(current)
    return rows


def effect_styles(effect):
    prefix = effect.get('condition', '')
    return [None]*len(re.findall(r'\d+(?:\.\d+)?', prefix))+effect.get('nativeNumberStyles', [])


def native_effects(document):
    """The game appends intrinsic Multicast to active effects, without a bullet."""
    variants = document['variants']
    values = [next((a['value'] for a in variant['attributes'] if a['key']=='Multicast'), '1') for variant in variants]
    try:
        enabled = any(float(value)>1 for value in values)
    except (TypeError,ValueError):
        enabled = False
    template = config()['labels']['multicast']['template']
    result = []
    for variant,value in zip(variants,values):
        # Quest rewards can be Active but are not the card's starting effects.
        effects = [e for e in variant['effects'] if not e.get('quest')]
        active = [e for e in effects if e.get('type') == 'Active' and e.get('source') != 'native-multicast']
        if enabled:
            active.append({'text':template.replace('{Multicast}',str(value)), 'type':'Active',
                           'source':'native-multicast', 'attribute':'Multicast', 'nativeNumberStyles':['Multicast']})
        result.append(active+[e for e in effects if e.get('type')!='Active'])
    return result, enabled


def quest_blocks(variants, canvas, sheet):
    """Keep native group/entry order across qualities, independent of reward type."""
    groups = {}
    for index, variant in enumerate(variants):
        for effect in variant['effects']:
            quest = effect.get('quest')
            if not quest:
                continue
            group = groups.setdefault(quest['group'], {})
            entry = group.setdefault(quest['entry'], {'meta': quest})
            column = entry.setdefault(quest['role'], [[] for _ in variants])
            column[index].append({**effect, 'condition': quest.get('condition', '')})

    def lines(column, width, size, spacing):
        merged = sheet._segments(column, [v['quality'] for v in variants])
        if merged is None:
            items = [([(v['qualityLabel']+'：'+sheet.effect_text(e), sheet.TEXT)], e)
                     for v, effects in zip(variants, column) for e in effects]
        else:
            items = [(chunks, e) for (_, chunks), e in zip(merged, column[0])]
        return [row for chunks, e in items for row in wrap(
            canvas, runs(chunks, effect_styles(e), spacing), width, size, keep_quality_groups=True)]

    for group in groups.values():
        # Tooltip_QuestGroup is 687 wide with 2 px padding on each side.
        cursor, entries, rows = 9.17, [], []
        for entry in group.values():
            quest = entry['meta']
            goal = lines(entry['goal'], 522, 36, -1) if 'goal' in entry else [[Run('暂无任务目标', MUTED)]]
            reward = lines(entry['reward'], 618, 39, -2) if 'reward' in entry else []
            if entries:
                cursor += 42  # Room for the localized OR between expanded hover texts.
            goal_height = max(73.64, rich_metrics(goal, 36, 45)[1]+24.6)
            reward_height = rich_metrics(reward, 39, 48.75)[1]+16 if reward else 0
            entries.append(dict(top=cursor, goal=goal, reward=reward, goal_height=goal_height,
                                reward_height=reward_height, target=quest['target'], icon=quest['icon']))
            cursor += goal_height+reward_height
            rows.extend(goal)
            rows.extend(reward)
        yield dict(area='body', effect_type='Quest', rows=rows, entries=entries, height=cursor)


def fit_active_line(canvas, content, size, width):
    """Fit upgraded numbers as one phrase, falling back to normal wrapping for prose."""
    if not any(r.parts for r in content) or any('\n' in r.text for r in content):
        return content, size
    compact = [replace(r, text=r.text.replace(' / ', '/'),
                       parts=tuple((t.strip(), color) for t, color in r.parts)) if r.parts else r
               for r in content]
    for runs_to_fit, minimum in ((content, 32), (compact, 30)):
        for candidate in range(size, minimum-1, -1):
            if sum(canvas.run_width(r, candidate) for r in runs_to_fit) <= width:
                return runs_to_fit, candidate
    return content, size


def content_blocks(document, canvas, sheet):
    variants = document['variants']
    qualities = [v['quality'] for v in variants]
    effects, _ = native_effects(document)
    quests = list(quest_blocks(variants, canvas, sheet))
    if document['cardId'] == '719c5db8-85ff-41ca-8494-25741c8c5f1d':
        # Its third ability pays twice TempoCost; the official placeholder
        # supplies the number while omitting the Tempo unit.
        effects = deepcopy(effects)
        for group in effects:
            if len(group) > 2:
                group[2]['text'] = re.sub(r'^(\d+)：', r'\1节奏：', group[2]['text'])
    merged = sheet._segments(effects, qualities)
    cooldown = next((r for r in document['comparison'] if r['label'] == '冷却'), None)
    rows = merged if merged is not None else [
        (effect.get('type'), [(variant['qualityLabel']+'：'+sheet.effect_text(effect), sheet.TEXT)])
        for variant, group in zip(variants,effects) for effect in group]
    source_effects = effects[0] if merged is not None else [e for group in effects for e in group]
    layout = config()['layout']
    size = layout['bodySize']
    leading = size*(layout['bodyLineHeightEm']+layout['bodyLineSpacing']*.01)
    ammo = ammo_data(document, canvas)
    active_clock = cooldown if any(row[0] == 'Active' for row in rows) else None
    groups = []
    for (kind, chunks), effect in zip(rows, source_effects):
        kind = 'Active' if kind == 'Active' else 'Passive'
        styled = runs(chunks, effect_styles(effect))
        if groups and groups[-1][0] == kind:
            groups[-1][1].append((styled, effect.get('attribute')))
        else:
            groups.append((kind, [(styled, effect.get('attribute'))]))
    blocks = []
    for kind, descriptions in groups:
        active = kind == 'Active'
        setting = layout['active' if active else 'passive']
        left, right, top, bottom = setting['padding']
        if active and not active_clock:
            left = setting['paddingNoClock']
        if active and ammo:
            right = max(right, 14+ammo['width']/2+9)
        if not active:
            left += setting['textMargin'][0]
            right += setting['textMargin'][1]
        x, width = CARD_LEFT+left, layout['width']-left-right
        if not active:
            combined = []
            for chunks, _ in descriptions:
                if combined:
                    combined.append(Run('\n'))
                combined.extend(chunks)
            descriptions = [(combined, None)]
        cursor, placed = top, []
        for chunks, attribute in descriptions:
            content = [replace(run, spacing=setting['characterSpacing']) for run in chunks]
            line_size = size
            if active:
                content, line_size = fit_active_line(canvas, content, size, width)
            lines = wrap(canvas, content, width, line_size, keep_quality_groups=True)
            if active and placed:
                cursor += setting['spacing']
            text_top = cursor+(setting['textMarginTop'] if active else 0)
            text_height = rich_metrics(lines, line_size, leading)[1]
            placed.append(dict(rows=lines, size=line_size, x=x, top=text_top, height=text_height, leading=leading,
                               bullet=active and attribute!='Multicast', attribute=attribute))
            cursor = text_top+text_height+(setting['textMarginBottom'] if active else 0)
        height = max(setting.get('minHeight',0),cursor+bottom)
        if active and len(placed) == 1 and placed[0]['size'] < size:
            placed[0]['top'] = (height-placed[0]['height'])/2
        blocks.append(dict(area='body',effect_type=kind,rows=[row for segment in placed for row in segment['rows']],
                           segments=placed,x=x,size=size,leading=leading,height=height,
                           clock=active_clock if active else None,ammo=ammo if active else None))
    if quests:
        quests[-1]['height'] += 35
        blocks.extend(quests)
    if not blocks:
        blocks.append(dict(area='body', effect_type='Passive', rows=[[Run('暂无效果资料', MUTED)]],
                           x=410, size=size, leading=leading, height=150))

    meta = [('适用英雄', [(sheet.hero_label(document), CREAM)]),
            ('隐藏标签', [(' · '.join(document.get('hiddenTags') or []) or '无', CREAM)])]
    for label, chunks in meta:
        lines = wrap(canvas, chunks, 850, 32)
        blocks.append(dict(area='meta', label=label, rows=lines, x=248, size=32, leading=45, height=len(lines)*45+29))

    for enchant in document['enchants']:
        if hasattr(sheet, '_enchant_rows'):
            descriptions = sheet._enchant_rows(enchant)
        else:
            descriptions = [[(sheet.QUALITY_LABELS.get(g['quality'], '')+'：'+sheet.effect_text(e), sheet.TEXT)]
                            for g in enchant['groups'] for key in ('effects', 'changes') for e in g[key]]
        if not descriptions:
            descriptions = [[('暂无附魔效果资料', MUTED)]]
        if enchant.get('hiddenTags'):
            descriptions.append([('新增隐藏标签：'+' · '.join(enchant['hiddenTags']), sheet.TEXT)])
        lines = []
        for chunks in descriptions:
            styles = []
            text = ''.join(t for t, _ in chunks).removeprefix('原有效果变更：')
            for key in ('effects', 'changes'):
                groups = enchant['groups']
                if len({len(g[key]) for g in groups}) == 1:
                    for corresponding in zip(*(g[key] for g in groups)):
                        combined = sheet._segments([[e] for e in corresponding], [g['quality'] for g in groups])
                        if combined is not None and ''.join(t for t, _ in combined[0][1]) == text:
                            styles = effect_styles(corresponding[0])
                for group in groups:
                    for e in group[key]:
                        if sheet.QUALITY_LABELS.get(group['quality'], '')+'：'+sheet.effect_text(e) == text:
                            styles = effect_styles(e)
            lines.extend(wrap(canvas, runs(chunks, styles), ENCHANT_TEXT_WIDTH, 34, keep_quality_groups=True))
        blocks.append(dict(area='enchant', label=enchant['label']+'附魔', rows=lines, x=ENCHANT_TEXT_X, size=34,
                           color=sheet.ENCHANT_COLORS.get(enchant.get('value'), GOLD),
                           leading=54, height=len(lines)*54+100))
    if document['showEnchants'] and not document['enchants']:
        blocks.append(dict(area='enchant', label='附魔', rows=[[Run('该卡牌没有可用附魔', MUTED)]],
                           x=ENCHANT_TEXT_X, size=34, leading=54, height=154))
    return blocks


def header_height(document):
    layout = config()['layout']['header']
    title_face = config()['cjkTitleFaceInfo']
    title_height = (title_face['m_AscentLine']-title_face['m_DescentLine'])/title_face['m_PointSize']*layout['fontSize']+layout['marginTop']
    content_height = max(90 if any(h in config()['heroes'] for h in document['heroes']) else 0, title_height)
    return content_height+layout['padding'][2]+layout['padding'][3]


def plan(document, canvas, sheet):
    layout = config()['layout']
    tag = layout['tags']
    labels = [('技能' if document['type'] == 'Skill' else {'Small':'小型','Medium':'中型','Large':'大型'}.get(document['size'], document['size'])), *document['tags']]
    if document.get('selectedEnchantment'):
        labels.append(document['selectedEnchantment']+'附魔')
    start = CARD_LEFT+tag['centerX']-tag['width']/2
    tabs, x, y = [], start, 94
    face = config()['cjkBodyFaceInfo']
    tag_height = (face['m_AscentLine']-face['m_DescentLine'])/face['m_PointSize']*tag['fontSize']+sum(tag['padding'][2:])
    for label in labels:
        lines = wrap(canvas, [Run(label, spacing=0)], tag['width']-32, tag['fontSize'])
        for row in lines:
            text = ''.join(run.text for run in row)
            width = canvas.measure(text, tag['fontSize'], spacing=0)+sum(tag['padding'][:2])
            if x+width > start+tag['width']+.01 and x > start:
                x, y = start, y+tag_height+tag['spacing']
            tabs.append((x,y,width,text))
            x += width+tag['spacing']
    header = y+tag_height+tag['bottom']
    content_top = header+header_height(document)+layout['mainSpacing']
    # Grow each image to fit its content. Only the enchantment list starts a new page.
    pages, bottom, previous = [[]], content_top, ''
    for block in content_blocks(document, canvas, sheet):
        area = block['area']
        gap = 0
        if area == 'enchant' and previous != 'enchant':
            pages.append([])
            bottom = content_top
        elif area == 'meta' and previous != 'meta':
            bottom = max(bottom, header+308 if document['type'] == 'Skill' else 610)
            gap = 44
        elif block.get('effect_type') == 'Quest':
            gap = 2 if pages[-1] and pages[-1][-1].get('effect_type') == 'Quest' else 12
        elif area == previous == 'body':
            gap = layout['mainSpacing']
        pages[-1].append({**block, 'y': bottom+gap})
        bottom += gap+block['height']
        previous = area
    return tabs, header, pages


def ammo_data(document, canvas):
    values = [next((a['value'] for a in variant['attributes'] if a['key']=='AmmoMax'), '-') for variant in document['variants']]
    def positive(value):
        try:
            return float(value)>0
        except (TypeError,ValueError):
            return False
    if not any(positive(value) for value in values):
        return None
    value = values[0] if len(set(values))==1 else '/'.join(values)
    setting = config()['layout']['ammo']
    size = setting['numberSize']
    while size > 16 and canvas.number_width(value, size, size*setting['characterSpacing']*.01)+13>174:
        size -= 1
    width = min(174, max(setting['size'][0], canvas.number_width(value, size, size*setting['characterSpacing']*.01)+13))
    return {'values':values,'text':value,'width':width,'size':size,'height':setting['size'][1]}


def draw_atlas(canvas, title, page, total):
    # The atlas backdrop and its edge shading sit underneath the tooltip layers.
    bg = tint_image(sprite('Atlas_Common_BG_Center_TUI'), dict(r=.48, g=.61, b=.88, a=1))
    shade = tint_image(sprite('Atlas_Page_Overlay_Darken_BlurredEdges_TUI'), dict(r=.06, g=.03, b=.02, a=.78))
    bg.alpha_composite(shade.resize(bg.size, Image.Resampling.BILINEAR))
    canvas.image.paste(bg.resize(canvas.image.size, Image.Resampling.BILINEAR))
    label = text_image(title, 37, GOLD, title=True)
    canvas.centered_image(label, WIDTH/2, 46)
    width = (WIDTH-label.width/SCALE)/2-110
    line = nine_slice('Atlas_Common_Divider_02_TUI', width, 40, 1.45)
    line = tint_image(line, dict(r=.91, g=.67, b=.35, a=.85))
    canvas.centered_image(line, 84+width/2, 46)
    canvas.centered_image(line, WIDTH-84-width/2, 46)
    if total > 1:
        canvas.centered_image(text_image(f'{page}/{total}', 23, MUTED), WIDTH-43, 46)


def draw_art(canvas, art, document, quality, has_clock, header, bottom):
    size = document['size'] if document['type'] == 'Item' else 'Skill'
    frame = f'Card_PreviewFrame_{quality}_{size}_TUI'
    if size == 'Skill':
        # All five sprites have a circular opening of ~304 source pixels.
        # Their outer spikes extend by different amounts, especially on Silver.
        scale = .68
        side = round(326*scale*SCALE)
        cx, cy = CARD_LEFT/2, header+min(215, max(154, (bottom-header)/2))
        if art is not None:
            layer = ImageOps.fit(art.convert('RGBA'), (side, side), Image.Resampling.LANCZOS)
            mask = Image.new('L', layer.size)
            ImageDraw.Draw(mask).ellipse((0, 0, side-1, side-1), fill=255)
            layer.putalpha(ImageChops.multiply(layer.getchannel('A'), mask))
            canvas.centered_image(layer, cx, cy)
        else:
            canvas.centered_image(text_image('图片暂缺', 28, MUTED), cx, cy)
        w, h = (v*scale for v in sprite(frame).size)
        canvas.asset(frame, (cx-w/2, cy-h/2, w, h), sliced=False)
        return
    width, height = {'Small': (212, 424), 'Large': (285, 190)}.get(size, (270, 270))
    # Leave the clock its full width, preserving the native 1:2, 1:1 or 3:2 art.
    cx = CARD_LEFT/2
    if has_clock:
        clock = config()['layout']['clock']
        cx = (CARD_LEFT+clock['centerX']-clock['width']/2+20)/2
        scale = min(1, (2*cx-70)/width)
        width, height = width*scale, height*scale
    x, y = cx-width/2, 385-height/2
    canvas.asset('Atlas_Cards_Item_Box_TUI', (x-23, y-25, width+46, height+50))
    if art is None:
        canvas.text(x+20, y+height/2-20, '图片暂缺', 28, MUTED)
    else:
        layer = ImageOps.contain(art.convert('RGBA'), (round(width*SCALE), round(height*SCALE)), Image.Resampling.LANCZOS)
        canvas.image.alpha_composite(layer, (round((x+width/2)*SCALE-layer.width/2), round((y+height/2)*SCALE-layer.height/2)))
    canvas.asset(frame, (x-13, y-15, width+26, height+30), sliced=False)


def draw_clock(canvas, clock, y, variants=None, height=180):
    setting = config()['layout']['clock']
    cx = 360+setting['centerX']
    cy = y+height/2+setting['centerY']
    canvas.asset(f'Tooltip_{canvas.quality}_Clock_TUI',
                 (cx-setting['width']/2,cy-setting['height']/2,setting['width'],setting['height']),
                 sliced=False,preserve_aspect=True)
    values = [v.removesuffix('秒') for v in clock['values']]
    value = values[0] if len(set(values)) == 1 else '/'.join(values)
    size = setting['numberSize']
    unit_size = setting['unitSize']
    while size > 12:
        tracking = size*setting['characterSpacing']*.01
        unit_size = max(11, setting['unitSize']*size/setting['numberSize'])
        width = canvas.number_width(value,size,tracking)+5+canvas.measure('秒',unit_size)
        if width <= setting['safeWidth']:
            break
        size -= 1
    layer = number_image(value,size,unit='秒',unit_size=unit_size,tracking=tracking)
    return canvas.centered_image(layer,cx+setting['discX'],cy+setting['discY'],setting['safeWidth'],setting['safeHeight'])


def draw_ammo(canvas, ammo, y):
    setting = config()['layout']['ammo']
    width, height = ammo['width'], ammo['height']
    cx = 1107+setting['anchor'][0]
    top = y+setting['anchor'][1]-height/2
    canvas.asset(setting['frame'],(cx-width/2,top,width,height))
    content_cx = cx+(setting['padding'][0]-setting['padding'][1])/2
    icon_size = setting['iconSize']
    canvas.asset(setting['icon'],(content_cx-icon_size/2,top,icon_size,icon_size),sliced=False,preserve_aspect=True)
    layer = number_image(ammo['text'],ammo['size'],setting['numberColor'],tracking=ammo['size']*setting['characterSpacing']*.01)
    face = config()['number']['face']
    baseline = top+icon_size+setting['numberHeight']/2+ammo['size']*(face['m_AscentLine']+face['m_DescentLine'])/face['m_PointSize']/2
    return canvas.centered_image(layer,content_cx,baseline-layer.info['baseline']+layer.height/SCALE/2)


def draw_quest_group(canvas, block):
    """Initial catalog state, with the hover reward expanded for a static image."""
    x, y, width = CARD_LEFT+32, block['y'], 683
    tint = dict(r=154/255, g=105/255, b=45/255, a=1)
    divider = nine_slice('Tooltip_Quest_Divider_TUI', width, 9.17, 2.18)
    canvas.centered_image(tint_image(divider, tint), x+width/2, y+4.585)
    vertical = tint_image(sprite('Tooltip_Quest_DividerVertical_TUI'), tint)
    for i, entry in enumerate(block['entries']):
        top = y+entry['top']
        if i:
            cy = top-21
            canvas.asset('Tooltip_Quest_DividerOperator_TUI', (x+width/2-100, cy-6.25, 200, 12.5),
                         sliced=False, preserve_aspect=True)
            label = text_image(config()['labels']['questOr']['template'], 36, '#9a692d', spacing=0)
            canvas.centered_image(label, x+width/2, cy)
        canvas.rows(entry['goal'], x+16, top+9.6, 36, 45, rich=True)
        criteria, cy = x+width-135, top+entry['goal_height']/2
        if entry['target'] is not None:
            canvas.centered_image(number_image('0', 42, CREAM), criteria+23, cy-10)
            canvas.centered_image(number_image('/'+str(entry['target']), 20, '#bf8137'), criteria+23, cy+18)
        canvas.centered_image(vertical, criteria+66.6, cy)
        icon = config()['icons'].get(entry['icon'])
        if icon:
            with Image.open(ROOT/icon['file']) as image:
                layer = ImageOps.contain(image.convert('RGBA'), (47*SCALE, 54*SCALE), Image.Resampling.LANCZOS)
            canvas.centered_image(layer, criteria+105.5, cy)
        else:
            canvas.asset('Tooltip_Quest_Lock', (criteria+82, cy-27, 47, 54), sliced=False, preserve_aspect=True)
        if entry['reward']:
            reward_y = top+entry['goal_height']
            canvas.asset('Tooltip_Quest_Frame_TUI', (x, reward_y, width, entry['reward_height']), multiplier=1.3)
            line_center = reward_y+4+sum(line_extents(entry['reward'][0], 39))/2
            canvas.asset('Tooltip_Quest_Lock', (x+11, line_center-22.5, 39, 45), sliced=False, preserve_aspect=True)
            canvas.rows(entry['reward'], x+64, reward_y+4, 39, 48.75, rich=True)


def render_native(document, output, cache=None):
    from . import card_sheet as sheet
    measure = Canvas(1)
    tabs, header, pages = plan(document, measure, sheet)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    fingerprint = hashlib.sha256((VERSION+config()['content_hash']+json.dumps(document, ensure_ascii=False, sort_keys=True)).encode()).hexdigest()[:24]
    targets = [output/f'{fingerprint}-native-{i+1}.png' for i in range(len(pages))]
    art = sheet.load_art(document['art'], document['size'] if document['type'] == 'Item' else None,
                         **({'cache': cache} if cache is not None else {}))
    if art is not None and all(p.is_file() for p in targets):
        return [str(p.resolve()) for p in targets]
    quality = document['selectedQuality'] or document['startingQuality']
    for page_index, (blocks, target) in enumerate(zip(pages, targets)):
        # The enchantment page has no card art, so use both margins for the tooltip.
        enchant_page = blocks[0]['area'] == 'enchant'
        left, right = (ENCHANT_LEFT, ENCHANT_RIGHT) if enchant_page else (CARD_LEFT, CARD_RIGHT)
        inset = 22 if enchant_page else 0
        height = math.ceil(max(blocks[-1]['y']+blocks[-1]['height']+inset+80, 720 if page_index == 0 else 0))
        canvas = Canvas(height)
        canvas.quality = quality
        title = '附魔一览' if enchant_page else ('技能图鉴' if document['type'] == 'Skill' else '物品图鉴')
        draw_atlas(canvas, title, page_index+1, len(pages))
        layout = config()['layout']
        tag = layout['tags']
        tag_height = (config()['cjkBodyFaceInfo']['m_AscentLine']-config()['cjkBodyFaceInfo']['m_DescentLine'])/config()['cjkBodyFaceInfo']['m_PointSize']*tag['fontSize']+sum(tag['padding'][2:])
        for x, y, width, label in tabs:
            x += left-CARD_LEFT
            canvas.asset(f'Tooltip_{quality}_Tag_TUI', (x,y,width,tag_height))
            color = config()['keywords'].get(label,{}).get('color',tag['color'])
            canvas.centered_image(text_image(label,tag['fontSize'],color,spacing=0),x+width/2,y+tag_height/2)
        body = [b for b in blocks if b['area'] != 'meta']
        heading_height = header_height(document)
        content_top = header+heading_height+layout['mainSpacing']
        bottom = max([b['y']+b['height'] for b in body]+[content_top])
        canvas.frame((left,header,right,bottom+inset))
        heroes = [h for h in document['heroes'] if h in config()['heroes']][:3]
        title_width = right-left-60-48-(len(heroes)*90+20 if heroes else 0)
        title_size = layout['header']['fontSize']
        while title_size > layout['header']['fontSizeMin'] and canvas.measure(document['name'],title_size,title=True)>title_width:
            title_size -= 1
        title_layer = text_image(document['name'],title_size,GOLD,title=True)
        # Left aligned horizontally, native middle alignment vertically.
        canvas.centered_image(title_layer,left+60+title_layer.width/SCALE/2,
                              header+18+(heading_height-18-23+layout['header']['marginTop'])/2,
                              width=title_width)
        for i, hero in enumerate(heroes):
            canvas.hero(hero,right-48-(i+1)*90,header+18)
        if page_index == 0:
            draw_art(canvas, art, document, quality, any(b.get('clock') for b in body), header, bottom)
        for index, block in enumerate(body):
            y = block['y']
            kind = block.get('effect_type',block['area'])
            if kind == 'Quest':
                draw_quest_group(canvas, block)
                continue
            if kind == 'Active':
                canvas.frame((left,y,right,y+block['height']),active=True)
            elif block['area'] == 'enchant':
                border = nine_slice('Tooltip_EnchantBox_01_TUI', right-left-40, block['height']-10, 2)
                canvas.centered_image(tint_image(border, dict(r=.85, g=.58, b=.29, a=.6)),
                                      (left+right)/2, y+block['height']/2)
            else:
                canvas.line([(left+5,y),(right-5,y)])
            if block.get('clock'):
                draw_clock(canvas,block['clock'],y,document['variants'],block['height'])
            if block['area'] == 'enchant':
                canvas.text(block['x'], y+16, block['label'], 32, block.get('color', GOLD), title=True)
            if block.get('segments'):
                for segment in block['segments']:
                    text_y = y+segment['top']
                    if segment['bullet']:
                        line_height = sum(line_extents(segment['rows'][0],segment['size']))
                        canvas.asset('Tooltip_Arrow_TUI',(segment['x']-53,text_y+line_height/2-13,34,26),sliced=False)
                    canvas.rows(segment['rows'],segment['x'],text_y,segment['size'],segment['leading'],rich=True)
            else:
                canvas.rows(block['rows'],block['x'],y+(72 if block['area']=='enchant' else 35),block['size'],block['leading'])
            if block.get('ammo'):
                draw_ammo(canvas,block['ammo'],y)
        metadata = [b for b in blocks if b['area'] == 'meta']
        if metadata:
            canvas.frame((47, metadata[0]['y'], 1107, metadata[-1]['y']+metadata[-1]['height']))
            for index, block in enumerate(metadata):
                if index:
                    canvas.line([(54, block['y']), (1100, block['y'])])
                cy = block['y']+block['height']/2
                canvas.centered_image(text_image(block['label'], 28, MUTED), 145, cy)
                _, h = rich_metrics(block['rows'], block['size'], block['leading'])
                canvas.rows(block['rows'], block['x'], cy-h/2, block['size'], block['leading'], rich=True)
        canvas.text(48, height-50, LABEL, 24, '#a18e68')
        fd, filename = tempfile.mkstemp(dir=output, suffix='.png')
        os.close(fd)
        try:
            info = PngImagePlugin.PngInfo()
            info.add_text(MARKER_KEY, MARKER)
            canvas.image.convert('RGB').resize((WIDTH, height), Image.Resampling.LANCZOS).save(filename, pnginfo=info)
            Path(filename).replace(target)
        finally:
            Path(filename).unlink(missing_ok=True)
    return [str(p.resolve()) for p in targets]
