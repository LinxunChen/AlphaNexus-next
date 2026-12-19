import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from investment_assistant.display_refresh import refresh_status
from investment_assistant.quality_commands import command_status

NOW=datetime(2026,11,16,1,20,tzinfo=UTC)

@pytest.fixture
def db(tmp_path):
    path=tmp_path/'runtime.sqlite'
    with sqlite3.connect(path) as c:
        c.execute('CREATE TABLE runtime_ticks(id TEXT,pid INTEGER,started_at TEXT,mode TEXT,status TEXT)')
        c.execute('CREATE TABLE runtime_liveness(pid INTEGER PRIMARY KEY,checked_at TEXT)')
        c.execute('INSERT INTO runtime_ticks VALUES (?,?,?,?,?)',('scheduled',42,(NOW-timedelta(minutes=20)).isoformat(),'scheduled','degraded'))
        c.execute('INSERT INTO runtime_liveness VALUES (?,?)',(42,(NOW-timedelta(seconds=20)).isoformat()))
    folder=Path(str(path)+'.display-refresh')
    folder.mkdir()
    (folder/'worker.json').write_text(json.dumps(dict(checked_at=(NOW-timedelta(minutes=15)).isoformat())))
    return path

def states(db):return [command_status(db,NOW)['worker_online'],refresh_status(db,['BAMLH0A0HYM2'],NOW)['worker_online']]

def test_long_deep_command_between_ticks_uses_independent_heartbeat(db):
    assert states(db)==[True,True]

@pytest.mark.parametrize('stamp,pid',[(NOW-timedelta(minutes=3),42),(NOW+timedelta(seconds=10),42),(NOW-timedelta(minutes=30),42),(NOW,99)])
def test_stale_future_prestart_or_other_worker_heartbeat_is_not_live(db,stamp,pid):
    with sqlite3.connect(db) as c:
        c.execute('DELETE FROM runtime_liveness')
        c.execute('INSERT INTO runtime_liveness VALUES (?,?)',(pid,stamp.isoformat()))
    assert states(db)==[False,False]

def test_manual_tick_cannot_hide_current_worker_heartbeat(db):
    with sqlite3.connect(db) as c:
        c.execute('INSERT INTO runtime_ticks VALUES (?,?,?,?,?)',('manual',99,NOW.isoformat(),'manual','complete'))
    assert states(db)==[True,True]

def test_legacy_queue_heartbeat_without_runtime_table(tmp_path):
    db=tmp_path/'not-created.sqlite'
    folder=Path(str(db)+'.display-refresh')
    folder.mkdir()
    (folder/'worker.json').write_text(json.dumps(dict(checked_at=NOW.isoformat())))
    assert states(db)==[True,True]
    assert not db.exists()


def test_heartbeat_committed_during_request_is_not_offline(db):
    with sqlite3.connect(db) as c:
        c.execute('UPDATE runtime_liveness SET checked_at=?',((NOW+timedelta(milliseconds=10)).isoformat(),))
    assert states(db)==[True,True]


def test_recent_heartbeat_before_next_tick_remains_online(db):
    with sqlite3.connect(db) as c:
        c.execute('UPDATE runtime_ticks SET started_at=?',(NOW.isoformat(),))
    assert states(db)==[True,True]


def test_independent_heartbeat_with_database_writer_lock(db):
    from investment_assistant.worker_liveness import publish_heartbeat
    with sqlite3.connect(db) as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.execute('UPDATE runtime_liveness SET checked_at=?',((NOW-timedelta(minutes=10)).isoformat(),))
        c.commit()
        c.execute('BEGIN IMMEDIATE')
        publish_heartbeat(db,42,NOW)
        assert states(db)==[True,True]
        publish_heartbeat(db,99,NOW)
        assert states(db)==[False,False]
        publish_heartbeat(db,42,NOW-timedelta(minutes=3))
        assert states(db)==[False,False]
        publish_heartbeat(db,42,NOW+timedelta(minutes=3))
        assert states(db)==[False,False]


def test_worker_publishes_before_blocked_database_heartbeat(db,monkeypatch):
    import os
    from contextlib import contextmanager
    from threading import Event

    from investment_assistant import runtime
    from investment_assistant.worker_liveness import heartbeat_path, worker_online
    called=Event()
    @contextmanager
    def blocked_connection(path):
        called.set()
        raise sqlite3.OperationalError('database is locked')
        yield
    with sqlite3.connect(db) as c:
        c.execute('UPDATE runtime_ticks SET pid=?',(os.getpid(),))
    monkeypatch.setattr(runtime,'connection',blocked_connection)
    handle=runtime.worker_lock(db)
    try:
        assert called.wait(2)
        assert json.loads(heartbeat_path(db).read_text())['pid']==os.getpid()
        assert worker_online(db,datetime.now(UTC)) is True
    finally:
        handle.close()


def test_runtime_overview_uses_file_when_database_heartbeat_is_blocked(tmp_path):
    from investment_assistant.runtime import read_runtime, start_tick
    from investment_assistant.storage import connection, initialize
    from investment_assistant.worker_liveness import publish_heartbeat
    db=tmp_path/'runtime.sqlite'
    initialize(db)
    start_tick(db,NOW-timedelta(minutes=20),scheduled=True)
    with connection(db) as c:
        pid=c.execute('SELECT pid FROM runtime_ticks').fetchone()[0]
        c.execute('CREATE TABLE runtime_liveness(pid INTEGER PRIMARY KEY,checked_at TEXT NOT NULL)')
        c.execute('INSERT INTO runtime_liveness VALUES (?,?)',(pid,(NOW-timedelta(minutes=15)).isoformat()))
        assert read_runtime(c,NOW)['status']=='overdue'
        publish_heartbeat(db,pid,NOW)
        assert read_runtime(c,NOW)['status']=='running'
        assert read_runtime(c,NOW+timedelta(minutes=11))['status']=='overdue'
        publish_heartbeat(db,pid+1,NOW)
        assert read_runtime(c,NOW)['status']=='overdue'


def test_database_heartbeat_fails_fast_behind_business_writer(tmp_path,monkeypatch):
    from contextlib import contextmanager
    from threading import Event

    from investment_assistant import runtime
    from investment_assistant.storage import connection, initialize
    from investment_assistant.worker_liveness import heartbeat_path
    db=tmp_path/'runtime.sqlite'
    initialize(db)
    with sqlite3.connect(db) as writer:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('CREATE TABLE runtime_liveness(pid INTEGER PRIMARY KEY,checked_at TEXT NOT NULL)')
        writer.commit()
        writer.execute('BEGIN IMMEDIATE')
        ended=Event()
        @contextmanager
        def observed(path):
            try:
                with connection(path) as conn:
                    yield conn
            finally:
                ended.set()
        monkeypatch.setattr(runtime,'connection',observed)
        handle=runtime.worker_lock(db)
        try:
            assert ended.wait(2),'heartbeat waited behind business write lock'
            assert heartbeat_path(db).exists()
        finally:
            handle.close()
