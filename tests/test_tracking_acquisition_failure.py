from datetime import UTC, datetime

import pytest
from source_fixtures import source_fields
from test_tracking_product import seed_at

from investment_assistant import tracking_sources
from investment_assistant.source_errors import SourceReadError
from investment_assistant.storage import connection, initialize
from investment_assistant.tracking import advance_tracking, initialize_tracking


@pytest.mark.parametrize('empty',['error','empty','missing','invalid'])
def test_failed_price_capture_never_becomes_completed_null_accounts(tmp_path,monkeypatch,empty):
    class CapturedClock(datetime):
        @classmethod
        def now(cls,tz=None):return datetime(2026,2,3,0,30,tzinfo=UTC)
    monkeypatch.setattr(tracking_sources,'datetime',CapturedClock)
    fault=SourceReadError({'stage':'cooldown','classification':'source_cooldown','retryable':True},message='source cooling down')
    class Prices:
        def __init__(self,*args,**kwargs):pass
        def fetch(self,*args):
            if empty=='empty':
                return []
            if empty=='missing':
                return [{'date':'2026-01-30','close':100.,'adj_close':100.}]
            if empty=='invalid':
                return [{'date':d,'close':100.,'adj_close':float('nan') if d=='2026-02-02' else 100.} for d in ['2026-01-30','2026-02-02']]
            raise fault
    monkeypatch.setattr(tracking_sources,'YahooPrices',Prices)
    cash_calls=[]
    def cash(*args,**kwargs):
        cash_calls.append(True)
        return b'',{'receipt_version':source_fields('cash/DFF')['source_version'],'fetched_at':'2026-02-03T00:30:00+00:00','observations':[{'observation_date':d,'value':3.65} for d in ['2026-01-26','2026-01-27','2026-01-28','2026-01-29','2026-01-30','2026-02-02']]}
    monkeypatch.setattr(tracking_sources,'capture_fred_evidenced',cash)
    db=tmp_path/'account.sqlite'
    initialize(db)
    initialize_tracking(db,seed_at(),datetime(2026,2,1,12,tzinfo=UTC))
    with connection(db,readonly=True) as c:
        before=[tuple(r) for r in c.execute('select * from tracking_accounts order by rowid')]
    now=datetime(2026,2,3,0,30,tzinfo=UTC)
    result=advance_tracking(db,tracking_sources.TrackingInputs(tmp_path/'inputs'),now,clock=lambda:now)
    assert result['status']=='failed'
    with connection(db,readonly=True) as c:
        assert [tuple(r) for r in c.execute('select * from tracking_accounts order by rowid')]==before
        assert c.execute('select count(*) from tracking_inputs').fetchone()[0]==0
        assert c.execute('select count(*) from tracking_decisions').fetchone()[0]==0
        assert c.execute('select count(*) from tracking_executions').fetchone()[0]==0
    assert not cash_calls
    def recovered(self,*args):
        return [{'date':d,'close':100.,'adj_close':100.,'open':100.,'adj_open':100.} for d in ['2026-01-30','2026-02-02']]
    monkeypatch.setattr(Prices,'fetch',recovered)
    retried=advance_tracking(db,tracking_sources.TrackingInputs(tmp_path/'inputs'),now,clock=lambda:now)
    assert retried['status']=='complete'
    with connection(db,readonly=True) as c:
        current=[__import__('json').loads(r[0]) for r in c.execute("select payload from tracking_accounts where date='2026-02-02'")]
        assert len(current)==9 and all(p['nav'] is not None and p['gap'] is None for p in current)

@pytest.mark.parametrize('point',[
    {'date':'2026-11-16','nav':None,'gap':'closing price missing'},
    {'date':'2026-11-16','nav':float('nan')},
    {'date':'2026-11-16','nav':float('inf')},
    {'date':'2026-11-16','nav':100,'cash_valid':False},
    {'date':'2026-11-16','nav':100,'gap':'cash input gap'},
    {'date':'2026-11-13','nav':100},
])
def test_current_date_is_not_proof_of_account_valuation(point):
    from investment_assistant.quality import _account_observation_state
    assert _account_observation_state(point,'2026-11-16')=='action'

def test_finite_current_account_and_zero_value_remain_valid():
    from investment_assistant.quality import _account_observation_state
    for nav in [0,100.25]:
        assert _account_observation_state({'date':'2026-11-16','nav':nav},'2026-11-16')=='pass'
