import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant.runtime import start_tick
from investment_assistant.storage import connection, initialize
from investment_assistant.worker_liveness import publish_heartbeat

NOW=datetime(2026,11,16,1,tzinfo=UTC)


def paused_tick(tmp_path):
    db=tmp_path/'runtime.sqlite'
    initialize(db)
    prior=start_tick(db,NOW-timedelta(minutes=1),scheduled=True)
    with connection(db) as c:
        c.execute("UPDATE runtime_ticks SET status='degraded',finished_at=?,payload='{}' WHERE id=?",(NOW.isoformat(),prior))
    return db


def test_long_inspection_with_regular_heartbeats_never_becomes_outage(tmp_path):
    db=paused_tick(tmp_path)
    # A single 20-minute phase; no quality report or stage completion exists yet.
    for seconds in range(0,1201,30):
        publish_heartbeat(db,os.getpid(),NOW+timedelta(seconds=seconds))
    tick=start_tick(db,NOW+timedelta(minutes=20,seconds=1),scheduled=True)
    with connection(db,readonly=True) as c:
        assert not c.execute('SELECT 1 FROM runtime_gaps WHERE id=?',(tick,)).fetchone()


@pytest.mark.parametrize('break_kind',['sleep','pid_change','clock_backwards','target_change'])
def test_real_unobserved_interval_or_changed_target_is_not_exempted(tmp_path,break_kind):
    db=paused_tick(tmp_path)
    publish_heartbeat(db,os.getpid(),NOW)
    end=NOW+timedelta(minutes=20)
    if break_kind=='sleep':
        publish_heartbeat(db,os.getpid(),end)
    elif break_kind=='pid_change':
        for seconds in range(30,1201,30):
            publish_heartbeat(db,os.getpid()+1,NOW+timedelta(seconds=seconds))
    elif break_kind=='clock_backwards':
        publish_heartbeat(db,os.getpid(),NOW-timedelta(seconds=1))
        publish_heartbeat(db,os.getpid(),end)
    else:
        for seconds in range(30,1201,30):
            publish_heartbeat(db,os.getpid(),NOW+timedelta(seconds=seconds))
        with connection(db) as c:
            c.execute('UPDATE runtime_ticks SET target=?',(json.dumps(dict(CN='2026-11-12',US='2026-11-12')),))
    tick=start_tick(db,end+timedelta(seconds=1),scheduled=True)
    with connection(db,readonly=True) as c:
        assert c.execute('SELECT 1 FROM runtime_gaps WHERE id=?',(tick,)).fetchone()


def test_legacy_heartbeat_cannot_invent_past_continuity(tmp_path):
    from investment_assistant.worker_liveness import continuous_activity, heartbeat_path
    db=paused_tick(tmp_path)
    heartbeat_path(db).write_text(json.dumps(dict(pid=os.getpid(),checked_at=NOW.isoformat())))
    publish_heartbeat(db,os.getpid(),NOW+timedelta(seconds=30))
    assert continuous_activity(db,os.getpid(),NOW,NOW+timedelta(seconds=31)) is None


def test_growing_history_keeps_bounded_receipt_and_rejects_stale_evidence(tmp_path):
    from investment_assistant.worker_liveness import continuous_activity, heartbeat_path
    db=paused_tick(tmp_path)
    for seconds in range(0,60001,30):
        publish_heartbeat(db,os.getpid(),NOW+timedelta(seconds=seconds))
    end=NOW+timedelta(seconds=60001)
    assert continuous_activity(db,os.getpid(),NOW,end)['financial_recovery_verified'] is False
    assert heartbeat_path(db).stat().st_size<256
    assert continuous_activity(db,os.getpid(),NOW,end+timedelta(minutes=2)) is None
