import json
import sqlite3

import pytest

from investment_assistant import diagnostic_store as store
from investment_assistant.storage import connection, initialize


def report():
    return dict(run_id="r", checks=[dict(key="original", status="pass", evidence="large" * 10000)],
                protected={str(i): "record" * 10 for i in range(1000)}, events=[], coverage=dict(n=1))


def test_compressed_objects_preserve_row_json_and_sql_queries(tmp_path):
    path = tmp_path / "db.sqlite"
    initialize(path)
    raw = json.dumps(report(), ensure_ascii=False)
    with connection(path) as conn:
        conn.execute("CREATE TABLE quality_reports(run_id TEXT,payload TEXT)")
        compact = store.encode(conn, raw)
        assert store.is_reference(compact) and len(compact) < len(raw) / 10
        conn.execute("INSERT INTO quality_reports VALUES (?,?)", ("r", compact))
        conn.execute("INSERT INTO quality_reports VALUES (?,?)", ("inline", '{"checks":[]}'))
        assert conn.execute("SELECT payload FROM quality_reports WHERE run_id='r'").fetchone()[0] == raw
        assert conn.execute("SELECT json_extract(diagnostic_json(payload),'$.checks[0].key') FROM quality_reports WHERE run_id='r'").fetchone()[0] == "original"
        assert conn.execute("SELECT j.value FROM quality_reports r,json_each(diagnostic_json(r.payload),'$.checks') j WHERE r.run_id='r'").fetchone()[0]
        summary = json.loads(conn.execute("SELECT json_remove(diagnostic_json(payload),'$.checks','$.protected') FROM quality_reports WHERE run_id='r'").fetchone()[0])
        assert summary == {k: v for k, v in report().items() if k not in {"checks", "protected"}}
        assert store.encode(conn, raw) == compact
        assert conn.execute("SELECT count(*) FROM diagnostic_objects").fetchone()[0] == 1
    # A SQLite backup remains self-contained; no external diagnostic files needed.
    destination = tmp_path / "backup.sqlite"
    source, target = sqlite3.connect(path), sqlite3.connect(destination)
    source.backup(target)
    source.close()
    target.close()
    with connection(destination, readonly=True) as conn:
        assert conn.execute("SELECT payload FROM quality_reports WHERE run_id='r'").fetchone()[0] == raw


def test_migration_preserves_every_original_byte_rowid_and_is_idempotent(tmp_path):
    path = tmp_path / "db.sqlite"
    initialize(path)
    raw = json.dumps(report(), indent=3, ensure_ascii=True)
    with connection(path) as conn:
        conn.execute("CREATE TABLE quality_reports(run_id TEXT,payload TEXT)")
        conn.execute("INSERT INTO quality_reports(rowid,run_id,payload) VALUES (27,'r',?)", (raw,))
        result = store.migrate(conn)
        assert result[0]["compressed_rows"] == 1
        assert tuple(conn.execute("SELECT rowid,payload FROM quality_reports").fetchone()) == (27, raw)
        assert store.migrate(conn)[0]["compressed_rows"] == 0


def test_missing_diagnostic_object_is_explicit_failure(tmp_path):
    path = tmp_path / "db.sqlite"
    initialize(path)
    with connection(path) as conn:
        conn.execute("CREATE TABLE quality_reports(payload TEXT)")
        packed = store.encode(conn, json.dumps(report()))
        conn.execute("INSERT INTO quality_reports VALUES (?)", (packed,))
        conn.execute("DELETE FROM diagnostic_objects")
    with connection(path, readonly=True) as conn:
        with pytest.raises(ValueError, match="missing or corrupt"):
            conn.execute("SELECT payload FROM quality_reports").fetchone()


