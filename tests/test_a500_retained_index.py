import json
import sqlite3
from datetime import UTC, datetime

import pytest

from investment_assistant.a500_index_history import (
    SOURCES,
    IndexConflict,
    accepted_pair,
    pending_conflicts,
    verify_fresh_window,
)
from investment_assistant.a500_model import SERIES, SYMBOL, VERSION
from investment_assistant.market_clock import sessions
from investment_assistant.pipeline import digest

START, LAST, TARGET = '2025-01-02','2026-11-26','2026-11-27'
STAMP = '2026-11-26T10:00:00+00:00'
NOW = datetime(2026,11,27,10,tzinfo=UTC)


def setup_pair(tmp, *, missing=None, wrong_identity=False, failed=False):
    db=tmp/'view.sqlite'
    with sqlite3.connect(db) as c:
        c.executescript("""
            CREATE TABLE score_records(id, symbol, date, model_version, record_kind, observed_at, snapshot_id);
            CREATE TABLE score_snapshots(id,payload);
            CREATE TABLE score_admissions(id,target,model_version,checked_at,snapshot_id,record_id,payload);
        """)
    cap, _ = append_pair(db,tmp,LAST,'original',STAMP,missing=missing,wrong_identity=wrong_identity)
    if failed:
        with sqlite3.connect(db) as c:
            c.execute('INSERT INTO score_admissions VALUES (?,?,?,?,?,?,?)',('b',LAST,VERSION,STAMP,None,None,'{"status":"blocked"}'))
    return db,cap


def append_pair(db, tmp, day, kind, stamp, *, missing=None, wrong_identity=False, retained=False):
    grid = sessions(START, day, 'CN')
    series = {k:dict(source=provider,source_version=version,object=SERIES[k][0],unit='points',collected_at=stamp,
                    observations=[{'date': d, 'value': None if (k,d)==missing or ('a500_price',d)==missing
                                   else 1500+i} for i,d in enumerate(grid)])
              for k,(provider,version) in SOURCES.items()}
    if wrong_identity:
        series['a500_total']['object'] = '000510'
    def response(k):
        return {'code':200,'success':True,'data':[dict(tradeDate=r['date'].replace('-',''),indexCode=SERIES[k][0],
            close=r['value']) for r in series[k]['observations'] if r['value'] is not None]}
    price = response('a500_price')
    params = dict(stockCode='000510',type='normal',startDate=START,endDate=day)
    supplement = [dict(date=r['tradeDate'][:4]+'-'+r['tradeDate'][4:6]+'-'+r['tradeDate'][6:],close=r['close'])
                  for r in price['data']]
    snap = dict(kind='current_capture', symbol=SYMBOL, market='CN', requested_target=day, series=series,
                supplement_dates=[],same_index_overlap=len(supplement))
    if retained:
        snap['retained_index'] = {'capture_digest':'prior'}
    capture = dict(snapshot=snap, official_total=response('a500_total'),official_price=price,
                   supplement=dict(parameters=params,rows=supplement))
    cap=tmp/(digest(capture)+'.json')
    cap.write_text(json.dumps(capture))
    snap = dict(snap,capture_path=str(cap))
    sid=digest(snap)
    rid=kind+'-'+day
    a=dict(target=day,record_id=rid,model_version=VERSION,status='passed',snapshot_id=sid)
    aid=digest(a)
    a['id']=aid
    with sqlite3.connect(db) as c:
        c.execute('INSERT INTO score_records VALUES (?,?,?,?,?,?,?)',(rid,SYMBOL,day,VERSION,kind,stamp,sid))
        c.execute('INSERT INTO score_snapshots VALUES (?,?)',(sid,json.dumps(snap)))
        c.execute('INSERT INTO score_admissions VALUES (?,?,?,?,?,?,?)',(aid,day,VERSION,stamp,sid,rid,json.dumps(a)))
    return cap, a


