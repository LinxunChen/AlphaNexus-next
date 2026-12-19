"""Normal verification progress must not become a fault or hide a real outage."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from source_fixtures import save_checked_qqqm

from investment_assistant.notification_evidence import EvidenceReader
from investment_assistant.quality_store import SCHEMA, input_fingerprint
from investment_assistant.storage import connection, initialize

NOW = datetime(2026, 10, 27, 3, 41, tzinfo=UTC)
DUE = datetime(2026, 10, 26, 23, 15, tzinfo=UTC)


def inspection_db(tmp_path, *, status='running', started=None, changed=True):
    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    save_checked_qqqm(db, '2026-10-26', DUE)
    checked = NOW - timedelta(minutes=68)
    with connection(db) as conn:
        conn.executescript(SCHEMA)
        conn.execute('CREATE TABLE dashboard_publications(id INTEGER PRIMARY KEY,key TEXT,run_id TEXT,published_at TEXT,payload TEXT)')
        report = {'run_id': 'report', 'finished_at': checked.isoformat(), 'execution_status': 'complete',
                  'input_fingerprint': input_fingerprint(conn),
                  'daily_health': {'checked_at': checked.isoformat(), 'targets': {'US': '2026-10-26'},
                                   'status': 'normal', 'incidents': []}}
        conn.execute('INSERT INTO quality_reports VALUES (?,?,?,?,?,?)',
                     ('report', 'light', '2026-10-26', checked.isoformat(), 'sha', json.dumps(report)))
        if changed:
            conn.execute('INSERT INTO dashboard_publications VALUES (?,?,?,?,?)',
                         (1, 'ndx_pb', 'capture', (NOW - timedelta(minutes=2)).isoformat(), '{}'))
        if status:
            conn.execute('INSERT INTO runs(id,target,started_at,status,mode) VALUES (?,?,?,?,?)',
                         ('checking', '2026-10-26', (started or NOW - timedelta(minutes=2)).isoformat(),
                          status, 'quality_light'))
    return db


def test_recent_update_and_running_check_are_progress_not_incidents(tmp_path):
    packet = EvidenceReader(inspection_db(tmp_path))('US', '2026-10-26', NOW, DUE)
    assert [(s['symbol'], s['status'], s['score']) for s in packet['scores']] == [('QQQM', 'current', 5)]
    assert packet['incidents'] == packet['issue_groups'] == []
    assert packet['inspection']['status'] == 'running'
    assert not packet['ready']  # Waiting is not verified healthy.


@pytest.mark.parametrize('status', ['failed', 'interrupted'])
def test_actual_check_failure_is_a_specific_incident(tmp_path, status):
    packet = EvidenceReader(inspection_db(tmp_path, status=status))('US', '2026-10-26', NOW, DUE)
    assert packet['inspection']['status'] == 'failed'
    assert [i['id'] for i in packet['incidents']] == ['inspection:US']
    group, = packet['issue_groups']
    assert '检查失败' in group['title']
    assert '检查失败' in group['cause']


def test_running_check_eventually_times_out_even_with_same_reader_cache(tmp_path):
    reader = EvidenceReader(inspection_db(tmp_path))
    first = reader('US', '2026-10-26', NOW, DUE)
    later = reader('US', '2026-10-26', NOW + timedelta(minutes=61), DUE)
    assert not first['incidents']
    assert later['inspection']['status'] == 'overdue'
    assert [i['id'] for i in later['incidents']] == ['inspection:US']
    group, = later['issue_groups']
    assert '超时' in group['title']


def test_queued_verification_survives_restart_and_does_not_wait_forever(tmp_path):
    db = inspection_db(tmp_path, status=None)
    first = EvidenceReader(db)('US', '2026-10-26', NOW, DUE)
    later = EvidenceReader(db)('US', '2026-10-26', NOW + timedelta(minutes=61), DUE)
    assert first['inspection']['status'] == 'pending'
    assert not first['incidents']
    assert later['inspection']['status'] == 'overdue'
    assert [i['id'] for i in later['incidents']] == ['inspection:US']


def test_starting_more_checks_does_not_reset_old_unverified_data_deadline(tmp_path):
    db = inspection_db(tmp_path)
    with connection(db) as conn:
        conn.execute("UPDATE runs SET started_at=? WHERE id='checking'", ((NOW + timedelta(minutes=59)).isoformat(),))
    packet = EvidenceReader(db)('US', '2026-10-26', NOW + timedelta(minutes=61), DUE)
    assert packet['inspection']['status'] == 'overdue'


def test_completed_partial_check_is_a_gap_not_normal_progress(tmp_path):
    db = inspection_db(tmp_path, status=None, changed=False)
    with connection(db) as conn:
        conn.execute("UPDATE quality_reports SET payload=json_set(payload,'$.execution_status','partial')")
    packet = EvidenceReader(db)('US', '2026-10-26', NOW, DUE)
    assert packet['inspection']['status'] == 'failed'
    assert [i['id'] for i in packet['incidents']] == ['inspection:US']
    group, = packet['issue_groups']
    assert '部分检查结论缺失' in group['cause']


def test_new_check_can_verify_old_failure_without_an_immediate_repeat_alert(tmp_path):
    db = inspection_db(tmp_path)
    with connection(db) as conn:
        conn.execute("UPDATE quality_reports SET payload=json_set(payload,'$.execution_status','failed')")
    packet = EvidenceReader(db)('US', '2026-10-26', NOW, DUE)
    assert packet['inspection']['status'] == 'running'
    assert packet['incidents'] == packet['issue_groups'] == []


def test_same_report_update_is_visible_to_same_reader_between_scopes(tmp_path):
    db = inspection_db(tmp_path, changed=False)
    reader = EvidenceReader(db)
    entry = dict(id='test', scope='today', assets=['QQQM'], source='local', category='data',
                 verification='confirmed', datasets=[], checks=[], repair_keys=[], summary='first')
    with connection(db) as conn:
        conn.execute("UPDATE quality_reports SET payload=json_set(payload,'$.daily_health.incidents',json(?))",
                     (json.dumps([entry]),))
        row = conn.execute('SELECT rowid,run_id FROM quality_reports').fetchone()
    first = reader('US', '2026-10-26', NOW, DUE)
    assert next(i['summary'] for i in first['incidents'] if i['id'] == 'test') == 'first'
    assert reader('US', '2026-10-26', NOW, DUE) == first
    with connection(db) as conn:
        conn.execute("UPDATE quality_reports SET payload=json_set(payload,'$.daily_health.incidents[0].summary','changed')")
        assert tuple(conn.execute('SELECT rowid,run_id FROM quality_reports').fetchone()) == tuple(row)
    updated = reader('US', '2026-10-26', NOW, DUE)
    assert next(i['summary'] for i in updated['incidents'] if i['id'] == 'test') == 'changed'
    assert updated['fingerprint'] != first['fingerprint']


def test_indexed_reader_keeps_unreadable_companion_unverified(tmp_path):
    db = inspection_db(tmp_path)
    missing = tmp_path / 'not-created.sqlite'
    with connection(db) as conn:
        conn.execute('CREATE TABLE observation_models(symbol TEXT, path TEXT)')
        conn.execute('INSERT INTO observation_models VALUES (?,?)', ('BRK-B', str(missing)))
    reader = EvidenceReader(db)
    packet = reader('US', '2026-10-26', NOW, DUE)
    absent = next(s for s in packet['scores'] if s['symbol'] == 'BRK-B')
    assert absent['status'] == 'unverified' and absent['score'] is None
    assert reader.late_score('US', '2026-10-26', 'BRK-B', NOW)['status'] == 'unverified'
    assert not missing.exists()
