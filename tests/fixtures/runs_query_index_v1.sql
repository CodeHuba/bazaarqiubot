CREATE TABLE runs_query_cards_v1(
            card_id TEXT NOT NULL, enchantment TEXT NOT NULL, run_id TEXT NOT NULL,
            PRIMARY KEY(card_id,enchantment,run_id)) WITHOUT ROWID;

CREATE INDEX idx_runs_query_card_run_v1 ON runs_query_cards_v1(run_id);

CREATE TRIGGER runs_query_insert_v1 AFTER INSERT ON runs BEGIN
            DELETE FROM runs_query_cards_v1 WHERE run_id=NEW.id; INSERT OR IGNORE INTO runs_query_cards_v1
            SELECT json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.cardId'), COALESCE(json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.enchantment'), ''), NEW.id
            FROM json_each(CASE WHEN json_valid(NEW.items_json) THEN NEW.items_json ELSE '[]' END) AS j
            WHERE typeof(json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.cardId'))='text' AND NEW.id IS NOT NULL ;INSERT OR IGNORE INTO runs_query_cards_v1
            SELECT COALESCE(json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.cardId'), json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.skillId')), '', NEW.id
            FROM json_each(CASE WHEN json_valid(NEW.skills_json) THEN NEW.skills_json ELSE '[]' END) AS j
            WHERE typeof(COALESCE(json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.cardId'), json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.skillId')))='text' AND NEW.id IS NOT NULL ; END;

CREATE TRIGGER runs_query_update_v1 AFTER UPDATE OF id,items_json,skills_json ON runs BEGIN
            DELETE FROM runs_query_cards_v1 WHERE run_id IN (OLD.id,NEW.id); INSERT OR IGNORE INTO runs_query_cards_v1
            SELECT json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.cardId'), COALESCE(json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.enchantment'), ''), NEW.id
            FROM json_each(CASE WHEN json_valid(NEW.items_json) THEN NEW.items_json ELSE '[]' END) AS j
            WHERE typeof(json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.cardId'))='text' AND NEW.id IS NOT NULL ;INSERT OR IGNORE INTO runs_query_cards_v1
            SELECT COALESCE(json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.cardId'), json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.skillId')), '', NEW.id
            FROM json_each(CASE WHEN json_valid(NEW.skills_json) THEN NEW.skills_json ELSE '[]' END) AS j
            WHERE typeof(COALESCE(json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.cardId'), json_extract(CASE WHEN j.type='object' THEN j.value ELSE '{}' END, '$.skillId')))='text' AND NEW.id IS NOT NULL ; END;

CREATE TRIGGER runs_query_delete_v1 AFTER DELETE ON runs BEGIN
            DELETE FROM runs_query_cards_v1 WHERE run_id=OLD.id; END;

CREATE TABLE runs_query_cards_ready_v1 (version INTEGER NOT NULL);
