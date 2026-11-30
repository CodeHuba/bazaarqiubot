"""Refresh the current Bazaar composition board from a read-only runs database."""

import argparse
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import ModuleType

from tools.check_web_resources import read_memory


MIN_AVAILABLE_MB = 1280


def load_query_packages():
    # Load the shared query modules without initializing the QQ bot runtime.
    root = Path(__file__).resolve().parents[1]
    for name, directory in (('plugins', root / 'plugins'),
                            ('plugins.bazaar_plugin', root / 'plugins' / 'bazaar_plugin')):
        if name not in sys.modules:
            package = ModuleType(name)
            package.__path__ = [str(directory)]
            sys.modules[name] = package


def refresh_headroom_mb(stall_limit=2):
    try:
        for line in Path('/proc/pressure/memory').read_text().splitlines():
            if line.startswith('full '):
                metrics = dict(field.split('=', 1) for field in line.split()[1:])
                if float(metrics['avg10']) >= stall_limit:
                    return 0
                break
    except (OSError, ValueError, KeyError):
        pass
    try:
        return read_memory()['available_mb']
    except (OSError, ValueError, KeyError):
        return None


def unit_busy(unit):
    try:
        state = subprocess.run(['systemctl', 'show', unit, '-p', 'ActiveState', '--value'],
                               capture_output=True, text=True, timeout=3, check=False)
        return state.stdout.strip() in ('activating', 'active', 'reloading')
    except (OSError, subprocess.TimeoutExpired):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default=os.getenv('RUNS_DB_PATH', '/opt/qiubot/data/bazaar_runs.db'))
    parser.add_argument('--output', required=True)
    parser.add_argument('--defer-while-unit')
    args = parser.parse_args()
    if args.defer_while_unit and unit_busy(args.defer_while_unit):
        print('comp_board_refresh skipped reason=other_model_refresh', flush=True)
        return 75
    available = refresh_headroom_mb()
    if available is not None and available < MIN_AVAILABLE_MB:
        print('comp_board_refresh skipped reason=memory', flush=True)
        return 75

    load_query_packages()
    from plugins.bazaar_plugin.query_budget import BudgetExceeded, QueryController

    budget = QueryController(limit=1, seconds=240, min_memory_mb=MIN_AVAILABLE_MB, interrupt_memory_mb=768,
                             memory=lambda: refresh_headroom_mb(stall_limit=5))
    started = time.monotonic()
    active_budget = None
    try:
        with budget.acquire(label='comp-board-refresh') as active_budget:
            from plugins.bazaar_plugin.data_client import CURRENT_PHASE, RUNS_SEASON_ID
            from plugins.bazaar_plugin.runs_query import HERO_EN_TO_ZH, RunsQuery
            from web_runs.comp_board_snapshot import CompBoardSnapshot, algorithm_version

            snapshot = CompBoardSnapshot(args.output, RUNS_SEASON_ID, CURRENT_PHASE,
                                         algorithm_version(RunsQuery.comp), HERO_EN_TO_ZH)
            document = snapshot.build(RunsQuery(db_path=args.db))
    except BudgetExceeded as exc:
        print(f'comp_board_refresh skipped reason={exc.reason}', flush=True)
        return 75
    except (sqlite3.OperationalError, ValueError):
        if active_budget is None or active_budget.reason is None:
            raise
        print(f'comp_board_refresh skipped reason={active_budget.reason}', flush=True)
        return 75
    print(f'comp_board_refresh published phase={document["phase"]} rows={document["source_rows"]} '
          f'heroes={len(document["boards"])} seconds={time.monotonic() - started:.2f}', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
