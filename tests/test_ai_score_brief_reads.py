import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant import ai_observation_store as archive
from investment_assistant.ai_score_brief import read_ai_scores

MONDAY = '2026-11-23'
FRIDAY = '2026-11-20'
THURSDAY = '2026-11-19'
SENT = datetime(2026, 11, 24, 1, tzinfo=UTC)
META = {'model': 'model-a', 'effort': 'high', 'skill_version': 'skill-a'}


def save(primary, symbol, session, score, generated, *, meta=META, snapshot=None):
    captured = generated - timedelta(minutes=2)
    assert archive.enqueue(primary, symbol, session, snapshot or {}, meta, captured)
    job = archive.claim_next(primary, captured)
    result = {'score': score, 'reason': '本期仪表盘理由', 'watch': '观察条件', 'evidence_ids': ['metric']}
    assert archive.finish(primary, job, result, generated)


def qqqm(primary, cutoff=SENT):
    return read_ai_scores(primary, 'US', MONDAY, ['QQQM'], cutoff)['QQQM']


def test_missing_store_is_read_only_and_symbols_follow_market(tmp_path):
    primary = tmp_path / 'market.sqlite'
    rows = read_ai_scores(primary, 'US', MONDAY, ['QQQM', '159209'], SENT)
    assert list(rows) == ['QQQM'] and rows['QQQM']['status'] == 'missing'
    assert read_ai_scores(primary, 'US', '2026-11-22', ['QQQM'], SENT) == {}
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('earlier,latest,delta,crossing', [(3, 5, 2, None), (5, 7, 2, 'above'),
                                                         (7, 7, 0, None), (7, 5, -2, 'below')])
def test_adjacent_market_sessions_use_the_research_change_rules(tmp_path, earlier, latest, delta, crossing):
    primary = tmp_path / 'market.sqlite'
    save(primary, 'QQQM', FRIDAY, earlier, SENT - timedelta(days=3))
    save(primary, 'QQQM', MONDAY, latest, SENT)
    row = qqqm(primary)
    assert (row['score_kind'], row['status'], row['score']) == ('ai', 'current', latest)
    assert (row['change'], row['previous_date'], row['sessions'], row['crossing']) == (delta, FRIDAY, 1, crossing)
    assert row['brief_reason'] == '本期仪表盘理由'
    assert qqqm(primary, SENT+timedelta(days=1))['record_id'] == row['record_id']


def test_future_judgment_is_missing_until_generated(tmp_path):
    primary = tmp_path / 'market.sqlite'
    save(primary, 'QQQM', FRIDAY, 3, SENT-timedelta(days=3))
    save(primary, 'QQQM', MONDAY, 7, SENT+timedelta(minutes=1))
    early = qqqm(primary)
    late = qqqm(primary, SENT+timedelta(minutes=1))
    assert (early['status'], early['score'], early['change']) == ('missing', None, None)
    assert early['expected_model_version'] == late['model_version']
    assert late['score'] == 7 and late['change'] == 4


@pytest.mark.parametrize('previous_day,previous_score,new_meta', [
    (THURSDAY, 5, META), (FRIDAY, None, META),
    (FRIDAY, 5, {**META, 'model': 'model-b'}),
    (FRIDAY, 5, {**META, 'skill_version': 'skill-b'}),
    (FRIDAY, 5, {**META, 'effort': 'medium'}),
])
def test_gap_abstention_and_version_change_start_a_new_series(tmp_path, previous_day, previous_score, new_meta):
    primary = tmp_path / 'market.sqlite'
    save(primary, 'QQQM', previous_day, previous_score, SENT-timedelta(days=4))
    save(primary, 'QQQM', MONDAY, 7, SENT, meta=new_meta)
    row = qqqm(primary)
    assert row['score'] == 7 and row['change'] is None and row['crossing'] is None


def test_null_score_keeps_reason_and_does_not_substitute_another_session(tmp_path):
    primary = tmp_path / 'market.sqlite'
    save(primary, 'QQQM', FRIDAY, 7, SENT-timedelta(days=3))
    assert qqqm(primary)['status'] == 'missing'
    save(primary, 'QQQM', MONDAY, None, SENT)
    row = qqqm(primary)
    assert row['status'] == 'insufficient' and row['score'] is None
    assert row['brief_reason'] == '本期仪表盘理由'


