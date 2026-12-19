"""The push explains the grade. Routine omissions stay in the frozen input record."""
import json

import pytest
from bs4 import BeautifulSoup

from investment_assistant import ai_model_packet, factor_ai_shadow
from investment_assistant.ai_score_brief import _presentation_facts
from investment_assistant.factor_catalog import fingerprint
from investment_assistant.pipeline import digest
from investment_assistant.score_brief import score_line


def macro(monkeypatch, *, role='optional', score=7, cited=False, sent=False,
          tamper=None, state='current', lag=0):
    day = '2026-12-15'
    source = dict(source='us-treasury', source_version='daily-par-real-yield-10y-v1')
    rule = dict(field='DFII10.value', role=role, **source)
    policy = dict(version='test', assets={'QQQM': [rule]})
    monkeypatch.setattr(factor_ai_shadow, '_policy_at', lambda at: policy)
    rate = dict(key='DFII10', label='10年期实际利率', subject='DFII10', group='macro', unit='%',
                date='2026-12-14' if lag else day, expected_quote_date=day,
                status='current' if sent else 'missing', value=2.7 if sent else None,
                freshness=dict(lag=lag, publication_state=state), publication_lag_sessions=1, **source)
    metric = dict(key='drawdown_history', group='technical', date=day, value=-6.5, status='available')
    snapshot = dict(symbol='QQQM', session=day, as_of='2026-12-15T22:30:00+00:00',
                    quote=dict(close=123, date=day), metrics=[metric, rate])
    proof = dict(status='passed', missing_required=[], snapshot_sha256=digest(snapshot),
                 rules_sha256=fingerprint(policy), input_contract=policy['version'],
                 used=['drawdown_history.value'] + (['DFII10.value'] if sent else []),
                 omitted={} if sent else {'DFII10.value': '该用途与来源版本尚无 L2 资格'})
    saved = ai_model_packet.receipt(ai_model_packet.build(snapshot, proof))
    if tamper == 'policy':
        proof['rules_sha256'] = 'wrong'
    if tamper == 'packet':
        saved['sha256'] = 'wrong'
    if tamper == 'required':
        proof['missing_required'] = ['DFII10.value']
    if tamper == 'omitted':
        proof['omitted'] = {}
    if tamper == 'role':
        rule.pop('role')
        proof['rules_sha256'] = fingerprint(policy)
    row = dict(symbol='QQQM', enqueued_at=snapshot['as_of'], snapshot=json.dumps(snapshot),
               metadata=json.dumps(dict(input_qualification=proof, model_input=saved)))
    result = dict(score=score, evidence_ids=['DFII10' if cited else 'drawdown_history'], reason='回撤6.5%。')
    item = {}
    _presentation_facts(item, row, result)
    return item.get('macro_limitation', '')


def test_unused_optional_input_is_quiet_for_a_verified_rated_observation(monkeypatch):
    assert not macro(monkeypatch)
    assert not macro(monkeypatch, lag=1, state='late')


@pytest.mark.parametrize('options', [
    dict(role='required'), dict(score=None), dict(cited=True), dict(tamper='policy'),
    dict(tamper='packet'), dict(tamper='required'), dict(tamper='omitted'), dict(tamper='role'),
    dict(sent=True, lag=2, state='late'), dict(sent=True, lag=1, state='verification_due'),
])
def test_missing_evidence_or_material_gap_retains_warning(monkeypatch, options):
    assert '10年期实际利率' in macro(monkeypatch, **options)


def test_normal_lag_keeps_the_cited_date_without_a_separate_warning(monkeypatch):
    assert not macro(monkeypatch, sent=True, lag=1, state='scheduled_wait', cited=True)


def reason_text(reason, score):
    ai = dict(symbol='QQQM', status='current' if score else 'insufficient', score=score, brief_reason=reason)
    text = BeautifulSoup(score_line(None, ai_score=ai), 'html.parser').get_text()
    assert ai['brief_reason'] == reason
    return text.split('AI评分理由 · ')[1]


@pytest.mark.parametrize(('grade', 'label'), [(7, '偏高'), (5, '一般'), (3, '偏低')])
def test_fact_only_reason_gets_the_grade_meaning_without_changing_the_original(grade, label):
    fact = '12月14日指数市盈率处于近五年第40分位。'
    assert reason_text(fact, grade) == fact + '买入吸引力' + label + '。'


@pytest.mark.parametrize(('grade', 'reason'), [
    (5, '回撤6.5%后，市净率仍在近五年第64分位，买点一般。'),
    (7, '股息率处于近五年第90分位，当前买入吸引力偏高。'),
    (3, '实际利率上升，持金机会成本偏高。'),
    (None, '估值记录不足，暂时无法判断。'),
])
def test_conclusion_or_insufficient_reason_appears_once(grade, reason):
    assert reason_text(reason, grade) == reason
