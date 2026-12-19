"""Unqualified observations can run, but never inherit ordinary-score qualification."""
import json
from copy import deepcopy
from datetime import UTC, datetime

import pytest

from investment_assistant import a500_model as model
from investment_assistant import forecast_opportunity
from investment_assistant.market_clock import sessions
from investment_assistant.market_notification_presentation import market_notification_content
from investment_assistant.notification_presentation import visible_text
from investment_assistant.research_observation import STAGE, enrich_asset, verify_active
from investment_assistant.score_effects import install_archive
from investment_assistant.score_release_gate import validate
from investment_assistant.scoring import public_score
from investment_assistant.storage import connection, initialize
from investment_assistant.x0599_sources import admitted_open

NOW = datetime(2026,10,28,0,tzinfo=UTC)
TARGET = '2026-10-27'


@pytest.fixture
def snapshot():
    grid = sessions('2024-01-02',TARGET,'CN')
    prices = [dict(date=d,open=1.,close=1.,adj_open=1.,adj_close=1.) for d in sessions(model.HISTORY_START,TARGET,'CN')]
    series = {k:dict(object=obj,unit=unit,collected_at=NOW.isoformat(),
                   observations=[dict(date=d,value=20. if k=='market800_pe' else 100.) for d in grid])
              for k,(obj,unit) in model.SERIES.items() if k!='cash'}
    return dict(symbol=model.SYMBOL,market='CN',kind='controlled',collected_at=NOW.isoformat(),prices=prices,series=series)


def test_cash_missing_does_not_block_frozen_score_but_own_price_does(snapshot):
    model.validate_snapshot(snapshot,TARGET,NOW)
    changed = deepcopy(snapshot)
    changed['prices'][-1]['adj_close'] = None
    with pytest.raises(ValueError,match='复权单位'):
        model.validate_snapshot(changed,TARGET,NOW)


@pytest.mark.parametrize('key',['a500_total','a500_price','market800_pe'])
def test_adopted_missing_cannot_carry_or_fill_neutral(snapshot,key):
    snapshot['series'][key]['observations'][-3]['value'] = None
    with pytest.raises(ValueError,match='缺值'):
        model.validate_snapshot(snapshot,TARGET,NOW)


def test_missing_inside_income_year_cannot_shrink_window(snapshot):
    snapshot['series']['a500_total']['observations'][-100]['value'] = None
    with pytest.raises(ValueError,match='完整一年'):
        model.validate_snapshot(snapshot,TARGET,NOW)


def test_index_and_market_identity_stay_distinct(snapshot):
    snapshot['series']['market800_pe']['object']='000510'
    with pytest.raises(ValueError,match='对象'):
        model.validate_snapshot(snapshot,TARGET,NOW)


def test_formal_gate_rejects_research_schema(tmp_path):
    p=tmp_path/'research.json'
    p.write_text(json.dumps(dict(schema_version='research-observation-preflight-v1',stage=STAGE)))
    with pytest.raises(ValueError,match='unified quality'):
        validate(p)


def test_stage_is_preserved_in_public_score_and_view_not_given_smoothness_qualification():
    explanation=dict(symbol=model.SYMBOL,date=TARGET,model_version=model.VERSION,model_definition_id='definition',
                     stage=STAGE,qualification=STAGE,record_kind='original',score=8.4,kind='exact_additive',factors=[])
    record=dict(symbol=model.SYMBOL,date=TARGET,record_kind='original',observed_at=NOW.isoformat(),payload=explanation)
    score=public_score(dict(records=[record],attempts=[]),model.SYMBOL,TARGET,NOW)
    asset=dict(score=score,score_history=dict(diagnostics=dict(status='passed')),tracking={})
    enrich_asset(asset)
    assert score['qualification']==STAGE
    assert asset['score_history']['diagnostics']['status']=='unverified'
    assert asset['tracking']['score_qualification']=='not_granted'


def test_active_package_cannot_silently_upgrade_qualification():
    with pytest.raises(ValueError,match='资格'):
        verify_active(dict(stage=STAGE,score_qualification='passed'))


@pytest.mark.parametrize('stage',[None,STAGE])
def test_empty_native_history_requires_explicit_unqualified_metadata(tmp_path,stage):
    path=tmp_path/'model.sqlite'
    initialize(path,symbol=model.SYMBOL)
    meta=dict(symbol=model.SYMBOL,market='CN',currency='CNY',model_version=model.VERSION,
              model_definition_id='model',boundary='2026-10-26',initialized_at=NOW.isoformat(),stage=stage)
    with connection(path) as conn:
        conn.execute('CREATE TABLE tracking_versions(id TEXT PRIMARY KEY,created_at TEXT,payload TEXT)')
        conn.execute('INSERT INTO tracking_versions VALUES (?,?,?)',('id',NOW.isoformat(),json.dumps(meta)))
        source=dict(native_history_status='insufficient',native_mature_n=0)
        if stage is None:
            with pytest.raises(ValueError,match='historical origins'):
                install_archive(conn,'id',[],dict(version=forecast_opportunity.VERSION),{},NOW,source)
        else:
            result=install_archive(conn,'id',[],dict(version=forecast_opportunity.VERSION),{},NOW,source)
            assert result['historical_n']==0


def test_market_digest_omits_routine_qualification_note_from_daily_and_late_scores():
    score = dict(symbol=model.SYMBOL, status='current', score=8.4, stage=STAGE)
    missing = dict(symbol='159209', status='missing', stage=STAGE, brief_reason='缺少全收益指数收盘值。')
    ai = dict(symbol='159209', status='current', score=7)
    prior = dict(symbol='159209', status='current', score=3.82, stage=STAGE, market='CN', session='2026-10-26')
    corrected = dict(prior, symbol='563020', score=1.3, misreported=True)
    batch = dict(market='CN', session=TARGET, evidence=dict(scores=[score, missing], ai_scores=[ai]),
                 late_scores=[prior, corrected])
    title, html = market_notification_content([batch], NOW)
    assert title == 'A 股评分' and '<strong>8.40 分</strong>' in html
    assert '量化评分 本期未出分' in html and '影响量化评分' in html and missing['brief_reason'] in html
    assert 'AI评分 <strong>7 分</strong>' in html
    text = visible_text(html)
    assert 'A 股补分 2026-10-26' in text and '量化评分 3.82 分' in text
    assert 'A 股更正 2026-10-26' in text and '量化评分 1.30 分' in text
    assert '未通过正式准入' not in html


def test_sz_open_must_match_sz_identity_and_corporate_action_check(snapshot):
    now=datetime(2026,10,28,1,31,tzinfo=UTC)
    q=dict(ret_code=0,data=dict(snapshot_list=[dict(code='SZ.159361',data_date='2026-10-28',
           update_time=int(now.timestamp()*1000),trust_valid=True,suspension=False,open_price=1.,prev_close_price=1.)]))
    dividends=[dict(ts_code='159361.SZ',ex_date='2026-01-01',ann_date='2025-12-20')]
    bar=admitted_open(q,dividends,snapshot,'2026-10-28',now,symbol=model.SYMBOL)
    assert bar['close'] is None and bar['adj_open']==1.
    q['data']['snapshot_list'][0]['code']='SH.159361'
    with pytest.raises(ValueError,match='身份'):
        admitted_open(q,dividends,snapshot,'2026-10-28',now,symbol=model.SYMBOL)
