"""Original Unity UI assets and measured rich text for offline card rendering."""
from dataclasses import dataclass, replace
from functools import lru_cache
import json
import math
from pathlib import Path
import re

from PIL import Image, ImageChops, ImageDraw, ImageFont

ROOT = Path(__file__).parent/'assets/native_ui'
SCALE = 2
TEXT, MUTED = '#ffcd92', '#d4b884'
NUMBER = re.compile(r'[-+]?\d+(?:\.\d+)?%?')


@lru_cache(maxsize=1)
def config():
    cfg = json.loads((ROOT/'config.json').read_text(encoding='utf-8'))
    cfg['body_face'] = cfg['bodyFaceInfo']
    cfg['hero_tint'] = cfg['heroTint']
    cfg['icon_colors'] = {v['icon']: v['color'] for v in cfg['attributes'].values() if v.get('icon')}
    number = cfg['number']
    glyphs = {g['m_Index']: g for g in number['glyphs']}
    number['characters'] = {chr(c['m_Unicode']): glyphs[c['m_GlyphIndex']] for c in number['characters']}
    number['material'] = dict(number['material']['m_SavedProperties']['m_Floats'])
    cfg['sprites']['number_atlas'] = {'file': number['atlas']}
    for name in ('main', 'active'):
        for child in cfg['layers'][name]['children']:
            child['sliced'] = child['type'] == 1
            child['tier_gradient'] = child['name'] == 'Main_Tier_Overlay'
    return cfg


@lru_cache(maxsize=128)
def sprite(name):
    return Image.open(ROOT/config()['sprites'][name]['file']).convert('RGBA')


@lru_cache(maxsize=32)
def font(size, title=False):
    return ImageFont.truetype(str(ROOT/config()['fonts']['title' if title else 'body']), round(size*SCALE))


@dataclass(frozen=True)
class Run:
    text: str
    color: str = TEXT
    icon: str = ''
    numeric: bool = False
    parts: tuple = ()
    spacing: float = -2

    def __iter__(self):
        return iter((self.text, self.color))


def runs(chunks, styles=(), spacing=-2):
    """Preserve merged quality groups and use verified placeholder icon metadata."""
    cfg = config()
    keywords = cfg['keywords']
    pattern = '('+'|'.join(re.escape(k) for k in sorted(keywords, key=len, reverse=True))+')'
    result, index, number_index = [], 0, 0
    while index < len(chunks):
        value, color = chunks[index]
        # A slash group represents one source placeholder across all qualities.
        if NUMBER.fullmatch(value) and index+1 < len(chunks) and chunks[index+1][0] == ' / ':
            group = [chunks[index]]
            index += 1
            while index+1 < len(chunks) and chunks[index][0] == ' / ':
                group.extend(chunks[index:index+2])
                index += 2
            icon = styles[number_index] if number_index < len(styles) else ''
            number_index += 1
            result.append(Run(''.join(t for t, _ in group), color, icon or '', bool(icon), tuple(group)))
            continue
        for part in re.split(r'([-+]?\d+(?:\.\d+)?%?)', value):
            if not part:
                continue
            if NUMBER.fullmatch(part):
                icon = styles[number_index] if number_index < len(styles) else ''
                number_index += 1
                tint = cfg['icon_colors'].get(icon, color)
                result.append(Run(part, tint, icon or '', bool(icon)))
            else:
                for word in re.split(pattern, part):
                    if not word:
                        continue
                    keyword = keywords.get(word)
                    result.append(Run(word, keyword['color'] if keyword else (TEXT if color == '#f0eee8' else color)))
        index += 1
    used = {r.icon for r in result if r.icon}
    for index, run in enumerate(result):
        keyword = keywords.get(run.text)
        icon = keyword.get('icon', '') if keyword else ''
        if icon and icon not in used and icon in cfg['icons']:
            result[index] = replace(run, icon=icon)
            used.add(icon)
    return [replace(run, spacing=spacing) for run in result]


def nine_slice(name, width, height, multiplier=1):
    image = sprite(name)
    left, bottom, right, top = config()['sprites'][name]['border']
    left, bottom, right, top = map(round, (left, bottom, right, top))
    scale = min(100/config()['sprites'][name]['ppu']/multiplier,
                width/max(1, left+right), height/max(1, top+bottom))
    dl, dr, dt, db = [round(n*scale*SCALE) for n in (left, right, top, bottom)]
    sx, sy = [0, left, image.width-right, image.width], [0, top, image.height-bottom, image.height]
    tx, ty = [0, dl, round(width*SCALE)-dr, round(width*SCALE)], [0, dt, round(height*SCALE)-db, round(height*SCALE)]
    result = Image.new('RGBA', (round(width*SCALE), round(height*SCALE)))
    for row in range(3):
        for col in range(3):
            w, h = tx[col+1]-tx[col], ty[row+1]-ty[row]
            if min(w, h, sx[col+1]-sx[col], sy[row+1]-sy[row]) <= 0:
                continue
            part = image.crop((sx[col], sy[row], sx[col+1], sy[row+1]))
            result.alpha_composite(part.resize((w, h), Image.Resampling.LANCZOS), (tx[col], ty[row]))
    return result