def test_corrupt_result_or_wrong_subject_remains_local_to_that_symbol(tmp_path):
    primary = tmp_path / 'market.sqlite'
    save(primary, 'QQQM', MONDAY, 5, SENT, snapshot={'symbol': 'BRK-B'})
    save(primary, 'BRK-B', MONDAY, 7, SENT)
    rows = read_ai_scores(primary, 'US', MONDAY, ['QQQM','BRK-B'], SENT)
    assert rows['QQQM']['status'] == 'unverified' and rows['BRK-B']['score'] == 7
    with sqlite3.connect(archive.state_path(primary)) as conn:
        conn.execute("UPDATE judgments SET result='{' WHERE symbol='BRK-B'")
    assert read_ai_scores(primary, 'US', MONDAY, ['BRK-B'], SENT)['BRK-B']['status'] == 'unverified'


def test_exchange_midnight_closes_only_an_absent_job_in_readable_store(tmp_path):
    primary = tmp_path / 'market.sqlite'
    midnight = datetime(2026, 11, 24, 5, tzinfo=UTC)
    assert qqqm(primary, midnight)['status'] == 'missing'
    save(primary, 'BRK-B', FRIDAY, 7, SENT-timedelta(days=3))
    assert qqqm(primary, midnight-timedelta(seconds=1))['status'] == 'missing'
    assert qqqm(primary, midnight)['status'] == 'not_captured'
    assert archive.enqueue(primary, 'QQQM', MONDAY, {}, META, SENT)
    assert qqqm(primary, midnight)['status'] == 'missing'
    job = archive.claim_next(primary, midnight)
    assert archive.finish(primary, job, {'score': 5, 'reason': '估值居中。', 'watch': '盈利变化。'}, midnight)
    assert qqqm(primary, midnight)['score'] == 5


def test_gold_input_reason_follows_the_receipt_visible_at_the_brief(tmp_path):
    primary = tmp_path / 'market.sqlite'
    target = '2026-12-09'
    cutoff = datetime(2026, 12, 9, 10, tzinfo=UTC)
    waiting_at = cutoff - timedelta(minutes=5)
    failed_at = cutoff + timedelta(seconds=47)
    proof = {'status': 'waiting', 'missing_required': ['DFII10.value'],
             'omitted': {'DFII10.value': '该用途与来源版本尚无 L2 资格'}}
    archive.record_input_qualification(primary, '518850', target, proof, waiting_at)
    blocked = {**proof, 'status': 'blocked'}
    archive.record_input_qualification(primary, '518850', target, blocked, failed_at)
    archive.enqueue(primary, '518850', target, {}, {**META, 'input_qualification': blocked},
                    failed_at, blocked_reason='评分输入用途资格未通过：DFII10.value')

    def read(now):
        return read_ai_scores(primary, 'CN', target, ['518850'], now)['518850']

    assert 'input_limitation' not in read(waiting_at - timedelta(seconds=1))
    early = read(cutoff)
    assert early['status'] == 'missing' and early['expected_model_version'] is None
    assert early['input_limitation'] == '美国10年期实际利率尚未获准用于本项AI评分。'
    late = read(failed_at)
    assert late['status'] == 'failed' and late['score'] is None
    assert late['input_limitation'] == early['input_limitation']


def test_input_check_does_not_overwrite_newer_pass_or_unrelated_score(tmp_path):
    primary = tmp_path / 'market.sqlite'
    capture = SENT - timedelta(minutes=10)
    proof = {'status': 'waiting', 'missing_required': ['quote.close'],
             'omitted': {'quote.close': '缺少当日合格证据'}}
    for symbol in ('QQQM', 'BRK-B'):
        archive.record_input_qualification(primary, symbol, MONDAY, proof, capture)
    passed = {**proof, 'status': 'passed', 'missing_required': [], 'omitted': {}}
    archive.record_input_qualification(primary, 'QQQM', MONDAY, passed, capture + timedelta(minutes=5))
    save(primary, 'BRK-B', MONDAY, 7, SENT)
    rows = read_ai_scores(primary, 'US', MONDAY, ['QQQM', 'BRK-B'], SENT)
    assert rows['QQQM']['status'] == 'missing' and 'input_limitation' not in rows['QQQM']
    assert rows['BRK-B']['score'] == 7 and 'input_limitation' not in rows['BRK-B']


