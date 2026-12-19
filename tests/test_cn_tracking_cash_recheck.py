import json

import pytest

from investment_assistant import source_admission, x0599_sources


@pytest.mark.parametrize('retained_series', [{}, {'cash': {'observations': [{'date': '2026-11-25', 'value': None}]}}])
def test_score_without_cash_rechecks_only_shibor_and_keeps_original(tmp_path, monkeypatch, retained_series):
    calls = []
    class Provider:
        receipts = []
        def __init__(self, settings):
            pass
        def _tushare(self, api, params, fields):
            calls.append((api, fields))
            return [{'date': '20261124', '3m': 1.5}, {'date': '20261125', '3m': 1.5}]
    settings_file = tmp_path / 'settings.json'
    settings_file.write_text('{}')
    monkeypatch.setattr(x0599_sources, '_TushareCN', Provider)
    monkeypatch.setattr(x0599_sources, 'timing', lambda *args: {'expected_session': '2026-11-26'})
    admitted = []
    monkeypatch.setattr(source_admission, 'admit', lambda key, data: admitted.append(key))
    monkeypatch.setattr(source_admission, 'admit_tracking',
                        lambda actual: admitted.append(actual['dff']['source_version']))
    source = x0599_sources.X0599Inputs(tmp_path, symbol='159209', settings_file=settings_file)
    original = dict(symbol='159209', market='CN', source='tushare_cn_fund_market', source_version='test',
                    collected_at='2026-11-26T09:21:02+00:00', prices=[{'date':'2026-11-26'}], series=retained_series)
    source.snapshot = original
    monkeypatch.setattr(source, 'market_capture', lambda *args: pytest.fail('refetched already available prices'))
    for _unused in range(2):
        snapshot = source.tracking('2026-11-24', '2026-11-26')
        assert snapshot['dff']['observations'][-1] == {'date':'2026-11-25', 'value':1.5}
    assert calls == [('shibor','date,3m')]
    assert admitted == ['model-price/159209','shibor.3m;percent;v1','shibor.3m;percent;v1']
    assert original['series'] == retained_series
    with open(snapshot['dff']['capture_path']) as handle:
        assert json.load(handle)['cash']['observations'] == snapshot['dff']['observations']


@pytest.mark.parametrize('rows', [[], [{'date':'20261128','3m':1.5}],
                                 [{'date':'20261125','3m':None}], [{'date':'20261125','3m':1.5}, {'date':'20261126','3m':None}],
                                 [{'date':'20261125','3m':float('nan')}],
                                 [{'date':'20261125','3m':1.5}]*2])
def test_cash_recheck_refuses_unusable_reply(tmp_path, rows):
    class Provider:
        def _tushare(self, *args):
            return rows
    source = x0599_sources.X0599Inputs(tmp_path, symbol='159209')
    with pytest.raises(ValueError, match='Shibor'):
        source.cash_capture(Provider(),'2026-11-26')


@pytest.mark.parametrize('old_prices', [[], [{'date': '2026-11-25'}]])
def test_stale_or_absent_price_rechecks_both_market_and_cash(tmp_path, monkeypatch, old_prices):
    """The cash-only shortcut requires a complete, contemporary price snapshot."""
    target = '2026-11-26'
    calls = []

    class Provider:
        def __init__(self, _settings):
            self.receipts = []

        def prices(self, asset, start, end):
            calls.append(('prices', asset['symbol'], end))
            return dict(source='tushare_cn_fund_market', version='test', rows=[
                dict(trade_date=target, open=1.1, close=1.2, adj_close=1.2)])

        def _tushare(self, api, params, fields):
            calls.append((api, fields, params['end_date']))
            return [{'date': '20261126', '3m': 1.55}]

    settings = tmp_path / 'settings.json'
    settings.write_text('{}')
    monkeypatch.setattr(x0599_sources, '_TushareCN', Provider)
    monkeypatch.setattr(x0599_sources, 'timing', lambda *args: {'expected_session': target})
    source = x0599_sources.X0599Inputs(tmp_path, symbol='159209', settings_file=settings)
    source.snapshot = {'prices': old_prices, 'series': {}}
    result = source.tracking('2026-11-24', target)
    assert result['rows'][-1]['date'] == target
    assert result['dff']['observations'] == [{'date': target, 'value': 1.55}]
    assert calls == [('prices', '159209', target), ('shibor', 'date,3m', '20261126')]


def test_repeated_empty_shibor_follows_existing_account_retry_budget():
    import sqlite3
    from datetime import UTC, datetime, timedelta

    from investment_assistant.tracking import _tracking_wait

    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('create table runs(id,target,mode,started_at,finished_at,status,reason)')
    day, mode = '2026-11-26', 'tracking-close:159209'
    now = datetime(2026, 11, 26, 12, tzinfo=UTC)
    for attempt in range(1, 4):
        db.execute("insert into runs values(?,?,?,?,?,'failed',?)",
                   (str(attempt), day, mode, now.isoformat(), now.isoformat(), 'Shibor3M返回的交易日期缺失、重复或越界'))
        def check(at):
            return _tracking_wait(db, '159209', day, mode, False, at)
        assert check(now + timedelta(minutes=1))['attempts'] == attempt
        after = check(now + timedelta(minutes=10))
        if attempt < 3:
            assert after is None
        else:
            assert after['attempts'] == 3
        now += timedelta(minutes=10)
