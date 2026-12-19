"""Only a failure receipt for the score in this brief can explain its absence."""
import json
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant import notification_evidence
from investment_assistant.scoring import SCORE_SCHEMA
from investment_assistant.storage import connection, initialize

TARGET = '2026-12-09'
MODEL = 'A500-PB-CYCLE-OBS-v1'
OVERLAP = '当期暂停出分：中证800市净率与冻结值的重叠区间缺失或修订超出核验范围'
QUALIFICATION = '当期暂停出分：评分输入用途资格未通过：market800_pb、pb_cycle'
BRIEF = '重新取得的中证800市净率与已保存的历史记录未能对上。'


def attempt_score():
    return dict(symbol='159361', status='missing', target=TARGET, expected_model_version=MODEL,
                model_version=MODEL, reason=OVERLAP, score=None,
                failure_evidence=dict(kind='score_attempt', id=11, attempted_at='2026-12-09T09:33:33+00:00',
                                      target=TARGET, model_version=MODEL, classification='unclassified'))


def test_saved_score_and_later_qualification_failure_have_distinct_reasons():
    score = attempt_score()
    assert notification_evidence.quant_failure_brief_reason(score) == BRIEF
    score.update(reason=QUALIFICATION)
    score['failure_evidence'].update(classification=None)
    assert notification_evidence.quant_failure_brief_reason(score) == '中证800市净率和估值周期指标尚未通过量化评分所需的核验。'


def test_web_names_research_impact_only_for_the_matching_model_and_day():
    from investment_assistant.incident_facts import incident_facts

    integrity = dict(rule='research_observation_integrity', dataset='159361', target=TARGET,
                     actual=dict(stage='research_observation_unqualified', model_version=MODEL))
    group = dict(role='score_context', score_symbol='159361', assets=['159361'], status='active',
                 admission=dict(id='frozen', status='blocked', target=TARGET, model_version=MODEL,
                                reasons=[dict(rule='required_inputs', reason=OVERLAP,
                                              source_failure=dict(classification='unclassified'))]),
                 checks=[dict(rule='current_score', dataset='159361:model', target=TARGET, status='action'), integrity])
    assert '少了一次研究用的量化评分，不影响实际持仓' in incident_facts(group)['summary']
    integrity['actual']['model_version'] = 'earlier-version'
    assert '研究用' not in incident_facts(group)['summary']
    integrity['actual']['model_version'] = MODEL
    integrity['target'] = '2026-12-08'
    assert '研究用' not in incident_facts(group)['summary']


@pytest.mark.parametrize('score_update,proof_update', [
    ({'symbol': '159209'}, {}), ({'status': 'current'}, {}), ({'expected_model_version': 'old-version'}, {}),
    ({}, {'target': '2026-12-08'}), ({}, {'kind': 'expected_score'}), ({}, {'model_version': None}),
    ({}, {'classification': 'permission'}), ({'reason': OVERLAP + ' token=<private>'}, {}),
    ({'reason': '/private/provider-response'}, {}), ({}, {'id': None}),
])
def test_other_failures_keep_existing_fallback(score_update, proof_update):
    score = attempt_score()
    score.update(score_update)
    score['failure_evidence'].update(proof_update)
    assert notification_evidence.quant_failure_brief_reason(score) is None


def test_live_evidence_uses_only_failures_observed_by_the_brief(tmp_path):
    db = tmp_path / 'a500.sqlite'
    initialize(db, symbol='159361')
    at = datetime(2026, 12, 9, 10, tzinfo=UTC)
    with connection(db) as conn:
        conn.executescript(SCORE_SCHEMA)
        conn.execute('CREATE TABLE model_activation(id TEXT,payload TEXT)')
        conn.execute('INSERT INTO model_activation VALUES (?,?)', ('active', json.dumps(dict(model_version=MODEL))))
        for reason, minutes, classification in [(OVERLAP, -26, 'unclassified'), (QUALIFICATION, 200, None)]:
            payload = dict(model_version=MODEL, source_failure=dict(classification=classification))
            conn.execute('INSERT INTO score_attempts(target,attempted_at,status,reason,payload) VALUES (?,?,?,?,?)',
                         (TARGET, (at + timedelta(minutes=minutes)).isoformat(), 'missing', reason, json.dumps(payload)))
    row = notification_evidence._score_at(db, '159361', 'CN', TARGET, at, activation_error='')
    assert row['reason'] == OVERLAP and row['brief_reason'] == BRIEF
