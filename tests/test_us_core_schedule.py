"""Cash-session boundaries and durable early Tiingo capture into the official worker paths."""

import json
from datetime import datetime, timedelta
from threading import Event, Lock, Thread

import pytest

from investment_assistant import us_core_schedule as schedule
from investment_assistant.market_clock import session_close_at
from investment_assistant.pipeline import collect
from investment_assistant.refresh_policy import due_at
from investment_assistant.source_errors import SourceReadError
from investment_assistant.storage import connection, initialize


@pytest.mark.parametrize('target', ['2026-11-30', '2026-10-20', '2026-11-27'])
def test_actual_close_controls_winter_summer_and_half_day(target):
    close = session_close_at(target, 'US')
    early = close + timedelta(minutes=90)
    assert schedule.core_target(close - timedelta(seconds=1)) != target
    assert schedule.core_target(early - timedelta(seconds=1)) != target
    assert schedule.priority_session(early - timedelta(seconds=1)) is None
    assert schedule.core_target(early) == schedule.priority_session(early) == target
    assert schedule.core_target(due_at(target)) == target


def test_half_day_holiday_and_next_open_leave_the_normal_work_running():
    # Thanksgiving, the following Friday's early (18:00 UTC) close, and Monday open.
    def at(text):
        return datetime.fromisoformat(text + '+00:00')
    assert schedule.core_target(at('2026-11-26T23:00')) == '2026-11-25'
    assert schedule.priority_session(at('2026-11-27T19:29')) is None
    assert schedule.priority_session(at('2026-11-27T19:30')) == '2026-11-27'
    assert schedule.priority_session(at('2026-11-30T14:30')) is None


def test_11_30_regular_and_early_price_jobs_share_finite_slots_across_restarts(tmp_path):
    target = '2026-11-30'
    close = session_close_at(target, 'US')
    due = due_at(target)
    db = tmp_path / 'primary.sqlite'
    initialize(db)
    actual = []

    class Source:
        name = 'tiingo'
        version = 'test'
        def fetch(self, start, end):
            actual.append(end)
            raise SourceReadError(dict(source='tiingo', classification='target_not_published',
                                       retryable=True, immediate_retry=False))

    def run(now):
        return collect(db, Source(), now, history_start=target, scheduled=True)['status']

    assert run(close + timedelta(minutes=90)) == 'failed'
    assert run(close + timedelta(minutes=149)) == 'already_attempted'
    assert run(close + timedelta(minutes=150)) == 'failed'
    assert run(due - timedelta(seconds=1)) == 'already_attempted'
    assert run(due) == 'failed'
    assert run(due) == 'already_attempted'
    assert run(due + timedelta(hours=1)) == 'failed'
    assert run(due + timedelta(hours=6)) == 'already_attempted'
    assert run(schedule.final_check_at(target)) == 'failed'
    assert run(schedule.final_check_at(target) + timedelta(minutes=1)) == 'already_attempted'
    assert actual == [target] * 5
    with connection(db, readonly=True) as conn:
        assert [r[0] for r in conn.execute('SELECT slot FROM us_price_rechecks ORDER BY rowid')] == [-2,-1,0,1,4]
        assert conn.execute('SELECT count(*) FROM publications').fetchone()[0] == 0


def test_adjacent_final_recheck_and_weekend_half_day_stay_separate():
    assert schedule.final_check_at('2026-11-30') == session_close_at('2026-12-01','US')
    assert schedule.final_check_at('2026-11-27') == due_at('2026-11-27') + timedelta(hours=23)
    assert schedule.final_check_at('2026-11-25') == due_at('2026-11-25') + timedelta(hours=23)
    assert schedule.core_target(schedule.final_check_at('2026-11-30')) == '2026-11-30'
    assert schedule.core_target(session_close_at('2026-12-01','US') + schedule.FIRST) == '2026-12-01'