def tint_image(image, color):
    rgba = tuple(round(color[c]*255) for c in ('r', 'g', 'b', 'a'))
    return ImageChops.multiply(image, Image.new('RGBA', image.size, rgba))


def unity_rect(rect, parent):
    x, y, w, h = parent
    lo, hi, pivot = rect['m_AnchorMin'], rect['m_AnchorMax'], rect['m_Pivot']
    pos, delta = rect['m_AnchoredPosition'], rect['m_SizeDelta']
    rw, rh = w*(hi['x']-lo['x'])+delta['x'], h*(hi['y']-lo['y'])+delta['y']
    px = x+w*(lo['x']+(hi['x']-lo['x'])*pivot['x'])+pos['x']
    py = y+h*(1-lo['y']-(hi['y']-lo['y'])*pivot['y'])-pos['y']
    return px-rw*pivot['x'], py-rh*(1-pivot['y']), rw, rh


def background(width, height, quality, active=False):
    group = config()['layers']['active' if active else 'main']
    gx, gy, gw, gh = unity_rect(group['rect'], (0, 0, width, height))
    layer = Image.new('RGBA', (round(gw*SCALE), round(gh*SCALE)))
    for child in group['children']:
        name = f'Tooltip_{quality}_Gradient_TUI' if child.get('tier_gradient') else child['sprite']
        rect = child['rect']
        x, y, w, h = unity_rect(rect, (0, 0, gw, gh))
        if w <= 0 or h <= 0:
            continue
        piece = nine_slice(name, w, h, child['multiplier']) if child['sliced'] else sprite(name).resize((round(w*SCALE), round(h*SCALE)), Image.Resampling.LANCZOS)
        piece = tint_image(piece, child['color'])
        rotation = rect['m_LocalRotation']
        angle = math.degrees(2*math.atan2(rotation['z'], rotation['w']))
        if abs(angle) > .1:
            piece = piece.rotate(angle, resample=Image.Resampling.BICUBIC)
        if rect['m_LocalScale']['x'] < 0:
            piece = piece.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        if rect['m_LocalScale']['y'] < 0:
            piece = piece.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        layer.alpha_composite(piece, (round(x*SCALE), round(y*SCALE)))
    mask = nine_slice('Tooltip_Mask_TUI', gw, gh, group['multiplier']).getchannel('A')
    layer.putalpha(ImageChops.multiply(layer.getchannel('A'), mask))
    result = Image.new('RGBA', (round(width*SCALE), round(height*SCALE)))
    result.alpha_composite(layer, (round(gx*SCALE), round(gy*SCALE)))
    return result


def line_extents(row, size):
    """TMP face ascenders/descenders include the rich-size and baseline offset."""
    cfg = config()
    ascenders, descenders = [], []
    for run in row:
        if run.icon:
            face, factor, offset = cfg['body_face'], 1.45, -4
            ascenders.append(size*factor*face['m_AscentLine']/face['m_PointSize']+offset)
            descenders.append(-size*factor*face['m_DescentLine']/face['m_PointSize']-offset)
        if run.numeric:
            face, factor, offset = cfg['number']['face'], 1.45, -4
        else:
            face = cfg['cjkBodyFaceInfo'] if any(ord(ch) >= 0x2e80 for ch in run.text) else cfg['body_face']
            factor, offset = 1, 0
        ascenders.append(size*factor*face['m_AscentLine']/face['m_PointSize']+offset)
        descenders.append(-size*factor*face['m_DescentLine']/face['m_PointSize']-offset)
    return max(ascenders, default=size), max(descenders, default=size*.3)


def rich_metrics(rows, size, leading):
    ascent = line_extents(rows[0], size)[0] if rows else size
    height = max((ascent+i*leading+line_extents(row, size)[1] for i, row in enumerate(rows)), default=size)
    return ascent, height


@lru_cache(maxsize=256)
def text_image(value, size, color=TEXT, title=False, spacing=None):
    measure = Canvas(1)
    tile = Canvas(math.ceil(size*3), width=math.ceil(measure.measure(value, size, title, spacing)+size*2+8), background=None)
    tile.text(size/2, 0, value, size, color, title, spacing)
    bounds = tile.image.getbbox()
    return tile.image.crop(bounds) if bounds else Image.new('RGBA', (1, 1))


