"""New observations, model isolation and shared quality monitoring, in isolated fixtures."""
import hashlib
import json
from datetime import UTC, datetime

import numpy as np
import pytest

from investment_assistant.daily_health import build_daily_health
from investment_assistant.market_clock import sessions, timing
from investment_assistant.pipeline import digest
from investment_assistant.qqqm_synthesis_model import VERSION
from investment_assistant.quality import SCORE_QUALITY_MONITOR_VERSION, Audit, _score_history_check
from investment_assistant.quality_store import SCHEMA, input_fingerprint
from investment_assistant.runtime import quality_due
from investment_assistant.score_history import QUALITY_CONTRACT, read_history
from investment_assistant.score_history import SCHEMA as HISTORY_SCHEMA
from investment_assistant.scoring import save_score
from investment_assistant.storage import connection, initialize

NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)


@pytest.fixture
def history_db(tmp_path):
    path = tmp_path/'runtime.sqlite'
    initialize(path)
    days = sessions('2022-01-03', '2026-10-16', 'US')
    points = [{'date': d, 'score': float(5+3*np.sin(i/80)), 'raw_score': float(5+3*np.sin(i/80)),
               'record_kind': 'historical_rebuild'} for i, d in enumerate(days)]
    archived = {'points': points, 'model_version': VERSION, 'seed_identity': 'controlled-seed',
                'quality_standard': 'asset-score-quality-v2-research', 'continuous_mapping': True,
                'quality_contract_sha256': hashlib.sha256(QUALITY_CONTRACT.read_bytes()).hexdigest()}
    with connection(path) as conn:
        conn.execute(HISTORY_SCHEMA)
        conn.execute('INSERT INTO score_history_archives VALUES (?,?,?)',
                     (digest(archived), NOW.isoformat(), json.dumps(archived)))
    return path, {'model_version': VERSION, 'tracking_id': 'controlled-active-tracking',
                  'seed_identity': 'controlled-seed', 'market': 'US'}, points[-1]['score']


def append_score(path, date, value, version=VERSION, now=NOW):
    save_score(path, {'symbol': 'QQQM', 'model_version': version, 'date': date, 'record_kind': 'controlled'},
               [{'id': 'controlled', 'label': 'controlled', 'subscore': value, 'coefficient': 1.}],
               {'kind': 'controlled'}, now)


def inspect(path, tracking, target='2026-10-19', now=NOW):
    with connection(path, readonly=True) as conn:
        history = read_history(conn, 'QQQM', now, tracking)
    asset = {'symbol': 'QQQM', 'score_history': history, 'tracking': tracking,
             'score': {'model_version': VERSION}, 'market_timing': {'expected_session': target}}
    audit = Audit(target)
    _score_history_check(audit, asset)
    assert len(audit.checks) == 1
    return audit.checks[0], asset


def test_new_observation_rechecks_and_old_model_cannot_fill_current_gap(history_db):
    path, tracking, last = history_db
    append_score(path, '2026-10-19', 10., version='QQQM-R006-v1')
    check, _ = inspect(path, tracking)
    assert check['status'] == 'unknown' and not check['actual']['current_coverage']
    with connection(path, readonly=True) as conn:
        before = input_fingerprint(conn)
    append_score(path, '2026-10-19', last)
    check, _ = inspect(path, tracking)
    assert check['status'] == 'pass' and check['actual']['version_binding']
    assert check['actual']['quality']['full']['max_move'] < 1
    with connection(path, readonly=True) as conn:
        assert input_fingerprint(conn) != before
    next_day = datetime(2026, 10, 21, 12, tzinfo=UTC)
    append_score(path, '2026-10-20', 0. if last > 5 else 10., now=next_day)
    check, _ = inspect(path, tracking, target='2026-10-20', now=next_day)
    assert check['status'] == 'action'
    assert not check['actual']['quality']['full']['checks']['maximum_step']
    assert check['actual']['tracking_id'] == tracking['tracking_id']
    stale, _ = inspect(path, tracking, target='2026-10-21', now=next_day)
    assert stale['status'] == 'action' and not stale['actual']['current_coverage']


@pytest.mark.parametrize('state,expected', [('action', 'issues'), ('unknown', 'unchecked')])
def test_quality_alert_does_not_enqueue_source_repair_or_parameter_changes(history_db, state, expected):
    path, tracking, last = history_db
    append_score(path, '2026-10-19', last)
    check, _ = inspect(path, tracking)
    check['status'] = state
    report = {'run_id': 'controlled', 'snapshot_sha256': 'controlled', 'finished_at': NOW.isoformat(),
              'targets': {m: timing(NOW, m) for m in ('CN', 'US')}, 'checks': [check]}
    health = build_daily_health(True, report)
    assert health['status'] == expected
    assert health['incidents'][0]['repair_keys'] == []
    assert '分数质量' in health['incidents'][0]['summary'] or '评分历史质量' in health['incidents'][0]['summary']


def test_wrong_score_account_version_is_not_quality_passed(history_db):
    path, tracking, last = history_db
    append_score(path, '2026-10-19', last)
    check, asset = inspect(path, tracking)
    assert check['status'] == 'pass'
    asset['tracking'] = {**tracking, 'model_version': 'QQQM-R006-v1'}
    audit = Audit('2026-10-19')
    _score_history_check(audit, asset)
    assert audit.checks[0]['status'] == 'unknown'


def test_first_monitor_upgrade_and_new_score_trigger_existing_scheduler(history_db):
    path, _, last = history_db
    from investment_assistant.quality import VERSION as quality_version
    with connection(path) as conn:
        conn.executescript(SCHEMA)
        report = {'version': quality_version, 'input_fingerprint': input_fingerprint(conn),
                  'started_at': NOW.isoformat(), 'finished_at': NOW.isoformat(), 'execution_status': 'complete'}
        for mode in ('light', 'deep'):
            conn.execute('INSERT INTO quality_reports VALUES (?,?,?,?,?,?)',
                         (mode, mode, '2026-10-20', NOW.isoformat(), 'controlled', json.dumps(report)))
    assert quality_due(path, NOW) == ['light']
    from investment_assistant.quality import EFFECT_MONITOR_VERSION
    report['score_quality_monitor_version'] = SCORE_QUALITY_MONITOR_VERSION
    report['score_effect_monitor_version'] = EFFECT_MONITOR_VERSION
    with connection(path) as conn:
        conn.execute('UPDATE quality_reports SET payload=?', (json.dumps(report),))
    assert quality_due(path, NOW) == []
    append_score(path, '2026-10-19', last)
    assert quality_due(path, NOW) == ['light']
