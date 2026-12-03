"""Draw and render a character's affectionate line for the group command."""

from collections import OrderedDict
from dataclasses import dataclass, field
from functools import lru_cache
from io import BytesIO
import json
from pathlib import Path
import random
import re
from threading import Lock

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .help_image import ART, CLOSING, fit_quote, font


VOICES = Path(__file__).with_name('npc_spouse_lines.json')
CARD_SIZE = (760, 699)
# The fixed-size template uses the native Diamond portrait frame and Gold tooltip.
TEMPLATE = ART.parent / 'npc_spouse' / 'card_template.png'
MAX_DRAW_HISTORIES = 1024


@dataclass
class DrawHistory:
    last_art: str = ''
    quotes: dict[str, list[str]] = field(default_factory=dict)


_history: OrderedDict[str, DrawHistory] = OrderedDict()
_history_lock = Lock()


@lru_cache(maxsize=1)
def npc_pool():
    return tuple(json.loads(VOICES.read_text(encoding='utf-8')))


def draw_npc(user_id):
    pool = npc_pool()
    key = str(user_id)
    with _history_lock:
        history = _history.get(key)
        if history is None:
            history = _history[key] = DrawHistory()
            if len(_history) > MAX_DRAW_HISTORIES:
                _history.popitem(last=False)
        _history.move_to_end(key)

        candidates = [npc for npc in pool if npc['art'] != history.last_art]
        npc = random.choice(candidates or pool)
        art = npc['art']
        seen = history.quotes.setdefault(art, [])
        unseen = [quote for quote in npc['quotes'] if quote not in seen]
        if not unseen:
            unseen = [quote for quote in npc['quotes'] if quote != seen[-1]] or npc['quotes']
            seen.clear()
        quote = random.choice(unseen)
        seen.append(quote)
        history.last_art = art
    return npc['name'], art, quote


def layout_quote(quote):
    line = f'「{quote}」'
    pauses = [pause.end() for pause in re.finditer(r'[，。！？：；…]+', line)
              if line[pause.end()] not in CLOSING]
    for size in (34, 32, 30):
        measure = font(size).getlength
        if measure(line) <= 620:
            return size, [line]

        candidates = []
        for pause in pauses:
            first, second = line[:pause], line[pause:]
            first_width, second_width = measure(first), measure(second)
            if max(first_width, second_width) <= 620:
                candidates.append((abs(first_width - second_width), first, second))
        if candidates:
            _, first, second = min(candidates)
            return size, [first, second]
    return fit_quote(line)


@lru_cache(maxsize=1)
def card_template():
    with Image.open(TEMPLATE) as image:
        return image.convert('RGB')


@lru_cache(maxsize=1)
def title_font():
    for path in (ART.parent / 'native_ui/fonts/NotoSerifSC-SemiBold.ttf',
                 Path('/usr/share/fonts/opentype/noto/NotoSerifCJK-SemiBold.ttc'),
                 Path('C:/Windows/Fonts/simsun.ttc')):
        if path.is_file():
            return ImageFont.truetype(path, 54)
    return font(54, True)


def render_card(name, art, quote):
    card = card_template().copy()
    center = CARD_SIZE[0] // 2
    draw = ImageDraw.Draw(card)

    with Image.open(ART / art) as image:
        portrait = image.convert('RGBA')
    portrait = ImageOps.contain(portrait.crop(portrait.getbbox()), (372, 345), Image.Resampling.LANCZOS)
    card.paste(portrait, (center - portrait.width // 2, 398 - portrait.height), portrait)

    draw.text((center, 501), name, font=title_font(), fill='#ffe4b7', anchor='mm')
    size, lines = layout_quote(quote)
    draw.multiline_text((center, 602), '\n'.join(lines), font=font(size), fill='#ffcd92',
                        spacing=11, align='center', anchor='mm')

    output = BytesIO()
    card.save(output, format='PNG')
    return output.getvalue()
