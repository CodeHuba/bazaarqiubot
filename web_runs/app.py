"""
BazaarDB Runs 查询 Web API
端口: 1027
"""
import sys
import os
import hmac
import time
import json
import re
import sqlite3 as _sqlite3
import hashlib
import math
import threading
import urllib.parse
import urllib.request
import secrets
from datetime import datetime, timedelta, timezone
from collections import defaultdict
from contextlib import closing
from dotenv import load_dotenv
load_dotenv("/opt/qiubot/.env")
from functools import wraps
from flask import Flask, request, jsonify, send_from_directory, send_file, abort, Response
from werkzeug.middleware.proxy_fix import ProxyFix
from search_analytics import (PATHS as SEARCH_PATHS, init_search_schema, issue_receipt, record_search, search_rankings)
from comp_analytics import create_comp_analytics_blueprint, init_comp_analytics
from library_analytics import create_library_analytics_blueprint, init_library_analytics
from acquisition import create_acquisition_blueprint, init_acquisition
from analytics import (
    FeatureEventWriter, aggregate_hot_card_queries, init_analytics_db,
    intraday as feature_intraday, overview as feature_overview,
)

_APP_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, '/opt/qiubot')
import sys as _sys
if _APP_DIR in _sys.path:
    _sys.path.remove(_APP_DIR)
_sys.path.insert(0, _APP_DIR)
if '/opt/qiubot/web_runs' not in _sys.path:
    _sys.path.append('/opt/qiubot/web_runs')
from feedback_utils import parse_feedback_page
from feedback_admin import (
    delete_feedback,
    list_feedback,
    migrate_feedback_schema,
    remove_feedback_image,
    update_feedback,
)
from ocr_worker import start_worker, enqueue_run

# 启动 OCR 后台线程
# start_worker()  # 已改为凌晨批量处理

from plugins.bazaar_plugin.runs_query import HERO_EN_TO_ZH, RunsQuery
from plugins.bazaar_plugin.run_card_filters import normalize_run_card_filters
from plugins.bazaar_plugin.data_client import RUNS_SEASON_ID, CURRENT_PHASE
from plugins.bazaar_plugin.query_budget import checkpoint
from day_stats_builder import (
    _build_daily_node_rankings,
    _build_daily_route_directions,
    _build_daily_route_direction_details,
)
from web_runs.day_snapshot_store import DaySnapshotStore
from web_runs.comp_board_snapshot import CompBoardSnapshot, algorithm_version
from card_preview_api import create_card_preview_blueprint

INGEST_TOKEN = os.getenv('BAZAAR_INGEST_TOKEN', '')
RUNS_DB_PATH = os.getenv('RUNS_DB_PATH', '/opt/qiubot/data/bazaar_runs.db')
DAY_SNAPSHOT_DB_PATH = os.getenv('DAY_SNAPSHOT_DB_PATH', '/opt/qiubot/data/bazaar_day_snapshots.db')
DAY_STATS_DB_PATH = os.getenv('DAY_STATS_DB_PATH', '/opt/qiubot/data/bazaar_day_stats.db')
ROUTES_MAINTENANCE = os.getenv('ROUTES_MAINTENANCE', '0') == '1'
ENABLE_DAY_SNAPSHOT_QUEUE = os.getenv('ENABLE_DAY_SNAPSHOT_QUEUE', '0') == '1'
SNAPSHOT_LEASE_MINUTES = int(os.getenv('SNAPSHOT_LEASE_MINUTES', '10'))


def _initialize_runs_db(db_path):
    """启动时固定为 WAL，避免后台长查询阻塞采集提交及后续读取。"""
    with closing(_sqlite3.connect(db_path, timeout=30)) as conn:
        mode = conn.execute('PRAGMA journal_mode=WAL').fetchone()[0]
        if mode.lower() != 'wal':
            raise RuntimeError(f'Runs database must use WAL, got {mode}')


_initialize_runs_db(RUNS_DB_PATH)
_day_snapshot_store = DaySnapshotStore(DAY_SNAPSHOT_DB_PATH)
_day_snapshot_store_error = None
try:
    _day_snapshot_store.initialize()
except Exception as exc:
    _day_snapshot_store_error = str(exc)
    print(f'[day-snapshot] independent store unavailable: {exc}', flush=True)


def _require_snapshot_store():
    if _day_snapshot_store_error:
        return jsonify({'error': 'day snapshot store unavailable'}), 503
    return None


def _ingest_authorized() -> bool:
    supplied = request.headers.get('X-Ingest-Token', '')
    return bool(INGEST_TOKEN) and hmac.compare_digest(supplied, INGEST_TOKEN)


# 旧快照队列保留其表结构以兼容历史数据库，但新 Worker 只使用独立 SQLite 队列。


def _ensure_snapshot_job_schema(conn):
    """详情快照队列只记录本服务新接收的 run，避免重叠采集和历史回填。"""
    conn.execute('''CREATE TABLE IF NOT EXISTS run_snapshot_jobs (
        run_id TEXT PRIMARY KEY,
        status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        queued_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT
    )''')
    conn.execute('''CREATE INDEX IF NOT EXISTS idx_snapshot_jobs_status_queued
                    ON run_snapshot_jobs(status, queued_at)''')


def _enqueue_snapshot_job(conn, run_id):
    before = conn.total_changes
    conn.execute('''INSERT OR IGNORE INTO run_snapshot_jobs (run_id, queued_at)
                    VALUES (?, ?)''', (run_id, datetime.now().isoformat()))
    return conn.total_changes > before


def _claim_snapshot_jobs(conn, limit=20, max_attempts=5):
    """原子领取待处理任务；超时 processing 会恢复，达到上限后不再领取。"""
    now = datetime.now()
    lease_cutoff = (now - __import__('datetime').timedelta(minutes=90)).isoformat()
    conn.execute('''UPDATE run_snapshot_jobs SET status='retry',
                    last_error='processing lease expired'
                    WHERE status='processing' AND started_at < ? AND attempts < ?''',
                 (lease_cutoff, max_attempts))
    conn.execute('''UPDATE run_snapshot_jobs SET status='failed', finished_at=?
                    WHERE status IN ('pending', 'retry', 'processing') AND attempts >= ?''',
                 (now.isoformat(), max_attempts))
    rows = conn.execute('''SELECT run_id, attempts FROM run_snapshot_jobs
                           WHERE status IN ('pending', 'retry') AND attempts < ?
                           ORDER BY queued_at LIMIT ?''', (max_attempts, limit)).fetchall()
    claimed = []
    for run_id, attempts in rows:
        updated = conn.execute('''UPDATE run_snapshot_jobs
            SET status='processing', attempts=attempts+1, started_at=?, last_error=NULL
            WHERE run_id=? AND status IN ('pending', 'retry') AND attempts=?''',
            (now.isoformat(), run_id, attempts)).rowcount
        if updated:
            claimed.append({'run_id': run_id, 'attempts': attempts + 1})
    return claimed


def _complete_snapshot_job(conn, run_id, success, error=None, max_attempts=5):
    attempts = conn.execute('SELECT attempts FROM run_snapshot_jobs WHERE run_id=?',
                            (run_id,)).fetchone()
    status = 'success' if success else ('failed' if attempts and attempts[0] >= max_attempts else 'retry')
    conn.execute('''UPDATE run_snapshot_jobs
                    SET status=?, last_error=?, finished_at=?
                    WHERE run_id=? AND status='processing' ''',
                 (status, error, datetime.now().isoformat(), run_id))


def _ensure_combat_snapshot_schema(conn):
    """为按游戏日的阵容/转型分析建立可索引的事实表。"""
    conn.execute('''CREATE TABLE IF NOT EXISTS run_combat_snapshots (
        event_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL,
        season INTEGER NOT NULL,
        phase TEXT NOT NULL,
        hero TEXT,
        player_rank TEXT,
        day INTEGER NOT NULL,
        hour INTEGER,
        captured_at TEXT,
        player_level INTEGER,
        outcome TEXT,
        is_pvp INTEGER,
        opponent_hero TEXT,
        opponent_name TEXT,
        player_board_json TEXT NOT NULL,
        player_skills_json TEXT NOT NULL,
        opponent_board_json TEXT NOT NULL,
        opponent_skills_json TEXT NOT NULL
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS run_combat_player_cards (
        event_id TEXT NOT NULL REFERENCES run_combat_snapshots(event_id),
        card_id TEXT NOT NULL,
        card_kind TEXT NOT NULL,
        tier TEXT,
        enchantment TEXT,
        slot_position INTEGER,
        PRIMARY KEY (event_id, card_id, card_kind, slot_position)
    ) WITHOUT ROWID''')
    # Day/hero/rank 限定目标样本后，以 run_id 快速关联同一局的后续快照。
    conn.execute('''CREATE INDEX IF NOT EXISTS idx_combat_snapshot_scope_day_run
                    ON run_combat_snapshots(season, phase, day, hero, player_rank, run_id)''')
    conn.execute('''CREATE INDEX IF NOT EXISTS idx_combat_snapshot_run_day
                    ON run_combat_snapshots(run_id, day, hour)''')
    # 以关键卡反查开局样本，避免扫描 snapshots_json 或 runs 全表。
    conn.execute('''CREATE INDEX IF NOT EXISTS idx_combat_player_cards_card_event
                    ON run_combat_player_cards(card_id, card_kind, event_id)''')


