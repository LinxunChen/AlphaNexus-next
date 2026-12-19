import json
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant.cn_display_history import fetch
from investment_assistant.cn_prices import fetch_cn_prices
from investment_assistant.market_clock import sessions
from investment_assistant.source_errors import SourceReadError

DAY='2026-11-26'
GOLD={'symbol':'518850','history_start':'2020-06-05'}
START=datetime(2026,11,26,10,tzinfo=UTC)


class Provider:
    def __init__(self):
        self.calls=[]
        self.failure=None
        self.bad_day=None
    def __call__(self,api,params,fields):
        self.calls.append((api,params['start_date'],params['end_date']))
        if self.failure==len(self.calls):
            raise SourceReadError({'classification':'rate_limit','stage':'provider','retryable':True,'http_status':429})
        names=fields.split(',')
        items=[]
        for d in sessions(params['start_date'],params['end_date'],'CN'):
            val=1. if api=='fund_adj' else 3.
            if api=='fund_daily' and d==self.bad_day:
                val=4.
            items.append([params['ts_code'],d.replace('-',''),val])
        return {'code':0,'data':{'fields':names,'items':items}}


def test_last_chunk_failure_resumes_only_missing_api_and_keeps_real_receipts(tmp_path):
    p=Provider()
    p.failure=6
    with pytest.raises(SourceReadError,match='rate_limit'):
        fetch(GOLD,DAY,p,tmp_path,clock=lambda: START)
    assert len(p.calls)==6
    with pytest.raises(SourceReadError,match='source_cooldown'):
        fetch(GOLD,DAY,p,tmp_path,clock=lambda: START)
    assert len(p.calls)==6
    (tmp_path/'tushare-fund-cooldown.json').write_text(json.dumps({'retry_at':START.isoformat()}))
    result=fetch(GOLD,DAY,p,tmp_path,clock=lambda: START)
    assert len(p.calls)==7 and p.calls[-1]==p.calls[-2]
    assert result['rows']==fetch_cn_prices(GOLD,DAY,Provider())['rows']
    assert [r['fresh_requests'] for r in result['history_chunks']]==[0,0,0,0,0,1]
    assert len(result['raw_response'])==6


def test_daily_tail_and_fresh_audit_do_not_share_physical_response_claims(tmp_path):
    p=Provider()
    fetch(GOLD,DAY,p,tmp_path,clock=lambda: START)
    p.calls.clear()
    next_day='2026-11-27'
    r=fetch(GOLD,next_day,p,tmp_path,clock=lambda:START+timedelta(days=1))
    assert len(p.calls)==2 and all(call[1]=='20261119' for call in p.calls)
    assert sum(x['fresh_requests'] for x in r['history_chunks'])==2
    assert r['rows']==fetch_cn_prices(GOLD,next_day,Provider())['rows']
    assert len(r['raw_response'])==8
    p.calls.clear()
    audit=fetch(GOLD,next_day,p,tmp_path,use_cache=False,clock=lambda:START+timedelta(days=1))
    assert len(p.calls)==6 and 'history_chunks' not in audit


def test_revised_price_overlap_demands_full_read_then_existing_revision_assessment(tmp_path):
    p=Provider()
    old=fetch(GOLD,DAY,p,tmp_path,clock=lambda:START)
    p.bad_day='2026-11-25'
    new_day='2026-11-27'
    with pytest.raises(ValueError,match='修订'):
        fetch(GOLD,new_day,p,tmp_path,clock=lambda:START+timedelta(days=1))
    p.calls.clear()
    updated=fetch(GOLD,new_day,p,tmp_path,clock=lambda:START+timedelta(days=1))
    assert len(p.calls)==6 and updated['rows']==fetch_cn_prices(GOLD,new_day,p)['rows']
    revised=next(row for row in updated['rows'] if row['date']==p.bad_day)
    old_row=next(row for row in old['rows'] if row['date']==p.bad_day)
    assert revised['close']!=old_row['close']


def test_gateway_http_200_business_429_blocks_other_datasets_without_another_request(tmp_path):
    p=Provider()
    def rejected(*args):
        p.calls.append('429')
        raise SourceReadError({'classification':'provider_rejected','http_status':200,'provider_code':429,
                               'stage':'provider','retryable':False})
    with pytest.raises(SourceReadError) as rejection:
        fetch(GOLD,DAY,rejected,tmp_path,clock=lambda:START)
    assert rejection.value.evidence['classification']=='rate_limit'
    assert rejection.value.evidence['http_status']==200
    assert rejection.value.evidence['provider_code']==429
    with pytest.raises(SourceReadError) as waiting:
        fetch({'symbol':'159361','history_start':'2024-11-19'},DAY,p,tmp_path,use_cache=False)
    assert waiting.value.evidence['network_attempted'] is False and p.calls==['429']


def test_dashboard_records_zero_attempts_when_request_already_deferred(tmp_path):
    import sqlite3

    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard
    from investment_assistant.storage import initialize
    class Cooling:
        datasets=DATASETS
        def fetch(self,*args):
            raise SourceReadError({'source':'tushare','classification':'source_cooldown','retryable':True,
                                   'immediate_retry':False,'network_attempted':False,'retry_at':'2026-11-26T10:01:00+00:00'})
    db=tmp_path/'run.sqlite'
    initialize(db)
    v=update_dashboard(db,Cooling(),START,keys=['price:159361'],scheduled=True,pause=lambda _:None)
    r=v['results']['price:159361']
    assert r['status']=='deferred' and r['attempts']==0
    with sqlite3.connect(db) as c:
        assert c.execute('SELECT status,attempts FROM runs WHERE id=?',(r['run_id'],)).fetchone()==('deferred',0)
