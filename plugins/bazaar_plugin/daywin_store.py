"""Incremental, local PvP index. Chat requests only read committed snapshots."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from threading import Lock
import time
import zlib

from .query_budget import BoundedTTLCache, singleflight

ROOT = Path('/opt/qiubot/data')
SOURCE = ROOT / 'day_cards/day_cards.db'
INDEX = SOURCE.with_name('daywin_paired.db')
FINALS = ROOT / 'bazaar_runs.db'
STATS = BoundedTTLCache(128)
BASELINES = BoundedTTLCache(16)
BASELINE_LOCK = Lock()
MIN_SAMPLE = 30
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshot(version TEXT, received TEXT, source_id TEXT, last_row INTEGER);
CREATE TABLE IF NOT EXISTS runs(
    run_num INTEGER PRIMARY KEY, run_id TEXT UNIQUE, season INTEGER, phase TEXT,
    hero TEXT, rank TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS cards(id TEXT PRIMARY KEY, card_key INTEGER UNIQUE);
CREATE TABLE IF NOT EXISTS pending(run_num INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS battles(
    run_num INTEGER, day INTEGER, won INTEGER, PRIMARY KEY(run_num,day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS items(
    card_key INTEGER, run_num INTEGER, day INTEGER, side INTEGER, copies INTEGER, won INTEGER,
    PRIMARY KEY(card_key,run_num,day,side)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS coverage(season INTEGER, phase TEXT, total INTEGER, PRIMARY KEY(season,phase));
"""


def _readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=3)


def _utc(value):
    date = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return date.astimezone(timezone.utc).isoformat(timespec='microseconds')


def _index_run(db, row, keys):
    run_num, run_id, days, payload, season, phase, hero, rank, created, wins, losses = row
    if season is None or phase is None or not created:
        db.execute('INSERT OR IGNORE INTO pending VALUES(?)', (run_num,))
        return
    battles = json.loads(zlib.decompress(payload))
    if (len(battles) != days or sum(b[3] == 'win' for b in battles) != wins
            or sum(b[3] == 'loss' for b in battles) != losses):
        db.execute('INSERT OR IGNORE INTO pending VALUES(?)', (run_num,))
        return
    db.execute('DELETE FROM pending WHERE run_num=?', (run_num,))
    db.execute('INSERT INTO runs VALUES(?,?,?,?,?,?,?)',
               (run_num, run_id, season, phase, hero, rank, _utc(created)))
    for day, battle in enumerate(battles, 1):
        if battle[0] != day or battle[3] not in ('win', 'loss'):
            raise ValueError('逐日对战记录不连续')
        # Keep the two sides on the same sample, including mirror matches.
        if not battle[8] or len(battle) <= 10 or not battle[10]:
            continue
        won = int(battle[3] == 'win')
        db.execute('INSERT INTO battles VALUES(?,?,?)', (run_num, day, won))
        for side, board in enumerate((battle[8], battle[10])):
            copies = Counter(keys[item[0]] for item in board)
            db.executemany('INSERT INTO items VALUES(?,?,?,?,?,?)',
                           ((key, run_num, day, side, count, won ^ side)
                            for key, count in copies.items()))


SOURCE_ROWS = '''
    SELECT d.rowid,d.run_id,d.days,d.payload,f.season,f.phase,f.hero,
           f.player_rank,f.created_at,f.stat_wins,f.stat_losses
    FROM main.runs d LEFT JOIN finals.runs f ON d.run_id=f.id
'''


