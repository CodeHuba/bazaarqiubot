import hashlib
import importlib.util
import sqlite3
from pathlib import Path
import pytest


SCRIPT = Path(__file__).parents[1] / "tools" / "season_archive_runs.py"
spec = importlib.util.spec_from_file_location("season_archive_runs", SCRIPT)
if spec is None or spec.loader is None:
    raise RuntimeError(f"could not load {SCRIPT}")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def make_source_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE phases (season INTEGER, phase TEXT, start_time TEXT,
            PRIMARY KEY (season, phase));
        CREATE TABLE runs (id TEXT PRIMARY KEY, created_at TEXT, season INTEGER,
            phase TEXT, raw_json TEXT);
        CREATE INDEX idx_runs_scope ON runs(season, phase, created_at);
        CREATE TABLE run_snapshot_jobs (run_id TEXT PRIMARY KEY, status TEXT);
        CREATE TABLE run_combat_snapshots (event_id TEXT PRIMARY KEY, run_id TEXT,
            season INTEGER, phase TEXT, day INTEGER NOT NULL);
        CREATE INDEX idx_snapshots_scope ON run_combat_snapshots(season, phase, day);
        CREATE TABLE run_combat_player_cards (event_id TEXT NOT NULL, card_id TEXT NOT NULL,
            card_kind TEXT NOT NULL, slot_position INTEGER, PRIMARY KEY(event_id, card_id, card_kind, slot_position)) WITHOUT ROWID;
        """
    )
    conn.execute("INSERT INTO phases VALUES (18, '18.1', '2026-09-01T00:00:00+00:00')")
    conn.execute("INSERT INTO runs VALUES ('r1', '2026-09-02T00:00:00+00:00', 18, '18.1', '{}')")
    conn.execute("INSERT INTO run_snapshot_jobs VALUES ('r1', 'done')")
    conn.execute("INSERT INTO run_combat_snapshots VALUES ('e1', 'r1', 18, '18.1', 5)")
    conn.execute("INSERT INTO run_combat_player_cards VALUES ('e1', 'c1', 'item', 1)")
    conn.commit()
    conn.close()


@pytest.mark.parametrize("target_season,target_phase", [(18, "18.2"), (20, "20.1")])
def test_empty_online_database_preserves_schema_and_starts_new_phase(tmp_path: Path, target_season, target_phase):
    source = tmp_path / "old.db"
    destination = tmp_path / "new.db"
    make_source_db(source)

    counts = module.create_empty_online_database(
        source, destination, "2026-09-20T02:00:00+00:00", target_season, target_phase
    )

    assert counts == {
        "phases": 1,
        "run_combat_player_cards": 0,
        "run_combat_snapshots": 0,
        "run_snapshot_jobs": 0,
        "runs": 0,
    }
    conn = sqlite3.connect(destination)
    assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    assert conn.execute("SELECT * FROM phases").fetchall() == [
        (target_season, target_phase, "2026-09-20T02:00:00+00:00")
    ]
    assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM run_combat_snapshots").fetchone()[0] == 0
    assert conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='idx_runs_scope'").fetchone()
    conn.close()


def test_empty_online_database_rejects_unknown_schema_table(tmp_path: Path):
    source = tmp_path / "old.db"
    destination = tmp_path / "new.db"
    make_source_db(source)
    conn = sqlite3.connect(source)
    conn.execute("CREATE TABLE unexpected_table (id INTEGER)")
    conn.close()

    try:
        module.create_empty_online_database(source, destination, "2026-09-20T02:00:00+00:00", 18, "18.2")
    except RuntimeError as error:
        assert "unexpected_table" in str(error)
    else:
        raise AssertionError("unknown schema table must be rejected")
    assert not destination.exists()


def test_query_index_retains_triggers_without_copying_previous_phase_rows(tmp_path: Path):
    source = tmp_path / "old.db"
    destination = tmp_path / "new.db"
    make_source_db(source)
    fixture = Path(__file__).parent / "fixtures" / "runs_query_index_v1.sql"
    with sqlite3.connect(source) as conn:
        conn.execute("ALTER TABLE runs ADD COLUMN items_json TEXT")
        conn.execute("ALTER TABLE runs ADD COLUMN skills_json TEXT")
        conn.executescript(fixture.read_text(encoding="utf-8"))
        conn.execute("INSERT INTO runs_query_cards_ready_v1 VALUES (1)")
        conn.execute("UPDATE runs SET items_json=?", ('[{"cardId":"old-card"}]',))
        assert conn.execute("SELECT run_id FROM runs_query_cards_v1").fetchall() == [("r1",)]
    original_hash = hashlib.sha256(source.read_bytes()).hexdigest()

    counts = module.create_empty_online_database(
        source, destination, "2026-12-01T22:00:00+00:00", 20, "20.3"
    )
    assert counts["runs_query_cards_v1"] == counts["runs_query_cards_ready_v1"] == 0
    assert hashlib.sha256(source.read_bytes()).hexdigest() == original_hash
    with sqlite3.connect(destination) as conn:
        assert conn.execute("SELECT * FROM phases").fetchall() == [(20, "20.3", "2026-12-01T22:00:00+00:00")]
        conn.execute(
            "INSERT INTO runs(id, items_json, skills_json) VALUES (?, ?, ?)",
            ("new-run", '[{"cardId":"new-card","enchantment":"Golden"}]', '[{"skillId":"new-skill"}]'),
        )
        assert set(conn.execute("SELECT * FROM runs_query_cards_v1")) == {
            ("new-card", "Golden", "new-run"), ("new-skill", "", "new-run"),
        }
        conn.execute("UPDATE runs SET id='renamed', items_json='invalid', skills_json='[42]' WHERE id='new-run'")
        assert conn.execute("SELECT COUNT(*) FROM runs_query_cards_v1").fetchone() == (0,)
        conn.execute("UPDATE runs SET items_json=?", ('[{"cardId":"updated-card"}]',))
        assert conn.execute("SELECT * FROM runs_query_cards_v1").fetchall() == [("updated-card", "", "renamed")]
        conn.execute("DELETE FROM runs")
        assert conn.execute("SELECT COUNT(*) FROM runs_query_cards_v1").fetchone() == (0,)