def test_input_reason_requires_intact_receipt_and_localizes_corruption(tmp_path):
    primary = tmp_path / 'market.sqlite'
    archive.record_input_qualification(primary, 'QQQM', MONDAY, {'status': 'waiting'}, SENT)
    with sqlite3.connect(archive.state_path(primary)) as conn:
        conn.execute("UPDATE input_qualification_checks SET payload='{'")
    save(primary, 'BRK-B', MONDAY, 7, SENT)
    rows = read_ai_scores(primary, 'US', MONDAY, ['QQQM', 'BRK-B'], SENT)
    assert rows['QQQM']['status'] == 'unverified'
    assert rows['QQQM']['input_limitation'] == '本期AI评分的输入核验记录不完整。'
    assert rows['BRK-B']['score'] == 7


def test_unreadable_checks_schema_preserves_other_archived_scores(tmp_path):
    primary = tmp_path / 'market.sqlite'
    save(primary, 'BRK-B', MONDAY, 7, SENT)
    with sqlite3.connect(archive.state_path(primary)) as conn:
        conn.execute('CREATE TABLE input_qualification_checks(id TEXT PRIMARY KEY)')
    rows = read_ai_scores(primary, 'US', MONDAY, ['QQQM', 'BRK-B'], SENT)
    assert rows['QQQM']['status'] == 'unverified'
    assert rows['BRK-B']['score'] == 7 and rows['BRK-B']['status'] == 'current'


def test_unmapped_field_id_and_freeform_errors_stay_out_of_push(tmp_path):
    primary = tmp_path / 'market.sqlite'
    fields = ['private_field.value', 'ndx_pe.display_pPRIVATE']
    archive.record_input_qualification(primary, 'QQQM', MONDAY, {
        'status': 'waiting', 'missing_required': fields,
        'omitted': dict.fromkeys(fields, 'internal stack trace'),
    }, SENT)
    row = qqqm(primary)
    assert row['status'] == 'missing'
    assert row['input_limitation'] == '必需数据尚未通过本期输入核验。'


def test_recent_issues_show_only_a_frozen_pre_call_block(tmp_path):
    from investment_assistant.incident_history import append_ai_input_issues
    from investment_assistant.issue_explanations import build_groups
    from investment_assistant.issue_group_presentation import render_groups

    primary = tmp_path / 'market.sqlite'
    capture = datetime(2026, 12, 9, 10, 0, 47, tzinfo=UTC)
    day = '2026-12-09'
    proof = {'status': 'blocked', 'missing_required': ['DFII10.value'],
             'omitted': {'DFII10.value': '该用途与来源版本尚无 L2 资格'}}
    archive.record_input_qualification(primary, '518850', day, proof, capture)
    archive.enqueue(primary, '518850', day, {}, {**META, 'input_qualification': proof},
                    capture, blocked_reason='评分输入用途资格未通过：DFII10.value')
    incidents = []
    append_ai_input_issues(primary, 'CN', day, capture - timedelta(seconds=1), incidents)
    append_ai_input_issues(primary, 'US', day, capture, incidents)
    assert not incidents
    append_ai_input_issues(primary, 'CN', day, capture, incidents)
    [group] = build_groups(incidents)
    assert group['incident']['scopes'] == ['ai_score']
    assert group['incident']['first_seen'] == capture.isoformat()
    assert '美国10年期实际利率尚未获准用于本项AI评分' in render_groups([group])
    with archive._db(primary, write=True) as conn:
        conn.execute("UPDATE judgments SET metadata='{}'")
    incidents.clear()
    append_ai_input_issues(primary, 'CN', day, capture, incidents)
    assert not incidents