def test_metadata_predicates_do_not_expand_large_objects_per_check(tmp_path, monkeypatch):
    path = tmp_path / "db.sqlite"
    initialize(path)
    with connection(path) as conn:
        conn.execute("CREATE TABLE quality_reports(payload TEXT)")
        value = report()
        value['model_definition_id'] = 'definition'
        conn.execute("INSERT INTO quality_reports VALUES (?)", (store.encode(conn, json.dumps(value)),))
    original = store.load_text
    calls = []

    def observed(conn, raw):
        if store.is_reference(raw):
            calls.append(raw)
        return original(conn, raw)

    monkeypatch.setattr(store, 'load_text', observed)
    with connection(path, readonly=True) as conn:
        for _ in range(100):
            assert conn.execute("SELECT json_extract(payload,'$.model_definition_id') FROM quality_reports").fetchone()[0] == 'definition'
            assert conn.execute("SELECT json_extract(payload,'$.failure') FROM quality_reports").fetchone()[0] is None
    assert calls == []


def test_check_queries_use_bound_projection_and_reject_tampering(tmp_path, monkeypatch):
    path = tmp_path / 'db.sqlite'
    initialize(path)
    with connection(path) as conn:
        conn.execute('CREATE TABLE quality_reports(payload TEXT)')
        conn.execute('INSERT INTO quality_reports VALUES (?)', (store.encode(conn, json.dumps(report())),))
    original = store.load_text
    loads = []

    def observed(conn, raw):
        loads.append(raw)
        return original(conn, raw)

    monkeypatch.setattr(store, 'load_text', observed)
    with connection(path, readonly=True) as conn:
        rows = conn.execute("SELECT json_extract(j.value,'$.key') FROM quality_reports r,json_each(diagnostic_checks(r.payload)) j").fetchall()
        assert [r[0] for r in rows] == ['original']
    assert loads == []
    with connection(path) as conn:
        conn.execute("UPDATE diagnostic_objects SET checks_json='[]'")
    with connection(path, readonly=True) as conn:
        with pytest.raises(sqlite3.OperationalError, match='user-defined function'):
            conn.execute('SELECT diagnostic_checks(payload) FROM quality_reports').fetchone()


def test_rollback_never_leaves_dangling_diagnostic_reference(tmp_path):
    path = tmp_path / "db.sqlite"
    initialize(path)
    with pytest.raises(RuntimeError):
        with connection(path) as conn:
            conn.execute("CREATE TABLE quality_reports(payload TEXT)")
            conn.execute("INSERT INTO quality_reports VALUES (?)", (store.encode(conn, json.dumps(report())),))
            raise RuntimeError("controlled interruption")
    with connection(path, readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM quality_reports").fetchone()[0] == 0


def test_compaction_preserves_gapped_rowids_composite_keys_triggers_and_objects(tmp_path):
    from investment_assistant.artifact_compaction import compact_into

    path = tmp_path / "db.sqlite"
    initialize(path)
    raw = json.dumps(report())
    with connection(path) as conn:
        conn.execute("CREATE TABLE quality_reports(run_id TEXT PRIMARY KEY,payload TEXT)")
        conn.execute("INSERT INTO quality_reports(rowid,run_id,payload) VALUES (27,'r',?)", (store.encode(conn, raw),))
        conn.execute("CREATE TABLE composite(a TEXT,b TEXT,PRIMARY KEY(a,b)) WITHOUT ROWID")
        conn.execute("INSERT INTO composite VALUES ('a','b')")
        conn.execute("CREATE INDEX ix_report ON quality_reports(run_id)")
        conn.execute("CREATE TRIGGER reject_change BEFORE DELETE ON quality_reports BEGIN SELECT RAISE(ABORT,'protected'); END")
    compact = tmp_path / "compact.sqlite"
    result = compact_into(path, compact)
    assert result["original_rowids_preserved"]
    with connection(compact, readonly=True) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == 'wal'
        assert tuple(conn.execute("SELECT rowid,payload FROM quality_reports").fetchone()) == (27, raw)
        assert tuple(conn.execute("SELECT * FROM composite").fetchone()) == ("a", "b")
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='reject_change'").fetchone()
