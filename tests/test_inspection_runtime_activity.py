import json
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant.runtime import start_tick
from investment_assistant.runtime_activity import activity_for_gap, inspection_activity
from investment_assistant.storage import connection, initialize

NOW=datetime(2026,11,16,1,tzinfo=UTC)

@pytest.fixture
def case(tmp_path):
    db=tmp_path/'runtime.sqlite'
    initialize(db)
    prior=start_tick(db,NOW-timedelta(minutes=1),scheduled=True)
    with connection(db) as c:
        c.execute("UPDATE runtime_ticks SET status='degraded',finished_at=?,payload='{}' WHERE id=?",(NOW.isoformat(),prior))
        previous=dict(c.execute('SELECT * FROM runtime_ticks WHERE id=?',(prior,)).fetchone())
        targets=json.loads(previous['target'])
        start=NOW+timedelta(seconds=1)
        end=NOW+timedelta(seconds=479)
        report=dict(run_id='inspection',mode='deep',started_at=start.isoformat(),finished_at=end.isoformat(),execution_status='partial',targets={k:dict(expected_session=v) for k,v in targets.items()},stage_seconds=dict(snapshot=120,product=120,datasets=120,models=118),checks=[dict(dataset='runtime',rule='heartbeat',status='pass',actual=dict(latest={k:previous[k] for k in ['id','pid','mode','finished_at']}))])
        c.execute('CREATE TABLE quality_reports(run_id TEXT,mode TEXT,finished_at TEXT,payload TEXT)')
        c.execute('INSERT INTO quality_reports VALUES (?,?,?,?)',('inspection','deep',end.isoformat(),json.dumps(report)))
        c.execute('INSERT INTO runs(id,target,started_at,finished_at,status,mode) VALUES (?,?,?,?,?,?)',('inspection','2026-11-13',start.isoformat(),end.isoformat(),'complete','quality_deep'))
    gap=dict(id='next',since=NOW.isoformat(),until=(NOW+timedelta(minutes=8)).isoformat(),previous_targets=targets,resume_targets=targets,unobserved_targets=dict(CN=[],US=[]))
    return db,previous,gap,report


def test_slow_inspection_is_activity_not_financial_recovery(case):
    db,previous,gap,_=case
    with connection(db,readonly=True) as c:
        evidence=inspection_activity(c,gap,previous,previous['pid'])
    assert evidence['largest_unobserved_seconds']==120
    assert evidence['financial_recovery_verified'] is False
    assert evidence['reports'][0]['run_id']=='inspection'


@pytest.mark.parametrize('damage',['different_pid','target_changed','missed_session','failed_report','wrong_tick','unobserved_pause','bad_durations','missing_receipt','missing_table','bad_target_shape'])
def test_outages_and_unproven_activity_remain_gaps(case,damage):
    db,previous,gap,report=case
    pid=previous['pid']
    if damage=='different_pid':
        pid+=1
    elif damage=='target_changed':
        gap['resume_targets']={**gap['resume_targets'],'CN':'2026-11-16'}
    elif damage=='missed_session':
        gap['unobserved_targets']['US']=['2026-11-12']
    elif damage=='failed_report':
        report['execution_status']='failed'
    elif damage=='bad_target_shape':
        report['targets']['CN']='invalid'
    elif damage=='wrong_tick':
        report['checks'][0]['actual']['latest']['id']='other'
    elif damage=='unobserved_pause':
        gap['until']=(NOW+timedelta(minutes=15)).isoformat()
    elif damage=='bad_durations':
        report['stage_seconds']['snapshot']=0
    with connection(db) as c:
        c.execute('UPDATE quality_reports SET payload=?',(json.dumps(report),))
        if damage=='missing_receipt':
            c.execute('DELETE FROM runs WHERE id=?',('inspection',))
        if damage=='missing_table':
            c.execute('DROP TABLE runs')
        assert inspection_activity(c,gap,previous,pid) is None


def test_next_scheduled_tick_does_not_invent_outage_after_inspection(case):
    db,_,_,_=case
    next_id=start_tick(db,NOW+timedelta(minutes=8),scheduled=True)
    with connection(db,readonly=True) as c:
        assert c.execute('SELECT count(*) FROM runtime_gaps WHERE id=?',(next_id,)).fetchone()[0]==0


def test_existing_gap_gets_evidence_without_deleting_original(case):
    db,previous,gap,_=case
    with connection(db) as c:
        c.execute('INSERT INTO runtime_ticks VALUES (?,?,?,?,?,?,?,?)',('next',previous['pid'],gap['until'],None,'scheduled','running',json.dumps(gap['resume_targets']),None))
        raw=json.dumps(gap)
        c.execute('INSERT INTO runtime_gaps VALUES (?,?,?)',('next',gap['until'],raw))
        assert activity_for_gap(c,gap)['financial_recovery_verified'] is False
        assert c.execute('SELECT payload FROM runtime_gaps WHERE id=?',('next',)).fetchone()[0]==raw