def refresh(source=SOURCE, finals=FINALS, index=INDEX):
    """Process only new rows from the append-only sync store, publishing atomically."""
    source = Path(source)
    if not source.is_file():
        return False
    with closing(_readonly(source)) as src, closing(sqlite3.connect(index, timeout=3)) as db:
        src.execute('ATTACH DATABASE ? AS finals', (Path(finals).resolve().as_uri() + '?mode=ro',))
        src.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA cache_size=-4096')
        db.executescript(SCHEMA)
        with db:
            db.execute('BEGIN IMMEDIATE')
            info = src.execute('SELECT snapshot,received,(SELECT max(rowid) FROM runs) '
                               'FROM sync_info WHERE id=1').fetchone()
            if not info:
                return False
            version, received, last = info
            stat = source.stat()
            identity = f'{stat.st_dev}:{stat.st_ino}'
            previous = db.execute('SELECT version,source_id,last_row FROM snapshot').fetchone()
            if previous and previous[:2] == (version, identity):
                return False
            cursor = previous[2] if previous and previous[1] == identity else 0
            if not cursor or cursor > (last or 0):
                for table in ('runs', 'items', 'battles', 'cards', 'pending'):
                    db.execute(f'DELETE FROM {table}')
                cursor = 0
            keys = dict(src.execute('SELECT id,key FROM cards'))
            db.executemany('INSERT OR IGNORE INTO cards VALUES(?,?)', keys.items())
            # Recheck only records whose terminal metadata was missing or inconsistent.
            for (run_num,) in db.execute('SELECT run_num FROM pending').fetchall():
                row = src.execute(SOURCE_ROWS+'WHERE d.rowid=?', (run_num,)).fetchone()
                if row is not None:
                    _index_run(db, row, keys)
            while cursor < (last or 0):
                batch = src.execute(SOURCE_ROWS+'WHERE d.rowid>? AND d.rowid<=? ORDER BY d.rowid LIMIT 256',
                                    (cursor, last)).fetchall()
                if not batch:
                    raise ValueError('逐日同步源已变化')
                for row in batch:
                    _index_run(db, row, keys)
                cursor = batch[-1][0]
            db.execute('DELETE FROM coverage')
            for season, phase in db.execute('SELECT DISTINCT season,phase FROM runs'):
                total = src.execute('SELECT count(*) FROM finals.runs WHERE season=? AND phase=?',
                                    (season, phase)).fetchone()[0]
                db.execute('INSERT INTO coverage VALUES(?,?,?)', (season, phase, total))
            db.execute('DELETE FROM snapshot')
            db.execute('INSERT INTO snapshot VALUES(?,?,?,?)', (version, received, identity, cursor))
    return True


class DaywinStore:
    def __init__(self, index=INDEX):
        self.db_path = Path(index)

    def query(self, groups, season, phase, *, hero=None, days=None, rank_filter='all'):
        if not self.db_path.is_file():
            raise ValueError('逐日数据正在准备中，请稍后再试。')
        with closing(_readonly(self.db_path)) as db:
            snapshot = db.execute('SELECT version,source_id FROM snapshot').fetchone()
        if not snapshot:
            raise ValueError('逐日数据正在准备中，请稍后再试。')
        requirements = tuple(sorted(tuple(sorted(set(group))) for group in groups))
        cutoff = None
        if days:
            now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
            try:
                cutoff = (now - timedelta(days=days)).isoformat(timespec='microseconds')
            except OverflowError as error:
                raise ValueError('请缩小 --days 的天数。') from error
        return self._query(snapshot, requirements, season, phase, hero, days, cutoff, rank_filter)

    @singleflight
    def _query(self, snapshot, groups, season, phase, hero, days, cutoff, rank_filter):
        cache_key = (str(self.db_path.resolve()), snapshot, groups, season, phase, hero, cutoff, rank_filter)
        cached = STATS.get(cache_key)
        if cached:
            return cached[0]
        with closing(_readonly(self.db_path)) as db:
            db.execute('BEGIN')
            version, received, identity = db.execute('SELECT version,received,source_id FROM snapshot').fetchone()
            coverage = db.execute('SELECT total FROM coverage WHERE season=? AND phase=?',
                                  (season, phase)).fetchone()
            if not coverage:
                raise ValueError('当前赛段暂无逐日数据。')
            where = ['r.season=?', 'r.phase=?']
            params = [season, phase]
            if hero:
                where.append('r.hero=?')
                params.append(hero)
            if rank_filter == 'legendary':
                where.append("r.rank='Legendary'")
            if cutoff:
                where.append('r.created_at>=?')
                params.append(cutoff)
            condition = ' AND '.join(where)
            count, start, end = db.execute('SELECT count(*),min(created_at),max(created_at) '
                                           'FROM runs r WHERE '+condition, params).fetchone()
            scope_key = (str(self.db_path.resolve()), version, identity, condition, tuple(params))
            matched = _match(db, groups, condition, params)
            baseline = _baseline(db, scope_key, condition, params, cutoff) if matched else {}
            rows = _summarize(matched, baseline)
            result = {
                'day_battles': rows,
                'recommended': _recommended_days(rows),
                'total': sum(row['total'] for row in rows), 'wins': sum(row['wins'] for row in rows),
                'scope': dict(season=season, phase=phase, days=days, start_at=start, end_at=end),
                'coverage': dict(checked=count, phase_total=coverage[0]),
                'snapshot': version, 'received': received,
            }
        if (version, identity) == snapshot:
            STATS[cache_key] = (result, time.time() + (60 if days else 7200))
        return result


