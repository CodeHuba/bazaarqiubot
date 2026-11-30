"""Shared typography, layout and atomic PNG output for QQ player reports."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile

from PIL import Image, ImageDraw, ImageFont

WIDTH, PAD = 1080, 52
BG, TEXT, MUTED, LINE = '#fbf9f4', '#252e32', '#5f6a6e', '#dedfd7'
GOLD, SCORE = '#a5722c', '#187864'
GAIN, LOSS = '#146851', '#a1463e'
GAIN_BG, LOSS_BG = '#e7f1eb', '#f6eae7'
CB_GAIN, CB_LOSS = '#075f91', '#885314'
CB_GAIN_BG, CB_LOSS_BG = '#e5eff7', '#f6eddf'


def _font_path(bold=False):
    candidates = [
        os.getenv('PLAYER_REPORT_FONT', ''),
        'C:/Windows/Fonts/msyhbd.ttc' if bold else 'C:/Windows/Fonts/msyh.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc' if bold else
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
    ]
    for path in candidates:
        if path and Path(path).is_file():
            return path
    raise OSError('未找到中文字体，请配置 PLAYER_REPORT_FONT')


def actual_season(season_id):
    if season_id is not None:
        return season_id
    from .data_client import CURRENT_SEASON_ID
    return CURRENT_SEASON_ID


class Report:
    def __init__(self, height):
        self.image = Image.new('RGB', (WIDTH, height), BG)
        self.draw = ImageDraw.Draw(self.image)
        self.fonts = {}
        self.draw.rounded_rectangle((PAD, 0, WIDTH-PAD, 8), radius=4, fill=GOLD)

    def font(self, size, bold=False):
        key = (size, bold)
        if key not in self.fonts:
            self.fonts[key] = ImageFont.truetype(_font_path(bold), size)
        return self.fonts[key]

    def text(self, x, y, value, size=28, color=TEXT, bold=False, align='left'):
        anchor = {'left': 'lt', 'right': 'rt', 'center': 'mt'}[align]
        self.draw.text((round(x), round(y)), str(value), font=self.font(size, bold), fill=color, anchor=anchor)

    def measure(self, value, size=28, bold=False):
        return self.draw.textlength(str(value), font=self.font(size, bold))

    def wrap(self, value, width, size=44):
        lines, line = [], ''
        for char in str(value):
            if line and self.measure(line+char, size, True) > width:
                lines.append(line)
                line = ''
            line += char
        return lines + [line]

    def header(self, username, subtitle, season):
        self.text(PAD, 42, '巴扎丘Bot / 玩家战报', 23, MUTED)
        lines = self.wrap(username, 720)
        for index, line in enumerate(lines):
            self.text(PAD, 91+index*56, line, 44, bold=True)
        self.text(WIDTH-PAD, 55, f'S{season}', 40, align='right')
        self.text(WIDTH-PAD, 115, subtitle, 25, MUTED, align='right')
        bottom = 180+56*(len(lines)-1)
        self.rule(bottom)
        return bottom

    def rule(self, y):
        self.draw.line((PAD, y, WIDTH-PAD, y), fill=LINE, width=2)

    def footer(self, y, timestamp, page=None, hint=None):
        self.rule(y)
        self.text(PAD, y+25, f'数据截至 {timestamp[:16]}', 24, MUTED)
        if page:
            self.text(WIDTH-PAD, y+25, page, 24, MUTED, align='right')
        if hint:
            self.text(PAD, y+69, hint, 23, MUTED)
        return y+(118 if hint else 80)


def save_report(report, height, directory, kind, username, identity):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    fingerprint = hashlib.sha256(json.dumps(
        ['player-report-1', username, identity], ensure_ascii=False, sort_keys=True,
    ).encode('utf-8')).hexdigest()[:24]
    target = directory / f'{kind}_{fingerprint}.png'
    fd, temporary = tempfile.mkstemp(prefix='.player-report-', suffix='.png', dir=directory)
    os.close(fd)
    try:
        report.image.crop((0, 0, WIDTH, height)).save(temporary, format='PNG')
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)
    path = target.resolve().as_posix()
    if path.startswith('/mnt/') and len(path) > 7 and path[6] == '/':
        return path[5].upper()+':\\'+path[7:].replace('/', '\\')
    return str(target.resolve())
