import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
from yahoo_transport_fixture import ticker_with_daily_response

from investment_assistant.pipeline import collect
from investment_assistant.provider import YahooPrices
from investment_assistant.storage import initialize


def test_incomplete_bar_retains_evidence_and_avoids_immediate_retry(tmp_path,monkeypatch):
    calls=[]
    class Ticker:
        def __init__(self,symbol,**kwargs):
            assert kwargs.get('session') is not None
            self.history_metadata={'symbol':symbol,'currency':'USD'}
        def history(self,**kwargs):
            calls.append(1)
            return pd.DataFrame({'Close':[float('nan')],'Adj Close':[float('nan')]},index=pd.to_datetime(['2026-11-16']))
    monkeypatch.setattr('investment_assistant.provider.yf.Ticker',ticker_with_daily_response(Ticker))
    db=tmp_path/'runtime.sqlite'
    initialize(db)
    result=collect(db,YahooPrices(tmp_path/'cache'),datetime(2026,11,17,0,20,tzinfo=UTC),scheduled=False,pause=lambda _:None)
    assert result['status']=='failed'
    assert result['attempts']==len(calls)==1
    assert result['source_failure']['classification']=='incomplete_price_bar'
    assert result['source_failure']['invalid']==[{'date':'2026-11-16','fields':['close','adj_close']}]
    assert result['source_failure']['retryable'] is True
    receipt, = result['source_failure']['chart_receipts']
    raw = Path(receipt['raw_path']).read_bytes()
    assert receipt['http_status'] == 200 and receipt['interval'] == '1d' and receipt['symbol'] == 'QQQM'
    assert hashlib.sha256(raw).hexdigest() == receipt['raw_sha256']
    chart = json.loads(raw)['chart']['result'][0]['indicators']
    assert chart['quote'][0]['close'][-1] is None and chart['adjclose'][0]['adjclose'][-1] is None