def _baseline(db, key, condition, params, cutoff):
    # Different item queries can share the same scope and snapshot.
    with BASELINE_LOCK:
        cached = BASELINES.get(key)
        if cached:
            return cached[0]
        rows = db.execute(f'''SELECT b.day,r.hero,r.rank,count(*),sum(b.won)
            FROM battles b JOIN runs r ON r.run_num=b.run_num
            WHERE {condition} GROUP BY b.day,r.hero,r.rank''', params)
        counts = {(day, hero, rank): (n, w) for day, hero, rank, n, w in rows}
        BASELINES[key] = (counts, time.time() + (60 if cutoff else 7200))
        return counts


def _match(db, groups, condition, params):
    """Match the entire combination on the player's board on the same day."""
    queries, values = [], []
    for group, required in Counter(groups).items():
        if not group:
            return []
        marks = ','.join('?' for _ in group)
        sql = f'''SELECT run_num,day,won FROM items WHERE side=0 AND card_key IN
                  (SELECT card_key FROM cards WHERE id IN ({marks}))'''
        values.extend(group)
        if len(group) == 1:
            sql += ' AND copies>=?'
        else:
            sql += ' GROUP BY run_num,day HAVING sum(copies)>=?'
        values.append(required)
        queries.append(sql)
    candidates = ' INTERSECT '.join(queries)
    return db.execute(f'''SELECT b.day,r.hero,r.rank,count(*),sum(b.won)
        FROM ({candidates}) b JOIN runs r ON r.run_num=b.run_num
        WHERE {condition} GROUP BY b.day,r.hero,r.rank ORDER BY b.day''', [*values, *params]).fetchall()


def _recommended_days(rows):
    """Maximize the cumulative lead above half the best three-day average."""
    leads = {row['day']: row['delta'] for row in rows
             if row['delta'] is not None and row['delta'] > 0}
    windows = {day: leads[day] + leads[day+1] + leads[day+2]
               for day in leads if day+1 in leads and day+2 in leads}
    if not windows:
        return None
    baseline = max(windows.values()) / 6
    best_score = 0
    period = None
    # Missing, negative and undersampled days break a run. A positive dip
    # can stay inside it if the surrounding days make up the shortfall.
    for start in windows:
        day = start
        total = 0
        while day in leads:
            total += leads[day]
            length = day-start+1
            score = total - length*baseline
            if length >= 3 and score > best_score:
                best_score = score
                period = dict(start=start, end=day, mean_delta=total/length)
            day += 1
    return period


def _summarize(matched, baseline):
    daily = defaultdict(Counter)
    for day, hero, rank, total, wins in matched:
        row = daily[day]
        row['total'] += total
        row['wins'] += wins
        games, victories = baseline[day, hero, rank]
        controls = games - total
        if controls >= MIN_SAMPLE:
            row['comparable'] += total
            row['matched_wins'] += wins
            # Weight each control rate by the number of matching appearances.
            row['expected'] += total * (victories - wins) / controls
    rows = []
    for day, row in sorted(daily.items()):
        n = row['comparable']
        delta = None
        if n >= MIN_SAMPLE and 10*n >= 9*row['total']:
            delta = 100 * (row['matched_wins'] - row['expected']) / n
        rows.append(dict(day=day, total=row['total'], wins=row['wins'], delta=delta))
    return rows
