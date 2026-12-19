import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from test_tracking_product import seed_at

from investment_assistant import tracking, worker_tracking
from investment_assistant.quality import protection
from investment_assistant.storage import connection, initialize

IDLE = datetime(2026, 1, 31, 12, tzinfo=UTC)
ARGS = dict(model_version="QQQM-R006-v1", model_definition_id="definition", scheduled=True)


def prepared(tmp_path):
    db = tmp_path / "primary.sqlite"
    initialize(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    tracking.initialize_tracking(db, seed_at(), IDLE)
    return db


def test_busy_worker_neither_takes_wal_lock_nor_hashes_accounts(tmp_path, monkeypatch):
    db = prepared(tmp_path)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO runs(id,mode,target,started_at,status) VALUES('other','quality_light','t',?,'running')",
                     (IDLE.isoformat(),))
    def forbidden(*args, **kwargs):
        pytest.fail("an active business writer must keep its turn")
    monkeypatch.setattr(worker_tracking, "protection_issues", forbidden)
    monkeypatch.setattr(tracking, "advance_tracking", forbidden)
    with sqlite3.connect(db, timeout=0) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert worker_tracking.advance_primary(db, None, IDLE, **ARGS) == {"status": "busy"}


@pytest.mark.parametrize("damage", [False, True])
def test_idle_worker_still_checks_the_original_hashes_while_wal_writer_is_available(tmp_path, monkeypatch, damage):
    db = prepared(tmp_path)
    with connection(db) as conn:
        baseline = protection(conn)
        conn.execute("CREATE TABLE quality_reports(run_id,finished_at,payload)")
        conn.execute("INSERT INTO quality_reports VALUES('baseline',?,?)",
                     (IDLE.isoformat(), json.dumps({"checks": [], "protected": baseline})))
        if damage:
            conn.execute("UPDATE tracking_accounts SET phase='changed' WHERE rowid=1")
    expected = tracking.advance_tracking(db, None, IDLE, **ARGS)
    assert expected["status"] == ("quality_blocked" if damage else "already_recorded")
    original = worker_tracking.protection_issues
    calls = []
    def check(conn):
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with sqlite3.connect(db, timeout=0) as other:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        calls.append(True)
        return original(conn)
    monkeypatch.setattr(worker_tracking, "protection_issues", check)
    monkeypatch.setattr(tracking, "advance_tracking", lambda *a, **kw: pytest.fail("idle tick acquired the writer"))
    assert worker_tracking.advance_primary(db, None, IDLE, **ARGS) == expected
    assert calls == [True]


@pytest.mark.parametrize("scenario", ["opening", "new_close", "model_change", "expired", "manual"])
def test_actions_and_expired_leases_remain_with_the_real_tracking_writer(tmp_path, monkeypatch, scenario):
    db = prepared(tmp_path)
    now, args = IDLE, dict(ARGS)
    if scenario == "opening":
        now = datetime(2026, 2, 2, 14, 31, tzinfo=UTC)
    elif scenario == "new_close":
        now = datetime(2026, 2, 3, 0, 30, tzinfo=UTC)
    elif scenario == "model_change":
        args["model_version"] = "other"
    elif scenario == "expired":
        with sqlite3.connect(db) as conn:
            conn.execute("INSERT INTO runs(id,mode,target,started_at,status) VALUES('old','quality_light','t',?,'running')",
                         ((now - timedelta(minutes=11)).isoformat(),))
    else:
        args["scheduled"] = False
    calls = []
    monkeypatch.setattr(tracking, "advance_tracking", lambda *a, **kw: calls.append((a,kw)) or {"status": "canonical"})
    assert worker_tracking.advance_primary(db, None, now, **args) == {"status": "canonical"}
    assert calls == [((db, None, now), args)]