def test_early_and_ordinary_price_reconciliation_remains_independent():
    target = '2026-11-30'
    due = due_at(target)
    first = dict(started_at=(due - timedelta(minutes=90)).isoformat(), failure=None, slot=-2)
    assert schedule.tiingo_price_slot(target, due, [first], pending=False) is None
    assert schedule.tiingo_price_slot(target, due + timedelta(hours=23), [first], pending=False) == (4,None)
    first['failure'] = 'permission'
    assert schedule.tiingo_price_slot(target, due - timedelta(minutes=10), [first], pending=True) is None
    assert schedule.tiingo_price_slot(target, due, [first], pending=True) == (0,None)


def test_stale_pre_window_caller_cannot_rewind_a_newer_publication(tmp_path):
    from investment_assistant.daily_scoring import update_score
    target = '2026-11-30'
    early = session_close_at(target, 'US') + timedelta(minutes=90)
    db = tmp_path / 'primary.sqlite'
    initialize(db)
    with connection(db) as conn:
        payload = {'symbol': 'QQQM', 'source': 'tiingo', 'rows': [{'date': target}]}
        conn.execute("INSERT INTO publications(run_id,revision,published_at,payload) VALUES('p','r',?,?)",
                     (early.isoformat(), json.dumps(payload)))
    class Source:
        name = 'tiingo'
        def fetch(self, start, end):
            pytest.fail('old target refetch')
    stale = early - timedelta(seconds=1)
    assert collect(db, Source(), stale, scheduled=True)['status'] == 'already_attempted'
    assert update_score(db, None, stale, tmp_path/'no-admission')['status'] == 'already_attempted'
    with connection(db, readonly=True) as conn:
        assert conn.execute('SELECT count(*) FROM runs').fetchone()[0] == 0


def test_berkshire_early_failure_does_not_spend_every_poll_or_hide_ordinary_due(tmp_path, monkeypatch):
    from investment_assistant import brkb_calibrated_model as model
    from investment_assistant import x0599_runtime as runtime
    from investment_assistant.scoring import SCORE_SCHEMA
    from investment_assistant.tiingo_sources import TiingoBerkshire

    primary, path = tmp_path/'primary.sqlite', tmp_path/'brk.sqlite'
    initialize(primary)
    initialize(path,symbol='BRK-B')
    with connection(primary) as conn:
        conn.execute('CREATE TABLE observation_models(symbol TEXT PRIMARY KEY,path TEXT)')
        conn.execute("INSERT INTO observation_models VALUES('BRK-B',?)",(str(path),))
    with connection(path) as conn:
        conn.executescript(SCORE_SCHEMA)
        conn.execute('CREATE TABLE model_activation(id TEXT,payload TEXT)')
        conn.execute("INSERT INTO model_activation VALUES('active','{}')")
    monkeypatch.setattr(runtime,'model_for_path',lambda *a,**kw:model)
    monkeypatch.setattr(runtime,'activation_valid',lambda conn:None)
    monkeypatch.setattr(runtime,'verify_retained',lambda conn:None)
    target='2026-11-30'
    close=session_close_at(target,'US')
    due=due_at(target)
    requested=[]
    class Source(TiingoBerkshire):
        def fetch_shared(self, day):
            requested.append(day)
            raise SourceReadError(dict(source='tiingo', classification='target_not_published',
                                       retryable=True,immediate_retry=False))
    for stamp in (close + timedelta(minutes=90), close + timedelta(minutes=140),
                  due - timedelta(minutes=1), due, due + timedelta(minutes=2)):
        runtime.update_observation(primary, Source(tmp_path), stamp, clock=lambda stamp=stamp:stamp,
                                   advance=False,symbol='BRK-B',observation_path=path)
    assert requested == [target]*3
    with connection(path, readonly=True) as conn:
        assert conn.execute('SELECT count(*) FROM score_records').fetchone()[0] == 0
        assert [r[0] for r in conn.execute('SELECT started_at FROM runs ORDER BY rowid')] == [
            (close+timedelta(minutes=90)).isoformat(),(due-timedelta(minutes=1)).isoformat(),due.isoformat()]


