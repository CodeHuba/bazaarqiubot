"""Stage recommendations. Read committed PvP snapshots, never scan runs on a chat request."""
import asyncio
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import sqlite3
import zlib

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / 'data/day_cards'
CATALOG = Path(__file__).parent / 'cache/card_images.json'
TOP_N = 5
LABELS = ('前期', '中期', '后期', '大后期')
DAYS = ('第 1–3 天', '第 4–7 天', '第 8–12 天', '第 13 天起')
CST = timezone(timedelta(hours=8))
DB = 'stage-board-v1.db'


def stage(day):
    return 0 if day <= 3 else 1 if day <= 7 else 2 if day <= 12 else 3


def owned(catalog, hero):
    owner = 'Hero8' if hero == 'The Dragons' else hero
    return {cid for cid, item in catalog.items() if item and item.get('type') == 'Item'
            and owner in (item.get('heroes') or ())}


def accumulate(counts, days, allowed):
    """Each cell counts appearances, wins and first appearances in distinct runs."""
    prior = 0
    seen = set()
    for day, row in enumerate(days, 1):
        if row[0] != day or row[3] not in ('win', 'loss'):
            raise ValueError('Invalid PvP day')
        win = int(row[3] == 'win')
        board = {item[0] for item in row[8]} & allowed
        board.add('')  # Denominator includes games without any eligible items.
        for cid in board:
            key = stage(day), cid
            cell = counts[day, prior, cid]
            cell[0] += 1
            cell[1] += win
            cell[2] += key not in seen
            seen.add(key)
        prior += win


def summarize(counts, catalog):
    games = [0] * 4
    stats = defaultdict(lambda: [0, 0, 0, 0, 0.0])
    for (day, prior, cid), (n, w, runs) in counts.items():
        s = stage(day)
        if not cid:
            games[s] += n
            continue
        total, wins, _ = counts[day, prior, '']
        record = stats[cid, s]
        record[0] += n
        record[1] += runs
        if total - n >= 20:
            record[2] += n
            record[3] += w
            # Standardize the unexposed group to the day/score mix of the exposed group.
            record[4] += n * (wins - w) / (total - n)
    cards = {}
    for (cid, s), (n, runs, used, won, expected) in stats.items():
        card = catalog[cid]
        entry = cards.setdefault(cid, dict(name=card['name'], art=card.get('artLarge'),
                                           size=card.get('size'), stages=[None]*4))
        if runs >= 100 and n*100 >= games[s] and used*100 >= n*95:
            entry['stages'][s] = dict(used=used, n=n, runs=runs, rate=100*won/used,
                                      baseline=100*expected/used, delta=100*(won-expected)/used)
    return dict(games=games, cards=cards, top=rank_cards(cards), top_limit=TOP_N)


def rank_cards(cards):
    top = []
    for s in range(4):
        rows = {cid: c['stages'][s] for cid, c in cards.items()
                if c['stages'][s] and c['stages'][s]['delta'] > 0}
        top.append(sorted(rows, key=lambda k: (-rows[k]['delta'], -rows[k]['n'], k))[:TOP_N])
    return top


def readonly(path):
    return Path(path).resolve().as_uri() + '?mode=ro'


