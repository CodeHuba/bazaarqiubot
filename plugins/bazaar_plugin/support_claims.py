"""Private claims for WeChat sponsorships awaiting manual payment verification."""
from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
import logging
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import unicodedata

from .support_invite import JOIN


DATABASE = Path(__file__).resolve().parents[2] / 'data/support_claims.sqlite3'
QQ_NUMBER = re.compile(r'[1-9][0-9]{4,11}')
CLAIM_NUMBER = re.compile(r'[1-9][0-9]{0,8}')
ADMIN_ACTIONS = {'待核对', '确认', '驳回', '结案'}
STATUS = {'pending': '待核对', 'sending': '发送中', 'uncertain': '发送结果待核实', 'sent': '已送出', 'rejected': '未通过'}
LOG = logging.getLogger(__name__)


@contextmanager
def database():
    try:
        fd = os.open(DATABASE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    with closing(sqlite3.connect(DATABASE, timeout=5)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute('''
            CREATE TABLE IF NOT EXISTS claims (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                group_id INTEGER NOT NULL,
                supporter_id TEXT NOT NULL,
                supporter_key TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending','sending','uncertain','sent','rejected')),
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (user_id, group_id, supporter_key)
            )
        ''')
        yield conn


def register(user_id, group_id, supporter_id):
    key = unicodedata.normalize('NFKC', supporter_id).casefold()
    with database() as conn:
        conn.execute('''
            INSERT INTO claims (user_id, group_id, supporter_id, supporter_key)
            VALUES (?, ?, ?, ?) ON CONFLICT(user_id, group_id, supporter_key) DO NOTHING
        ''', (user_id, group_id, supporter_id, key))
        return conn.execute('''
            SELECT id, status FROM claims WHERE user_id = ? AND group_id = ? AND supporter_key = ?
        ''', (user_id, group_id, key)).fetchone()


def pending(after):
    with database() as conn:
        return conn.execute('''
            SELECT * FROM claims WHERE id > ? AND status IN ('pending','sending','uncertain')
            ORDER BY id LIMIT 12
        ''', (after,)).fetchall()


def claim(number):
    with database() as conn:
        return conn.execute('SELECT * FROM claims WHERE id = ?', (number,)).fetchone()


def transition(number, previous, target):
    with database() as conn:
        return conn.execute('''
            UPDATE claims SET status = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = ?
        ''', (target, number, previous)).rowcount == 1


def close_uncertain(number):
    with database() as conn:
        return conn.execute('''
            UPDATE claims SET status = 'sent', updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND (status = 'uncertain' OR
                (status = 'sending' AND updated_at < datetime('now', '-3 minutes')))
        ''', (number,)).rowcount == 1


async def is_group_member(api, group_id, user_id):
    try:
        response = await asyncio.wait_for(api.async_callback('/get_group_member_info', {
            'group_id': group_id, 'user_id': user_id, 'no_cache': True,
        }), timeout=10)
        data = response.get('data') or {}
        return (response.get('retcode') == 0 and int(data.get('group_id', 0)) == group_id
                and int(data.get('user_id', 0)) == user_id)
    except Exception:
        LOG.warning('无法核验赞赏登记的群成员身份', exc_info=True)
        return False


async def register_claim(plugin, arg, event):
    parts = arg.split(maxsplit=1)
    if len(parts) != 2 or not QQ_NUMBER.fullmatch(parts[0]):
        return f'用法：{JOIN}'
    supporter_id = parts[1]
    if len(supporter_id) > 40 or any(unicodedata.category(ch).startswith('C') for ch in supporter_id) or '[CQ:' in supporter_id:
        return '请填写 1 到 40 个可见字符的赞赏备注 ID。'
    group_id, user_id = int(parts[0]), int(event.user_id)
    if not await is_group_member(plugin._image_api(), group_id, user_id):
        return '暂时无法确认你在这个群内，请核对群号，并确认丘Bot也在群里。'
    row = await asyncio.to_thread(register, user_id, group_id, supporter_id)
    status = STATUS[row['status']]
    message = f'赞赏登记 #{row["id"]} · {status}。'
    if row['status'] == 'pending':
        message += '核对后，专属感谢海报会发到你填写的群里。'
    return message


def build_thanks(row):
    from .qq_images import upload_value
    from .support_thanks import Request, render_poster

    request = Request(row['group_id'], row['supporter_id'], '')
    with TemporaryDirectory(prefix='qiubot-support-') as directory:
        return upload_value(render_poster(request, directory=directory))


async def confirm_claim(plugin, number):
    row = await asyncio.to_thread(claim, number)
    if row is None or row['status'] != 'pending':
        return '找不到待核对的这笔登记，或它已经处理。'
    if not await asyncio.to_thread(transition, number, 'pending', 'sending'):
        return '这笔登记正在处理。'
    api = plugin._image_api()
    try:
        if not await is_group_member(api, row['group_id'], row['user_id']):
            await asyncio.to_thread(transition, number, 'sending', 'pending')
            return '暂时无法核验申请人仍在目标群，登记保留待核对。'
        image = await asyncio.to_thread(build_thanks, row)
    except Exception:
        LOG.exception('赞赏感谢海报生成失败')
        await asyncio.to_thread(transition, number, 'sending', 'pending')
        return '感谢海报暂时无法生成，登记保留待核对。'

    try:
        receipt = await asyncio.wait_for(
            api.post_group_msg(group_id=row['group_id'], at=row['user_id'], image=image), timeout=35,
        )
        if not isinstance(receipt, (str, int)) or not receipt or str(receipt) == '0':
            raise RuntimeError('QQ 群消息未返回有效回执')
    except Exception:
        LOG.exception('赞赏感谢海报发送未确认')
        await asyncio.to_thread(transition, number, 'sending', 'uncertain')
        return f'登记 #{number} 发送结果待核实。请先查看目标群，确认已收到后使用 #bz 支持 结案 {number}。'

    await asyncio.to_thread(transition, number, 'sending', 'sent')
    return f'登记 #{number} 的 NPC 感谢海报已发送至 QQ 群 {row["group_id"]}。'


async def handle_claim(plugin, arg, event):
    if event.message_type != 'private':
        return f'赞赏后请私聊丘Bot，发送 {JOIN}。'

    parts = arg.split(maxsplit=1)
    action = parts[0]
    value = parts[1].strip() if len(parts) == 2 else ''
    if action == '登记':
        return await register_claim(plugin, value, event)
    if action not in ADMIN_ACTIONS or not plugin._is_bot_admin(event):
        return f'赞赏后可私聊发送 {JOIN}。'

    if action == '待核对':
        if value and not CLAIM_NUMBER.fullmatch(value):
            return '用法：#bz 支持 待核对 [从哪个编号之后查看]'
        rows = await asyncio.to_thread(pending, int(value or 0))
        if not rows:
            return '没有待核对的赞赏登记。'
        lines = ['请先核对微信赞赏记录。']
        for row in rows:
            lines.append(f'#{row["id"]} · {STATUS[row["status"]]} · 群 {row["group_id"]} · ID {row["supporter_id"]}')
        lines.append(f'下一页：#bz 支持 待核对 {rows[-1]["id"]}')
        await event.reply('\n'.join(lines))
        return None

    if not CLAIM_NUMBER.fullmatch(value):
        return f'用法：#bz 支持 {action} <登记编号>'
    number = int(value)
    if action == '确认':
        return await confirm_claim(plugin, number)
    if action == '驳回':
        ok = await asyncio.to_thread(transition, number, 'pending', 'rejected')
        return f'登记 #{number} 已驳回。' if ok else '找不到可驳回的登记。'
    ok = await asyncio.to_thread(close_uncertain, number)
    return f'登记 #{number} 已标记为送达。' if ok else '这笔登记当前不能结案。'