def test_score_only_wake_is_not_delayed_by_another_symbol_or_other_work():
    service = schedule.USCoreService.__new__(schedule.USCoreService)
    service.locks = {k: Lock() for k in ('BRK-B','QQQM')}
    entered,release = Event(),Event()
    def long_job():
        entered.set()
        release.wait(5)
    job=Thread(target=lambda:service.guarded('BRK-B', long_job))
    job.start()
    try:
        assert entered.wait(1)
        assert service.guarded('QQQM', lambda:'done') == 'done'
        assert service.guarded('BRK-B', lambda:pytest.fail('double writer')) == {'status':'busy'}
    finally:
        release.set()
        job.join(2)
    assert service.guarded('BRK-B', lambda:'done') == 'done'


def test_display_callback_can_run_before_model_finishes_and_retries_until_published(tmp_path, monkeypatch):
    from investment_assistant import tiingo_prices
    monkeypatch.setattr(tiingo_prices,'CACHE',tmp_path)
    target='2026-11-30'
    now=session_close_at(target,'US')+schedule.FIRST
    service=schedule.USCoreService.__new__(schedule.USCoreService)
    service.locks={s:Lock() for s in ('QQQM','BRK-B')}
    calls=[]
    def publish(s,t,n):
        calls.append((s,t))
        return calls.count((s,t)) == 2
    service.after_price=publish
    finished={}
    service.locks['BRK-B'].acquire()
    service._display_once(now,finished)
    assert calls==[]
    for symbol in service.locks:
        p=tmp_path/'sessions'/symbol/(target+'.json')
        p.parent.mkdir(parents=True)
        p.write_text('{}')
    for _ in range(3):
        service._display_once(now,finished)
    service.locks['BRK-B'].release()
    assert calls==[('QQQM',target),('BRK-B',target)]*2
    assert finished=={'QQQM':target,'BRK-B':target}


def test_wake_prioritizes_missing_without_replacing_pending_macro_revision(tmp_path, monkeypatch):
    from investment_assistant.score_admission import make_admission, persist_admission
    from investment_assistant.scoring import SCORE_SCHEMA
    db=tmp_path/'runtime.sqlite'
    initialize(db)
    t='2026-11-30'
    early=session_close_at(t,'US')+schedule.FIRST
    with connection(db) as c:
        c.executescript(SCORE_SCHEMA)
    assert schedule.priority_needed(db,'QQQM',t,early)
    with connection(db) as c:
        c.execute("INSERT INTO runs(id,target,started_at,status,mode) VALUES('r',?,?,'running','tracking-close')",
                  (t,early.isoformat()))
    assert not schedule.priority_needed(db,'QQQM',t,early+timedelta(hours=2),worker_started=early-timedelta(seconds=1))
    with connection(db) as c:
        c.execute("UPDATE runs SET status='complete'")
        decision=make_admission(t,'v',early,record_id='raw',snapshot={'prices':[]})
        c.execute("INSERT INTO score_records VALUES('raw','QQQM',?,'v','original',?,?,'{}')",
                  (t,early.isoformat(),decision['snapshot_id']))
        persist_admission(c,decision)
        c.execute("""INSERT INTO score_attempts(target,attempted_at,status,payload) VALUES(?,?,'complete',?)""",
                  (t,early.isoformat(),json.dumps({'input_refresh':{'status':'pending'}})))
        assert schedule.current_original(c,'QQQM',t)
    assert not schedule.priority_needed(db,'QQQM',t,early)
    from types import SimpleNamespace
    service=schedule.USCoreService.__new__(schedule.USCoreService)
    service.settings=SimpleNamespace(db=db)
    service.locks={'QQQM':Lock()}
    service.locks['QQQM'].acquire()
    monkeypatch.setattr(schedule,'core_target',lambda _:t)
    assert service.guarded('QQQM',lambda:pytest.fail('second writer'),acknowledge_current=True)=={
        'status':'already_attempted','target':t}
    with connection(db) as c:
        blocked=make_admission(t,'v',early+timedelta(minutes=1),reasons=[{'rule':'required_inputs'}])
        persist_admission(c,blocked)
    assert service.guarded('QQQM',lambda:pytest.fail('second writer'),acknowledge_current=True)=={'status':'busy'}
    service.locks['QQQM'].release()