def refresh(folder, catalog_path, season, phase, heroes):
    """Publish all heroes atomically. The paired index admits only score-verified runs."""
    source, paired = folder/'day_cards.db', folder/'daywin_paired.db'
    if not all(path.is_file() for path in (source, paired, catalog_path)):
        return False
    with closing(sqlite3.connect(folder/DB, timeout=4, uri=True)) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA cache_size=-4096')
        db.execute('ATTACH DATABASE ? AS idx', (readonly(paired),))
        db.execute('ATTACH DATABASE ? AS src', (readonly(source),))
        db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(scope TEXT, version TEXT);
            CREATE TABLE IF NOT EXISTS done(num INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS reports(hero TEXT PRIMARY KEY, tally BLOB, report TEXT);
        """)
        with db:
            db.execute('BEGIN')
            snap = db.execute('SELECT version,received,source_id,last_row FROM idx.snapshot').fetchone()
            sync = db.execute('SELECT snapshot FROM src.sync_info WHERE id=1').fetchone()
            if not snap or not sync or snap[0] != sync[0]:
                return False
            version, received, identity, last = snap
            stat = catalog_path.stat()
            scope = json.dumps([season, phase, identity, stat.st_mtime_ns, stat.st_size])
            old = db.execute('SELECT scope,version FROM meta').fetchone()
            if old == (scope, version):
                return False
            if not old or old[0] != scope or (db.execute('SELECT max(num) FROM done').fetchone()[0] or 0) > (last or 0):
                db.execute('DELETE FROM done')
                db.execute('DELETE FROM reports')
            catalog = json.loads(catalog_path.read_text(encoding='utf-8-sig'))
            catalog = catalog.get('cards', catalog)
            for hero, zh in heroes.items():
                allowed = owned(catalog, hero)
                if not allowed:
                    raise ValueError('Missing hero in item catalog: '+hero)
                counts = defaultdict(lambda: [0, 0, 0])
                previous = db.execute('SELECT tally FROM reports WHERE hero=?', (hero,)).fetchone()
                runs = 0
                if previous:
                    runs, cells = json.loads(zlib.decompress(previous[0]))
                    counts.update({(d, b, c): values for d, b, c, values in cells})
                # Take pending runs too, even if they arrived below the last row number.
                pending = db.execute("""SELECT r.run_num FROM idx.runs r
                    WHERE r.season=? AND r.phase=? AND r.hero=?
                    AND NOT EXISTS (SELECT 1 FROM done WHERE num=r.run_num)""",
                    (season, phase, hero)).fetchall()
                for (num,) in pending:
                    row = db.execute("""SELECT s.payload FROM src.runs s JOIN idx.runs r
                        ON r.run_num=s.rowid AND r.run_id=s.run_id WHERE s.rowid=?""", (num,)).fetchone()
                    if not row:
                        raise ValueError('PvP index and sync store differ')
                    accumulate(counts, json.loads(zlib.decompress(row[0])), allowed)
                db.executemany('INSERT INTO done VALUES(?)', pending)
                runs += len(pending)
                report = summarize(counts, catalog)
                report.update(hero=hero, zh=zh, runs=runs, phase=phase, season=season, received=received)
                tally = json.dumps([runs, [[*k, v] for k, v in counts.items()]]).encode()
                db.execute('INSERT OR REPLACE INTO reports VALUES(?,?,?)',
                           (hero, zlib.compress(tally, 1), json.dumps(report, ensure_ascii=False)))
            db.execute('DELETE FROM meta')
            db.execute('INSERT INTO meta VALUES(?,?)', (scope, version))
    return True


async def maintain():
    from .data_client import CURRENT_PHASE, RUNS_SEASON_ID
    from .runs_query import HERO_EN_TO_ZH
    while True:
        try:
            if await asyncio.to_thread(refresh, DATA, CATALOG, RUNS_SEASON_ID, CURRENT_PHASE, HERO_EN_TO_ZH):
                logging.info('阶段榜已更新')
        except Exception:
            logging.exception('阶段榜更新失败，保留上次结果')
        await asyncio.sleep(90)


def read_reports(folder, season, phase, hero=None):
    with closing(sqlite3.connect(readonly(folder/DB), uri=True, timeout=2)) as db:
        sql = 'SELECT report FROM reports' + (' WHERE hero=?' if hero else '')
        rows = db.execute(sql, (hero,) if hero else ())
        reports = []
        for raw, in rows:
            r = json.loads(raw)
            if r['season'] != season or r['phase'] != phase or not r['runs']:
                continue
            # Older snapshots keep the full card statistics but store only three ranks.
            if r.get('top_limit') != TOP_N:
                r.update(top=rank_cards(r['cards']), top_limit=TOP_N)
            reports.append(r)
        return reports


def stamp(report):
    return datetime.fromisoformat(report['received'].replace('Z', '+00:00')).astimezone(CST).strftime('%m-%d %H:%M')


def query(arg, single=False):
    from .data_client import CURRENT_PHASE, RUNS_SEASON_ID
    from .runs_query import HERO_EN_TO_ZH, HERO_ZH_TO_EN

    name = ' '.join(arg.split())
    hero = HERO_ZH_TO_EN.get(name) or next((h for h in HERO_EN_TO_ZH if h.lower() == name.lower()), None)
    if single and not name:
        raise ValueError('用法：#bz 阶段 <本家卡名>，例如 #bz 阶段 管风琴')
    if not single and not hero:
        raise ValueError('用法：#bz 阶段榜 <职业>，例如 #bz 阶段榜 双龙\n支持：'+'、'.join(HERO_EN_TO_ZH.values()))
    reports = read_reports(DATA, RUNS_SEASON_ID, CURRENT_PHASE, None if single else hero)
    if not reports:
        return None, None
    if not single:
        return reports[0], None
    hits = [(r, cid) for r in reports for cid, item in r['cards'].items() if item['name'] == name]
    if not hits:
        raise ValueError('未找到该本家装备的阶段数据，请使用完整中文卡名，例如 #bz 阶段 管风琴。')
    if len(hits) > 1:
        raise ValueError('该卡有多个职业或版本，请分别查职业榜：'+'、'.join(sorted({r['zh'] for r, _ in hits})))
    return hits[0]


def format_text(report, cid=None):
    cards = report['cards']
    title = cards[cid]['name'] if cid else f'本家卡 TOP {TOP_N}'
    lines = [f"{report['zh']} · {title}（带卡与不带卡的胜率差）"]
    for s, label in enumerate(LABELS):
        entries = []
        for key in ([cid] if cid else report['top'][s]):
            item = cards[key]
            row = item['stages'][s]
            if not row:
                continue
            prefix = f"带 {row['rate']:.1f}% / 不带 {row['baseline']:.1f}% " if cid else item['name']+' '
            entries.append(prefix+f"{row['delta']:+.1f}%")
        lines.append(label+' '+DAYS[s]+'　'+('、'.join(entries) or '暂无达标数据'))
    lines.append(f"同职业、同日、同战绩对比 · {stamp(report)} 同步")
    return '\n'.join(lines)


async def handle(plugin, arg, event, single=False):
    try:
        from bot_query_analytics import mark
    except ModuleNotFoundError as error:
        if error.name != 'bot_query_analytics':
            raise

        def mark(*args, **kwargs):
            pass

    try:
        report, cid = await asyncio.to_thread(query, arg, single)
    except ValueError as error:
        mark('invalid')
        return str(error)
    except Exception:
        logging.exception('阶段数据读取失败')
        mark('error')
        return '阶段数据暂时无法读取，请稍后再试。'
    if not report:
        mark('empty')
        return '当前赛段暂无可用的逐日对战数据。'
    available = any(report['cards'][cid]['stages'] if cid else report['top'])
    mark('success' if available else 'empty', params={'hero': report['hero']})
    fallback = format_text(report, cid)
    if event is None or not available:
        return fallback
    try:
        from .stage_image import prepare
        if not hasattr(plugin, '_stage_slots'):
            plugin._stage_slots = asyncio.Semaphore(1)
        async with plugin._stage_slots:
            image = await asyncio.to_thread(prepare, report, cid)
        api = plugin._image_api()
        if getattr(event, 'message_type', None) == 'private':
            result = await api.post_private_msg(user_id=event.user_id, image=image)
        else:
            result = await api.post_group_msg(group_id=event.group_id, image=image)
        if isinstance(result, dict) and (result.get('status') in ('failed', 'error')
                                         or result.get('retcode', 0) not in (0, '0', None)):
            mark(degraded=True)
            return fallback
    except Exception:
        logging.exception('阶段榜图片回复失败')
        mark(degraded=True)
        return fallback
    return None