def test_lagged_full_window_uses_bound_source_time_and_rejects_revised_point(tmp_path):
    db,_=setup_pair(tmp_path)
    r=accepted_pair(db,tmp_path,START,TARGET,NOW)
    assert r['proof']['adopted_date']=='2026-11-25'
    assert r['proof']['anchor_date']=='2025-11-25' and r['proof']['covered_sessions']==243
    assert r['collected_at']==dict(a500_price=STAMP,a500_total=STAMP)
    assert not r['has_original']
    fresh = r['values']['a500_total']
    verify_fresh_window(r,'a500_total',fresh)
    with pytest.raises(ValueError,match='修订'):
        verify_fresh_window(r,'a500_total',{**fresh,'2026-03-17':10})


@pytest.mark.parametrize('kwargs',[dict(missing=('a500_price','2026-11-25')),dict(missing=('a500_total','2026-03-17')),dict(failed=True)])
def test_missing_adopted_day_interior_day_or_revoked_admission_needs_cold_source(tmp_path, kwargs):
    db,_=setup_pair(tmp_path,**kwargs)
    assert accepted_pair(db,tmp_path,START,TARGET,NOW) is None


def test_wrong_index_identity_or_changed_capture_cannot_be_reused(tmp_path):
    db,cap=setup_pair(tmp_path,wrong_identity=True)
    with pytest.raises(ValueError,match='来源不匹配'):
        accepted_pair(db,tmp_path,START,TARGET,NOW)
    cap.write_text('{}')
    with pytest.raises(ValueError,match='快照不匹配'):
        accepted_pair(db,tmp_path,START,TARGET,NOW)


def test_cannot_borrow_snapshot_received_after_observation_time(tmp_path):
    db,_=setup_pair(tmp_path)
    assert accepted_pair(db,tmp_path,START,TARGET,datetime(2026,11,26,9,tzinfo=UTC)) is None


def test_confirmed_fresh_recomputations_roll_forward_across_four_sessions(tmp_path):
    db,_ = setup_pair(tmp_path)
    for current, following in [(TARGET,'2026-11-30'), ('2026-11-30','2026-12-01')]:
        first = current+'T09:00:00+00:00'
        assert accepted_pair(db,tmp_path,START,current,datetime.fromisoformat(first))['complete']
        append_pair(db,tmp_path,current,'original',first,retained=True)
        last = current+'T10:00:00+00:00'
        cap, approval = append_pair(db,tmp_path,current,'recomputed',last)
        found = accepted_pair(db,tmp_path,START,following,datetime.fromisoformat(following+'T09:00:00+00:00'))
        assert found['proof']['admission_id'] == approval['id']
        assert found['proof']['capture_path'] == str(cap)
        assert found['collected_at']['a500_total'] == last


def test_partial_prior_remains_revision_reference_after_multiday_outage(tmp_path):
    db,_ = setup_pair(tmp_path)
    target = '2026-12-01'
    now = datetime.fromisoformat(target+'T10:00:00+00:00')
    ref = accepted_pair(db,tmp_path,START,target,now,allow_partial=True)
    assert not ref['complete'] and accepted_pair(db,tmp_path,START,target,now) is None
    original = ref['values']['a500_total']
    with pytest.raises(IndexConflict):
        verify_fresh_window(ref,'a500_total',{**original,'2026-03-17':1.})
    verify_fresh_window(ref,'a500_total',{**original,'2026-11-27':1700.})