def _insert_combat_snapshots(conn, run):
    """写入每场 CombatStart；卡牌拆为行，卡面 JSON 仅保存在战斗详情行。"""
    snapshots = run.get('combatSnapshots') or []
    for snapshot in snapshots:
        event_id = snapshot.get('eventId')
        day = snapshot.get('day')
        if not event_id or not isinstance(day, int):
            continue
        combat = snapshot.get('combat') or {}
        conn.execute('''INSERT OR IGNORE INTO run_combat_snapshots
            (event_id, run_id, season, phase, hero, player_rank, day, hour, captured_at,
             player_level, outcome, is_pvp, opponent_hero, opponent_name,
             player_board_json, player_skills_json, opponent_board_json, opponent_skills_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (event_id, run['id'], RUNS_SEASON_ID, CURRENT_PHASE, run.get('hero'),
             run.get('playerRank'), day, snapshot.get('hour'), snapshot.get('ts'),
             snapshot.get('playerLevel'), combat.get('outcome'), int(bool(combat.get('is_pvp'))),
             combat.get('opponent_hero'), combat.get('opponent_name'),
             json.dumps(snapshot.get('playerBoard', []), ensure_ascii=False),
             json.dumps(snapshot.get('playerSkills', []), ensure_ascii=False),
             json.dumps(snapshot.get('opponentBoard', []), ensure_ascii=False),
             json.dumps(snapshot.get('opponentSkills', []), ensure_ascii=False)))
        for card_kind, cards in (('item', snapshot.get('playerBoard', [])),
                                 ('skill', snapshot.get('playerSkills', []))):
            for card in cards:
                # tracker 的 board/skills 在部分 run 中包含字符串引用；原始值保留在 JSON，
                # 只有完整对象才能物化为可检索卡牌事实行。
                if not isinstance(card, dict):
                    continue
                card_id = card.get('baseId') or card.get('cardId')
                if not card_id:
                    continue
                conn.execute('''INSERT OR IGNORE INTO run_combat_player_cards
                    (event_id, card_id, card_kind, tier, enchantment, slot_position)
                    VALUES (?, ?, ?, ?, ?, ?)''',
                    (event_id, card_id, card_kind, card.get('tierOverride'),
                     card.get('enchantmentOverride'),
                     card.get('slotPosition') if card.get('slotPosition') is not None else -1))


def _mask_ip(ip):
    """IP脱敏：只保留前两段，如 115.238.*.*"""
    if not ip:
        return '*.*.*.*'
    p = str(ip).split('.')
    return f"{p[0]}.{p[1]}.*.*" if len(p) == 4 else ip

app = Flask(__name__, static_folder='static')
app.register_blueprint(create_card_preview_blueprint(data_label=CURRENT_PHASE))
app.config['MAX_CONTENT_LENGTH'] = 2 * 1024 * 1024
_card_art_proxy_locks: dict[str, threading.Lock] = {}
# 线上仅通过 Caddy 单层反代访问；由 Caddy 覆盖 X-Forwarded-For 后再解析真实客户端地址。
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)

# ── card search 全局索引（启动时预热）──
_card_search_index = []

def _build_card_search_index():
    global _card_search_index
    try:
        import sys as _sys2
        _sys2.path.insert(0, '/opt/qiubot')
        from plugins.bazaar_plugin.runs_query import RunsQuery
        rq = RunsQuery()
        rq.load()
        seen = set()
        items = []
        for card_id, info in rq.card_mapping.items():
            if not isinstance(info, dict):
                continue
            if info.get('type', '') == 'other':
                continue
            en_orig = info.get('name', '')
            if not en_orig or en_orig in seen:
                continue
            seen.add(en_orig)
            image_info = rq._card_image_info(card_id)
            zh_name = image_info.get('name') or rq.get_zh_name(en_orig)
            if not zh_name:
                continue
            items.append({
                'zh': zh_name,
                'en': en_orig,
                'cardId': card_id,
                # 启动时禁止逐张联网探测；直接使用本地 card_images.json 缓存。
                'img': image_info.get('artLarge') or image_info.get('art') or '',
                'size': rq.size_map.get(card_id) or image_info.get('size') or 'Small',
                'type': image_info.get('type') or info.get('type') or '',
            })
        _card_search_index = items
        print(f'[card_search] 索引构建完成，共 {len(items)} 张卡牌', flush=True)
    except Exception as e:
        print(f'[card_search] 索引构建失败: {e}', flush=True)

def _find_card_search_matches(query_text):
    """从启动时预热的卡牌索引精确匹配中英文名，避免请求内重复读取 JSON。"""
    normalized = (query_text or '').strip().lower().replace(' ', '')
    if not normalized:
        return []
    return [
        item for item in _card_search_index
        if normalized in (
            str(item.get('en') or '').lower().replace(' ', ''),
            str(item.get('zh') or '').lower().replace(' ', ''),
        )
    ]


import threading as _threading
_threading.Thread(target=_build_card_search_index, daemon=True).start()

# ── Redis winrate 缓存 ──
import redis as _redis
import pickle as _pickle

_redis_client = _redis.Redis(host='localhost', port=6379, db=0,
                             socket_connect_timeout=.5, socket_timeout=1)
_WINRATE_CACHE_KEY = f'winrate_cache:{RUNS_SEASON_ID}:{CURRENT_PHASE}'
_winrate_cache_ready = False

def _build_winrate_cache():
    """启动时把当前赛段所有 runs 的 (frozenset(card_ids), stat_wins) 存入 Redis list。"""
    global _winrate_cache_ready
    try:
        import sqlite3 as _sl3, json as _j3
        # 已有缓存则跳过重建（进程重启不需要重建）
        existing = _redis_client.llen(_WINRATE_CACHE_KEY)
        if existing > 1000:
            _winrate_cache_ready = True
            print(f'[winrate_cache] 复用已有缓存，共 {existing} 条', flush=True)
            return
        conn = _sl3.connect('/opt/qiubot/data/bazaar_runs.db', check_same_thread=False)
        rows = conn.execute(
            'SELECT items_json, stat_wins FROM runs WHERE season=? AND phase=?',
            (RUNS_SEASON_ID, CURRENT_PHASE)
        ).fetchall()
        conn.close()
        pipe = _redis_client.pipeline(transaction=False)
        _redis_client.delete(_WINRATE_CACHE_KEY)
        for items_json, stat_wins in rows:
            try:
                items = _j3.loads(items_json)
                card_ids = frozenset(item['cardId'] for item in items if 'cardId' in item)
                pipe.rpush(_WINRATE_CACHE_KEY, _pickle.dumps((card_ids, int(stat_wins or 0))))
            except Exception:
                pass
        pipe.execute()
        _winrate_cache_ready = True
        print(f'[winrate_cache] 构建完成，共 {len(rows)} 条', flush=True)
    except Exception as e:
        print(f'[winrate_cache] 构建失败: {e}', flush=True)

def _winrate_cache_append(items_json: str, stat_wins: int):
    """ingest 新 run 后增量追加到缓存。"""
    try:
        import json as _j4
        items = _j4.loads(items_json)
        card_ids = frozenset(item['cardId'] for item in items if 'cardId' in item)
        _redis_client.rpush(_WINRATE_CACHE_KEY, _pickle.dumps((card_ids, int(stat_wins or 0))))
    except Exception:
        pass

def _iter_cached_winrate_runs():
    count = _redis_client.llen(_WINRATE_CACHE_KEY)
    for offset in range(0, count, 512):
        checkpoint()
        for raw in _redis_client.lrange(_WINRATE_CACHE_KEY, offset, min(offset + 511, count - 1)):
            try:
                card_ids, wins = _pickle.loads(raw)
            except Exception:
                continue
            if isinstance(card_ids, (set, frozenset)):
                yield card_ids, wins


def _winrate_batch_from_cache(groups, min_wins=10):
    """Scan cached runs once and count only the groups a run can match."""
    totals = [[0, 0] for _ in groups]
    by_card = {}
    required = []
    for index, selectors in enumerate(groups):
        required.append((1 << len(selectors)) - 1)
        for part, alternatives in enumerate(selectors):
            for card_id in alternatives:
                links = by_card.setdefault(card_id, {})
                links[index] = links.get(index, 0) | (1 << part)
    if not by_card:
        return totals

    for card_ids, wins in _iter_cached_winrate_runs():
        matched = {}
        for card_id in card_ids:
            links = by_card.get(card_id)
            if links:
                for index, parts in links.items():
                    matched[index] = matched.get(index, 0) | parts
        for index, parts in matched.items():
            if parts != required[index]:
                continue
            totals[index][0] += 1
            if isinstance(wins, (int, float)) and wins >= min_wins:
                totals[index][1] += 1
    return totals


def _winrate_from_cache(card_ids_sets: list, min_wins: int = 10) -> tuple:
    total = ten_win = 0
    for card_ids, wins in _iter_cached_winrate_runs():
        if all(card_ids & alternatives for alternatives in card_ids_sets):
            total += 1
            if isinstance(wins, (int, float)) and wins >= min_wins:
                ten_win += 1
    return total, ten_win


def _fill_cached_winrates(results, groups):
    started = time.perf_counter()
    for result, (total, wins) in zip(results, _winrate_batch_from_cache(groups)):
        result.update(total=total, ten_win=wins, rate=wins / total if total else 0.0)
    g.winrate_batch_ms = (time.perf_counter() - started) * 1000

_threading.Thread(target=_build_winrate_cache, daemon=True).start()



# 在 app.py 开头（imports 后）添加统一埋点中间件和 stats 表

import time
import hmac
import ipaddress
import threading as _analytics_threading
from flask import g

# 扩展 query_log 表，添加 fingerprint 和 duration
# 新增 stats_pv 表记录页面访问
def _init_stats_tables():
    import sqlite3 as _sl
    conn = _sl.connect(os.getenv('STATS_DB_PATH', '/opt/qiubot/data/stats.db'))
    
    # API 调用日志（扩展）
    conn.execute('''CREATE TABLE IF NOT EXISTS api_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        endpoint TEXT,
        method TEXT,
        params_json TEXT,
        ip TEXT,
        fingerprint TEXT,
        result_count INTEGER,
        success INTEGER,
        duration_ms INTEGER,
        created_at TEXT
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_api_endpoint ON api_log(endpoint)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_api_time ON api_log(created_at)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_api_fp ON api_log(fingerprint)')
    
    # 页面 PV
    conn.execute('''CREATE TABLE IF NOT EXISTS page_view (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tab TEXT,
        ip TEXT,
        fingerprint TEXT,
        created_at TEXT
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_pv_tab ON page_view(tab)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_pv_time ON page_view(created_at)')
    
    # Feedback 行为
    conn.execute('''CREATE TABLE IF NOT EXISTS feedback_action (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        action TEXT,
        feedback_id INTEGER,
        ip TEXT,
        fingerprint TEXT,
        created_at TEXT
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_fb_action ON feedback_action(action)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_fb_time ON feedback_action(created_at)')

    # 数据清理：保留最近 90 天的 api_log/page_view/feedback_action，query_log 保留 180 天
    conn.execute("DELETE FROM api_log WHERE created_at < datetime('now', '-90 days')")
    conn.execute("DELETE FROM page_view WHERE created_at < datetime('now', '-90 days')")
    conn.execute("DELETE FROM feedback_action WHERE created_at < datetime('now', '-90 days')")
    conn.execute("DELETE FROM query_log WHERE rowid IN (SELECT rowid FROM query_log WHERE created_at < datetime('now', '-180 days'))") if 'query_log' in [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()] else None

    # 赞赏者名单
    conn.execute('''CREATE TABLE IF NOT EXISTS supporters (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        display_name TEXT NOT NULL,
        visible INTEGER NOT NULL DEFAULT 1,
        sort_order INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )''')

    # 冷知识问答
    conn.execute('''CREATE TABLE IF NOT EXISTS trivia (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        question TEXT NOT NULL,
        description TEXT,
        answer TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        author_name TEXT,
        author_contact TEXT,
        upvotes INTEGER NOT NULL DEFAULT 0,
        downvotes INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        published_at TEXT,
        updated_at TEXT
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_trivia_status ON trivia(status)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_trivia_published_at ON trivia(published_at)')

    conn.execute('''CREATE TABLE IF NOT EXISTS trivia_votes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trivia_id INTEGER NOT NULL,
        fingerprint TEXT NOT NULL,
        vote_type TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(trivia_id, fingerprint)
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_trivia_votes_trivia ON trivia_votes(trivia_id)')

    conn.execute('''CREATE TABLE IF NOT EXISTS announcements (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'draft',
        created_at TEXT NOT NULL,
        updated_at TEXT,
        published_at TEXT
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_announcements_status ON announcements(status)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_announcements_published_at ON announcements(published_at)')

    # 固定版本路线分享：只保存公开定位和快照版本，不保存 run_id。
    conn.execute('''CREATE TABLE IF NOT EXISTS route_shares (
        share_id TEXT PRIMARY KEY,
        share_type TEXT NOT NULL,
        version_id TEXT NOT NULL,
        hero TEXT NOT NULL,
        start_day INTEGER,
        node_id TEXT,
        snapshot_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        last_accessed_at TEXT,
        open_count INTEGER NOT NULL DEFAULT 0,
        expand_count INTEGER NOT NULL DEFAULT 0
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_route_shares_created_at ON route_shares(created_at)')
    conn.execute('''CREATE TABLE IF NOT EXISTS route_share_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        share_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        created_at TEXT NOT NULL
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_route_share_events_share ON route_share_events(share_id, event_type)')
    conn.commit()
    conn.close()

_init_stats_tables()

STATS_DB = os.getenv('STATS_DB_PATH', '/opt/qiubot/data/stats.db')
try:
    init_acquisition(STATS_DB)
except _sqlite3.Error:
    app.logger.warning('Acquisition analytics initialization unavailable')
app.register_blueprint(create_acquisition_blueprint(
    stats_path=lambda: STATS_DB, admin_authorized=lambda: _stats_authorized(),
))
try:
    init_comp_analytics(STATS_DB)
except _sqlite3.Error:
    app.logger.warning('Composition analytics initialization unavailable')
app.register_blueprint(create_comp_analytics_blueprint(
    stats_path=lambda: STATS_DB, admin_authorized=lambda: _stats_authorized(),
))
try:
    init_library_analytics(STATS_DB)
except _sqlite3.Error:
    app.logger.warning('Library analytics initialization unavailable')
app.register_blueprint(create_library_analytics_blueprint(
    stats_path=lambda: STATS_DB, admin_authorized=lambda: _stats_authorized(),
))
_search_receipt_secret = os.getenv('SEARCH_ANALYTICS_SECRET') or os.getenv('STATS_PASSWORD') or secrets.token_hex(32)
try:
    init_search_schema(STATS_DB)
    _search_analytics_ready = True
except Exception as _search_init_error:
    _search_analytics_ready = False
    print(f'[search analytics] 初始化失败: {type(_search_init_error).__name__}', flush=True)

try:
    init_analytics_db(STATS_DB)
    _feature_event_writer = FeatureEventWriter(STATS_DB)
except Exception as _analytics_init_error:
    _feature_event_writer = None
    print(f'[analytics] 初始化失败，主服务继续运行: {_analytics_init_error}', flush=True)

_event_rate_lock = _analytics_threading.Lock()
_event_rate = {}
_EVENT_RATE_WINDOW = 10
_EVENT_RATE_MAX_KEYS = 10000


def _event_identity(feature, page):
    return (getattr(g, 'fingerprint', '') or request.remote_addr or '', feature, page)


def _allow_feature_event(feature, page):
    now = time.time()
    with _event_rate_lock:
        stale = [key for key, seen_at in _event_rate.items() if now - seen_at >= _EVENT_RATE_WINDOW]
        for key in stale:
            _event_rate.pop(key, None)
        key = _event_identity(feature, page)
        if key in _event_rate:
            return False
        if len(_event_rate) >= _EVENT_RATE_MAX_KEYS:
            return False
        _event_rate[key] = now
        return True


def _masked_client_ip():
    raw_ip = request.remote_addr or ''
    try:
        addr = ipaddress.ip_address(raw_ip)
        if addr.version == 4:
            octets = raw_ip.split('.')
            return f'{octets[0]}.{octets[1]}.*.*'
        parts = addr.exploded.split(':')
        return f'{parts[0]}:{parts[1]}:{parts[2]}:*'
    except ValueError:
        return '*.*.*.*'


def _stats_authorized():
    auth = request.authorization
    expected_password = os.getenv('STATS_PASSWORD', '')
    return bool(auth and expected_password
                and hmac.compare_digest(auth.password or '', expected_password))


def require_stats_auth(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not _stats_authorized():
            return Response('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="BazaarQiuBot Admin"'})
        return view(*args, **kwargs)
    return wrapper


def _day_stats_connection():
    """Open the versioned statistics DB read-only; never touch source facts."""
    path = os.getenv('DAY_STATS_DB_PATH', DAY_STATS_DB_PATH)
    uri = f"file:{os.path.abspath(path)}?mode=ro"
    conn = _sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = _sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    return conn


_DAY_STATS_LATEST_TTL = max(1, int(os.getenv('DAY_STATS_LATEST_CACHE_TTL', '60')))
_DAY_STATS_VERSION_TTL = max(1, int(os.getenv('DAY_STATS_VERSION_CACHE_TTL', '86400')))
_day_stats_memory_cache = {}
_day_stats_cache_lock = threading.Lock()
# Match the service's local Redis setup, but keep cache failure latency bounded.
_day_stats_redis_client = _redis.Redis(host='localhost', port=6379, db=0,
                                       socket_connect_timeout=0.05, socket_timeout=0.05)


def _day_stats_cache_get(key):
    now = time.time()
    with _day_stats_cache_lock:
        cached = _day_stats_memory_cache.get(key)
        if cached:
            expires_at, value = cached
            if expires_at > now:
                return value
            _day_stats_memory_cache.pop(key, None)
    try:
        raw = _day_stats_redis_client.get(key)
        if raw is not None:
            value = json.loads(raw)
            ttl = (_DAY_STATS_LATEST_TTL
                   if key == _day_stats_metadata_cache_key('latest')
                   else _DAY_STATS_VERSION_TTL)
            with _day_stats_cache_lock:
                _day_stats_memory_cache[key] = (now + ttl, value)
            return value
    except Exception:
        pass
    return None


def _day_stats_cache_set(key, value, ttl):
    with _day_stats_cache_lock:
        _day_stats_memory_cache[key] = (time.time() + ttl, value)
    try:
        payload = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
        _day_stats_redis_client.setex(key, ttl, payload)
    except Exception:
        pass


def _day_stats_metadata_cache_key(version):
    return f'day-stats:metadata:{version}'


def _day_stats_result_cache_key(version, resource, *parts):
    encoded = ':'.join(urllib.parse.quote(str(part), safe='') for part in parts)
    suffix = f':{encoded}' if encoded else ''
    # v3 renames the node ratio in API payloads to day_observable_rate.
    return f'day-stats:result:v3:{version}:{resource}{suffix}'


def _day_stats_metadata(conn, version):
    if version == 'latest':
        row = conn.execute('SELECT * FROM build_versions ORDER BY built_at DESC, version_id DESC LIMIT 1').fetchone()
    else:
        row = conn.execute('SELECT * FROM build_versions WHERE version_id=?', (version,)).fetchone()
    if row is None:
        return None
    return dict(row)


def _day_stats_cached_metadata(conn, version):
    key = _day_stats_metadata_cache_key(version)
    metadata = _day_stats_cache_get(key)
    if metadata is not None:
        return metadata
    metadata = _day_stats_metadata(conn, version)
    if metadata is not None:
        _day_stats_cache_set(_day_stats_metadata_cache_key(metadata['version_id']),
                             metadata, _DAY_STATS_VERSION_TTL)
        if version == 'latest':
            _day_stats_cache_set(key, metadata, _DAY_STATS_LATEST_TTL)
    return metadata


def _valid_day_stats_version(version):
    return bool(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}', version or ''))


def _day_stats_invalid_version_response():
    return jsonify({
        'error': ('invalid version; expected latest or 1-80 characters matching '
                  '[A-Za-z0-9][A-Za-z0-9_.-]*')
    }), 400


def _day_stats_context(conn):
    version = (request.args.get('version') or '').strip()
    if not version:
        return None, (jsonify({'error': 'version is required'}), 400)
    if not _valid_day_stats_version(version):
        return None, _day_stats_invalid_version_response()
    metadata = _day_stats_cached_metadata(conn, version)
    if metadata is None:
        return None, (jsonify({'error': 'version not found'}), 404)
    return metadata, None


_DAY_STATS_HEROES = frozenset({
    'Vanessa', 'Dooley', 'Mak', 'Pygmalien', 'Stelle', 'Jules', 'Karnok', 'The Dragons'
})


def _valid_day_stats_hero(hero):
    return hero in _DAY_STATS_HEROES


def _valid_day_stats_core_id(core_id):
    return bool(core_id and len(core_id) <= 64 and re.fullmatch(r'[A-Za-z0-9_-]+', core_id))


def _day_stats_envelope(metadata, **payload):
    payload.update({
        'version_id': metadata['version_id'],
        'source_cutoff': metadata['source_cutoff'],
        'sample_counts': {
            'source_success_run_count': metadata['source_success_run_count'],
            'source_snapshot_count': metadata['source_snapshot_count'],
            'final_composition_count': metadata['final_composition_count'],
        },
    })
    return payload


_day_stats_card_query = None
_day_stats_card_query_lock = threading.Lock()


def _day_stats_cards(card_ids):
    """Project internal IDs to safe display metadata without exposing auth material."""
    global _day_stats_card_query
    ids = [str(card_id) for card_id in card_ids if card_id and card_id != '__OTHER__']
    if not ids:
        return []
    if _day_stats_card_query is None:
        with _day_stats_card_query_lock:
            if _day_stats_card_query is None:
                query = RunsQuery()
                query.load()
                _day_stats_card_query = query
    cards = []
    for card_id in ids:
        try:
            card = dict(_day_stats_card_query.card_display_info_cached(card_id))
        except Exception:
            card = {}
        cards.append({
            'cardId': card_id,
            'name': card.get('name') or card_id,
            'name_en': card.get('name_en') or card_id,
            'img': card.get('img') or '',
            'size': card.get('size') or 'Small',
        })
    return cards


def _day_stats_signature_ids(signature):
    if signature == '__OTHER__':
        return []
    try:
        parsed = json.loads(signature)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _daily_recommendation_cards(conn, version_id, day, representative_run, item_ids):
    """Return recommendation cards in the slot order of a real member snapshot."""
    wanted = set(item_ids)
    if not representative_run or not wanted:
        return [dict(card, slot_position=-1) for card in _day_stats_cards(item_ids)]
    rows = conn.execute(
        '''SELECT card_id, slot_position
           FROM final_composition_cards
           WHERE version_id=? AND run_id=? AND day=? AND card_kind='item'
             AND card_id IN ({placeholders})
           ORDER BY slot_position, card_id'''.format(
               placeholders=','.join('?' for _ in wanted) or "NULL"
           ),
        (version_id, representative_run, day, *sorted(wanted)),
    ).fetchall()
    positions = {row['card_id']: int(row['slot_position']) for row in rows}
    cards = _day_stats_cards([row['card_id'] for row in rows])
    by_id = {card['cardId']: card for card in cards}
    ordered = []
    for card_id in sorted(wanted, key=lambda value: (positions.get(value, -1), value)):
        card = dict(by_id.get(card_id) or _day_stats_cards([card_id])[0])
        card['slot_position'] = positions.get(card_id, -1)
        ordered.append(card)
    return ordered


def _daily_node_associated_skills(conn, version_id, day, run_ids, limit=8):
    """Rank skills observed in the node's real member snapshots."""
    if not run_ids:
        return []
    rows = _day_stats_batched_rows(
        conn,
        '''SELECT card_id, COUNT(DISTINCT run_id) AS support_runs
           FROM final_composition_cards
           WHERE version_id=? AND day=? AND card_kind='skill'
             AND run_id IN ({placeholders})
           GROUP BY card_id
           ORDER BY support_runs DESC, card_id''',
        (version_id, day), sorted(run_ids),
    )
    total = len(run_ids)
    return [
        {"card_id": row["card_id"], "support_runs": int(row["support_runs"]),
         "support_rate": int(row["support_runs"]) / total if total else 0.0}
        for row in rows[:limit]
    ]


def _track_feature(feature, page, outcome):
    try:
        ip = _masked_client_ip()
        if _feature_event_writer:
            _feature_event_writer.submit(feature, page, outcome, getattr(g, 'fingerprint', ''), ip)
    except Exception:
        pass


def _feature_outcome(response):
    if response.status_code >= 400:
        return 'error'
    if request.method != 'GET':
        return 'success'
    try:
        data = response.get_json(silent=True)
    except Exception:
        return 'error'
    if not isinstance(data, dict):
        return 'error'
    if request.path in ('/api/runs', '/api/winrate') and data.get('total') == 0:
        return 'empty'
    if request.path == '/api/winrate' and not data.get('results'):
        return 'empty'
    if request.path == '/api/winrate' and not all(isinstance(row, dict) for row in data['results']):
        return 'error'
    if request.path == '/api/winrate' and not any(row.get('total', 0) for row in data['results']):
        return 'empty'
    if request.path == '/api/partner' and not data.get('by_winrate'):
        return 'empty'
    if request.path in ('/api/comp', '/api/comp/card') and not (data.get('groups') or data.get('recommendations') or data.get('layers')):
        return 'empty'
    if request.path == '/api/topcard' and not data.get('top'):
        return 'empty'
    if request.path == '/api/hero_overview' and not data.get('heroes'):
        return 'empty'
    if request.path == '/api/routes/daily' and not data.get('nodes'):
        return 'empty'
    return 'success'


@app.before_request
def before_request():
    g.start_time = time.time()
    if request.method == 'GET' and request.path == '/api/comp':
        g.comp_board_started_at = time.perf_counter()
    g.fingerprint = request.headers.get('X-Fingerprint', '')
    if ROUTES_MAINTENANCE and (request.path == '/routes' or request.path.startswith('/api/routes/')):
        if request.path.startswith('/api/'):
            return jsonify({'error': '阵容路线正在进行赛季更新，暂时下线', 'maintenance': True}), 503
        return Response('阵容路线正在进行赛季更新，暂时下线', status=503, mimetype='text/plain; charset=utf-8')

@app.after_request
def after_request(response):
    if request.method == 'GET' and request.path in SEARCH_PATHS:
        response.vary.add('X-Search-Action')
        if request.headers.get('X-Search-Action') == 'user':
            try:
                if getattr(g, 'search_resolution_failed', False):
                    raise ValueError('查询名称未完成验证')
                search_result = response.get_json(silent=True)
                if getattr(g, 'search_unrecognized', False) and isinstance(search_result, dict):
                    search_result = dict(search_result, not_found=True)
                response.headers['X-Search-Receipt'] = issue_receipt(
                    SEARCH_PATHS[request.path], dict(request.args), search_result,
                    response.status_code, _search_receipt_secret, _resolve_search_card,
                    RUNS_SEASON_ID, CURRENT_PHASE, getattr(g, 'search_resolved_cards', None),
                )
            except Exception as exc:
                # Receipt generation cannot affect the actual query response.
                app.logger.warning('Search analytics receipt unavailable: %s', type(exc).__name__)
    if hasattr(g, 'start_time'):
        duration_ms = int((time.time() - g.start_time) * 1000)
        endpoint = request.endpoint
        _user_api_paths = ('/api/comp/card', '/api/runs', '/api/winrate', '/api/partner', '/api/heroes', '/api/suggestions', '/api/card_img', '/api/topcard', '/api/card-tier', '/api/feedback', '/api/routes')
        if endpoint and endpoint.startswith('api_') and request.path.startswith(_user_api_paths):
            _log_api_call(
                endpoint=request.path,
                method=request.method,
                params=dict(request.args) or dict(request.form) or {},
                ip=_masked_client_ip(),
                fingerprint=g.fingerprint,
                result_count=getattr(g, 'result_count', 0),
                success=response.status_code < 400,
                duration_ms=duration_ms
            )
    _feature_routes = {
        ('GET', '/api/runs'): ('runs_query', 'runs'),
        ('GET', '/api/winrate'): ('winrate_query', 'winrate'),
        ('GET', '/api/partner'): ('partner_query', 'partner'),
        ('GET', '/api/topcard'): ('topcard_query', 'topcard'),
        ('GET', '/api/card-tier'): ('card_tier_query', 'topcard'),
        ('GET', '/api/comp'): ('comp_query', 'topcard'),
        ('GET', '/api/comp/card'): ('comp_card_query', 'runs'),
        ('GET', '/api/hero_overview'): ('hero_overview', 'topcard'),
        ('GET', '/api/routes/daily'): ('routes_query', 'routes'),
        ('GET', '/api/routes/daily/node'): ('routes_node_detail', 'routes'),
        ('GET', '/api/routes/daily/nodes/<node_id>'): ('routes_node_detail', 'routes'),
        ('POST', '/api/routes/daily/expand'): ('routes_expand', 'routes'),
        ('GET', '/api/routes/daily/summary'): ('routes_summary', 'routes'),
        ('GET', '/api/routes/latest'): ('routes_latest', 'routes'),
        ('GET', '/api/routes/cores'): ('routes_cores', 'routes'),
        ('GET', '/api/routes/cores/<core_id>'): ('routes_detail', 'routes'),
        ('POST', '/api/feedback'): ('feedback_submit', 'feedback'),
        ('POST', '/api/feedback/<int:fid>/like'): ('feedback_like', 'feedback'),
        ('POST', '/api/feedback/<int:fid>/comments'): ('feedback_comment', 'feedback'),
        ('POST', '/api/trivia'): ('trivia_submit', 'trivia'),
        ('POST', '/api/trivia/<int:tid>/vote'): ('trivia_vote', 'trivia'),
    }
    for (method, rule), (feature, page) in _feature_routes.items():
        if request.method == method and request.url_rule and request.url_rule.rule == rule:
            outcome = _feature_outcome(response)
            if _allow_feature_event(feature, page):
                _track_feature(feature, page, outcome)
            break
    # 大型只读统计结果允许浏览器/CDN 短期复用；服务端统计缓存仍负责更长周期复用。
    if request.method == 'GET' and (request.path in ('/api/comp', '/api/comp/card') or request.path.startswith('/api/routes/')) and response.status_code == 200:
        response.cache_control.public = True
        response.cache_control.max_age = 60
        response.cache_control.stale_while_revalidate = 300
    # Day stats require Basic Auth; never retain credentials-bound responses in browsers/proxies.
    if request.path.startswith('/api/day-stats/') or request.path == '/api/stats/intraday':
        response.cache_control.private = True
        response.cache_control.no_store = True
    # 静态资源缓存头
    if request.path.startswith('/static/'):
        ext = request.path.rsplit('.', 1)[-1].lower()
        if ext in ('png', 'jpg', 'jpeg', 'gif', 'webp', 'ico', 'woff', 'woff2'):
            response.cache_control.max_age = 86400 * 30  # 图片字体 30 天
            response.cache_control.public = True
        elif ext in ('css', 'js'):
            response.cache_control.max_age = 86400 * 7   # CSS/JS 7 天
            response.cache_control.public = True
        elif ext == 'html':
            response.cache_control.no_cache = True        # HTML 不缓存
    started = getattr(g, 'comp_board_started_at', None)
    if started is not None:
        timing = [f'app;dur={(time.perf_counter() - started) * 1000:.1f}']
        source = getattr(g, 'comp_board_source', None)
        if source is not None:
            timing.append(f'board;desc="{source}"')
        response.headers.add('Server-Timing', ', '.join(timing))
    winrate_batch_ms = getattr(g, 'winrate_batch_ms', None)
    if winrate_batch_ms is not None:
        response.headers.add('Server-Timing', f'winrate_batch;dur={winrate_batch_ms:.1f}')
    return response

# Flask runs after_request callbacks in reverse registration order. Translate
# overload/timeout responses before the existing analytics callback records them.
from resource_guard import install_resource_guard
_comp_board_path = os.getenv('COMP_BOARD_SNAPSHOT_PATH')
_comp_board_snapshot = (CompBoardSnapshot(_comp_board_path, RUNS_SEASON_ID, CURRENT_PHASE,
                                         algorithm_version(RunsQuery.comp), HERO_EN_TO_ZH)
                        if _comp_board_path else None)
install_resource_guard(app, comp_board_snapshot=_comp_board_snapshot)


@app.route('/api/stats/resources', methods=['GET'])
@require_stats_auth
def api_stats_resources():
    from plugins.bazaar_plugin.query_budget import available_memory_mb
    from plugins.bazaar_plugin.comp_analysis_store import cache_status
    response = jsonify(queries=app.extensions['query_controller'].status(),
                       available_memory_mb=available_memory_mb(), analysis=cache_status())
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def _log_api_call(endpoint, method, params, ip, fingerprint, result_count, success, duration_ms):
    try:
        import sqlite3 as _sl, json as _j
        from datetime import datetime
        conn = _sl.connect(STATS_DB)
        conn.execute(
            'INSERT INTO api_log (endpoint, method, params_json, ip, fingerprint, result_count, success, duration_ms, created_at) VALUES (?,?,?,?,?,?,?,?,?)',
            (endpoint, method, _j.dumps(params, ensure_ascii=False), ip, fingerprint, result_count, 1 if success else 0, duration_ms, datetime.utcnow().isoformat())
        )
        conn.commit()
        conn.close()
    except: pass

def _log_page_view(tab, ip, fingerprint):
    try:
        import sqlite3 as _sl
        from datetime import datetime
        conn = _sl.connect(STATS_DB)
        conn.execute('INSERT INTO page_view (tab, ip, fingerprint, created_at) VALUES (?,?,?,?)',
                     (tab, ip, fingerprint, datetime.utcnow().isoformat()))
        conn.commit()
        conn.close()
    except: pass

def _log_feedback_action(action, feedback_id, ip, fingerprint):
    try:
        import sqlite3 as _sl
        from datetime import datetime
        conn = _sl.connect(STATS_DB)
        conn.execute('INSERT INTO feedback_action (action, feedback_id, ip, fingerprint, created_at) VALUES (?,?,?,?,?)',
                     (action, feedback_id, ip, fingerprint, datetime.utcnow().isoformat()))
        conn.commit()
        conn.close()
    except: pass

# 新增埋点 API
_search_name_index = {}
_search_name_source = None

def _resolve_search_card(name):
    global _search_name_source, _search_name_index
    if _search_name_source is not _card_search_index:
        names = {}
        for row in _card_search_index:
            en, zh = row.get('en') or '', row.get('zh') or ''
            if en or zh:
                item = ((en or zh).casefold(), zh or en)
                for alias in (en, zh):
                    if alias:
                        names[alias.strip().casefold()] = item
        _search_name_source, _search_name_index = _card_search_index, names
    result = _search_name_index.get(name.strip().casefold())
    if result:
        return result
    try:
        from plugins.bazaar_plugin.translations import get_zh
        return _search_name_index.get(str(get_zh(name) or '').strip().casefold())
    except Exception:
        return None

@app.route('/api/track/search', methods=['POST'])
def api_track_search():
    if not _search_analytics_ready:
        return jsonify({'error': '搜索统计暂不可用'}), 503
    if request.content_length and request.content_length > 40000:
        return jsonify({'error': '搜索记录过大'}), 413
    try:
        result = record_search(STATS_DB, request.get_json(silent=True), getattr(g, 'fingerprint', ''),
                               _search_receipt_secret, _resolve_search_card, RUNS_SEASON_ID, CURRENT_PHASE)
        return jsonify(result)
    except (ValueError, TypeError, KeyError):
        return jsonify({'error': '搜索记录格式或查询凭据无效'}), 400
    except _sqlite3.Error:
        return jsonify({'error': '搜索统计暂不可用'}), 503

@app.route('/api/stats/search', methods=['GET'])
@require_stats_auth
def api_stats_search():
    if not _search_analytics_ready:
        return jsonify({'error': '搜索统计暂不可用'}), 503
    try:
        data = search_rankings(
            STATS_DB, days=request.args.get('days', 7), board=request.args.get('board', 'cards'),
            feature=request.args.get('feature', 'all'), offset=request.args.get('offset', 0),
            limit=request.args.get('limit', 20), hero=request.args.get('hero', ''),
            rank=request.args.get('rank', ''), day=request.args.get('day'),
            enchantment=request.args.get('enchantment', ''), combos=request.args.get('combos') == '1',
            item=request.args.get('item'),
        )
        response = jsonify(data)
        response.cache_control.private = True
        response.cache_control.no_store = True
        return response
    except (ValueError, TypeError):
        return jsonify({'error': '搜索排行筛选条件无效'}), 400
    except _sqlite3.Error:
        return jsonify({'error': '搜索统计暂不可用'}), 503


@app.route('/api/track/pv', methods=['POST'])
def api_track_pv():
    data = request.get_json(silent=True) or {}
    tab = data.get('tab', '')
    if tab:
        _log_page_view(tab, _masked_client_ip(), g.fingerprint)
    return jsonify({'ok': True})



@app.route('/api/track/event', methods=['POST'])
def api_track_event():
    data = request.get_json(silent=True) or {}
    feature = str(data.get('feature', '')).strip()
    page = str(data.get('page', '')).strip()
    allowed_events = {
        ('support_page_view', 'support'),
        ('donation_qr_open', 'support'),
        ('trivia_share', 'trivia'),
    }
    if (feature, page) not in allowed_events:
        return jsonify({'error': 'invalid event'}), 400
    if not _allow_feature_event(feature, page):
        return jsonify({'ok': True, 'deduplicated': True})
    _track_feature(feature, page, 'success')
    return jsonify({'ok': True})


QUERY_STATS_DB = '/opt/qiubot/data/query_stats.db'

def _init_stats_db():
    conn = _sqlite3.connect(QUERY_STATS_DB)
    conn.execute('''CREATE TABLE IF NOT EXISTS query_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        query_type TEXT,
        params_json TEXT,
        ip TEXT,
        result_count INTEGER,
        success INTEGER,
        created_at TEXT
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_ql_type ON query_log(query_type)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_ql_time ON query_log(created_at)')
    conn.commit()
    conn.close()

def _log_query(query_type, params, ip, result_count, success):
    try:
        timeout = 0.05 if query_type == 'comp' else 5
        with closing(_sqlite3.connect(QUERY_STATS_DB, timeout=timeout)) as conn:
            conn.execute(
                'INSERT INTO query_log (query_type, params_json, ip, result_count, success, created_at) VALUES (?,?,?,?,?,?)',
                (query_type, json.dumps(params, ensure_ascii=False), ip,
                 result_count, 1 if success else 0, datetime.utcnow().isoformat())
            )
            conn.commit()
    except Exception:
        pass

_init_stats_db()

# ===== 限流：同一 IP 3秒内只能查一次 =====
_rate_limit = defaultdict(float)
_routes_rate_limit = defaultdict(list)
_routes_rate_limit_lock = threading.Lock()


def routes_rate_limit(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        # ProxyFix already resolves the one trusted Caddy hop. Use the full
        # client address for fairness; masking is only appropriate for logs.
        raw_ip = request.remote_addr or ''
        try:
            ip = ipaddress.ip_address(raw_ip).compressed
        except ValueError:
            ip = raw_ip or 'unknown'
        now = time.time()
        with _routes_rate_limit_lock:
            recent = [seen for seen in _routes_rate_limit.get(ip, ()) if now - seen < 10]
            if len(recent) >= 30:
                return jsonify({'error': '路线查询太频繁，请稍后再试'}), 429
            recent.append(now)
            _routes_rate_limit[ip] = recent
            if len(_routes_rate_limit) > 4096:
                stale = [key for key, values in _routes_rate_limit.items() if not values or now - values[-1] >= 10]
                for key in stale[:1024]:
                    _routes_rate_limit.pop(key, None)
        return f(*args, **kwargs)
    return wrapper


def rate_limit(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        ip = _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0].strip())
        now = time.time()
        last = _rate_limit.get(ip, 0)
        if now - last < 1:
            return jsonify({'error': '查询太频繁，请稍后再试'}), 429
        _rate_limit[ip] = now
        return f(*args, **kwargs)
    return wrapper


# ===== API 路由 =====

@app.route('/api/day-stats/latest', methods=['GET'])
@require_stats_auth
def api_day_stats_latest():
    return _day_stats_latest_response()


def _day_stats_latest_response():
    metadata = _day_stats_cache_get(_day_stats_metadata_cache_key('latest'))
    if metadata is None:
        try:
            conn = _day_stats_connection()
        except (_sqlite3.Error, OSError):
            return jsonify({'error': 'day stats database unavailable'}), 503
        try:
            metadata = _day_stats_cached_metadata(conn, 'latest')
        finally:
            conn.close()
    if metadata is None:
        return jsonify({'error': 'no day stats versions'}), 404
    return jsonify({key: metadata[key] for key in (
        'version_id', 'schema_version', 'built_at', 'source_cutoff',
        'source_success_run_count', 'source_snapshot_count', 'final_composition_count')})


@app.route('/api/day-stats/cores', methods=['GET'])
@require_stats_auth
def api_day_stats_cores():
    return _day_stats_cores_response()


def _day_stats_cores_response():
    version = (request.args.get('version') or '').strip()
    if not version:
        return jsonify({'error': 'version is required'}), 400
    if not _valid_day_stats_version(version):
        return _day_stats_invalid_version_response()
    hero = request.args.get('hero', '').strip()
    day_raw = request.args.get('day', '').strip()
    if not _valid_day_stats_hero(hero):
        return jsonify({'error': 'invalid hero'}), 400
    if not day_raw.isdigit() or int(day_raw) not in (1, 2, 3):
        return jsonify({'error': 'day must be between 1 and 3'}), 400
    day = int(day_raw)

    metadata = _day_stats_cache_get(_day_stats_metadata_cache_key(version))
    if metadata is not None:
        cache_key = _day_stats_result_cache_key(metadata['version_id'], 'cores', hero, day)
        cached = _day_stats_cache_get(cache_key)
        if cached is not None:
            return jsonify(cached)
    try:
        conn = _day_stats_connection()
    except (_sqlite3.Error, OSError):
        return jsonify({'error': 'day stats database unavailable'}), 503
    try:
        metadata, error = _day_stats_context(conn)
        if error:
            return error
        cache_key = _day_stats_result_cache_key(metadata['version_id'], 'cores', hero, day)
        cached = _day_stats_cache_get(cache_key)
        if cached is not None:
            return jsonify(cached)
        rows = conn.execute('''SELECT season, phase, hero, day, core_id, card_ids,
                                      support_runs, observable_runs, coverage, rank, min_support
                               FROM early_day_item_cores
                               WHERE version_id=? AND hero=? AND day=?
                               ORDER BY rank, core_id''',
                            (metadata['version_id'], hero, day)).fetchall()
        cores = []
        for row in rows:
            item = dict(row)
            item['card_ids'] = json.loads(item['card_ids'])
            item['cards'] = _day_stats_cards(item['card_ids'])
            cores.append(item)
        payload = _day_stats_envelope(metadata, hero=hero, day=day, cores=cores)
        _day_stats_cache_set(cache_key, payload, _DAY_STATS_VERSION_TTL)
        return jsonify(payload)
    finally:
        conn.close()


@app.route('/api/day-stats/cores/<core_id>/route', methods=['GET'])
@require_stats_auth
def api_day_stats_core_route(core_id):
    return _day_stats_core_route_response(core_id)


def _day_stats_core_route_response(core_id):
    version = (request.args.get('version') or '').strip()
    if not version:
        return jsonify({'error': 'version is required'}), 400
    if not _valid_day_stats_version(version):
        return _day_stats_invalid_version_response()
    if not _valid_day_stats_core_id(core_id):
        return jsonify({'error': 'invalid core_id'}), 400

    metadata = _day_stats_cache_get(_day_stats_metadata_cache_key(version))
    if metadata is not None:
        cache_key = _day_stats_result_cache_key(metadata['version_id'], 'route', core_id)
        cached = _day_stats_cache_get(cache_key)
        if cached is not None:
            return jsonify(cached)
    try:
        conn = _day_stats_connection()
    except (_sqlite3.Error, OSError):
        return jsonify({'error': 'day stats database unavailable'}), 503
    try:
        metadata, error = _day_stats_context(conn)
        if error:
            return error
        cache_key = _day_stats_result_cache_key(metadata['version_id'], 'route', core_id)
        cached = _day_stats_cache_get(cache_key)
        if cached is not None:
            return jsonify(cached)
        exists = conn.execute('SELECT 1 FROM early_day_item_cores WHERE version_id=? AND core_id=? LIMIT 1',
                              (metadata['version_id'], core_id)).fetchone()
        if exists is None:
            return jsonify({'error': 'core not found'}), 404
        nodes = [dict(row) for row in conn.execute('''SELECT day, signature, run_count,
                    observable_runs, parent_rate AS day_observable_rate,
                    start_rate, added, removed, retained
                    FROM item_core_route_nodes WHERE version_id=? AND core_id=?
                    ORDER BY day, run_count DESC, signature''',
                    (metadata['version_id'], core_id)).fetchall()]
        edges = [dict(row) for row in conn.execute('''SELECT parent_day, parent_signature,
                    child_day, child_signature, run_count, observable_runs, transition_rate
                    FROM item_core_route_edges WHERE version_id=? AND core_id=?
                    ORDER BY parent_day, child_day, run_count DESC, parent_signature, child_signature''',
                    (metadata['version_id'], core_id)).fetchall()]
        for row in nodes:
            row['is_other'] = row['signature'] == '__OTHER__'
            row['signature_ids'] = _day_stats_signature_ids(row['signature'])
            row['cards'] = _day_stats_cards(row['signature_ids'])
            for field in ('added', 'removed', 'retained'):
                row[field] = json.loads(row[field])
                row[f'{field}_cards'] = _day_stats_cards(row[field])
        payload = _day_stats_envelope(metadata, core_id=core_id, nodes=nodes, edges=edges)
        _day_stats_cache_set(cache_key, payload, _DAY_STATS_VERSION_TTL)
        return jsonify(payload)
    finally:
        conn.close()




_ROUTE_SHARE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{16,64}$')


def _route_share_db():
    conn = _sqlite3.connect(STATS_DB, timeout=5)
    conn.row_factory = _sqlite3.Row
    return conn


def _route_share_snapshot(row):
    snapshot = json.loads(row['snapshot_json'])
    snapshot.update({
        'share_id': row['share_id'],
        'share_type': row['share_type'],
        'version_id': row['version_id'],
        'hero': row['hero'],
        'created_at': row['created_at'],
        'open_count': row['open_count'],
        'expand_count': row['expand_count'],
    })
    return snapshot


@app.route('/api/routes/share', methods=['POST'])
def api_routes_share_create():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get('share_type') not in {'node', 'route'}:
        return jsonify({'error': 'share_type must be node or route'}), 400
    share_type = data['share_type']
    version = str(data.get('version') or '').strip()
    hero = str(data.get('hero') or '').strip()
    day_raw = data.get('day') if share_type == 'node' else data.get('start_day', data.get('day'))
    node_id = str(data.get('node_id') or '').strip()
    if (not _valid_day_stats_version(version) or not _valid_day_stats_hero(hero)
            or isinstance(day_raw, bool) or not isinstance(day_raw, int) or not 1 <= day_raw <= 99):
        return jsonify({'error': 'invalid share request'}), 400
    paths = None
    if share_type == 'route':
        paths = data.get('paths')
        if not isinstance(paths, list) or not paths or len(paths) > 64:
            return jsonify({'error': 'route paths must contain 1 to 64 paths'}), 400
        normalized_paths = []
        for path in paths:
            if not isinstance(path, list) or not path or len(path) > 16:
                return jsonify({'error': 'each route path must contain 1 to 16 nodes'}), 400
            normalized = []
            for item in path:
                if not isinstance(item, dict):
                    return jsonify({'error': 'invalid route path node'}), 400
                item_day = item.get('day')
                item_node = str(item.get('node_id') or '').strip()
                if (isinstance(item_day, bool) or not isinstance(item_day, int)
                        or not 1 <= item_day <= 99 or not _valid_day_stats_core_id(item_node)):
                    return jsonify({'error': 'invalid route path node'}), 400
                normalized.append({'day': item_day, 'node_id': item_node})
            normalized_paths.append(normalized)
        paths = normalized_paths
        if not node_id:
            node_id = paths[0][0]['node_id']
    elif not _valid_day_stats_core_id(node_id):
        return jsonify({'error': 'invalid node share request'}), 400
    conn = None
    try:
        stats_conn = _day_stats_connection()
        try:
            metadata = _day_stats_cached_metadata(stats_conn, version)
            if metadata is None:
                return jsonify({'error': 'version not found'}), 404
            if share_type == 'node':
                node = _daily_route_node_row(stats_conn, metadata['version_id'], hero, day_raw, node_id)
                if node is None:
                    return jsonify({'error': 'node not found'}), 404
            else:
                for path in paths:
                    for item in path:
                        node = _daily_route_node_row(
                            stats_conn, metadata['version_id'], hero, item['day'], item['node_id']
                        )
                        if node is None:
                            return jsonify({'error': 'route contains node not found'}), 404
        finally:
            stats_conn.close()
        share_id = secrets.token_urlsafe(18)
        created_at = datetime.utcnow().isoformat(timespec='seconds') + 'Z'
        snapshot = ({'day': day_raw, 'node_id': node_id} if share_type == 'node'
                    else {'start_day': day_raw, 'node_id': node_id, 'paths': paths})
        conn = _route_share_db()
        conn.execute('''INSERT INTO route_shares
            (share_id, share_type, version_id, hero, start_day, node_id,
             snapshot_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
            (share_id, share_type, metadata['version_id'], hero, day_raw, node_id,
             json.dumps(snapshot, ensure_ascii=False, separators=(',', ':')), created_at))
        conn.commit()
        return jsonify({'share_id': share_id, 'share_type': share_type,
                        'version_id': metadata['version_id'], 'hero': hero,
                        'start_day': day_raw, 'day': day_raw, 'node_id': node_id}), 201
    except _sqlite3.Error:
        if conn:
            conn.rollback()
        return jsonify({'error': 'share storage unavailable'}), 503
    finally:
        if conn:
            conn.close()


@app.route('/api/routes/share/<share_id>/event', methods=['POST'])
def api_routes_share_event(share_id):
    if not _ROUTE_SHARE_ID_RE.fullmatch(share_id or ''):
        return jsonify({'error': 'share not found'}), 404
    data = request.get_json(silent=True) or {}
    event_type = data.get('event_type')
    if event_type not in {'image_generated', 'image_downloaded', 'route_expanded'}:
        return jsonify({'error': 'invalid share event'}), 400
    conn = _route_share_db()
    try:
        row = conn.execute('SELECT share_type FROM route_shares WHERE share_id=?', (share_id,)).fetchone()
        if row is None:
            return jsonify({'error': 'share not found'}), 404
        now = datetime.utcnow().isoformat(timespec='seconds') + 'Z'
        conn.execute('INSERT INTO route_share_events (share_id,event_type,created_at) VALUES (?,?,?)',
                     (share_id, event_type, now))
        if event_type == 'route_expanded':
            conn.execute('UPDATE route_shares SET expand_count=expand_count+1 WHERE share_id=?', (share_id,))
        conn.commit()
        return jsonify({'ok': True}), 201
    finally:
        conn.close()


@app.route('/api/routes/share/<share_id>', methods=['GET'])
def api_routes_share_read(share_id):
    if not _ROUTE_SHARE_ID_RE.fullmatch(share_id or ''):
        return jsonify({'error': 'share not found'}), 404
    conn = _route_share_db()
    try:
        now = datetime.utcnow().isoformat(timespec='seconds') + 'Z'
        cursor = conn.execute('''UPDATE route_shares
            SET open_count=open_count+1, last_accessed_at=? WHERE share_id=?''', (now, share_id))
        if cursor.rowcount != 1:
            conn.rollback()
            return jsonify({'error': 'share not found'}), 404
        row = conn.execute('SELECT * FROM route_shares WHERE share_id=?', (share_id,)).fetchone()
        conn.commit()
        return jsonify(_route_share_snapshot(row))
    finally:
        conn.close()


@app.route('/api/routes/daily', methods=['GET'])
@routes_rate_limit
def api_routes_daily():
    return _day_stats_daily_response()


def _day_stats_batched_rows(conn, sql_template, fixed_params, values, batch_size=900):
    rows = []
    for start in range(0, len(values), batch_size):
        batch = values[start:start + batch_size]
        placeholders = ','.join('?' for _ in batch)
        rows.extend(conn.execute(
            sql_template.format(placeholders=placeholders),
            (*fixed_params, *batch),
        ).fetchall())
    return rows


def _day_stats_daily_response():
    version = (request.args.get('version') or 'latest').strip()
    hero = request.args.get('hero', '').strip()
    day_raw = request.args.get('day', '').strip()
    if not _valid_day_stats_hero(hero):
        return jsonify({'error': 'invalid hero'}), 400
    if not day_raw.isdigit() or not 1 <= int(day_raw) <= 99:
        return jsonify({'error': 'day must be between 1 and 99'}), 400
    if not _valid_day_stats_version(version):
        return _day_stats_invalid_version_response()
    day = int(day_raw)
    cache_key = _day_stats_result_cache_key(version, 'daily-v9', hero, day)
    cached = _day_stats_cache_get(cache_key)
    if cached is not None:
        return jsonify(cached)
    try:
        conn = _day_stats_connection()
    except (_sqlite3.Error, OSError):
        return jsonify({'error': 'day stats database unavailable'}), 503
    try:
        metadata, error = _day_stats_context(conn)
        if error:
            return error
        # Cache against the immutable resolved version so a fresh "latest"
        # build cannot reuse a previous version's payload.
        resolved_cache_key = _day_stats_result_cache_key(
            metadata['version_id'], 'daily-v9', hero, day
        )
        cached = _day_stats_cache_get(resolved_cache_key)
        if cached is not None:
            return jsonify(cached)
        nodes = [dict(row) for row in conn.execute('''SELECT node_id, rank, run_count,
                    day_observable_runs, day_share, core_items, core_support_runs,
                    core_support_rate, representative_items
                    FROM daily_archetype_nodes
                    WHERE version_id=? AND hero=? AND day=?
                    ORDER BY rank, node_id''', (metadata['version_id'], hero, day)).fetchall()]
        for display_rank, node in enumerate(nodes, start=1):
            node['rank'] = display_rank
            node['core_items'] = json.loads(node['core_items'])
            node['representative_items'] = json.loads(node['representative_items'])
            node['cards'] = _day_stats_cards(node['core_items'])
            node['representative_cards'] = _day_stats_cards(node['representative_items'])
            node['card_stats'] = [dict(card) for card in conn.execute('''SELECT card_id, role, support_runs, support_rate
                FROM daily_archetype_cards WHERE version_id=? AND node_id=? ORDER BY role, support_rate DESC''',
                (metadata['version_id'], node['node_id'])).fetchall()]
            for card in node['card_stats']:
                card['display'] = _day_stats_cards([card['card_id']])[0]
            node['signature_cards'] = _daily_route_representative_cards(
                conn, metadata['version_id'], node['node_id'], node['run_count'], node['core_items']
            )
        node_ids = [node['node_id'] for node in nodes]
        edges = []
        if node_ids:
            rows = conn.execute('''SELECT e.parent_day, e.parent_node_id, e.child_day,
                    e.child_node_id, e.run_count, e.parent_runs,
                    e.parent_observable_runs, e.continuation_rate,
                    e.transition_rate, e.stage_gap, e.edge_id
                    FROM daily_archetype_edges e
                    JOIN daily_archetype_nodes child
                      ON child.version_id=e.version_id AND child.node_id=e.child_node_id
                    WHERE e.version_id=? AND e.parent_day=?
                    ORDER BY e.transition_rate DESC, e.run_count DESC''',
                    (metadata['version_id'], day)).fetchall()
            edges = [dict(row) for row in rows if row['parent_node_id'] in node_ids]
            for edge in edges:
                edge['changes'] = [dict(card) for card in conn.execute('''SELECT change_kind, card_id, run_count, change_rate
                    FROM daily_archetype_edge_cards WHERE version_id=? AND edge_id=?
                    ORDER BY change_kind, change_rate DESC''',
                    (metadata['version_id'], edge['edge_id'])).fetchall()]
                for card in edge['changes']:
                    card['display'] = _day_stats_cards([card['card_id']])[0]
        directions_by_parent = _build_daily_route_directions(
            [
                {"node_id": row["node_id"], "day": row["day"],
                 "core_items": row["core_items"]}
                for row in conn.execute('''SELECT node_id, day, core_items
                    FROM daily_archetype_nodes WHERE version_id=? AND hero=?''',
                    (metadata['version_id'], hero)).fetchall()
            ],
            edges,
        )
        edge_ids = [edge['edge_id'] for edge in edges]
        edge_member_map = defaultdict(set)
        if edge_ids:
            for row in _day_stats_batched_rows(
                conn,
                '''SELECT edge_id, run_id FROM daily_archetype_edge_members
                   WHERE version_id=? AND edge_id IN ({placeholders})''',
                (metadata['version_id'],), edge_ids,
            ):
                edge_member_map[row['edge_id']].add(row['run_id'])
        run_ids = sorted({run_id for runs in edge_member_map.values() for run_id in runs})
        run_days = defaultdict(dict)
        if run_ids:
            for row in _day_stats_batched_rows(
                conn,
                '''SELECT run_id, day, item_signature FROM final_compositions
                   WHERE version_id=? AND run_id IN ({placeholders})''',
                (metadata['version_id'],), run_ids,
            ):
                run_days[row['run_id']][int(row['day'])] = frozenset(json.loads(row['item_signature']))
        directions = directions_by_parent
        for parent_directions in directions.values():
            for direction in parent_directions:
                for variant in direction['variants']:
                    child = next((row for row in conn.execute(
                        '''SELECT core_items FROM daily_archetype_nodes
                           WHERE version_id=? AND node_id=?''',
                        (metadata['version_id'], variant['child_node_id'])).fetchall()), None)
                    variant['target_core_items'] = json.loads(child['core_items']) if child else []
                    variant['target_cards'] = _day_stats_cards(variant['target_core_items'])
                    variant['direction_share'] = (
                        variant['run_count'] / direction['run_count']
                        if direction['run_count'] else 0.0
                    )
                detail = _build_daily_route_direction_details(
                    direction, edge_member_map, run_days
                )
                direction.update(detail)
                direction['target_cards'] = _day_stats_cards(direction['target_core_items'])
                direction['representative_cards'] = _day_stats_cards(direction['representative_items'])
                for card in direction['associated_cards']:
                    card['display'] = _day_stats_cards([card['card_id']])[0]
        payload = _day_stats_envelope(
            metadata, hero=hero, day=day, nodes=nodes, edges=edges,
            directions=directions,
        )
        _day_stats_cache_set(resolved_cache_key, payload, _DAY_STATS_VERSION_TTL)
        return jsonify(payload)
    finally:
        conn.close()


def _daily_route_node_row(conn, version_id, hero, day, node_id):
    return conn.execute('''SELECT day, node_id, rank, run_count, day_observable_runs,
            day_share, core_items, core_support_runs, core_support_rate, representative_items
        FROM daily_archetype_nodes
        WHERE version_id=? AND hero=? AND day=? AND node_id=?''',
        (version_id, hero, day, node_id)).fetchone()


def _daily_route_representative_cards(conn, version_id, node_id, run_count, core_items):
    """Choose 1-3 stable high-frequency cards for nodes without a formal core."""
    if core_items or not run_count:
        return []
    rows = [dict(row) for row in conn.execute('''SELECT card_id, support_runs, support_rate
        FROM daily_archetype_cards
        WHERE version_id=? AND node_id=? AND role!='core'
        ORDER BY support_rate DESC, support_runs DESC, card_id''',
        (version_id, node_id)).fetchall()]
    minimum_support = max(2, math.ceil(math.sqrt(run_count)))
    ranked = []
    z = 1.28
    for row in rows:
        support = int(row['support_runs'])
        if support < minimum_support:
            continue
        rate = float(row['support_rate'])
        denominator = 1 + z * z / run_count
        centre = rate + z * z / (2 * run_count)
        margin = z * math.sqrt((rate * (1 - rate) + z * z / (4 * run_count)) / run_count)
        row['stability_score'] = (centre - margin) / denominator
        ranked.append(row)
    if not ranked:
        return []
    threshold = max(0.08, ranked[0]['stability_score'] * 0.5)
    selected = [row for row in ranked if row['stability_score'] >= threshold][:3]
    for row in selected:
        row['display'] = _day_stats_cards([row['card_id']])[0]
    return selected


def _daily_route_member_runs(conn, version_id, day, node_id):
    return {row['run_id'] for row in conn.execute('''SELECT run_id
        FROM daily_archetype_members WHERE version_id=? AND day=? AND node_id=?''',
        (version_id, day, node_id)).fetchall()}


_DAILY_ROUTE_MAX_PATHS = 64
_DAILY_ROUTE_MAX_PATH_LENGTH = 16
_DAILY_ROUTE_MAX_TOTAL_NODES = 256


def _daily_route_validate_path_cost(raw_paths):
    """Bound attacker-controlled work before opening the statistics database."""
    if not isinstance(raw_paths, list) or not raw_paths:
        raise ValueError('paths must be a non-empty array')
    if len(raw_paths) > _DAILY_ROUTE_MAX_PATHS:
        raise ValueError(f'paths may contain at most {_DAILY_ROUTE_MAX_PATHS} paths')
    total_nodes = 0
    for raw_path in raw_paths:
        if not isinstance(raw_path, list) or not raw_path:
            raise ValueError('each path must be a non-empty array')
        if len(raw_path) > _DAILY_ROUTE_MAX_PATH_LENGTH:
            raise ValueError(
                f'each path may contain at most {_DAILY_ROUTE_MAX_PATH_LENGTH} nodes'
            )
        total_nodes += len(raw_path)
        if total_nodes > _DAILY_ROUTE_MAX_TOTAL_NODES:
            raise ValueError(
                f'paths may contain at most {_DAILY_ROUTE_MAX_TOTAL_NODES} total nodes'
            )


def _daily_route_node_rows(conn, version_id, hero):
    rows = conn.execute('''SELECT day, node_id, rank, run_count, day_observable_runs,
            day_share, core_items, core_support_runs, core_support_rate, representative_items
        FROM daily_archetype_nodes WHERE version_id=? AND hero=?''',
        (version_id, hero)).fetchall()
    by_key = {(int(row['day']), row['node_id']): row for row in rows}
    days_by_node = defaultdict(list)
    for row in rows:
        days_by_node[row['node_id']].append(int(row['day']))
    return by_key, days_by_node


def _daily_route_member_map(conn, version_id, node_keys):
    members = defaultdict(set)
    keys = sorted(set(node_keys))
    # Two bind variables per key plus version_id; stay below conservative
    # SQLite variable limits while retaining a constant number of queries.
    for start in range(0, len(keys), 400):
        batch = keys[start:start + 400]
        predicates = ' OR '.join('(day=? AND node_id=?)' for _ in batch)
        params = [version_id]
        for day, node_id in batch:
            params.extend((day, node_id))
        for row in conn.execute(f'''SELECT day, node_id, run_id
            FROM daily_archetype_members
            WHERE version_id=? AND ({predicates})''', params).fetchall():
            members[(int(row['day']), row['node_id'])].add(row['run_id'])
    return members


def _daily_route_parse_paths(raw_paths, conn, version_id, hero):
    _daily_route_validate_path_cost(raw_paths)
    node_rows, days_by_node = _daily_route_node_rows(conn, version_id, hero)
    parsed = []
    seen_paths = set()
    current = None
    origin = None
    for raw_path in raw_paths:
        path = []
        previous_day = None
        for index, raw_node in enumerate(raw_path):
            if isinstance(raw_node, dict):
                node_id = str(raw_node.get('node_id') or '').strip()
                day = raw_node.get('day')
                if not isinstance(day, int) or isinstance(day, bool):
                    raise ValueError('path node day must be an integer')
            else:
                node_id = str(raw_node).strip()
                candidates = days_by_node.get(node_id, ())
                if len(candidates) != 1:
                    raise ValueError('path node must resolve to exactly one day')
                day = candidates[0]
            if not _valid_day_stats_core_id(node_id) or (day, node_id) not in node_rows:
                raise ValueError('path node not found')
            if index and day <= previous_day:
                raise ValueError('path days must be strictly increasing')
            path.append((day, node_id))
            previous_day = day
        endpoint = path[-1]
        if origin is None:
            origin = path[0]
        elif path[0] != origin:
            raise ValueError('all paths must start at the same node')
        if current is None:
            current = endpoint
        elif endpoint != current:
            raise ValueError('all paths must end at the same node')
        canonical = tuple(path)
        if canonical not in seen_paths:
            seen_paths.add(canonical)
            parsed.append(path)
    return parsed, current


def _daily_route_path_runs(member_map, observed_days, path):
    runs = None
    for index, node_key in enumerate(path):
        node_runs = member_map.get(node_key, set())
        runs = set(node_runs) if runs is None else runs & node_runs
        if index:
            previous_day = path[index - 1][0]
            target_day = node_key[0]
            runs = {
                run_id for run_id in runs
                if next((day for day in observed_days.get(run_id, ()) if day > previous_day), None)
                == target_day
            }
    return runs or set()


@app.route('/api/routes/daily/node', methods=['GET'])
@app.route('/api/routes/daily/nodes/<node_id>', methods=['GET'])
@routes_rate_limit
def api_routes_daily_node(node_id=None):
    version = (request.args.get('version') or 'latest').strip()
    hero = request.args.get('hero', '').strip()
    day_raw = request.args.get('day', '').strip()
    node_id = node_id or request.args.get('node_id', '').strip()
    if (not _valid_day_stats_version(version) or not _valid_day_stats_hero(hero)
            or not day_raw.isdigit() or not 1 <= int(day_raw) <= 99
            or not _valid_day_stats_core_id(node_id)):
        return jsonify({'error': 'invalid node detail request'}), 400
    day = int(day_raw)
    metadata = _day_stats_cache_get(_day_stats_metadata_cache_key(version))
    if metadata is not None:
        cache_key = _day_stats_result_cache_key(
            metadata['version_id'], 'daily-node-v4', hero, day, node_id
        )
        cached = _day_stats_cache_get(cache_key)
        if cached is not None:
            return jsonify(cached)
    try:
        conn = _day_stats_connection()
    except (_sqlite3.Error, OSError):
        return jsonify({'error': 'day stats database unavailable'}), 503
    try:
        metadata = _day_stats_cached_metadata(conn, version)
        if metadata is None:
            return jsonify({'error': 'version not found'}), 404
        cache_key = _day_stats_result_cache_key(
            metadata['version_id'], 'daily-node-v4', hero, day, node_id
        )
        cached = _day_stats_cache_get(cache_key)
        if cached is not None:
            return jsonify(cached)
        row = _daily_route_node_row(conn, metadata['version_id'], hero, day, node_id)
        if row is None:
            return jsonify({'error': 'node not found'}), 404
        node = dict(row)
        node['core_items'] = json.loads(node['core_items'])
        node['representative_items'] = json.loads(node['representative_items'])
        member_runs = _daily_route_member_runs(conn, metadata['version_id'], day, node_id)
        snapshots = {}
        if member_runs:
            for snapshot in _day_stats_batched_rows(
                conn,
                '''SELECT run_id, item_signature FROM final_compositions
                   WHERE version_id=? AND day=? AND run_id IN ({placeholders})''',
                (metadata['version_id'], day), sorted(member_runs),
            ):
                snapshots[snapshot['run_id']] = frozenset(json.loads(snapshot['item_signature']))
        rankings = _build_daily_node_rankings(node['core_items'], snapshots)
        node['global_run_count'] = rankings['node_global_runs']
        node['cards'] = _day_stats_cards(node['core_items'])
        node['signature_cards'] = _daily_route_representative_cards(
            conn, metadata['version_id'], node_id, node['run_count'], node['core_items']
        )
        recommendations = []
        for item in rankings['recommended_compositions']:
            recommendations.append({
                'item_ids': item['items'],
                'cards': _daily_recommendation_cards(
                    conn, metadata['version_id'], day,
                    item.get('representative_run'), item['items']
                ),
                'run_count': item['run_count'], 'rate': item['rate'],
            })
        associated = rankings['associated_cards']
        for card in associated:
            card['display'] = _day_stats_cards([card['card_id']])[0]
        associated_skills = _daily_node_associated_skills(
            conn, metadata['version_id'], day, member_runs
        )
        for skill in associated_skills:
            skill['display'] = _day_stats_cards([skill['card_id']])[0]
        payload = _day_stats_envelope(
            metadata, hero=hero, day=day, node=node,
            recommended_compositions=recommendations, associated_cards=associated,
            associated_skills=associated_skills,
        )
        _day_stats_cache_set(cache_key, payload, _DAY_STATS_VERSION_TTL)
        return jsonify(payload)
    finally:
        conn.close()


@app.route('/api/routes/daily/expand', methods=['GET', 'POST'])
@routes_rate_limit
def api_routes_daily_expand():
    data = request.get_json(silent=True) if request.method == 'POST' else None
    data = data if isinstance(data, dict) else request.args
    version = str(data.get('version') or 'latest').strip()
    hero = str(data.get('hero') or '').strip()
    raw_paths = data.get('paths')
    if isinstance(raw_paths, str):
        try:
            raw_paths = json.loads(raw_paths)
        except ValueError:
            return jsonify({'error': 'paths must be valid JSON'}), 400
    if not _valid_day_stats_version(version) or not _valid_day_stats_hero(hero):
        return jsonify({'error': 'invalid path expansion request'}), 400
    try:
        _daily_route_validate_path_cost(raw_paths)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    try:
        conn = _day_stats_connection()
    except (_sqlite3.Error, OSError):
        return jsonify({'error': 'day stats database unavailable'}), 503
    try:
        metadata = _day_stats_cached_metadata(conn, version)
        if metadata is None:
            return jsonify({'error': 'version not found'}), 404
        try:
            paths, current = _daily_route_parse_paths(
                raw_paths, conn, metadata['version_id'], hero
            )
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        current_day, current_node_id = current
        member_map = _daily_route_member_map(
            conn, metadata['version_id'],
            (node_key for path in paths for node_key in path),
        )
        candidate_runs = set().union(*member_map.values()) if member_map else set()
        observed_days = defaultdict(list)
        if candidate_runs:
            for row in _day_stats_batched_rows(
                conn,
                '''SELECT run_id, day FROM daily_archetype_members
                   WHERE version_id=? AND run_id IN ({placeholders})
                   ORDER BY run_id, day''',
                (metadata['version_id'],), sorted(candidate_runs),
            ):
                observed_days[row['run_id']].append(int(row['day']))
        path_runs_by_index = []
        path_runs = set()
        for path in paths:
            runs = _daily_route_path_runs(member_map, observed_days, path)
            if len(path) > 1 and not runs:
                return jsonify({'error': 'path transition is not a next observed Day'}), 400
            path_runs_by_index.append(runs)
            path_runs.update(runs)
        next_members = defaultdict(set)
        # Branches belong to the current node, not to the intersection of the
        # paths selected by the caller. The selected paths are only annotations
        # (path_run_count/path_indexes); using path_runs here hides legitimate
        # late transformations that diverge from an earlier displayed path.
        current_node_runs = member_map.get((current_day, current_node_id), set())
        branch_runs = current_node_runs
        if branch_runs:
            for row in _day_stats_batched_rows(
                conn,
                '''SELECT m.node_id, m.day, m.run_id
                   FROM daily_archetype_members m
                   JOIN (
                       SELECT version_id, run_id, MIN(day) AS next_day
                       FROM daily_archetype_members
                       WHERE version_id=? AND day>? AND run_id IN ({placeholders})
                       GROUP BY version_id, run_id
                   ) next ON next.run_id=m.run_id AND next.next_day=m.day
                          AND m.version_id=next.version_id''',
                (metadata['version_id'], current_day),
                sorted(branch_runs),
            ):
                next_members[(int(row['day']), row['node_id'])].add(row['run_id'])
        observable_runs = set().union(*next_members.values()) if next_members else set()
        observable = len(observable_runs)
        threshold = min(15, max(3, math.ceil(observable * 0.03)))
        branches = []
        visible_runs = set()
        for (target_day, child_node_id), runs in next_members.items():
            if len(runs) < threshold:
                continue
            child = _daily_route_node_row(
                conn, metadata['version_id'], hero, target_day, child_node_id
            )
            if child is None:
                continue
            child = dict(child)
            child['core_items'] = json.loads(child['core_items'])
            child['representative_items'] = json.loads(child['representative_items'])
            child['cards'] = _day_stats_cards(child['core_items'])
            child['signature_cards'] = _daily_route_representative_cards(
                conn, metadata['version_id'], child_node_id, child['run_count'], child['core_items']
            )
            count = len(runs)
            branches.append({
                'node': child, 'node_id': child_node_id, 'day': target_day,
                'target_day': target_day, 'day_gap': target_day - current_day,
                'skipped_days': target_day - current_day - 1,
                'is_gap': target_day > current_day + 1,
                'path_run_count': count,
                'transition_rate': count / observable if observable else 0.0,
                'path_indexes': [
                    index for index, path_runs_for_index in enumerate(path_runs_by_index)
                    if path_runs_for_index & runs
                ],
            })
            visible_runs.update(runs)
        branches.sort(key=lambda row: (
            -row['path_run_count'], row['target_day'], row['node_id']
        ))
        payload = _day_stats_envelope(
            metadata, hero=hero, current_day=current_day,
            current_node_id=current_node_id, path_run_count=len(path_runs),
            path_observable_runs=observable, display_threshold=threshold,
            branches=branches, hidden_run_count=observable - len(visible_runs),
            visible_coverage_rate=len(visible_runs) / observable if observable else 0.0,
        )
        return jsonify(payload)
    finally:
        conn.close()


@app.route('/api/routes/daily/summary', methods=['GET'])
@routes_rate_limit
def api_routes_daily_summary():
    version = (request.args.get('version') or 'latest').strip()
    hero = request.args.get('hero', '').strip()
    if not _valid_day_stats_hero(hero):
        return jsonify({'error': 'invalid hero'}), 400
    if not _valid_day_stats_version(version):
        return _day_stats_invalid_version_response()
    cache_key = _day_stats_result_cache_key(version, 'daily-summary-v7', hero)
    cached = _day_stats_cache_get(cache_key)
    if cached is not None:
        return jsonify(cached)
    try:
        conn = _day_stats_connection()
    except (_sqlite3.Error, OSError):
        return jsonify({'error': 'day stats database unavailable'}), 503
    try:
        metadata, error = _day_stats_context(conn)
        if error:
            return error
        resolved_cache_key = _day_stats_result_cache_key(
            metadata['version_id'], 'daily-summary-v7', hero
        )
        cached = _day_stats_cache_get(resolved_cache_key)
        if cached is not None:
            return jsonify(cached)
        rows = [dict(row) for row in conn.execute('''SELECT day, node_id, rank, run_count,
                    day_observable_runs, day_share, core_items, core_support_runs,
                    core_support_rate, representative_items
                    FROM daily_archetype_nodes
                    WHERE version_id=? AND hero=?
                    ORDER BY day, rank''', (metadata['version_id'], hero)).fetchall()]
        next_display_rank = None
        display_rank = 0
        for row in rows:
            if next_display_rank != row['day']:
                next_display_rank = row['day']
                display_rank = 0
            display_rank += 1
            row['rank'] = display_rank
            row['core_items'] = json.loads(row['core_items'])
            row['representative_items'] = json.loads(row['representative_items'])
            row['cards'] = _day_stats_cards(row['core_items'])
        payload = _day_stats_envelope(metadata, hero=hero, nodes=rows)
        _day_stats_cache_set(resolved_cache_key, payload, _DAY_STATS_VERSION_TTL)
        return jsonify(payload)
    finally:
        conn.close()


@app.route('/api/routes/latest', methods=['GET'])
@routes_rate_limit
def api_routes_latest():
    return _day_stats_latest_response()


@app.route('/api/routes/cores', methods=['GET'])
@routes_rate_limit
def api_routes_cores():
    return _day_stats_cores_response()


@app.route('/api/routes/cores/<core_id>', methods=['GET'])
@routes_rate_limit
def api_routes_core(core_id):
    return _day_stats_core_route_response(core_id)


@app.route('/api/runs/<run_id>', methods=['GET'])
@rate_limit
def api_run_detail(run_id):
    # Public run IDs are opaque identifiers, never SQL or paths.
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', run_id):
        return jsonify({'error': '无效的对局链接'}), 400
    client = None
    try:
        client = RunsQuery(db_path=RUNS_DB_PATH)
        run = client.get_run(run_id)
        if run is None:
            return jsonify({'error': '这条对局不存在或已移除，可返回阵容查询查找其他阵容'}), 404
        return jsonify({'run': run})
    except Exception:
        app.logger.exception('Public run detail unavailable')
        return jsonify({'error': '对局暂时无法读取，请稍后重试'}), 503
    finally:
        if client is not None and client.conn is not None:
            client.conn.close()



@app.route('/api/runs', methods=['GET'])
@rate_limit
def api_runs():
    hero = request.args.get('hero', '').strip() or None
    cards_raw = request.args.get('cards', '').strip()
    cards = [c.strip() for c in cards_raw.split('+') if c.strip()] or None
    try:
        card_filters = normalize_run_card_filters(request.args.get('card_filters'))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    log_cards = (cards or []) + [entry['name'] for entry in card_filters]
    days = request.args.get('days', type=int)
    day = request.args.get('day', type=int)
    if day is not None and day < 1:
        return jsonify({'error': '游戏 Day 必须大于等于 1'}), 400
    min_wins = request.args.get('min_wins', default=10, type=int)
    page = request.args.get('page', default=1, type=int)
    rank_filter = request.args.get('rank', 'all')

    try:
        client = RunsQuery(db_path=RUNS_DB_PATH)
        client.load()
        if hero:
            resolved = client.resolve_hero(hero)
            if not resolved:
                return jsonify({'error': f'未识别的英雄: {hero}'}), 400
            hero = resolved
        result = client.query(hero=hero, cards=cards, days=days, min_wins=min_wins,
                              page=page, rank_filter=rank_filter, day=day,
                              card_filters=card_filters)
        if request.headers.get('X-Search-Action') == 'user':
            try:
                # Query() returns total=0 for unknown cards and for no matching runs.
                # Its in-memory resolver distinguishes them without another run query.
                g.search_resolved_cards = {}
                for name in log_cards:
                    ids = client.find_card_ids(name)
                    if not ids:
                        g.search_unrecognized = True
                        continue
                    labels = {client.card_display_info(card_id).get('name') for card_id in ids}
                    if len(labels) == 1 and next(iter(labels)):
                        g.search_resolved_cards[name.strip().casefold()] = next(iter(labels))
            except Exception:
                g.search_resolution_failed = True
                app.logger.warning('Search card resolution unavailable')
        ip = _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0].strip())
        _log_query('runs', {'hero': hero, 'cards': log_cards, 'card_filters': card_filters,
                            'days': days, 'day': day,
                            'min_wins': min_wins, 'page': page, 'rank': rank_filter},
                   ip, result.get('total', 0), True)
        return jsonify(result)
    except Exception as e:
        ip = _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0].strip())
        _log_query('runs', {'hero': hero, 'cards': log_cards, 'card_filters': card_filters,
                            'days': days, 'day': day,
                            'min_wins': min_wins, 'page': page}, ip, 0, False)
        return jsonify({'error': str(e)}), 500


@app.route('/api/winrate', methods=['GET'])
@rate_limit
def api_winrate():
    cards_raw = request.args.get('cards', '').strip()
    hero_raw = request.args.get('hero', '').strip() or None
    days = request.args.get('days', type=int)
    rank_filter = request.args.get('rank', 'all')
    # multi=1 时 cards 为逗号分隔的多张卡，返回数组
    multi = request.args.get('multi', '0') == '1'

    if not cards_raw:
        return jsonify({'error': '请指定至少一张卡牌'}), 400

    try:
        client = RunsQuery()
        client.load()
        hero = client.resolve_hero(hero_raw) if hero_raw else None
        ip = _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0].strip())

        # 走 Redis 缓存的条件：无 days/hero/rank 过滤，且缓存已就绪
        use_cache = (_winrate_cache_ready and not days and not hero and rank_filter == 'all')

        if multi:
            card_list = [c.strip() for c in cards_raw.split(',') if c.strip()]
            results = []
            cache_groups = []
            for card in card_list:
                cards = [c.strip() for c in card.split('+') if c.strip()]
                if use_cache:
                    card_ids_sets = []
                    not_found = []
                    card_names = []
                    card_details = []
                    for cn in cards:
                        ids = client.find_card_ids(cn)
                        if not ids:
                            not_found.append(cn)
                        else:
                            card_ids_sets.append(set(ids))
                            primary_id = ids[0]
                            display = client.card_display_info(primary_id)
                            card_names.append(display['name'])
                            card_details.append(display)
                    cache_groups.append(card_ids_sets)
                    r = {'card_names': card_names, 'card_details': card_details, 'not_found': not_found, 'tag': card}
                else:
                    r = client.winrate(cards=cards, hero=hero, days=days, rank_filter=rank_filter)
                    r['tag'] = card
                results.append(r)
            if use_cache:
                _fill_cached_winrates(results, cache_groups)
            _log_query('winrate', {'cards': card_list, 'hero': hero_raw, 'days': days, 'rank': rank_filter}, ip, len(results), True)
            return jsonify({'results': results, 'phase': CURRENT_PHASE})
        else:
            cards = [c.strip() for c in cards_raw.split('+') if c.strip()]
            if not cards:
                return jsonify({'error': '请指定至少一张卡牌'}), 400
            if use_cache:
                card_ids_sets = []
                not_found = []
                card_names = []
                card_details = []
                for card_name in cards:
                    ids = client.find_card_ids(card_name)
                    if not ids:
                        not_found.append(card_name)
                    else:
                        card_ids_sets.append(set(ids))
                        display = client.card_display_info(ids[0])
                        card_names.append(display['name'])
                        card_details.append(display)
                total, ten_win = _winrate_from_cache(card_ids_sets) if card_ids_sets else (0, 0)
                result = {
                    'total': total,
                    'ten_win': ten_win,
                    'rate': ten_win / total if total else 0.0,
                    'card_names': card_names,
                    'card_details': card_details,
                    'not_found': not_found,
                }
            else:
                result = client.winrate(cards=cards, hero=hero, days=days, rank_filter=rank_filter)
            _log_query('winrate', {'cards': cards, 'hero': hero_raw, 'days': days, 'rank': rank_filter}, ip, result.get('total', 0), True)
            return jsonify(result)
    except Exception as e:
        ip = _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0].strip())
        _log_query('winrate', {'cards': cards_raw, 'hero': hero_raw, 'days': days}, ip, 0, False)
        return jsonify({'error': str(e)}), 500


@app.route('/api/partner', methods=['GET'])
@rate_limit
def api_partner():
    card = request.args.get('card', '').strip()
    days = request.args.get('days', type=int)
    rank_filter = request.args.get('rank', 'all')

    if not card:
        return jsonify({'error': '请指定卡牌名称'}), 400

    try:
        client = RunsQuery()
        client.load()
        result = client.partner(card=card, days=days, rank_filter=rank_filter)
        ip = _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0].strip())
        _log_query('partner', {'card': card, 'days': days, 'rank': rank_filter}, ip, len(result.get('by_winrate', [])), True)
        return jsonify(result)
    except Exception as e:
        ip = _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0].strip())
        _log_query('partner', {'card': card, 'days': days}, ip, 0, False)
        return jsonify({'error': str(e)}), 500


@app.route('/api/heroes', methods=['GET'])
def api_heroes():
    from plugins.bazaar_plugin.runs_query import HERO_EN_TO_ZH
    return jsonify([{'zh': zh, 'en': en} for en, zh in HERO_EN_TO_ZH.items()])





@app.route('/api/card_search')
def api_card_search():
    """模糊搜索卡牌名，从预热索引查询，返回中英文名。"""
    q = request.args.get('q', '').strip()
    if not q or len(q) > 40:
        return jsonify([])
    try:
        q_lower = q.lower().replace(' ', '')
        results = []
        for item in _card_search_index:
            if request.args.get('type') == 'item' and str(item.get('type', '')).lower() != 'item':
                continue
            zh_norm = item['zh'].replace(' ', '')
            en_norm = item['en'].lower().replace(' ', '')
            if q_lower in zh_norm or q_lower in en_norm:
                results.append(item)
            if len(results) >= 20:
                break

        def sort_key(r):
            zh_n = r['zh'].replace(' ', '')
            en_n = r['en'].lower().replace(' ', '')
            zh_prefix = zh_n.startswith(q_lower) or r['zh'].startswith(q)
            en_prefix = en_n.startswith(q_lower)
            return (0 if zh_prefix else (1 if en_prefix else 2), r['zh'])

        results.sort(key=sort_key)
        return jsonify(results[:10])
    except Exception as e:
        return jsonify([])


@app.route('/api/suggestions')
def api_suggestions():
    try:
        conn = _sqlite3.connect(QUERY_STATS_DB)
        rows = conn.execute(
            "SELECT params_json, query_type FROM query_log WHERE success=1 ORDER BY id DESC LIMIT 500"
        ).fetchall()
        conn.close()

        from collections import Counter
        hero_counter = Counter()
        card_counter = Counter()

        for params_json, qtype in rows:
            try:
                p = json.loads(params_json)
            except Exception:
                continue
            # 英雄
            hero = p.get('hero')
            if hero:
                from plugins.bazaar_plugin.runs_query import HERO_EN_TO_ZH
                hero_counter[HERO_EN_TO_ZH.get(hero, hero)] += 1
            # 卡牌
            cards = p.get('cards') or []
            if isinstance(cards, str):
                cards = [cards]
            for c in cards:
                if c:
                    card_counter[c] += 1
            card = p.get('card')
            if card:
                card_counter[card] += 1

        return jsonify({
            'heroes': [{'name': k, 'count': v} for k, v in hero_counter.most_common(7)],
            'cards': [{'name': k, 'count': v} for k, v in card_counter.most_common(10)],
        })
    except Exception as e:
        return jsonify({'heroes': [], 'cards': []}), 200


@app.route('/api/card_art_proxy')
def card_art_proxy():
    """为分享图提供同源 BazaarDB 卡图：落盘缓存 + 单飞锁，避免并发分享重复拉 CDN。"""
    raw_url = request.args.get('url', '')
    parsed = urllib.parse.urlparse(raw_url)
    if parsed.scheme != 'https' or parsed.netloc != 's.bazaardb.gg' or not parsed.path.startswith('/v1/'):
        abort(400)
    suffix = os.path.splitext(parsed.path)[1].lower()
    if suffix not in ('.webp', '.png', '.jpg', '.jpeg'):
        abort(400)
    cache_dir = '/opt/qiubot/web_runs/cache/share_card_art'
    cache_key = hashlib.sha256(raw_url.encode('utf-8')).hexdigest()
    cache_path = os.path.join(cache_dir, cache_key + suffix)
    mime_types = {'.webp': 'image/webp', '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg'}
    content_type = mime_types[suffix]
    if os.path.isfile(cache_path):
        return send_file(cache_path, mimetype=content_type, max_age=2678400)
    lock = _card_art_proxy_locks.setdefault(cache_key, threading.Lock())
    with lock:
        if os.path.isfile(cache_path):
            return send_file(cache_path, mimetype=content_type, max_age=2678400)
        try:
            upstream = urllib.request.Request(raw_url, headers={'User-Agent': 'BazaarQiuBot/1.0'})
            with urllib.request.urlopen(upstream, timeout=10) as response:
                upstream_type = response.headers.get_content_type()
                if upstream_type != content_type:
                    abort(502)
                payload = response.read()
            os.makedirs(cache_dir, exist_ok=True)
            temp_path = cache_path + '.tmp'
            with open(temp_path, 'wb') as file:
                file.write(payload)
            os.replace(temp_path, cache_path)
            return Response(payload, content_type=content_type,
                            headers={'Cache-Control': 'public, max-age=2678400'})
        except Exception:
            abort(502)
        finally:
            _card_art_proxy_locks.pop(cache_key, None)


@app.route('/api/card_img/<path:tex_name>')
def card_img(tex_name):
    img_dir = '/opt/qiubot/plugins/bazaar_plugin/cache/card_images'
    img_path = os.path.join(img_dir, tex_name + '.png')
    if not os.path.exists(img_path):
        abort(404)
    return send_file(img_path, mimetype='image/png')



@app.route('/api/ingest', methods=['POST'])
def api_ingest():
    """采集脚本专用：批量写入 runs 数据"""
    if not _ingest_authorized():
        return jsonify({'error': 'unauthorized'}), 401

    data = request.get_json(silent=True)
    if not data or not isinstance(data, list):
        return jsonify({'error': 'body must be a JSON array'}), 400

    db_path = RUNS_DB_PATH
    try:
        new_count = 0
        eligible_snapshot_jobs = []
        cache_updates = []
        # with conn 负责提交/回滚；closing 保证 COMMIT 失败也立即释放连接和锁。
        with closing(_sqlite3.connect(db_path, timeout=30)) as conn:
            columns = {row[1] for row in conn.execute('PRAGMA table_info(runs)')}
            if 'snapshots_json' not in columns:
                conn.execute('ALTER TABLE runs ADD COLUMN snapshots_json TEXT')
            _ensure_snapshot_job_schema(conn)
            _ensure_combat_snapshot_schema(conn)
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                for run in data:
                    if not isinstance(run, dict):
                        continue
                    wins = run.get('statWins') or 0
                    if not isinstance(wins, (int, float)) or wins < 1:
                        continue
                    conn.execute('SAVEPOINT ingest_run')
                    try:
                        items_json = json.dumps(run.get('items', []), ensure_ascii=False)
                        card_ids_text = ' '.join(
                            item['cardId'] for item in (run.get('items') or [])
                            if isinstance(item, dict) and isinstance(item.get('cardId'), str)
                        )
                        inserted = conn.execute("""INSERT OR IGNORE INTO runs
                            (id, hero, username, created_at, items_json, skills_json, combats_json,
                             snapshots_json, stat_wins, stat_losses, player_rating, player_rating_after,
                             player_rank, player_rank_after, screenshot_url, raw_json, collected_at, season, phase, card_ids_text)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (run['id'], run.get('hero'), run.get('username'), run.get('createdAt'),
                             items_json, json.dumps(run.get('skills', []), ensure_ascii=False),
                             json.dumps(run.get('combats', []), ensure_ascii=False),
                             json.dumps(run.get('combatSnapshots', []), ensure_ascii=False),
                             run.get('statWins'), run.get('statLosses'),
                             run.get('playerRating'), run.get('playerRatingAfter'),
                             run.get('playerRank'), run.get('playerRankAfter'), run.get('screenshotUrl'),
                             json.dumps(run, ensure_ascii=False), datetime.now().isoformat(),
                             RUNS_SEASON_ID, CURRENT_PHASE, card_ids_text)).rowcount > 0
                        if inserted:
                            _insert_combat_snapshots(conn, run)
                    except _sqlite3.Error:
                        # 锁、磁盘等数据库异常必须回滚整批，不能伪报入库成功。
                        raise
                    except (AttributeError, KeyError, TypeError, ValueError):
                        conn.execute('ROLLBACK TO ingest_run')
                        conn.execute('RELEASE ingest_run')
                        app.logger.warning('Skipping malformed ingest run', exc_info=True)
                        continue
                    conn.execute('RELEASE ingest_run')
                    if inserted:
                        new_count += 1
                        cache_updates.append((items_json, wins))
                        if ENABLE_DAY_SNAPSHOT_QUEUE and _day_snapshot_store.eligible(
                                run.get('playerRank'), wins):
                            eligible_snapshot_jobs.append({
                                'run_id': run['id'], 'season': RUNS_SEASON_ID,
                                'phase': CURRENT_PHASE, 'hero': run.get('hero'),
                                'player_rank': run.get('playerRank'), 'stat_wins': wins,
                            })
                total = conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0]
        if new_count:
            # 当前 Phase 有新 run 后，使所有派生统计缓存失效。
            from plugins.bazaar_plugin import runs_query as _runs_query
            _runs_query._card_tier_cache.clear()
            _runs_query._hero_overview_cache.clear()
            from plugins.bazaar_plugin.comp_analysis_store import invalidate as invalidate_comp_analysis
            invalidate_comp_analysis()
        # Redis/派生缓存操作一律在 SQLite 提交并关闭后执行。
        for items_json, wins in cache_updates:
            _winrate_cache_append(items_json, wins)
        snapshot_queue_errors = []
        if ENABLE_DAY_SNAPSHOT_QUEUE and _day_snapshot_store_error:
            snapshot_queue_errors.append({'error': 'day snapshot store unavailable'})
        elif ENABLE_DAY_SNAPSHOT_QUEUE:
            for job in eligible_snapshot_jobs:
                try:
                    _day_snapshot_store.enqueue_if_eligible(**job)
                except Exception as exc:
                    snapshot_queue_errors.append({
                        'run_id': job['run_id'], 'error': str(exc)[:200]})
        return jsonify({
            'ok': True,
            'new': new_count,
            'total': total,
            'snapshot_jobs_eligible': len(eligible_snapshot_jobs),
            'snapshot_queue_errors': snapshot_queue_errors,
        })
    except _sqlite3.OperationalError as e:
        app.logger.exception('Runs ingest database operation failed')
        code = getattr(e, 'sqlite_errorcode', 0) or 0
        if (code & 0xff) in (_sqlite3.SQLITE_BUSY, _sqlite3.SQLITE_LOCKED):
            return jsonify({'error': 'database is busy; retry ingest'}), 503, {'Retry-After': '2'}
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        app.logger.exception('Runs ingest failed')
        return jsonify({'error': str(e)}), 500



@app.route('/api/snapshot-jobs/status', methods=['GET'])
def api_snapshot_jobs_status():
    if not _ingest_authorized():
        return jsonify({'error': 'unauthorized'}), 401
    unavailable = _require_snapshot_store()
    if unavailable:
        return unavailable
    return jsonify({'ok': True, **_day_snapshot_store.status(), 'store': 'day-snapshots'})


@app.route('/api/snapshot-jobs/claim', methods=['POST'])
def api_snapshot_jobs_claim():
    if not _ingest_authorized():
        return jsonify({'error': 'unauthorized'}), 401
    body = request.get_json(silent=True) or {}
    limit = body.get('limit', 5)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 20:
        return jsonify({'error': 'limit must be an integer between 1 and 20'}), 400
    unavailable = _require_snapshot_store()
    if unavailable:
        return unavailable
    return jsonify({'jobs': _day_snapshot_store.claim(
        limit=limit, lease_minutes=SNAPSHOT_LEASE_MINUTES)})


@app.route('/api/snapshot-jobs/<run_id>', methods=['PUT'])
def api_snapshot_job_complete(run_id):
    if not _ingest_authorized():
        return jsonify({'error': 'unauthorized'}), 401
    body = request.get_json(silent=True) or {}
    lease_token = body.get('leaseToken')
    if not isinstance(lease_token, str) or not 16 <= len(lease_token) <= 128:
        return jsonify({'error': 'valid leaseToken is required'}), 400
    unavailable = _require_snapshot_store()
    if unavailable:
        return unavailable
    try:
        if body.get('error'):
            status = _day_snapshot_store.complete_failure(
                run_id, body['error'], lease_token, http_status=body.get('httpStatus'),
                elapsed_ms=body.get('elapsedMs'), error_type=body.get('errorType'))
            return jsonify({'ok': True, 'status': status})
        snapshots = body.get('combatSnapshots')
        if not isinstance(snapshots, list):
            return jsonify({'error': 'combatSnapshots must be a list'}), 400
        if not snapshots:
            status = _day_snapshot_store.complete_failure(
                run_id, 'RSC response contains no CombatStart snapshots', lease_token,
                http_status=body.get('httpStatus'), elapsed_ms=body.get('elapsedMs'),
                error_type='EmptySnapshotPayload')
            return jsonify({'ok': True, 'status': status})
        if len(snapshots) > 50:
            return jsonify({'error': 'combatSnapshots exceeds maximum length'}), 400
        _day_snapshot_store.complete_success(
            run_id, snapshots, lease_token,
            http_status=body.get('httpStatus', 200), elapsed_ms=body.get('elapsedMs'))
        return jsonify({'ok': True, 'status': 'success'})
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 409


@app.route('/api/snapshot-jobs/backfill-current-phase', methods=['POST'])
def api_snapshot_jobs_backfill_current_phase():
    if not _ingest_authorized():
        return jsonify({'error': 'unauthorized'}), 401
    body = request.get_json(silent=True) or {}
    unavailable = _require_snapshot_store()
    if unavailable:
        return unavailable
    if body.get('season') not in (None, RUNS_SEASON_ID) or body.get('phase') not in (None, CURRENT_PHASE):
        return jsonify({'error': 'only current season/phase can be backfilled'}), 400
    result = _day_snapshot_store.backfill_current_phase(
        '/opt/qiubot/data/bazaar_runs.db', RUNS_SEASON_ID, CURRENT_PHASE)
    return jsonify({'ok': True, **result, 'store': 'day-snapshots'})


@app.route('/api/card-tier', methods=['GET'])
@rate_limit
def api_card_tier():
    """返回当前职业、筛选条件下的卡牌 T 表。"""
    hero_raw = request.args.get('hero', '').strip()
    days = request.args.get('days', type=int)
    rank_filter = request.args.get('rank', 'all')
    if days not in (None, 1, 3, 7):
        return jsonify({'error': '时间范围仅支持本版本全部、近1天、近3天或近7天'}), 400
    if rank_filter not in ('all', 'legendary'):
        return jsonify({'error': '段位仅支持全部或传奇'}), 400
    ip = _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr))
    if not hero_raw:
        return jsonify({'error': '请指定职业'}), 400
    try:
        query = RunsQuery()
        query.load()
        hero = query.resolve_hero(hero_raw)
        if not hero:
            return jsonify({'error': f'未知职业: {hero_raw}'}), 400
        result = query.card_tier_table(hero=hero, days=days, rank_filter=rank_filter)
        _log_query('card_tier', {'hero': hero_raw, 'days': days, 'rank': rank_filter}, ip,
                   sum(len(group.get('cards', [])) for group in result.get('tiers', [])), True)
        return jsonify(result)
    except Exception as exc:
        _log_query('card_tier', {'hero': hero_raw, 'days': days, 'rank': rank_filter}, ip, 0, False)
        return jsonify({'error': str(exc)}), 500


@app.route('/api/topcard', methods=['GET'])
def api_topcard():
    from plugins.bazaar_plugin.runs_query import RunsQuery
    hero = request.args.get('hero', '').strip()
    top_n = min(int(request.args.get('top', 5)), 30)
    days = request.args.get('days')
    if days:
        days = int(days)
    all_phases = request.args.get('all_phases') == 'true'
    sort_by = request.args.get('sort_by', 'total')  # total/rate/ten_win
    rank_filter = request.args.get('rank', 'legendary')  # legendary/all
    ip = _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr))
    try:
        query = RunsQuery()
        result = query.topcard(hero=hero, top_n=top_n, days=days, all_phases=all_phases, sort_by=sort_by, rank_filter=rank_filter)
        _log_query('topcard', {'hero': hero, 'top': top_n, 'days': days, 'all_phases': all_phases, 'sort_by': sort_by, 'rank': rank_filter}, ip, len(result.get('top', [])), True)
        return jsonify({**result, 'season': RUNS_SEASON_ID, 'phase': None if all_phases else CURRENT_PHASE})
    except Exception as e:
        _log_query('topcard', {'hero': hero}, ip, 0, False)
        return jsonify({'error': str(e)}), 500




@app.route('/api/comp', methods=['GET'])
@rate_limit
def api_comp():
    hero_raw = request.args.get('hero', '').strip()
    try:
        n = min(max(int(request.args.get('n', 3)), 2), 4)
        top_k = min(int(request.args.get('top', 10)), 20)
    except ValueError:
        return jsonify({'error': 'n 和 top 必须为整数'}), 400
    all_phases = request.args.get('all_phases') == 'true'
    ip = _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr))
    if not hero_raw:
        return jsonify({'error': '请指定职业'}), 400
    try:
        query = RunsQuery()
        hero = query.resolve_hero(hero_raw)
        if not hero:
            return jsonify({'error': f'未知职业: {hero_raw}'}), 400
        snapshot = app.extensions.get('comp_board_snapshot')
        if snapshot is not None:
            item = snapshot.get(hero)
            if item is None:
                g.comp_board_source = 'unavailable'
                app.logger.warning('comp_board_unavailable reason=missing_or_expired')
                response = jsonify(error='阵容榜数据正在更新，请稍后重试', code='query_board_unavailable', retryable=True)
                response.status_code = 503
                response.headers['Retry-After'] = '30'
                response.cache_control.no_store = True
                return response
            result, age = item
            g.comp_board_source = 'snapshot'
            _log_query('comp', {'hero': hero_raw, 'n': n}, ip, len(result['layers']), True)
            response = jsonify(result)
            response.headers['X-QiuBot-Result-Age'] = str(age)
            response.cache_control.no_store = True
            return response
        g.comp_board_source = 'live'
        result = query.comp(hero=hero, n=n, top_k=top_k, all_phases=all_phases)
        _log_query('comp', {'hero': hero_raw, 'n': n}, ip, len(result.get('groups', [])), True)
        return jsonify(result)
    except Exception as e:
        _log_query('comp', {'hero': hero_raw}, ip, 0, False)
        return jsonify({'error': str(e)}), 500


@app.route('/api/comp/card', methods=['GET'])
@rate_limit
def api_comp_card():
    from plugins.bazaar_plugin.runs_query import RunsQuery
    from plugins.bazaar_plugin.comp_analysis_store import analyze
    card_raw = request.args.get('card', '').strip()
    hero_raw = request.args.get('hero', '').strip()
    rank_filter = request.args.get('rank', 'all')
    ip = _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr))
    query = None
    try:
        raw_ids = request.args.get('card_ids')
        card_ids = json.loads(raw_ids) if raw_ids else []
        raw_names = request.args.get('cards')
        names = json.loads(raw_names) if raw_names and raw_names.startswith('[') else (raw_names or card_raw).split('+')
        names = [name.strip() for name in names if isinstance(name, str) and name.strip()] if isinstance(names, list) else []
        if not isinstance(card_ids, list) or len(card_ids) > 5 or any(not isinstance(cid, str) or not cid or len(cid) > 160 for cid in card_ids):
            raise ValueError('请选择 1–5 张有效物品')
        if not card_ids and (not names or len(names) > 5 or any(len(name) > 160 for name in names)):
            raise ValueError('请选择 1–5 张物品，多张物品需同时包含')
        days_raw = request.args.get('days', '')
        if days_raw and (not days_raw.isdigit() or not 1 <= int(days_raw) <= 365):
            raise ValueError('最近天数须为 1–365 的整数')
        query = RunsQuery(db_path=RUNS_DB_PATH)
        query.load()
        if not card_ids:
            for name in names:
                matches = _find_card_search_matches(name)
                if not matches:
                    candidate_ids = query.find_card_ids(name)
                    matches = []
                    for candidate_id in candidate_ids:
                        display = query.card_display_info_cached(candidate_id)
                        if name.casefold().replace(' ', '') in (display['name'].casefold().replace(' ', ''), display['name_en'].casefold().replace(' ', '')):
                            matches.append({'cardId': candidate_id})
                if not matches:
                    return jsonify({'error': f'未找到物品: {name}'}), 404
                card_ids.append(matches[0]['cardId'])
        for cid in card_ids:
            image = query._card_image_info(cid)
            info = query._safe_mapping_info(cid)
            if not image and not info:
                raise ValueError('存在无效的物品，请重新从联想列表选择')
            if str(image.get('type') or info.get('type') or '').lower() != 'item':
                raise ValueError('阵容分析仅支持物品筛选，技能作为搭配结果展示')
        hero = query.resolve_hero(hero_raw) if hero_raw else ''
        if hero_raw and not hero:
            raise ValueError(f'未知职业: {hero_raw}')
        result = analyze(query, card_ids, season=RUNS_SEASON_ID, phase=CURRENT_PHASE,
                         hero=hero, rank=rank_filter, days=int(days_raw) if days_raw else None,
                         sort=request.args.get('sort', 'reliable'),
                         qq_view=request.args.get('view') == 'qq')
        _log_query('comp_card', {'cards': [c['name'] for c in result['anchors']], 'hero': hero_raw,
                               'days': result['scope']['days'], 'rank': rank_filter}, ip, len(result['groups']), True)
        return jsonify(result)
    except (json.JSONDecodeError, TypeError):
        return jsonify({'error': '无效的阵容分析条件，请重新选择物品'}), 400
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except Exception:
        import traceback
        traceback.print_exc()
        _log_query('comp_card', {'card': card_raw}, ip, 0, False)
        return jsonify({'error': '阵容分析暂时无法读取，请稍后重试'}), 500
    finally:
        if query is not None and query.conn is not None:
            query.conn.close()

# ===== Feedback API =====
FEEDBACK_DB = os.getenv('FEEDBACK_DB_PATH', '/opt/qiubot/data/feedback.db')
UPLOAD_DIR = os.path.join(os.path.dirname(__file__), 'static', 'uploads')
os.makedirs(UPLOAD_DIR, exist_ok=True)
ALLOWED_EXT = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

try:
    migrate_feedback_schema(FEEDBACK_DB)
except Exception as _feedback_schema_error:
    print(f'[feedback] schema migration failed: {_feedback_schema_error}', flush=True)


def _fb_conn():
    import sqlite3 as _sl
    c = _sl.connect(FEEDBACK_DB)
    c.row_factory = _sl.Row
    return c

def _allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXT


@app.route('/api/hero_overview', methods=['GET'])
def api_hero_overview():
    from plugins.bazaar_plugin.runs_query import RunsQuery
    days = request.args.get('days')
    if days:
        days = int(days)
    sort_by = request.args.get('sort_by', 'total')  # total/wins/rate
    rank_filter = request.args.get('rank', 'legendary')  # legendary/all
    ip = _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr))
    try:
        query = RunsQuery()
        result = query.hero_overview(days=days, sort_by=sort_by, rank_filter=rank_filter)
        _log_query('hero_overview', {'days': days, 'sort_by': sort_by, 'rank': rank_filter}, ip, len(result.get('heroes', [])), True)
        return jsonify({**result, 'season': RUNS_SEASON_ID, 'phase': CURRENT_PHASE})
    except Exception as e:
        _log_query('hero_overview', {}, ip, 0, False)
        return jsonify({'error': str(e)}), 500


@app.route('/api/feedback', methods=['GET'])
def api_feedback_list():
    try:
        page = parse_feedback_page(request.args.get('page', '1'))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    per = 20
    offset = (page - 1) * per
    try:
        conn = _fb_conn()
        rows = conn.execute(
            "SELECT id, content, image_path, likes, created_at "
            "FROM feedback WHERE COALESCE(status, 'open') != 'hidden' "
            "ORDER BY likes DESC, created_at DESC LIMIT ? OFFSET ?",
            (per, offset)
        ).fetchall()
        total = conn.execute(
            "SELECT COUNT(*) FROM feedback WHERE COALESCE(status, 'open') != 'hidden'"
        ).fetchone()[0]
        conn.close()
        return jsonify({
            'items': [dict(r) for r in rows],
            'total': total,
            'page': page,
            'pages': (total + per - 1) // per
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/feedback', methods=['POST'])
def api_feedback_post():
    import uuid, werkzeug.utils
    content = request.form.get('content', '').strip()
    contact = request.form.get('contact', '').strip()
    if not content:
        return jsonify({'error': '内容不能为空'}), 400
    if len(content) > 2000:
        return jsonify({'error': '内容不能超过2000字'}), 400

    image_path = None
    file = request.files.get('image')
    if file and file.filename and _allowed_file(file.filename):
        ext = file.filename.rsplit('.', 1)[1].lower()
        fname = str(uuid.uuid4()) + '.' + ext
        file.save(os.path.join(UPLOAD_DIR, fname))
        image_path = '/static/uploads/' + fname

    try:
        conn = _fb_conn()
        cur = conn.execute(
            'INSERT INTO feedback (content, image_path, contact) VALUES (?, ?, ?)',
            (content, image_path, contact or None)
        )
        fid = cur.lastrowid
        conn.commit()
        row = conn.execute(
            'SELECT id, content, image_path, likes, created_at FROM feedback WHERE id=?',
            (fid,)
        ).fetchone()
        conn.close()
        _log_feedback_action('submit', fid, _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr)), g.fingerprint)
        return jsonify(dict(row)), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/admin/feedback', methods=['GET'])
@require_stats_auth
def admin_feedback_list():
    try:
        page = parse_feedback_page(request.args.get('page', '1'))
        status = (request.args.get('status') or 'all').strip()
        search = (request.args.get('q') or '').strip()
        if len(search) > 100:
            return jsonify({'error': 'search is too long'}), 400
        return jsonify(list_feedback(
            FEEDBACK_DB, status=status, search=search, page=page, per_page=20
        ))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except Exception:
        app.logger.exception('admin feedback list failed')
        return jsonify({'error': '服务器内部错误'}), 500


@app.route('/api/admin/feedback/<int:fid>', methods=['PUT'])
@require_stats_auth
def admin_feedback_update(fid):
    data = request.get_json(silent=True) or {}
    status = (data.get('status') or '').strip()
    admin_note = (data.get('adminNote') or '').strip()
    try:
        return jsonify(update_feedback(
            FEEDBACK_DB, fid, status=status, admin_note=admin_note
        ))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except LookupError:
        return jsonify({'error': 'feedback not found'}), 404
    except Exception:
        app.logger.exception('admin feedback update failed')
        return jsonify({'error': '服务器内部错误'}), 500


@app.route('/api/admin/feedback/<int:fid>', methods=['DELETE'])
@require_stats_auth
def admin_feedback_delete(fid):
    try:
        deleted = delete_feedback(FEEDBACK_DB, fid)
        image_deleted = remove_feedback_image(deleted.get('image_path'), UPLOAD_DIR)
        return jsonify({'ok': True, 'image_deleted': image_deleted})
    except LookupError:
        return jsonify({'error': 'feedback not found'}), 404
    except Exception:
        app.logger.exception('admin feedback delete failed')
        return jsonify({'error': '服务器内部错误'}), 500


@app.route('/api/feedback/<int:fid>/like', methods=['POST'])
def api_feedback_like(fid):
    try:
        conn = _fb_conn()
        conn.execute('UPDATE feedback SET likes = likes + 1 WHERE id = ?', (fid,))
        conn.commit()
        likes = conn.execute('SELECT likes FROM feedback WHERE id = ?', (fid,)).fetchone()
        conn.close()
        if not likes:
            return jsonify({'error': 'not found'}), 404
        _log_feedback_action('like', fid, _mask_ip(request.headers.get('X-Forwarded-For', request.remote_addr)), g.fingerprint)
        return jsonify({'likes': likes[0]})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/feedback/<int:fid>/comments', methods=['GET'])
def api_comments_get(fid):
    try:
        conn = _fb_conn()
        rows = conn.execute(
            'SELECT * FROM comments WHERE feedback_id = ? ORDER BY created_at ASC', (fid,)
        ).fetchall()
        conn.close()
        return jsonify([dict(r) for r in rows])
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/feedback/<int:fid>/comments', methods=['POST'])
def api_comments_post(fid):
    data = request.get_json(silent=True) or {}
    content = (data.get('content') or '').strip()
    parent_id = data.get('parent_id')
    if not content:
        return jsonify({'error': '评论不能为空'}), 400
    if len(content) > 500:
        return jsonify({'error': '评论不能超过500字'}), 400
    try:
        conn = _fb_conn()
        exists = conn.execute('SELECT id FROM feedback WHERE id=?', (fid,)).fetchone()
        if not exists:
            conn.close()
            return jsonify({'error': 'not found'}), 404
        cur = conn.execute(
            'INSERT INTO comments (feedback_id, parent_id, content) VALUES (?, ?, ?)',
            (fid, parent_id or None, content)
        )
        cid = cur.lastrowid
        conn.commit()
        row = conn.execute('SELECT * FROM comments WHERE id=?', (cid,)).fetchone()
        conn.close()
        return jsonify(dict(row)), 201
    except Exception as e:
        return jsonify({'error': str(e)}), 500


_intraday_cache = {}
_intraday_cache_lock = threading.Lock()


@app.route('/api/stats/intraday', methods=['GET'])
@require_stats_auth
def api_stats_intraday():
    """单日逐小时使用趋势；前一天按相同时间进度对比。"""
    date = request.args.get('date')
    today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    key = (STATS_DB, date, today)
    now = time.monotonic()
    with _intraday_cache_lock:
        cached = _intraday_cache.get(key)
        if cached and cached[0] > now:
            return jsonify(cached[1])
    try:
        data = feature_intraday(STATS_DB, date)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except Exception:
        app.logger.exception('intraday stats failed')
        return jsonify({'error': '日内统计暂不可用，请稍后重试'}), 500
    with _intraday_cache_lock:
        expired = [cache_key for cache_key, (until, _) in _intraday_cache.items() if until <= now]
        for cache_key in expired:
            _intraday_cache.pop(cache_key, None)
        if len(_intraday_cache) >= 96:
            _intraday_cache.pop(next(iter(_intraday_cache)))
        _intraday_cache[key] = (time.monotonic() + 60, data)
    return jsonify(data)


@app.route('/api/stats/overview', methods=['GET'])
@require_stats_auth
def api_stats_overview():
    """数据看板总览"""
    import sqlite3 as _sl
    try:
        days = max(1, min(int(request.args.get('days', 7)), 90))
    except (TypeError, ValueError):
        days = 7
    try:
        conn = _sl.connect(STATS_DB)
        # cutoff 按北京时间自然日计算（UTC+8），避免滚动窗口导致跨天数据不一致
        import datetime as _dt2
        _now_bj = datetime.utcnow() + _dt2.timedelta(hours=8)
        _today_bj = _now_bj.replace(hour=0, minute=0, second=0, microsecond=0)
        _cutoff_bj = _today_bj - _dt2.timedelta(days=days - 1)
        # 转回 UTC 存入 cutoff
        cutoff = (_cutoff_bj - _dt2.timedelta(hours=8)).isoformat()

        # API 总调用量
        total_calls = conn.execute('SELECT COUNT(*) FROM api_log WHERE created_at >= ?', (cutoff,)).fetchone()[0]
        # UV（独立 fingerprint）
        uv = conn.execute('SELECT COUNT(DISTINCT fingerprint) FROM api_log WHERE created_at >= ? AND fingerprint != ""', (cutoff,)).fetchone()[0]
        # UV by IP（未带 fingerprint 的）
        uv_ip = conn.execute('SELECT COUNT(DISTINCT ip) FROM api_log WHERE created_at >= ? AND fingerprint = ""', (cutoff,)).fetchone()[0]
        total_uv = uv + uv_ip

        # PV by tab
        tab_pv = [{'tab': r[0], 'cnt': r[1]} for r in conn.execute(
            'SELECT tab, COUNT(*) as cnt FROM page_view WHERE created_at >= ? GROUP BY tab ORDER BY cnt DESC', (cutoff,)
        ).fetchall()]

        # API 调用分布
        api_dist = [{'endpoint': r[0], 'cnt': r[1], 'avg_ms': r[2], 'errors': r[3]} for r in conn.execute(
            'SELECT endpoint, COUNT(*) as cnt, AVG(duration_ms) as avg_ms, SUM(CASE WHEN success=0 THEN 1 ELSE 0 END) as errors FROM api_log WHERE created_at >= ? GROUP BY endpoint ORDER BY cnt DESC', (cutoff,)
        ).fetchall()]

        # 每日 API 调用趋势（按天，北京时间 UTC+8）
        daily = [{'day': r[0], 'cnt': r[1], 'uv': r[2]} for r in conn.execute(
            "SELECT DATE(created_at, '+8 hours') as day, COUNT(*) as cnt, COUNT(DISTINCT COALESCE(NULLIF(fingerprint,''), ip)) as uv FROM api_log WHERE created_at >= ? GROUP BY day ORDER BY day", (cutoff,)
        ).fetchall()]

        # Feedback 行为统计
        fb_actions = {r[0]: r[1] for r in conn.execute(
            'SELECT action, COUNT(*) as cnt FROM feedback_action WHERE created_at >= ? GROUP BY action', (cutoff,)
        ).fetchall()}

        conn.close()

        # 热门查询卡牌：统计所有用户主动输入卡牌条件的核心功能。
        # 每次查询内同一张卡只计一次；多卡组合拆成单卡；英文官方名归一为官方中文名。
        old_conn = _sl.connect('/opt/qiubot/data/query_stats.db')
        hot_card_rows = old_conn.execute(
            """SELECT query_type, params_json, result_count
               FROM query_log
               WHERE created_at >= ?
                 AND query_type IN ('runs','winrate','partner','comp_card')
                 AND success=1""",
            (cutoff,),
        ).fetchall()
        old_conn.close()
        try:
            from plugins.bazaar_plugin.translations import get_zh
            canonicalize_card = lambda name: get_zh(name) or name
        except Exception:
            canonicalize_card = None
        hot_cards = aggregate_hot_card_queries(hot_card_rows, canonicalize=canonicalize_card, limit=10)

        try:
            feature_stats = feature_overview(STATS_DB, days)
        except Exception:
            feature_stats = {'feature_total': 0, 'feature_usage': [], 'feature_daily': [], 'module_usage': []}
        return jsonify({
            'period_days': days,
            'total_calls': total_calls,
            'total_uv': total_uv,
            'tab_pv': tab_pv,
            'api_dist': api_dist,
            'daily': daily,
            'fb_actions': fb_actions,
            'hot_cards': hot_cards,
            **feature_stats,
        })
    except Exception as e:
        import traceback
        return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500

@app.route('/')
@app.route('/runs')
def runs_page():
    return send_from_directory('static', 'runs.html')

@app.route('/winrate')
def winrate_page():
    return send_from_directory('static', 'winrate.html')

@app.route('/partner')
def partner_page():
    return send_from_directory('static', 'partner.html')

@app.route('/topcard')
def topcard_page():
    return send_from_directory('static', 'topcard.html')

@app.route('/share/routes/<share_id>')
def routes_share_page(share_id):
    if not _ROUTE_SHARE_ID_RE.fullmatch(share_id or ''):
        return jsonify({'error': 'share not found'}), 404
    return send_from_directory('static', 'routes-share.html')


@app.route('/routes')
def routes_page():
    return send_from_directory('static', 'routes.html')

@app.route('/feedback')
def feedback_page():
    return send_from_directory('static', 'feedback.html')

@app.route('/support')
def support():
    return send_from_directory('static', 'support.html')

@app.route('/trivia')
def trivia():
    return send_from_directory('static', 'trivia.html')

# ===== Supporters API =====

@app.route('/api/supporters', methods=['GET'])
def get_supporters():
    """公开接口：返回 visible=1 的支持者列表"""
    import sqlite3 as _sl
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    rows = conn.execute(
        'SELECT id, display_name, sort_order FROM supporters WHERE visible=1 ORDER BY sort_order ASC, created_at ASC'
    ).fetchall()
    conn.close()
    return jsonify({'supporters': [{'id': r[0], 'displayName': r[1], 'order': r[2]} for r in rows]})

@app.route('/api/admin/supporters', methods=['GET'])
def admin_list_supporters():
    """管理接口：返回全部支持者（含隐藏）"""
    auth = request.authorization
    if not auth or auth.password != os.getenv('STATS_PASSWORD', ''):
        return Response('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="BazaarQiuBot Admin"'})
    import sqlite3 as _sl
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    rows = conn.execute(
        'SELECT id, display_name, visible, sort_order, created_at FROM supporters ORDER BY sort_order ASC, created_at ASC'
    ).fetchall()
    conn.close()
    return jsonify({'supporters': [
        {'id': r[0], 'displayName': r[1], 'visible': bool(r[2]), 'order': r[3], 'createdAt': r[4]}
        for r in rows
    ]})

@app.route('/api/admin/supporters', methods=['POST'])
def admin_add_supporter():
    """新增支持者"""
    auth = request.authorization
    if not auth or auth.password != os.getenv('STATS_PASSWORD', ''):
        return Response('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="BazaarQiuBot Admin"'})
    data = request.get_json() or {}
    name = (data.get('displayName') or '').strip()
    if not name:
        return jsonify({'error': 'displayName 不能为空'}), 400
    visible = 1 if data.get('visible', True) else 0
    order = int(data.get('order', 0))
    import sqlite3 as _sl
    from datetime import datetime
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    cur = conn.execute(
        'INSERT INTO supporters (display_name, visible, sort_order, created_at) VALUES (?,?,?,?)',
        (name, visible, order, datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    )
    new_id = cur.lastrowid
    conn.commit()
    conn.close()
    return jsonify({'id': new_id, 'displayName': name, 'visible': bool(visible), 'order': order}), 201

@app.route('/api/admin/supporters/<int:sid>', methods=['PUT'])
def admin_update_supporter(sid):
    """编辑支持者"""
    auth = request.authorization
    if not auth or auth.password != os.getenv('STATS_PASSWORD', ''):
        return Response('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="BazaarQiuBot Admin"'})
    data = request.get_json() or {}
    import sqlite3 as _sl
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    row = conn.execute('SELECT id FROM supporters WHERE id=?', (sid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'error': '不存在'}), 404
    name = (data.get('displayName') or '').strip()
    if not name:
        conn.close()
        return jsonify({'error': 'displayName 不能为空'}), 400
    visible = 1 if data.get('visible', True) else 0
    order = int(data.get('order', 0))
    conn.execute(
        'UPDATE supporters SET display_name=?, visible=?, sort_order=? WHERE id=?',
        (name, visible, order, sid)
    )
    conn.commit()
    conn.close()
    return jsonify({'id': sid, 'displayName': name, 'visible': bool(visible), 'order': order})

@app.route('/api/admin/supporters/<int:sid>', methods=['DELETE'])
def admin_delete_supporter(sid):
    """删除支持者"""
    auth = request.authorization
    if not auth or auth.password != os.getenv('STATS_PASSWORD', ''):
        return Response('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="BazaarQiuBot Admin"'})
    import sqlite3 as _sl
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    conn.execute('DELETE FROM supporters WHERE id=?', (sid,))
    conn.commit()
    conn.close()
    return jsonify({'ok': True})

# ===== Trivia API =====

@app.route('/api/trivia', methods=['GET'])
def get_trivia():
    """公开接口：返回已发布的冷知识列表"""
    import sqlite3 as _sl
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    # 排序：置顶 > 热度(upvotes-downvotes) > 时间倒序
    rows = conn.execute('''
        SELECT id, question, description, answer, upvotes, downvotes, published_at, updated_at
        FROM trivia 
        WHERE status IN ('published', 'pinned')
        ORDER BY 
            CASE status WHEN 'pinned' THEN 0 ELSE 1 END,
            (upvotes - downvotes) DESC,
            published_at DESC
    ''').fetchall()
    conn.close()
    return jsonify({'trivia': [
        {
            'id': r[0], 'question': r[1], 'description': r[2], 'answer': r[3],
            'upvotes': r[4], 'downvotes': r[5], 'publishedAt': r[6], 'updatedAt': r[7]
        }
        for r in rows
    ]})

@app.route('/api/trivia', methods=['POST'])
def submit_trivia():
    """用户提交问题"""
    data = request.get_json() or {}
    question = (data.get('question') or '').strip()
    if not question:
        return jsonify({'error': '问题不能为空'}), 400
    description = (data.get('description') or '').strip()
    author_name = (data.get('authorName') or '').strip()
    author_contact = (data.get('authorContact') or '').strip()
    
    import sqlite3 as _sl
    from datetime import datetime
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    cur = conn.execute(
        'INSERT INTO trivia (question, description, author_name, author_contact, status, created_at) VALUES (?,?,?,?,?,?)',
        (question, description, author_name, author_contact, 'pending', datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    )
    new_id = cur.lastrowid
    conn.commit()
    conn.close()
    return jsonify({'id': new_id, 'message': '提交成功，等待审核'}), 201

@app.route('/api/trivia/<int:tid>/vote', methods=['POST'])
def vote_trivia(tid):
    """点赞/点踩"""
    data = request.get_json() or {}
    vote_type = data.get('voteType')
    if vote_type not in ('upvote', 'downvote'):
        return jsonify({'error': '无效的投票类型'}), 400
    
    fingerprint = data.get('fingerprint', '')
    if not fingerprint:
        return jsonify({'error': '缺少指纹'}), 400
    
    import sqlite3 as _sl
    from datetime import datetime
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    
    # 检查是否已投票
    existing = conn.execute(
        'SELECT vote_type FROM trivia_votes WHERE trivia_id=? AND fingerprint=?',
        (tid, fingerprint)
    ).fetchone()
    
    if existing:
        old_type = existing[0]
        if old_type == vote_type:
            conn.close()
            return jsonify({'message': '已投过此票'}), 200
        # 改票：撤销旧票，投新票
        conn.execute('DELETE FROM trivia_votes WHERE trivia_id=? AND fingerprint=?', (tid, fingerprint))
        if old_type == 'upvote':
            conn.execute('UPDATE trivia SET upvotes = upvotes - 1 WHERE id=?', (tid,))
        else:
            conn.execute('UPDATE trivia SET downvotes = downvotes - 1 WHERE id=?', (tid,))
    
    # 记录新投票
    conn.execute(
        'INSERT INTO trivia_votes (trivia_id, fingerprint, vote_type, created_at) VALUES (?,?,?,?)',
        (tid, fingerprint, vote_type, datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    )
    if vote_type == 'upvote':
        conn.execute('UPDATE trivia SET upvotes = upvotes + 1 WHERE id=?', (tid,))
    else:
        conn.execute('UPDATE trivia SET downvotes = downvotes + 1 WHERE id=?', (tid,))
    
    conn.commit()
    # 返回最新计数
    row = conn.execute('SELECT upvotes, downvotes FROM trivia WHERE id=?', (tid,)).fetchone()
    conn.close()
    return jsonify({'upvotes': row[0] if row else 0, 'downvotes': row[1] if row else 0})

@app.route('/api/admin/trivia', methods=['GET'])
def admin_list_trivia():
    """管理接口：返回全部冷知识（含待审核）"""
    auth = request.authorization
    if not auth or auth.password != os.getenv('STATS_PASSWORD', ''):
        return Response('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="BazaarQiuBot Admin"'})
    import sqlite3 as _sl
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    rows = conn.execute('''
        SELECT id, question, description, answer, status, author_name, author_contact, 
               upvotes, downvotes, created_at, published_at, updated_at
        FROM trivia 
        ORDER BY 
            CASE status WHEN 'pinned' THEN 0 WHEN 'published' THEN 1 ELSE 2 END,
            created_at DESC
    ''').fetchall()
    conn.close()
    return jsonify({'trivia': [
        {
            'id': r[0], 'question': r[1], 'description': r[2], 'answer': r[3],
            'status': r[4], 'authorName': r[5], 'authorContact': r[6],
            'upvotes': r[7], 'downvotes': r[8],
            'createdAt': r[9], 'publishedAt': r[10], 'updatedAt': r[11]
        }
        for r in rows
    ]})

@app.route('/api/admin/trivia/<int:tid>', methods=['PUT'])
def admin_update_trivia(tid):
    """管理员编辑/审核/置顶"""
    auth = request.authorization
    if not auth or auth.password != os.getenv('STATS_PASSWORD', ''):
        return Response('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="BazaarQiuBot Admin"'})
    data = request.get_json() or {}
    
    import sqlite3 as _sl
    from datetime import datetime
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    row = conn.execute('SELECT id, status FROM trivia WHERE id=?', (tid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'error': '不存在'}), 404
    
    old_status = row[1]
    question = data.get('question')
    description = data.get('description')
    answer = data.get('answer')
    status = data.get('status')
    
    updates = []
    params = []
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    
    if question is not None:
        updates.append('question=?')
        params.append(question.strip())
    if description is not None:
        updates.append('description=?')
        params.append(description.strip())
    if answer is not None:
        updates.append('answer=?')
        params.append(answer.strip())
        updates.append('updated_at=?')
        params.append(now)
    if status and status in ('pending', 'published', 'pinned'):
        updates.append('status=?')
        params.append(status)
        # 首次发布时记录时间
        if old_status == 'pending' and status in ('published', 'pinned'):
            updates.append('published_at=?')
            params.append(now)
    
    if updates:
        params.append(tid)
        conn.execute(f'UPDATE trivia SET {", ".join(updates)} WHERE id=?', tuple(params))
        conn.commit()
    conn.close()
    return jsonify({'ok': True})

@app.route('/api/admin/trivia/<int:tid>', methods=['DELETE'])
def admin_delete_trivia(tid):
    """删除冷知识"""
    auth = request.authorization
    if not auth or auth.password != os.getenv('STATS_PASSWORD', ''):
        return Response('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="BazaarQiuBot Admin"'})
    import sqlite3 as _sl
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    conn.execute('DELETE FROM trivia WHERE id=?', (tid,))
    conn.execute('DELETE FROM trivia_votes WHERE trivia_id=?', (tid,))
    conn.commit()
    conn.close()
    return jsonify({'ok': True})

# ===== Announcement API =====

@app.route('/api/announcement/latest', methods=['GET'])
def get_latest_announcement():
    """公开接口：返回最新已发布公告"""
    import sqlite3 as _sl
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    row = conn.execute(
        "SELECT id, title, content, published_at FROM announcements WHERE status='published' ORDER BY published_at DESC LIMIT 1"
    ).fetchone()
    conn.close()
    if not row:
        return jsonify({'announcement': None})
    return jsonify({'announcement': {
        'id': row[0], 'title': row[1], 'content': row[2], 'publishedAt': row[3]
    }})

@app.route('/api/admin/announcements', methods=['GET'])
def admin_list_announcements():
    """管理接口：返回所有公告"""
    auth = request.authorization
    if not auth or auth.password != os.getenv('STATS_PASSWORD', ''):
        return Response('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="BazaarQiuBot Admin"'})
    import sqlite3 as _sl
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    rows = conn.execute(
        'SELECT id, title, content, status, created_at, published_at FROM announcements ORDER BY created_at DESC'
    ).fetchall()
    conn.close()
    return jsonify({'announcements': [
        {'id': r[0], 'title': r[1], 'content': r[2], 'status': r[3], 'createdAt': r[4], 'publishedAt': r[5]}
        for r in rows
    ]})

@app.route('/api/admin/announcements', methods=['POST'])
def admin_create_announcement():
    """管理接口：新增公告"""
    auth = request.authorization
    if not auth or auth.password != os.getenv('STATS_PASSWORD', ''):
        return Response('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="BazaarQiuBot Admin"'})
    import sqlite3 as _sl
    data = request.get_json() or {}
    title = (data.get('title') or '').strip()
    content = (data.get('content') or '').strip()
    if not title or not content:
        return jsonify({'error': 'title 和 content 不能为空'}), 400
    status = data.get('status', 'draft')
    if status not in ('draft', 'published'):
        status = 'draft'
    now = __import__('datetime').datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    published_at = now if status == 'published' else None
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    cur = conn.execute(
        'INSERT INTO announcements (title, content, status, created_at, published_at) VALUES (?,?,?,?,?)',
        (title, content, status, now, published_at)
    )
    ann_id = cur.lastrowid
    conn.commit()
    conn.close()
    return jsonify({'id': ann_id, 'title': title, 'content': content, 'status': status, 'createdAt': now, 'publishedAt': published_at})

@app.route('/api/admin/announcements/<int:aid>', methods=['PUT'])
def admin_update_announcement(aid):
    """管理接口：更新公告"""
    auth = request.authorization
    if not auth or auth.password != os.getenv('STATS_PASSWORD', ''):
        return Response('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="BazaarQiuBot Admin"'})
    import sqlite3 as _sl
    data = request.get_json() or {}
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    row = conn.execute('SELECT id, title, content, status, published_at FROM announcements WHERE id=?', (aid,)).fetchone()
    if not row:
        conn.close()
        return jsonify({'error': '公告不存在'}), 404
    title = (data.get('title') or row[1]).strip()
    content = (data.get('content') or row[2]).strip()
    status = data.get('status', row[3])
    if status not in ('draft', 'published'):
        status = row[3]
    now = __import__('datetime').datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    published_at = row[4]
    if status == 'published' and not published_at:
        published_at = now
    elif status == 'draft':
        published_at = None
    conn.execute(
        'UPDATE announcements SET title=?, content=?, status=?, updated_at=?, published_at=? WHERE id=?',
        (title, content, status, now, published_at, aid)
    )
    conn.commit()
    conn.close()
    return jsonify({'id': aid, 'title': title, 'content': content, 'status': status, 'updatedAt': now, 'publishedAt': published_at})

@app.route('/api/admin/announcements/<int:aid>', methods=['DELETE'])
def admin_delete_announcement(aid):
    """管理接口：删除公告"""
    auth = request.authorization
    if not auth or auth.password != os.getenv('STATS_PASSWORD', ''):
        return Response('Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="BazaarQiuBot Admin"'})
    import sqlite3 as _sl
    conn = _sl.connect('/opt/qiubot/data/stats.db')
    conn.execute('DELETE FROM announcements WHERE id=?', (aid,))
    conn.commit()
    conn.close()
    return jsonify({'ok': True})

# ===== Admin Stats =====

@app.route('/admin/day-routes')
@require_stats_auth
def day_routes_dashboard():
    return send_from_directory('static', 'day-routes.html')


@app.route('/admin/stats')
@require_stats_auth
def stats_dashboard():
    return send_from_directory('static', 'stats.html')



@app.errorhandler(404)
def not_found(e):
    if request.path.startswith('/api/'):
        return jsonify({'error': 'API endpoint not found'}), 404
    return '<!DOCTYPE html><html><head><meta charset="UTF-8"><title>404 - BazaarQiuBot</title><style>body{font-family:sans-serif;background:#0a0e1a;color:#e5e7eb;text-align:center;padding:100px 20px}h1{color:#f59e0b;font-size:72px;margin:0}p{font-size:18px;margin:20px 0}a{color:#60a5fa;text-decoration:none}</style></head><body><h1>404</h1><p>页面未找到</p><a href="/">返回首页</a></body></html>', 404

@app.errorhandler(500)
def internal_error(e):
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Internal server error'}), 500
    return '<!DOCTYPE html><html><head><meta charset="UTF-8"><title>500 - BazaarQiuBot</title><style>body{font-family:sans-serif;background:#0a0e1a;color:#e5e7eb;text-align:center;padding:100px 20px}h1{color:#ef4444;font-size:72px;margin:0}p{font-size:18px;margin:20px 0}a{color:#60a5fa;text-decoration:none}</style></head><body><h1>500</h1><p>服务器内部错误，请稍后重试</p><a href="/">返回首页</a></body></html>', 500

if __name__ == '__main__':
    from plugins.bazaar_plugin.comp_analysis_store import start_background_refresh
    start_background_refresh(lambda: RunsQuery(db_path=RUNS_DB_PATH),
                             season=RUNS_SEASON_ID, phase=CURRENT_PHASE)
    # 单个慢统计请求不能阻塞其它页面/API 请求。
    app.run(
        host=os.getenv('WEB_HOST', '0.0.0.0'),
        port=int(os.getenv('WEB_PORT', '1027')),
        debug=False,
        threaded=True,
    )
