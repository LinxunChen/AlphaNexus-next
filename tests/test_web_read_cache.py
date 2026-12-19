"""Web-only reuse must track real SQLite snapshots and retain every guard."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant.pipeline import digest
from investment_assistant.storage import initialize
from investment_assistant.web_read_cache import WebReadCache, connection, verified_read
from investment_assistant.x0599_runtime import verify_retained


def test_compressed_diagnostics_survive_cache_thread_reuse_and_update(tmp_path):
    from investment_assistant.diagnostic_store import CHECKS_EXPR, encode

    db = fixture_db(tmp_path)
    original = dict(checks=[dict(key="old", detail="x" * 30000)], protected={})
    with connection(db) as conn:
        conn.execute("CREATE TABLE quality_reports(payload TEXT)")
        conn.execute("INSERT INTO quality_reports VALUES (?)", (encode(conn, json.dumps(original)),))
    cache = WebReadCache()

    def read():
        with cache.scope(), connection(db, readonly=True) as conn:
            payload = json.loads(conn.execute("SELECT payload FROM quality_reports").fetchone()[0])
            key = conn.execute("SELECT json_extract(diagnostic_checks(payload),'$[0].key') FROM quality_reports").fetchone()[0]
            each = conn.execute("SELECT j.value FROM quality_reports r,json_each(diagnostic_checks(r.payload)) j").fetchone()[0]
            projected = conn.execute(f"SELECT j.value FROM quality_reports r,json_each({CHECKS_EXPR}) j").fetchone()
            assert json.loads(projected[0])["key"] == key
            return payload, key, json.loads(each)["key"]

    assert read() == (original, "old", "old")
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: read(), range(4))) == [(original, "old", "old")] * 4
    newer = dict(checks=[dict(key="new", detail="y" * 30000)], protected={})
    with connection(db) as conn:
        conn.execute("UPDATE quality_reports SET payload=?", (encode(conn, json.dumps(newer)),))
    assert read() == (newer, "new", "new")
    cache.close()


def fixture_db(tmp_path):
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    with connection(db) as conn:
        conn.execute("CREATE TABLE facts(value TEXT)")
        conn.execute("INSERT INTO facts VALUES ('old')")
    return db


def test_reuse_and_update_existing_row_without_new_rowid(tmp_path):
    db = fixture_db(tmp_path)
    cache = WebReadCache()

    def read():
        with cache.scope(), connection(db, readonly=True) as conn:
            return conn.execute("SELECT value FROM facts").fetchone()[0]

    assert read() == read() == "old"
    assert cache.hits > 0
    with connection(db) as conn:
        conn.execute("UPDATE facts SET value='new'")
    assert read() == "new"
    with pytest.raises(RuntimeError):
        with connection(db) as conn:
            conn.execute("UPDATE facts SET value='rollback'")
            raise RuntimeError("rollback")
    assert read() == "new"
    cache.close()


def test_snapshot_consistency_during_concurrent_commit(tmp_path):
    db = fixture_db(tmp_path)
    cache = WebReadCache()
    with cache.scope(), connection(db, readonly=True) as conn:
        assert conn.execute("SELECT value FROM facts").fetchone()[0] == "old"
        with connection(db) as writer:
            writer.execute("UPDATE facts SET value='next'")
        assert conn.execute("SELECT value FROM facts").fetchone()[0] == "old"
    with cache.scope(), connection(db, readonly=True) as conn:
        assert conn.execute("SELECT value FROM facts").fetchone()[0] == "next"
    cache.close()


def test_file_replacement_and_secondary_database_are_detected(tmp_path):
    db = fixture_db(tmp_path)
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    child = fixture_db(other_dir)
    cache = WebReadCache()

    def read(path):
        with cache.scope(), connection(path, readonly=True) as conn:
            return conn.execute("SELECT value FROM facts").fetchone()[0]

    assert read(db) == read(child) == "old"
    with connection(child) as conn:
        conn.execute("UPDATE facts SET value='child changed'")
    assert read(child) == "child changed" and read(db) == "old"
    replacement = tmp_path / "replacement.sqlite"
    with sqlite3.connect(replacement) as conn:
        conn.execute("PRAGMA application_id=1095653460")
        conn.execute("CREATE TABLE facts(value TEXT)")
        conn.execute("INSERT INTO facts VALUES ('replaced')")
    # A replacement without WAL sidecars has a new file identity.
    cache.close()
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert read(db) == "old"
    replacement.replace(db)
    assert read(db) == "replaced"
    cache.close()


def test_protection_verification_runs_again_after_tamper(tmp_path):
    db = fixture_db(tmp_path)
    with connection(db) as conn:
        conn.execute("CREATE TABLE tracking_accounts(value TEXT)")
        conn.execute("INSERT INTO tracking_accounts VALUES ('original')")
        conn.execute("CREATE TABLE model_integrity(payload TEXT)")
        conn.execute(
            "INSERT INTO model_integrity VALUES (?)",
            (json.dumps({"protected": {"tracking_accounts": {"1": digest(("original",))}}}),),
        )
    cache = WebReadCache()
    calls = []

    def verify(conn):
        calls.append(1)
        verify_retained(conn)

    for _ in range(2):
        with cache.scope(), connection(db, readonly=True) as conn:
            verified_read(conn, verify)
    assert len(calls) == 1
    with connection(db) as conn:
        conn.execute("UPDATE tracking_accounts SET value='modified'")
    with pytest.raises(ValueError, match="保护失败"):
        with cache.scope(), connection(db, readonly=True) as conn:
            verified_read(conn, verify)
    assert len(calls) == 2
    # Outside an HTTP read scope there is no reuse or bypass.
    with pytest.raises(ValueError, match="保护失败"):
        with connection(db, readonly=True) as conn:
            verified_read(conn, verify)
    assert len(calls) == 3
    cache.close()


def test_time_is_not_cached_and_concurrent_requests_are_isolated(tmp_path):
    db = fixture_db(tmp_path)
    cache = WebReadCache()
    first = datetime(2026, 10, 21, tzinfo=UTC)
    with connection(db) as conn:
        conn.execute("ALTER TABLE facts ADD COLUMN expires TEXT")
        conn.execute("UPDATE facts SET expires=?", ((first + timedelta(hours=1)).isoformat(),))

    def state(now):
        with cache.scope(), connection(db, readonly=True) as conn:
            row = conn.execute("SELECT value,expires FROM facts").fetchone()
            return "current" if now < datetime.fromisoformat(row["expires"]) else "overdue"

    assert state(first) == "current"
    assert state(first + timedelta(hours=2)) == "overdue"
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(state, [first, first + timedelta(hours=2), first])) == ["current", "overdue", "current"]
    with cache.scope(), connection(db, readonly=True) as conn:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("UPDATE facts SET value='forbidden'")
    cache.close()


def test_old_fault_survives_unrelated_report_and_future_pass_is_time_bound(tmp_path):
    from investment_assistant.score_admission import _confirmed_local

    db = fixture_db(tmp_path)
    now = datetime(2026, 10, 21, tzinfo=UTC)
    check = {
        "key": "original-fault",
        "dataset": "price:QQQM",
        "field": "close",
        "rule": "source_revision",
        "status": "action",
        "actual": {},
        "target": "2026-10-20",
    }
    with connection(db) as conn:
        conn.execute("CREATE TABLE quality_reports(run_id TEXT,finished_at TEXT,payload TEXT)")
        for name, at, checks in [
            ("fault", now - timedelta(days=1), [check]),
            ("unrelated", now, [{**check, "key": "other", "dataset": "price:BRK-B", "status": "pass"}]),
            ("later-recovery", now + timedelta(hours=1), [{**check, "status": "pass"}]),
        ]:
            conn.execute(
                "INSERT INTO quality_reports VALUES (?,?,?)", (name, at.isoformat(), json.dumps({"checks": checks}))
            )
    cache = WebReadCache()
    for _ in range(2):
        with cache.scope(), connection(db, readonly=True) as conn:
            assert _confirmed_local(conn, now=now)[0]["report_id"] == "fault"
    with cache.scope(), connection(db, readonly=True) as conn:
        assert _confirmed_local(conn, now=now + timedelta(hours=2)) == []
    cache.close()


def test_named_bindings_and_mutable_projections_do_not_leak(tmp_path):
    from investment_assistant.web_read_cache import snapshot_projection

    db = fixture_db(tmp_path)
    cache = WebReadCache()

    @snapshot_projection
    def projection(conn, *, include_inputs=False):
        return {"values": [conn.execute("SELECT value FROM facts").fetchone()[0]]}

    with cache.scope(), connection(db, readonly=True) as conn:
        assert conn.execute("SELECT :value", {"value": 1}).fetchone()[0] == 1
        assert conn.execute("SELECT :value", {"value": 2}).fetchone()[0] == 2
        projection(conn, include_inputs=False)["values"].append("consumer mutation")
        assert projection(conn, include_inputs=False) == {"values": ["old"]}
    cache.close()


def test_http_cache_is_static_only(tmp_path):
    import threading
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, Request, build_opener

    from bs4 import BeautifulSoup

    from investment_assistant.web import create_server

    db = fixture_db(tmp_path)
    server = create_server(db, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    op = build_opener(ProxyHandler({}))
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with op.open(base + "/?tab=data") as r:
            assert r.headers["Cache-Control"] == "no-store"
            src = BeautifulSoup(r.read(), "html.parser").select_one("script[src]")["src"]
        assert "?v=" in src
        with op.open(base + src) as r:
            assert "immutable" in r.headers["Cache-Control"]
            etag = r.headers["ETag"]
        with pytest.raises(HTTPError) as caught:
            op.open(Request(base + src, headers={"If-None-Match": etag}))
        assert caught.value.code == 304 and caught.value.read() == b""
        with op.open(base + "/static/product.js") as r:
            assert r.headers["Cache-Control"] == "no-cache"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_failed_request_cleanup_and_identity_change_fail_closed(tmp_path):
    db = fixture_db(tmp_path)
    cache = WebReadCache()
    with pytest.raises(RuntimeError):
        with cache.scope(), connection(db, readonly=True) as conn:
            conn.execute("SELECT value FROM facts").fetchall()
            raise RuntimeError("request failed")
    with connection(db) as conn:
        conn.execute("PRAGMA application_id=1")
    with pytest.raises(ValueError, match="identity"):
        with cache.scope(), connection(db, readonly=True):
            pass
    cache.close()


def test_mid_request_replacement_does_not_mix_database_generations(tmp_path):
    db = fixture_db(tmp_path)
    cache = WebReadCache()
    replacement = tmp_path / "replacement.sqlite"
    with sqlite3.connect(replacement) as conn:
        conn.execute("PRAGMA application_id=1095653460")
        conn.execute("CREATE TABLE facts(value TEXT)")
        conn.execute("INSERT INTO facts VALUES ('new generation')")
    with pytest.raises(sqlite3.OperationalError, match="replaced during read"):
        with cache.scope(), connection(db, readonly=True) as conn:
            conn.execute("SELECT value FROM facts").fetchall()
            replacement.replace(db)
            with connection(db, readonly=True):
                pass
    cache.close()


def test_volatile_sql_is_not_reused_and_memory_limit_can_bypass_retention(tmp_path):
    db = fixture_db(tmp_path)
    cache = WebReadCache(max_bytes=64)
    with cache.scope(), connection(db, readonly=True) as conn:
        for _ in range(2):
            conn.execute("SELECT datetime('now')").fetchall()
            assert conn.execute("SELECT value FROM facts").fetchone()[0] == "old"
    assert cache.hits == 0 and cache.size <= cache.limit
    cache.close()


def test_delete_journal_writer_is_not_held_until_http_response(tmp_path):
    db = fixture_db(tmp_path)
    with sqlite3.connect(db) as writer:
        writer.execute('PRAGMA journal_mode=DELETE')
    cache = WebReadCache()
    with cache.scope():
        with connection(db, readonly=True) as conn:
            assert conn.execute('SELECT value FROM facts').fetchone()[0] == 'old'
        # Rendering/other model reads may continue, but this DB connection ended.
        with sqlite3.connect(db, timeout=0.1) as writer:
            writer.execute("UPDATE facts SET value='writer proceeded'")
            writer.commit()
        with connection(db, readonly=True) as conn:
            assert conn.execute('SELECT value FROM facts').fetchone()[0] == 'writer proceeded'
    cache.close()


def test_full_page_reuses_small_rows_and_bounds_query_metadata(tmp_path):
    db = fixture_db(tmp_path)
    cache = WebReadCache()
    try:
        for _ in range(2):
            with cache.scope(), connection(db, readonly=True) as reader:
                for key in range(768):
                    assert reader.execute("SELECT value, ? FROM facts", (key,)).fetchone()[0] == "old"
        assert cache.hits >= 768
        with cache.scope(), connection(db, readonly=True) as reader:
            for key in range(1600):
                reader.execute(f"SELECT value, {key} FROM facts").fetchone()
            assert len(reader.query_deps) <= 512
            assert len(cache.rows) <= 2048 and cache.size <= cache.limit
        with sqlite3.connect(db) as writer:
            writer.execute("UPDATE facts SET value='new'")
        with cache.scope(), connection(db, readonly=True) as reader:
            assert reader.execute("SELECT value, ? FROM facts", (767,)).fetchone()[0] == "new"
    finally:
        cache.close()
