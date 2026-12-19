"""Ordinary worker reads must make the same decisions as the original quality reports."""

import json
import sqlite3
from datetime import UTC, datetime

import pytest

from investment_assistant import read_index
from investment_assistant.diagnostic_store import encode
from investment_assistant.score_admission import bind_quality_origin, confirmed_input_issues
from investment_assistant.storage import connection, initialize

AT = datetime(2026, 12, 1, 0, 47, tzinfo=UTC)
BEFORE = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
FIRST = "2026-11-29T17:00:00+00:00"
SECOND = "2026-11-30T09:00:00+00:00"


def report(status):
    check = {
        "key": "563020-price",
        "dataset": "price:563020",
        "rule": "source_revision",
        "status": status,
        "field": "close",
        "target": "2026-11-27",
        "actual": {},
    }
    other = dict(check, key="unrelated", dataset="price:518850", status="action")
    return json.dumps({"checks": [check, other], "padding": "a" * 20_000})


@pytest.fixture
def ledgers(tmp_path):
    primary, model = tmp_path / "primary.sqlite", tmp_path / "model.sqlite"
    initialize(primary)
    initialize(model, symbol="563020")
    with sqlite3.connect(primary) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    with connection(primary) as conn:
        conn.execute("CREATE TABLE quality_reports(run_id TEXT,finished_at TEXT,payload TEXT)")
        # Both compressed and legacy inline original reports participate.
        conn.execute("INSERT INTO quality_reports VALUES (?,?,?)", ("first", FIRST, encode(conn, report("action"))))
        conn.execute("INSERT INTO quality_reports VALUES (?,?,?)", ("second", SECOND, report("pass")))
        read_index.install(conn)
    bind_quality_origin(model, primary, "563020")
    return primary, model


def issues(conn, when=AT):
    return confirmed_input_issues(conn, symbol="563020", now=when)


def reports(issues):
    return [i["report_id"] for i in issues]


class NativeReader:
    """Run the exact original SQL on the same transaction as the indexed read."""

    def __init__(self, conn):
        self.execute = conn.execute


def test_routed_worker_reads_index_and_keeps_as_of_and_model_scope(ledgers):
    primary, model = ledgers
    with connection(primary, readonly=True) as raw, connection(model, readonly=True) as routed:
        trace = []
        raw.set_trace_callback(trace.append)
        assert reports(issues(raw, BEFORE)) == ["first"]
        assert not issues(raw)
        assert any("SELECT q.rowid FROM read_cache_quality" in sql for sql in trace)
        for cutoff in (BEFORE, AT):
            assert issues(raw, cutoff) == issues(NativeReader(raw), cutoff) == issues(routed, cutoff)


def test_concurrent_commit_and_dirty_index_tampering_use_original_rows(ledgers):
    primary, _ = ledgers
    with connection(primary, readonly=True) as first:
        assert not issues(first)
        # Bypass normal index maintenance to expose the exact state after an external commit.
        with sqlite3.connect(primary) as writer:
            writer.execute("DELETE FROM read_cache_quality WHERE report_rowid=2")
            writer.execute("UPDATE quality_reports SET payload=? WHERE run_id='second'", (report("action"),))
        assert not issues(first) and not issues(NativeReader(first))
        with connection(primary, readonly=True) as after:
            assert after.execute("SELECT 1 FROM read_cache_dirty_quality").fetchone()
            trace = []
            after.set_trace_callback(trace.append)
            assert reports(issues(after)) == ["second"]
            assert any("json_each(diagnostic_checks(p.payload))" in q for q in trace)
            assert issues(after) == issues(NativeReader(after))


@pytest.mark.parametrize("failure", ["legacy", "missing_trigger", "missing_dirty_table"])
def test_missing_or_invalid_index_falls_back_to_originals(ledgers, tmp_path, failure):
    path = ledgers[0]
    if failure == "legacy":
        path = tmp_path / "legacy.sqlite"
        initialize(path)
        with connection(path) as c:
            c.execute("CREATE TABLE quality_reports(run_id TEXT,finished_at TEXT,payload TEXT)")
            c.execute("INSERT INTO quality_reports VALUES (?,?,?)", ("first", FIRST, report("action")))
    else:
        with sqlite3.connect(path) as c:
            if failure == "missing_trigger":
                c.execute("DROP TRIGGER read_cache_quality_reports_update")
            c.execute("UPDATE quality_reports SET payload=? WHERE run_id='second'", (report("action"),))
            if failure == "missing_dirty_table":
                c.execute("DROP TABLE read_cache_dirty_quality")
    with connection(path, readonly=True) as c:
        assert not read_index.valid(c)
        trace = []
        c.set_trace_callback(trace.append)
        assert reports(issues(c)) == ["first" if failure == "legacy" else "second"]
        assert any("json_each(diagnostic_checks(r.payload))" in sql for sql in trace)
        assert issues(c) == issues(NativeReader(c))


def test_damaged_referenced_original_blocks_routed_worker(ledgers):
    primary, model = ledgers
    with sqlite3.connect(primary) as writer:
        writer.execute("UPDATE diagnostic_objects SET checks_json='[]'")
    with connection(model, readonly=True) as routed:
        assert [r["rule"] for r in issues(routed, BEFORE)] == ["quality_origin"]


def test_unpinned_writer_does_not_trust_an_earlier_index_check(ledgers):
    with connection(ledgers[0]) as conn:
        assert not conn.in_transaction
        trace = []
        conn.set_trace_callback(trace.append)
        assert reports(issues(conn, BEFORE)) == ["first"]
        assert any("json_each(diagnostic_checks(r.payload))" in q for q in trace)
        assert not conn.in_transaction
