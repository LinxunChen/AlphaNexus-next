"""Native Yahoo values must fail at collection, before JSON or retry exhaustion."""
import json

import pandas as pd
import pytest

from investment_assistant import brkb_x_sources as sources
from investment_assistant.source_errors import SourceReadError


@pytest.mark.parametrize('column,value,field', [
    ('Open', None, 'open'),
    ('Close', 0., 'close'),
    ('Adj Close', float('inf'), 'adj_close'),
    ('Dividends', float('nan'), 'dividend'),
    ('Dividends', 'invalid', 'dividend'),
    ('Stock Splits', float('inf'), 'split'),
    ('Stock Splits', -1., 'split'),
])
def test_fetch_rejects_invalid_native_values_with_source_receipt(tmp_path, monkeypatch, column, value, field):
    row={'Open':100.,'Close':101.,'Adj Close':101.,'Dividends':0.,'Stock Splits':0.}
    row[column]=value
    frame=pd.DataFrame([row],index=pd.to_datetime(['2026-11-13']))
    receipts=[{'raw_sha256':'a'*64,'symbol':'BRK-B','http_status':200}]
    monkeypatch.setattr(sources.DashboardSources,'_yahoo',lambda *a:(frame,{'currency':'USD','capture_receipts':receipts}))
    def unexpected(*a,**kw):
        pytest.fail('invalid Yahoo value reached an unrelated source or serialization')
    monkeypatch.setattr(sources,'capture_fred_evidenced',unexpected)
    monkeypatch.setattr(sources.BRKBInputs,'_financials',unexpected)
    with pytest.raises(SourceReadError) as raised:
        sources.BRKBInputs(tmp_path).fetch('2026-11-13')
    evidence=raised.value.evidence
    assert evidence['classification']=='incomplete_bar' and evidence['retryable'] is True
    assert evidence['stage']=='values' and evidence['source']=='yahoo'
    assert evidence['capture_receipts']==receipts
    assert field in evidence['missing_values'][0]['fields']
    assert evidence['missing_values'][0]['date']=='2026-11-13'
    json.dumps(evidence,allow_nan=False)
    assert not list(tmp_path.glob('*.json'))


def test_fetch_preserves_valid_prices_and_corporate_actions(tmp_path, monkeypatch):
    row={'Open':100.,'Close':101.,'Adj Close':50.5,'Dividends':1.25,'Stock Splits':2.}
    frame=pd.DataFrame([row],index=pd.to_datetime(['2026-11-13']))
    monkeypatch.setattr(sources.DashboardSources,'_yahoo',lambda *a:(frame,{'currency':'USD','capture_receipts':[]}))
    monkeypatch.setattr(sources,'capture_fred_evidenced',lambda *a,**kw:(b'raw',{'receipt_version':'test','fetched_at':'2026-11-16T15:00:00+00:00','observations':[{'observation_date':'2026-11-13','value':4.}]}))
    monkeypatch.setattr(sources.BRKBInputs,'_financials',lambda *a:{'test':'financials'})
    snap=sources.BRKBInputs(tmp_path).fetch('2026-11-13')
    assert snap['prices']==[dict(date='2026-11-13',open=100.,close=101.,adj_close=50.5,adj_open=50.,dividend=1.25,split=2.)]
    from pathlib import Path
    assert json.loads(Path(snap['capture_path']).read_text())['snapshot']['prices']==snap['prices']
