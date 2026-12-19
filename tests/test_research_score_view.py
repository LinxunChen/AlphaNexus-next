import copy
import hashlib
import json
from datetime import UTC, datetime

import pytest

from investment_assistant.research_score_view import CONTRACTS, ROOT, apply_reference, read_reference

NOW=datetime(2026,10,26,12,tzinfo=UTC)

def snapshot(tmp_path,change=None):
    value=dict(schema='score-reference-view-v1',symbol='159209',created_at='2026-10-26T10:00:00+00:00',model_definition_id='definition',formal_promotion=False,
        score=dict(value=3.7,date='2026-10-23',model_version='reference',qualification='research_reference',record_kind='historical_rebuild',status='research_reference',explanation={'model_definition_id':'definition'}),
        score_history=dict(model_version='reference',points=[dict(date='2026-10-23',score=3.7)]),score_effects={'model_version':'reference'},records={})
    if change:
        change(value)
    raw=json.dumps(value).encode()
    (tmp_path/'159209.json').write_bytes(raw)
    (tmp_path/'159209.manifest.json').write_text(json.dumps(dict(symbol='159209',sha256=hashlib.sha256(raw).hexdigest(),model_definition_id='definition',
        contracts={k:hashlib.sha256((ROOT/'research/contracts'/v).read_bytes()).hexdigest() for k,v in CONTRACTS.items()})))
    return value

def test_read_only_reference_and_current_score_priority(tmp_path):
    snapshot(tmp_path)
    before={p.name:p.read_bytes() for p in tmp_path.iterdir()}
    asset=dict(symbol='159209',score={'value':None},market_timing={'expected_session':'2026-10-26'})
    result=apply_reference(asset,tmp_path,NOW)
    assert result['score']['status']=='stale' and result['score']['date']=='2026-10-23'
    assert result['score_status']=='research_reference'
    assert result['score']['records_url'].endswith('reference=1')
    assert {p.name:p.read_bytes() for p in tmp_path.iterdir()}==before
    actual=dict(symbol='159209',score=dict(value=4.1,qualification='research_observation'))
    assert apply_reference(copy.deepcopy(actual),tmp_path,NOW)==actual
    pending=dict(symbol='159209',score=dict(value=None,qualification='research_observation',model_version='active'))
    assert apply_reference(copy.deepcopy(pending),tmp_path,NOW)==pending

def test_changed_snapshot_fails_closed(tmp_path):
    snapshot(tmp_path)
    p=tmp_path/'159209.json'
    p.write_bytes(p.read_bytes()+b' ')
    assert read_reference(tmp_path,'159209',NOW)['error']
    assert read_reference(tmp_path,'../159209',NOW) is None


def test_contract_change_requires_new_display_review(tmp_path):
    snapshot(tmp_path)
    path=tmp_path/'159209.manifest.json'
    meta=json.loads(path.read_text())
    meta['contracts']['evaluation']='old'
    path.write_text(json.dumps(meta))
    assert read_reference(tmp_path,'159209',NOW)['error']

@pytest.mark.parametrize('change',[
    lambda v:v.update(symbol='QQQM'),
    lambda v:v.update(formal_promotion=True),
    lambda v:v['score'].update(qualification='research_observation'),
    lambda v:v['score'].update(date='2026-10-27'),
    lambda v:v.update(created_at='2026-10-27T10:00:00+00:00'),
    lambda v:v['score_effects'].update(model_version='another'),
    lambda v:v['score'].update(value=float('nan')),
])
def test_reference_never_transfers_identity_or_future_data(tmp_path,change):
    snapshot(tmp_path,change)
    assert read_reference(tmp_path,'159209',NOW)['error']
