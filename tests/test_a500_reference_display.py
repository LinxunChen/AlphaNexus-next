"""Reference identity and common presentation for an unlaunched A500 candidate."""
import copy
import hashlib
import json
from datetime import UTC, datetime

from investment_assistant.research_score_view import CONTRACTS, ROOT, apply_reference, read_reference
from investment_assistant.score_effects import evaluate
from investment_assistant.score_effects_presentation import render_result

NOW=datetime(2026,10,26,12,tzinfo=UTC)

def write_view(path):
    value=dict(schema='score-reference-view-v1',symbol='159361',created_at='2026-10-26T10:00:00+00:00',model_definition_id='definition',formal_promotion=False,
        score=dict(value=8.5,date='2026-10-23',model_version='A500-INCOME_MA-OBS-v1',qualification='research_reference',record_kind='historical_rebuild',status='research_reference',explanation={'model_definition_id':'definition'}),
        score_history=dict(model_version='A500-INCOME_MA-OBS-v1',subject='159361',points=[dict(date='2026-10-23',score=8.5)],display_review_error='ETF一年评分未到期'),
        score_effects=dict(model_version='A500-INCOME_MA-OBS-v1',research_subject='000510CNY010',context=dict(evidence_label='A500指数研究')),records={})
    raw=json.dumps(value).encode()
    (path/'159361.json').write_bytes(raw)
    (path/'159361.manifest.json').write_text(json.dumps(dict(symbol='159361',sha256=hashlib.sha256(raw).hexdigest(),model_definition_id='definition',contracts={k:hashlib.sha256((ROOT/'research/contracts'/v).read_bytes()).hexdigest() for k,v in CONTRACTS.items()})))

def test_unlaunched_etf_view_keeps_index_evidence_and_native_limit(tmp_path):
    write_view(tmp_path)
    before={p.name:p.read_bytes() for p in tmp_path.iterdir()}
    asset=dict(symbol='159361',score=dict(value=None),market_timing=dict(expected_session='2026-10-26'))
    result=apply_reference(asset,tmp_path,NOW)
    assert result['score']['value']==8.5 and result['score']['status']=='stale'
    assert result['score']['qualification']=='research_reference'
    assert result['score_history']['subject']=='159361' and result['score_history']['display_review_error']
    assert result['score_effects']['research_subject']=='000510CNY010'
    assert {p.name:p.read_bytes() for p in tmp_path.iterdir()}==before
    assert read_reference(tmp_path,'QQQM',NOW) is None
    actual=dict(symbol='159361',score=dict(value=8.4,model_version='live',qualification='research_observation'))
    assert apply_reference(copy.deepcopy(actual),tmp_path,NOW)==actual

def test_index_identity_uses_existing_date_row_and_does_not_change_default_layout():
    rows=[]
    for i in range(18):
        rows.append(dict(signal_date=f'{2018+i//12}-{i%12+1:02d}-28',entry_date=f'{2018+i//12}-{i%12+1:02d}-29',exit_date=f'{2019+i//12}-{i%12+1:02d}-28',horizon=12,
            score=float(i%3+3),prediction=float(i%3+3),log_return=.02*(i%3),log_excess=.02*(i%3)-.01,drawdown=-.1,training_applicable=False,training_n=0))
    support=dict(minimum_mature_training_origins=1,minimum_common_evaluation_origins=9,minimum_origins_per_group=3,minimum_entry_year_coverage=1,minimum_remaining_support_after_each_deletion=3)
    standard=json.loads((ROOT/'research/contracts/score-review-standard-v6.json').read_text())
    result=evaluate(rows,support,standard)
    default=render_result(result)
    html=render_result(result,context=dict(symbol='中证A500全收益指数',currency='CNY',holding_entry_label='下一交易日收盘',evidence_label='A500指数研究',diagnostic_note='固定排序评分无数值收益预测。'))
    assert 'A500指数研究 · 信号' in html and '下一交易日收盘' in html and '人民币' in html
    assert 'QQQM' not in html and '美元' not in html
    assert html.count('<p')==default.count('<p')
    assert html.count('<tr>')==default.count('<tr>')
    assert 'A500指数研究' not in default
