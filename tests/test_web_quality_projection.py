"""Six callers must share one diagnostic scan while preserving native SQL results."""

import json
import sqlite3

import pytest

from investment_assistant.storage import initialize
from investment_assistant.web_read_cache import WebReadCache, connection, snapshot_projection

QUERY = """SELECT r.run_id,r.finished_at,j.value payload FROM quality_reports r,
        json_each(diagnostic_checks(r.payload)) j
        WHERE substr(json_extract(j.value,'$.rule'),1,instr(json_extract(j.value,'$.rule')||':',':')-1)
        IN ('source_reread','source_revision','snapshot_recompute','append_only')
        AND (json_extract(j.value,'$.dataset') IN (?)
             OR json_extract(j.value,'$.rule') LIKE 'append_only%')
        ORDER BY r.rowid DESC,CAST(j.key AS INTEGER)"""


def database(tmp_path):
    path = tmp_path / 'runtime.sqlite'
    initialize(path)
    with connection(path) as conn:
        conn.execute('CREATE TABLE quality_reports(run_id TEXT,finished_at TEXT,payload TEXT)')
        for index in range(3):
            checks = [dict(key=f'{name}:{index}', dataset=name, rule='source_reread', status='pass')
                      for name in ('QQQM', 'BRK-B', '563020')]
            checks += [dict(key=f'guard:{index}', dataset='all', rule='append_only:records', status='pass')]
            conn.execute('INSERT INTO quality_reports VALUES (?,?,?)',
                         (f'run-{index}', f'2026-10-{20+index}', json.dumps(dict(checks=checks))))
    return path


def rows(conn, symbol):
    return [dict(row) for row in conn.execute(QUERY, (symbol,))]


def test_different_score_callers_scan_quality_history_once(tmp_path):
    path = database(tmp_path)
    with connection(path, readonly=True) as conn:
        expected = {name: rows(conn, name) for name in ('QQQM', 'BRK-B', '563020')}
    cache = WebReadCache()
    traced = []
    try:
        with cache.scope(), connection(path, readonly=True) as conn:
            conn.source.set_trace_callback(traced.append)
            for name, result in expected.items():
                assert rows(conn, name) == result
        scans = [sql for sql in traced if 'json_each(diagnostic_checks(' in sql]
        assert len(scans) == 1, f'{len(scans)} repeated diagnostic scans for three score callers'
    finally:
        cache.close()


@pytest.mark.parametrize('mutation', ['update', 'delete', 'insert'])
def test_quality_projection_tracks_actual_database_changes(tmp_path, mutation):
    path = database(tmp_path)
    cache = WebReadCache()
    try:
        with cache.scope(), connection(path, readonly=True) as conn:
            before = rows(conn, 'QQQM')
        with connection(path) as writer:
            if mutation == 'update':
                payload = dict(checks=[dict(key='new', dataset='QQQM', rule='source_revision', status='action')])
                writer.execute('UPDATE quality_reports SET payload=? WHERE run_id=?',
                               (json.dumps(payload), 'run-1'))
            elif mutation == 'delete':
                writer.execute("DELETE FROM quality_reports WHERE run_id='run-1'")
            else:
                writer.execute('INSERT INTO quality_reports VALUES (?,?,?)',
                               ('new', '2026-10-23', json.dumps(dict(checks=[
                                   dict(key='new', dataset='QQQM', rule='source_reread', status='action')]))))
        with connection(path, readonly=True) as original:
            expected = rows(original, 'QQQM')
        with cache.scope(), connection(path, readonly=True) as conn:
            assert rows(conn, 'QQQM') == expected != before
    finally:
        cache.close()


def test_decoded_chart_is_not_evicted_by_one_use_navigation_queries(tmp_path):
    path = database(tmp_path)
    cache = WebReadCache(max_bytes=2048)
    calls = []

    @snapshot_projection
    def chart(conn, *, include_inputs=False):
        calls.append(1)
        return {'points': ['value' * 40] * 3}

    try:
        with cache.scope(), connection(path, readonly=True) as conn:
            expected = chart(conn, include_inputs=False)
            for i in range(12):
                conn.execute('SELECT ?,?', (i, 'one use navigation' * 20)).fetchall()
            assert chart(conn, include_inputs=False) == expected
            assert len(calls) == 1, 'navigation queries discarded the decoded chart'
            assert cache.size <= cache.limit
    finally:
        cache.close()


def test_changed_compact_diagnostic_cannot_reuse_verified_projection(tmp_path):
    from investment_assistant.diagnostic_store import encode

    path = database(tmp_path)
    with connection(path) as writer:
        payload = json.dumps(dict(checks=[dict(key='protected', dataset='QQQM', rule='source_reread',
                                               status='pass', actual='x' * 20000)]))
        packed = encode(writer, payload)
        writer.execute('INSERT INTO quality_reports VALUES (?,?,?)', ('compact', '2026-10-23', packed))
    cache = WebReadCache()
    try:
        with cache.scope(), connection(path, readonly=True) as conn:
            assert len(rows(conn, 'QQQM')) == 7
        with connection(path) as writer:
            writer.execute("UPDATE diagnostic_objects SET checks_json='[]'")
        with cache.scope(), connection(path, readonly=True) as conn:
            with pytest.raises(sqlite3.OperationalError, match='user-defined function'):
                rows(conn, 'QQQM')
    finally:
        cache.close()


def test_projection_over_memory_budget_falls_back_to_original_query(tmp_path):
    path = database(tmp_path)
    with connection(path, readonly=True) as conn:
        expected = rows(conn, 'QQQM')
    cache = WebReadCache(max_bytes=64)
    try:
        with cache.scope(), connection(path, readonly=True) as conn:
            assert rows(conn, 'QQQM') == expected
            assert cache.size <= cache.limit
    finally:
        cache.close()