def test_dispute_survives_transport_then_recovers_only_after_a_bound_fresh_capture(tmp_path,monkeypatch):
    from pathlib import Path
    from unittest.mock import Mock

    from investment_assistant import a500_sources as module
    from investment_assistant.score_admission import make_admission
    db,prior_cap = setup_pair(tmp_path)
    raw = json.loads(prior_cap.read_bytes())
    orig = {k:{r['date']:r['value'] for r in item['observations']} for k,item in raw['snapshot']['series'].items()}
    day='2026-03-17'
    live = object.__new__(module.A500Inputs)
    live.observation_path,live.cache,live.symbol,live.secrets_file=db,tmp_path,SYMBOL,None
    live.force_fresh=False
    live.settings_file=tmp_path/'settings.json'
    live.settings_file.write_text('{}')
    live.fund_prices=lambda *args:dict(source='tushare',version='v1',rows=[])
    ts=Mock()
    ts._tushare.return_value=[]
    ts.receipts=[]
    lx=Mock()
    lx._lixinger.side_effect=lambda api,params: raw['supplement']['rows'] if api.endswith('candlestick') else []
    monkeypatch.setattr(module,'INDEX_START',START)
    monkeypatch.setattr(module,'datetime',type('Clock',(datetime,),{'now':classmethod(lambda cls,tz:NOW)}))
    monkeypatch.setattr(module,'_TushareCN',lambda settings:ts)
    monkeypatch.setattr(module,'DashboardSources',lambda *a,**kw:lx)
    from investment_assistant import cn_index_shadow
    monkeypatch.setattr(cn_index_shadow,'observe_close',lambda *a,**kw:None)
    live.force_fresh=True
    altered = json.loads(json.dumps(raw['official_total']))
    next(r for r in altered['data'] if r['tradeDate']==day.replace('-',''))['close']=1.
    monkeypatch.setattr(module,'official_index',lambda *args:({**orig['a500_total'],day:1.}, altered))
    with pytest.raises(IndexConflict) as changed:
        live.fetch(TARGET)
    conflict_capture=Path(changed.value.evidence['capture_path'])
    conflict_raw=json.loads(conflict_capture.read_bytes())
    assert conflict_capture.stem==digest(conflict_raw)
    assert conflict_raw['official_total']==altered and conflict_raw['prior']['capture_path']==str(prior_cap)
    block=make_admission(TARGET,VERSION,NOW,reasons=[{'rule':'required_inputs','source_failure':changed.value.evidence}])
    with sqlite3.connect(db) as c:
        c.execute('INSERT INTO score_admissions VALUES (?,?,?,?,?,?,?)',(block['id'],TARGET,VERSION,block['checked_at'],
                  None,None,json.dumps(block)))
        c.execute('CREATE TABLE score_attempts(id INTEGER PRIMARY KEY,target,attempted_at,status,payload)')
    live.force_fresh=False
    unavailable=Mock(side_effect=TimeoutError())
    monkeypatch.setattr(module,'official_index',unavailable)
    with pytest.raises(TimeoutError):
        live.fetch(TARGET)
    assert unavailable.call_count==1
    assert block['id'] in pending_conflicts(db,tmp_path,START,TARGET,NOW)
    live.force_fresh=True
    def fresh(code,target):
        key='a500_price' if code=='000510' else 'a500_total'
        return orig[key],raw['official_price' if key=='a500_price' else 'official_total']
    monkeypatch.setattr(module,'official_index',fresh)
    snapshot=live.fetch(TARGET)
    assert snapshot['reconciled_a500_conflicts']==[block['id']]
    assert block['id'] in pending_conflicts(db,tmp_path,START,TARGET,NOW)
    later = NOW.replace(hour=11)
    accept = make_admission(TARGET,VERSION,later,snapshot=snapshot,record_id='bound')
    with sqlite3.connect(db) as c:
        c.execute('INSERT INTO score_admissions VALUES (?,?,?,?,?,?,?)',(accept['id'],TARGET,VERSION,later.isoformat(),
                  accept['snapshot_id'],accept['record_id'],json.dumps(accept)))
        c.execute('INSERT INTO score_attempts VALUES (1,?,?,?,?)',(TARGET,later.isoformat(),'complete',
                  json.dumps(dict(admission=accept,capture_path=snapshot['capture_path']))))
    assert pending_conflicts(db,tmp_path,START,TARGET,later)=={}
    assert block['id'] in pending_conflicts(db,tmp_path,START,TARGET,NOW)
