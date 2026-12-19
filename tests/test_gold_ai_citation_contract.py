"""Gold model delivery may report missing evidence, but cannot cite it in support of a grade."""
from threading import Event

import pytest

from investment_assistant import ai_observation_model as ai
from investment_assistant.notification_diagnosis import CodexDiagnosis


def snapshot():
    day = '2026-12-11'
    return {'symbol': '518850', 'session': day, 'as_of': day + 'T10:00:00+00:00',
            'metrics': [
                {'key': 'drawdown_history', 'status': 'available', 'value': -34.95, 'date': day},
                {'key': 'DFII10', 'status': 'current', 'value': 2.81, 'date': '2026-12-10'},
                {'key': 'TIINGO_USDCNY_DAILY', 'status': 'missing', 'value': None, 'date': day},
                {'key': 'ma60', 'status': 'stale', 'value': 1, 'date': day},
                {'key': 'ma250', 'status': 'current', 'value': 1, 'date': '2026-12-12'},
                {'key': 'rsi14', 'status': 'available', 'value': 1, 'date': day, 'freshness': {'publication_state':'late'}},
            ]}


def judgment(score_key, score, refs):
    return {'judgment': {score_key: score, 'reason': '历史回撤较深。', 'watch': '关注实际利率。', 'evidence_ids': refs}}


@pytest.mark.parametrize('score_key,score,refs', [
    ('score',3,['drawdown_history','DFII10']),
    ('insufficient',None,['TIINGO_USDCNY_DAILY']),
])
def test_model_receives_separate_reference_choices_and_returns_original_fields(monkeypatch, score_key, score, refs):
    packet = snapshot()
    result = judgment(score_key,score,refs)

    def transport(self, evidence, _cancel):
        variants = self.schema['properties']['judgment']['anyOf']
        choices = {next(iter(v['properties'])):v['properties']['evidence_ids']['items']['enum'] for v in variants}
        assert choices['score'] == ['drawdown_history','DFII10']
        assert choices['insufficient'] == [m['key'] for m in packet['metrics']]
        assert 'drawdown_history、DFII10' in self.system
        self.last_status.update(status='completed')
        return self.validator(result, evidence)

    monkeypatch.setattr(CodexDiagnosis, '_invoke', transport)
    judge = ai.DashboardAIObservation(skill_text='模型原技能')
    actual = judge(packet, Event())
    assert actual == {'score':score, 'reason':'历史回撤较深。','watch':'关注实际利率。','evidence_ids':refs}
    assert judge.skill_text == judge.system == '模型原技能' and judge.schema == ai.SCHEMA


@pytest.mark.parametrize('invalid', ['TIINGO_USDCNY_DAILY', 'ma60', 'ma250', 'rsi14', 'invented'])
def test_nonempty_score_rejects_even_one_invalid_reference_without_rewriting_any(monkeypatch,invalid):
    packet = snapshot()
    refs = ['drawdown_history', invalid]
    result = judgment('score',3,refs)
    validate = ai.validate_judgment
    checks = []

    def transport(self, evidence, cancel):
        with pytest.raises(ValueError):
            self.validator(result, evidence)
        checks.append(evidence is packet)
        self.last_status.update(status='failed', failure_code='result_rejected')
        return None

    judge = ai.DashboardAIObservation(skill_text='原技能')
    monkeypatch.setattr(CodexDiagnosis,'_invoke',transport)
    with pytest.raises(RuntimeError,match='result_rejected'):
        judge(packet,Event())
    assert checks == [True] and result['judgment']['evidence_ids'] == ['drawdown_history',invalid]
    with pytest.raises(ValueError):
        validate(result['judgment'], packet)


def test_evidence_insufficient_cannot_invent_a_card_or_smuggle_a_grade():
    packet = snapshot()
    with pytest.raises(ValueError):
        ai.validate_judgment(ai._gold_response(judgment('insufficient',None,['invented'])),packet)
    with pytest.raises(ValueError):
        ai._gold_response({'judgment':{**judgment('insufficient',None,['DFII10'])['judgment'],'score':3}})
    for data in (judgment('score',None,['DFII10']), judgment('insufficient',5,['DFII10'])):
        with pytest.raises(ValueError):
            ai._gold_response(data)


def test_no_usable_card_has_only_insufficient_branch_and_old_payload_keeps_its_format():
    packet = snapshot()
    for m in packet['metrics']:
        m['status'] = 'missing'
    assert ai._rated_evidence_ids(packet) == []
    schema = ai._gold_response_schema(packet, [])
    assert [next(iter(v['properties'])) for v in schema['properties']['judgment']['anyOf']] == ['insufficient']
    previous = {**packet, 'as_of':'2026-12-10T09:00:00+00:00'}
    assert not ai._gold_citation_contract(previous)
    assert not ai._gold_citation_contract({**packet,'symbol':'QQQM'})