def test_compact_report_uses_actual_stage_timer_endpoint(case):
    from investment_assistant.diagnostic_store import encode
    db, previous, gap, report = case
    end = datetime.fromisoformat(report['finished_at'])
    save = end + timedelta(seconds=2)
    gap['until'] = (save + timedelta(seconds=3)).isoformat()
    report['stage_seconds']['models'] += 2
    report['padding'] = 'sample' * 5000
    with connection(db) as c:
        c.execute('UPDATE quality_reports SET payload=?', (encode(c,json.dumps(report)),))
        assert c.execute("SELECT json_type(payload,'$.checks') FROM quality_reports").fetchone()[0] is None
        assert inspection_activity(c,gap,previous,previous['pid']) is None
        c.execute('CREATE TABLE inspection_progress(run_id TEXT,stage TEXT,changed_at TEXT)')
        c.execute('INSERT INTO inspection_progress VALUES (?,?,?)', ('inspection','report_save',save.isoformat()))
        assert inspection_activity(c,gap,previous,previous['pid'])['reports'][0]['run_id'] == 'inspection'


@pytest.mark.parametrize('end_drift,save_drift', [(0.104179,1.138718),(0.898795,1.206327)])
def test_later_save_marker_does_not_invalidate_legacy_report_clock(case,end_drift,save_drift):
    db, previous, gap, report = case
    origin = datetime.fromisoformat(report['started_at'])
    clock_end = origin + timedelta(seconds=sum(report['stage_seconds'].values()))
    end = clock_end + timedelta(seconds=end_drift)
    report['finished_at'] = end.isoformat()
    with connection(db) as c:
        c.execute('UPDATE quality_reports SET payload=?,finished_at=?',(json.dumps(report),end.isoformat()))
        c.execute('UPDATE runs SET finished_at=? WHERE id=?',(end.isoformat(),'inspection'))
        c.execute('CREATE TABLE inspection_progress(run_id TEXT,stage TEXT,changed_at TEXT)')
        c.execute('INSERT INTO inspection_progress VALUES (?,?,?)',
                  ('inspection','report_save',(clock_end+timedelta(seconds=save_drift)).isoformat()))
        assert inspection_activity(c,gap,previous,previous['pid'])['reports'][0]['run_id'] == 'inspection'


@pytest.mark.parametrize('damage', [None, 'wrong_pid','wrong_old_tick','wrong_new_tick','wrong_hash',
                                    'stale_heartbeat','no_history','late_handoff','unobserved_session'])
def test_reviewed_legacy_handoff_requires_original_and_independent_evidence(case,tmp_path,monkeypatch,damage):
    import hashlib

    from investment_assistant import runtime_activity
    db, previous, gap, report = case
    new_pid = previous['pid'] + 1
    until = datetime.fromisoformat(gap['until']) + timedelta(seconds=10)
    gap['until'] = until.isoformat()
    stamp = until - timedelta(seconds=5)
    receipt = dict(before_pid=previous['pid'], idle_databases=[db.name],
                   at=(until+timedelta(seconds=1) if damage == 'late_handoff' else stamp).isoformat())
    origin = tmp_path/'operator.json'
    origin.write_text(json.dumps(receipt))
    entry = dict(path=origin.name,previous_tick=previous['id'],before_pid=previous['pid'],after_pid=new_pid,
                 sha256=hashlib.sha256(origin.read_bytes()).hexdigest())
    if damage == 'wrong_pid':
        entry['after_pid'] += 1
    if damage == 'wrong_old_tick':
        entry['previous_tick'] = 'other'
    if damage == 'wrong_hash':
        entry['sha256'] = 'other'
    if damage == 'unobserved_session':
        gap['unobserved_targets']['US'] = ['2026-11-13']
    registry = tmp_path/'review.json'
    registry.write_text(json.dumps({'other' if damage == 'wrong_new_tick' else gap['id']:entry}))
    monkeypatch.setattr(runtime_activity,'HANDOFF_REVIEWS',registry)
    with connection(db) as c:
        c.execute('CREATE TABLE runtime_liveness(pid INTEGER PRIMARY KEY,checked_at TEXT)')
        heartbeat = stamp - timedelta(seconds=91 if damage == 'stale_heartbeat' else 3)
        if damage != 'no_history':
            c.execute('INSERT INTO runtime_liveness VALUES (?,?)',(previous['pid'],heartbeat.isoformat()))
        found = inspection_activity(c,gap,previous,new_pid,primary=db)
    if damage:
        assert found is None
    else:
        assert found['planned_handoff']['receipt_sha256'] == entry['sha256']
        assert found['financial_recovery_verified'] is False