@lru_cache(maxsize=256)
def number_image(value, size, color='#fff8e8', unit='', unit_size=0, tracking=0):
    """Measure the complete visible label instead of fixing a baseline at all sizes."""
    measure = Canvas(1)
    gap = 5 if unit else 0
    advance = measure.number_width(value, size, tracking)
    unit_width = measure.measure(unit, unit_size) if unit else 0
    tile = Canvas(math.ceil(size*3+30), width=math.ceil(advance+gap+unit_width+size*2+30), background=None)
    x, baseline = size/2+5, size*1.6+5
    tile.number(x, baseline, value, size, color, tracking)
    if unit:
        for ch in unit:
            tile.draw.text((round((x+advance+gap)*SCALE), round(baseline*SCALE)), ch,
                           font=font(unit_size), fill='#fbe1b7', anchor='ls')
            advance += measure.measure(ch, unit_size)
    bounds = tile.image.getbbox()
    result = tile.image.crop(bounds) if bounds else Image.new('RGBA', (1, 1))
    result.info['baseline'] = baseline-bounds[1]/SCALE if bounds else 0
    return result


class Canvas:
    def __init__(self, height, font_path=None, *, width=1200, background='#211a11'):
        self.image = Image.new('RGBA', (round(width*SCALE), round(height*SCALE)), background)
        self.draw = ImageDraw.Draw(self.image)
        self.quality = 'Gold'

    def font(self, size):
        return font(size)

    def measure(self, value, size, title=False, spacing=None):
        spacing = (-1.5 if title else -2) if spacing is None else spacing
        return self.draw.textlength(value, font=font(size, title))/SCALE+len(value)*size*spacing*.01

    def text(self, x, y, value, size=39, color=TEXT, title=False, spacing=None):
        for ch in value:
            self.draw.text((round(x*SCALE), round(y*SCALE)), ch, font=font(size, title), fill=color)
            x += self.measure(ch, size, title, spacing)

    def line(self, points, color=None, width=1):
        (x, y), (right, _) = points
        quality = 'Bronze' if self.quality == 'Legendary' else self.quality
        self.asset(f'Tooltip_{quality}_Divider_TUI', (x, y-3, right-x, 7), sliced=False)

    def asset(self, name, rect, sliced=True, multiplier=1, preserve_aspect=False):
        x, y, w, h = rect
        if preserve_aspect:
            from PIL import ImageOps
            layer = ImageOps.contain(sprite(name), (round(w*SCALE), round(h*SCALE)), Image.Resampling.LANCZOS)
            x, y = x+(w-layer.width/SCALE)/2, y+(h-layer.height/SCALE)/2
        else:
            layer = nine_slice(name, w, h, multiplier) if sliced else sprite(name).resize((round(w*SCALE), round(h*SCALE)), Image.Resampling.LANCZOS)
        self.image.alpha_composite(layer, (round(x*SCALE), round(y*SCALE)))

    def frame(self, rect, active=False):
        x, y, right, bottom = rect
        self.image.alpha_composite(background(right-x, bottom-y, self.quality, active), (round(x*SCALE), round(y*SCALE)))
        name = f'Tooltip_{self.quality}_Frame_Active_TUI' if active else f'Tooltip_{self.quality}_Frame_Main_TUI'
        self.asset(name, (x, y, right-x, bottom-y), multiplier=3 if active else 1)

    def icon_scale(self, name, size):
        metrics = config()['icons'][name]['metrics']
        face = config()['body_face']
        return face['m_AscentLine']/metrics['m_Height']*(size*1.45/face['m_PointSize']*face['m_Scale'])

    def icon_width(self, name, size):
        return config()['icons'][name]['metrics']['m_HorizontalAdvance']*self.icon_scale(name, size)

    def number_width(self, value, size, tracking=0):
        numbers = config()['number']
        chars = numbers['characters']
        return sum(chars[ch]['m_Metrics']['m_HorizontalAdvance']*size/numbers['face']['m_PointSize']+tracking for ch in value)

    def run_width(self, run, size):
        icon_width = self.icon_width(run.icon, size) if run.icon else 0
        width = self.number_width(run.text, size*1.45, size*run.spacing*.01) if run.numeric else self.measure(run.text, size, spacing=run.spacing)
        return icon_width+width

    def number(self, x, baseline, value, size, color, tracking=0):
        cfg = config()['number']
        atlas = sprite('number_atlas').getchannel('A')
        material = cfg['material']
        ratio = material['_ScaleRatioA']
        face_edge = .5-material['_FaceDilate']*ratio*.5
        outline_edge = face_edge-material['_OutlineWidth']*ratio*.5
        for ch in value:
            glyph = cfg['characters'][ch]
            rect, metrics = glyph['m_GlyphRect'], glyph['m_Metrics']
            scale, padding = size/cfg['face']['m_PointSize'], 9
            if not rect['m_Width'] or not rect['m_Height']:
                x += metrics['m_HorizontalAdvance']*scale+tracking
                continue
            crop = atlas.crop((rect['m_X']-padding, atlas.height-rect['m_Y']-rect['m_Height']-padding,
                               rect['m_X']+rect['m_Width']+padding, atlas.height-rect['m_Y']+padding))
            crop = crop.resize((max(1, round(crop.width*scale*SCALE)), max(1, round(crop.height*scale*SCALE))), Image.Resampling.BICUBIC)
            def mask(edge):
                return crop.point(lambda v: max(0, min(255, round((v-edge*255)*24))))
            px = round((x+(metrics['m_HorizontalBearingX']-padding)*scale)*SCALE)
            py = round((baseline-(metrics['m_HorizontalBearingY']+padding)*scale)*SCALE)
            shadow = Image.new('RGBA', crop.size)
            shadow.putalpha(mask(outline_edge-material['_UnderlayDilate']*ratio*.5).point(lambda v: round(v*223/255)))
            dx = material['_UnderlayOffsetX']*material['_GradientScale']*ratio*scale*SCALE
            dy = -material['_UnderlayOffsetY']*material['_GradientScale']*ratio*scale*SCALE
            self.image.alpha_composite(shadow, (px+round(dx), py+round(dy)))
            outline = Image.new('RGBA', crop.size, '#000000')
            outline.putalpha(mask(outline_edge))
            self.image.alpha_composite(outline, (px, py))
            face = Image.new('RGBA', crop.size, color)
            face.putalpha(mask(face_edge))
            self.image.alpha_composite(face, (px, py))
            x += metrics['m_HorizontalAdvance']*scale+tracking

    def inline(self, x, y, row, size, baseline=None):
        baseline = y+size*config()['body_face']['m_AscentLine']/config()['body_face']['m_PointSize'] if baseline is None else baseline
        for run in row:
            if run.icon:
                icon = config()['icons'][run.icon]
                metrics, scale = icon['metrics'], self.icon_scale(run.icon, size)
                layer = Image.open(ROOT/icon['file']).convert('RGBA').resize(
                    (round(metrics['m_Width']*scale*SCALE), round(metrics['m_Height']*scale*SCALE)), Image.Resampling.LANCZOS)
                self.image.alpha_composite(layer, (round((x+metrics['m_HorizontalBearingX']*scale)*SCALE),
                                                  round((baseline+4-metrics['m_HorizontalBearingY']*scale)*SCALE)))
                x += self.icon_width(run.icon, size)
            if run.numeric:
                for value, color in run.parts or ((run.text, run.color),):
                    self.number(x, baseline+4, value, size*1.45, color, size*run.spacing*.01)
                    x += self.number_width(value, size*1.45, size*run.spacing*.01)
            else:
                for value, color in run.parts or ((run.text, run.color),):
                    for ch in value:
                        self.draw.text((round(x*SCALE), round(baseline*SCALE)), ch, font=font(size), fill=color, anchor='ls')
                        x += self.measure(ch, size, spacing=run.spacing)

    def rows(self, rows, x, y, size, leading, rich=False):
        baseline = y+rich_metrics(rows, size, leading)[0] if rich else None
        for row in rows:
            self.inline(x, y, row, size, baseline)
            y += leading
            if baseline is not None:
                baseline += leading

    def centered_image(self, layer, cx, cy, width=None, height=None):
        scale = min(1, (width*SCALE/layer.width) if width else 1, (height*SCALE/layer.height) if height else 1)
        if scale < 1:
            layer = layer.resize((max(1, round(layer.width*scale)), max(1, round(layer.height*scale))), Image.Resampling.LANCZOS)
        x, y = round(cx*SCALE-layer.width/2), round(cy*SCALE-layer.height/2)
        self.image.alpha_composite(layer, (x, y))
        return x/SCALE, y/SCALE, layer.width/SCALE, layer.height/SCALE

    def hero(self, name, x, y):
        file = config()['heroes'].get(name)
        if not file:
            return
        layer = Image.open(ROOT/file).convert('RGBA').resize((90*SCALE, 90*SCALE), Image.Resampling.LANCZOS)
        color = dict(zip(('r', 'g', 'b', 'a'), config()['hero_tint']))
        self.image.alpha_composite(tint_image(layer, color), (round(x*SCALE), round(y*SCALE)))
