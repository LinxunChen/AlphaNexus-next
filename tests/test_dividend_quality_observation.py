"""PC_DD keeps index drawdown, original input clocks and independent ETF execution."""
from copy import deepcopy
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from investment_assistant import dividend_quality_model as model
from investment_assistant.market_clock import sessions
from investment_assistant.observation_models import inputs_for, model_for_version, registered_symbols
from investment_assistant.storage import connection, initialize


@pytest.fixture
def snapshot():
    target='2025-04-02'
    stamp='2025-04-02T10:00:00+00:00'
    def item(key,rows):
        obj,unit=model.SERIES[key]
        return dict(object=obj,unit=unit,collected_at=stamp,observations=[dict(date=d,value=v) for d,v in rows])
    grid=sessions(model.INDEX_START,target,'CN')
    series=dict(index_total=item('index_total',[(d,200. if i==0 else 150.) for i,d in enumerate(grid)]),
                ppi=item('ppi',[('2025-02-10',.01),('2025-03-10',-.02)]),
                cd1y=item('cd1y',[(d,.02) for d in sessions('2025-02-03',target,'CN')]),
                cn1y=item('cn1y',[(d,.015) for d in sessions('2025-02-03',target,'CN')]))
    return dict(kind='controlled',symbol='159209',market='CN',prefix_sha256=model.PREFIX_SHA256,collected_at=stamp,
        prices=[dict(date=d,open=1.,close=1.,adj_open=1.,adj_close=1.) for d in sessions(model.HISTORY_START,target,'CN')],series=series)

def test_formula_uses_entire_index_peak_not_etf_peak(snapshot):
    model.validate_snapshot(snapshot,'2025-04-02',datetime(2025,4,2,12,tzinfo=UTC))
    value=model.raw_scores(model.frames(snapshot)).iloc[-1]
    expected=.25*(5-5*np.tanh(-.02/.04))+.25*5+.5*10*(1-np.exp(-.25/.2))
    assert value==pytest.approx(expected,abs=1e-12)
    changed=deepcopy(snapshot)
    for i,r in enumerate(changed['prices']):
        r.update(open=1.+i,close=1.+i,adj_open=1.+i,adj_close=1.+i)
    pd.testing.assert_frame_equal(model.frames(changed),model.frames(snapshot))

def test_missing_cash_does_not_change_score(snapshot):
    model.validate_snapshot(snapshot,'2025-04-02',datetime(2025,4,2,12,tzinfo=UTC))
    assert 'cash' not in snapshot['series']

@pytest.mark.parametrize('kind',['index_gap','ppi_missing','units','wrong_identity','bad_open'])
def test_invalid_inputs_block_score(snapshot,kind):
    if kind=='index_gap':
        snapshot['series']['index_total']['observations'].pop(0)
    elif kind=='ppi_missing':
        snapshot['series']['ppi']['observations'][-1]['value']=None
    elif kind=='units':
        snapshot['series']['ppi']['unit']='percent'
    elif kind=='wrong_identity':
        snapshot['series']['index_total']['object']='159209'
    else:
        snapshot['prices'][-1]['adj_open']=None
    with pytest.raises(ValueError):
        model.validate_snapshot(snapshot,'2025-04-02',datetime(2025,4,2,12,tzinfo=UTC))

def test_registration_is_explicit_and_native_source_dispatch(tmp_path):
    primary=tmp_path/'primary.sqlite'
    initialize(primary,symbol='QQQM')
    assert registered_symbols(primary)==[]
    assert model_for_version(model.VERSION) is model
    source=inputs_for(primary,symbol='159209')
    assert source.symbol=='159209' and source.history_start=='2025-03-25'
    with connection(primary) as c:
        c.execute('CREATE TABLE observation_models(symbol TEXT PRIMARY KEY,path TEXT NOT NULL)')
        c.execute('INSERT INTO observation_models VALUES (?,?)',('159209',str(tmp_path/'model.sqlite')))
    assert registered_symbols(primary)==['159209']
