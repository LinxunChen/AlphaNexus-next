"""Contemporaneous evidence of an actual ETF session belongs to the score, not the account."""
import hashlib
import json
import sqlite3
from datetime import datetime
from types import SimpleNamespace

import pytest

from investment_assistant import dividend_session as session
from investment_assistant.pipeline import digest
from investment_assistant.source_errors import SourceReadError
from investment_assistant.storage import initialize

DAY = '2026-11-27'
NOW = datetime.fromisoformat(DAY + 'T17:02:30+08:00')


def quote_text(day='20261127', *, symbol='159209', volume=1000, time='150000'):
    fields = [''] * 40
    fields[1:7] = ['ETF', symbol, '1.01', '1.00', '1.00', str(volume)]
    fields[30] = day + time
    return 'v_sz' + symbol + '="' + '~'.join(fields) + '";'


def daily_receipt(*, code=session.CODE, volume=1000, observed_at=None):
    stamp = observed_at or NOW.isoformat()
    data = {'fields': ['ts_code', 'trade_date', 'open', 'high', 'low', 'close', 'vol'],
            'items': [[code, '20261127', 1., 1.01, .99, 1., volume]]}
    body = json.dumps({'code': 0, 'data': data})
    return {'api': 'fund_daily', 'params': {'ts_code': code, 'start_date': '20261127', 'end_date': '20261127'},
            'fetched_at': stamp, 'body': body, 'sha256': hashlib.sha256(body.encode()).hexdigest()}


def test_score_proof_reuses_only_valid_same_session_raw_and_needs_no_adjustment(tmp_path, monkeypatch):
    price_cache = tmp_path / 'prices'
    price_cache.mkdir()
    raw = daily_receipt()
    state = {'identity': [session.TUSHARE_ENDPOINT, '159209.SZ', '2025-03-25', 'tushare_cn_fund_market',
                          'fund_daily+fund_adj/qfq-v1'], 'receipts': [raw]}
    (price_cache / '159209.json').write_text(json.dumps({'state': state, 'digest': digest(state)}))
    def network(*args, **kwargs):
        pytest.fail('A verified local trade must not require another provider or adjustment')
    monkeypatch.setattr(session, 'fetch_etf_quote_raw', network)
    receipt = session.read_session(tmp_path, DAY, price_cache=price_cache, source=network, now=NOW)
    assert receipt['source'] == 'tushare/fund_daily'
    assert receipt['raw'] == raw
    assert receipt['observed_at'] == raw['fetched_at']
    assert session.read_session(tmp_path, DAY, source=network, now=NOW) == receipt


@pytest.mark.parametrize('raw', [
    quote_text(day='20261126'), quote_text(symbol='159361'), quote_text(volume=0),
    quote_text(volume=-2), quote_text(time='090000'), quote_text(time='180000'),
])
def test_unusable_quotes_cannot_substitute_for_actual_trade(raw, monkeypatch, tmp_path):
    monkeypatch.setattr(session, 'fetch_etf_quote_raw', lambda symbol: raw.encode('gbk'))
    with pytest.raises((SourceReadError, ValueError)):
        session.read_session(tmp_path, DAY, now=NOW)
    assert not (tmp_path / 'traded-sessions' / (DAY + '.json')).exists()


def test_single_day_fallback_only_requests_raw_target_bar_after_failed_spot(monkeypatch, tmp_path):
    calls = []
    raw = daily_receipt()
    provider = SimpleNamespace(receipts=[], requests=0)
    def read(api, params, fields):
        calls.append((api, params, fields))
        provider.receipts.append(raw)
    provider._tushare = read
    def stale_quote(symbol):
        return quote_text(day='20261126').encode('gbk')
    monkeypatch.setattr(session, 'fetch_etf_quote_raw', stale_quote)
    proof = session.read_session(tmp_path, DAY, source=lambda: provider, now=NOW)
    assert len(calls) == 1
    assert calls[0][:2] == ('fund_daily', {'ts_code': '159209.SZ', 'start_date': '20261127', 'end_date': '20261127'})
    assert 'vol' in calls[0][2].split(',')
    assert proof['raw'] == raw


@pytest.mark.parametrize('raw', [
    daily_receipt(code='159361.SZ'), daily_receipt(volume=0),
    daily_receipt(observed_at='2026-11-27T14:00:00+08:00'),
    daily_receipt(observed_at='2026-11-27T17:30:00+08:00'),
])
def test_unusable_daily_response_cannot_admit_session(raw):
    receipt = session._pack('tushare/fund_daily', DAY, raw['fetched_at'], raw)
    with pytest.raises(ValueError):
        session.verify_session(receipt, DAY, NOW)


def test_persisted_proof_is_reparsed_at_reuse(tmp_path, monkeypatch):
    raw = quote_text()
    monkeypatch.setattr(session, 'fetch_etf_quote_raw', lambda symbol: raw.encode('gbk'))
    receipt = session.read_session(tmp_path, DAY, now=NOW)
    assert receipt['raw'] == raw
    # A damaged raw cannot be reused, even if a session has already been admitted.
    receipt['raw'] = quote_text(volume=0)
    path = tmp_path / 'traded-sessions' / (DAY + '.json')
    path.write_text(json.dumps(receipt))
    original = path.read_bytes()
    recovered = session.read_session(tmp_path, DAY, now=NOW)
    assert recovered['raw'] == raw and recovered['sha256'] == digest(raw)
    archived = list((path.parent / 'rejected').glob('*.json'))
    assert len(archived) == 1 and archived[0].read_bytes() == original
    # Even a matching content fingerprint cannot turn a zero-volume response into a trade.
    receipt['sha256'] = digest(receipt['raw'])
    with pytest.raises(ValueError):
        session.verify_session(receipt, DAY, NOW)


@pytest.mark.parametrize(('day','when'), [
    ('2026-11-28', '2026-11-28T17:00:00+08:00'),
    ('2026-11-27', '2026-11-27T14:59:59+08:00'),
    ('2025-03-24', '2025-03-24T17:00:00+08:00'),
])
def test_invalid_session_does_not_consume_a_request(day, when, monkeypatch, tmp_path):
    monkeypatch.setattr(session, 'fetch_etf_quote_raw', lambda symbol: pytest.fail('Unexpected quote request'))
    with pytest.raises(ValueError):
        session.read_session(tmp_path, day, now=datetime.fromisoformat(when))


def test_exchange_session_after_hours_update_and_early_zero_have_different_meanings(tmp_path, monkeypatch):
    capture = quote_text(time='161100')
    monkeypatch.setattr(session, 'fetch_etf_quote_raw', lambda sym: capture.encode('gbk'))
    assert session.read_session(tmp_path / 'positive', DAY, now=NOW)['raw'] == capture
    stale = quote_text(time='094500', volume=0)
    monkeypatch.setattr(session, 'fetch_etf_quote_raw', lambda sym: stale.encode('gbk'))
    raw = daily_receipt()
    provider = SimpleNamespace(requests=0, receipts=[raw], _tushare=lambda *args: None)
    assert session.read_session(tmp_path / 'early', DAY, now=NOW, source=lambda: provider)['raw'] == raw


def test_final_zero_is_retained_and_cannot_be_overridden_by_a_positive(tmp_path, monkeypatch):
    raw = quote_text(volume=0, time='160100').replace('~1.00~1.00~0~', '~1.00~0~0~')
    monkeypatch.setattr(session, 'fetch_etf_quote_raw', lambda sym: raw.encode('gbk'))
    def unexpected():
        pytest.fail('Conflicting positive fallback must never override a confirmed zero')
    with pytest.raises(session.NoTrades) as stopped:
        session.read_session(tmp_path, DAY, now=NOW, source=unexpected)
    assert isinstance(stopped.value, SourceReadError)
    assert stopped.value.evidence['classification'] == 'confirmed_no_trades'
    assert stopped.value.evidence['retryable'] is False
    assert stopped.value.evidence['receipt_sha256'] == digest(raw)
    saved = json.loads((tmp_path / 'traded-sessions' / 'zero-volume' / (DAY + '.json')).read_bytes())
    assert saved['raw'] == raw
    monkeypatch.setattr(session, 'fetch_etf_quote_raw', lambda sym: quote_text().encode('gbk'))
    with pytest.raises(session.NoTrades):
        session.read_session(tmp_path, DAY, now=NOW, source=unexpected)


def test_fund_daily_partial_without_adjustment_is_reused_and_conflict_blocks(tmp_path, monkeypatch):
    cache = tmp_path / 'prices'
    cache.mkdir()
    def pending(raw):
        key = digest([session.TUSHARE_ENDPOINT, 'fund_daily', raw['params'], session.DAILY_FIELDS])
        entries = {key: raw}
        (cache / '159209.pending.json').write_text(json.dumps({'scope': 'request', 'items': entries, 'sha256': digest(entries)}))
    pending(daily_receipt())
    monkeypatch.setattr(session, 'fetch_etf_quote_raw', lambda sym: pytest.fail('Pending raw is already available'))
    proof = session.read_session(tmp_path, DAY, price_cache=cache, now=NOW)
    assert proof['source'] == 'tushare/fund_daily'
    pending(daily_receipt(volume=0))
    with pytest.raises(session.NoTrades):
        session.read_session(tmp_path, DAY, price_cache=cache, now=NOW)
    (cache / '159209.pending.json').unlink()
    with pytest.raises(session.NoTrades):
        session.read_session(tmp_path, DAY, price_cache=cache, now=NOW)


def test_opening_uses_bounded_ledger_reference_and_original_observation_time(tmp_path, monkeypatch):
    raw = quote_text(time='100000')
    original = {'collected_at': DAY + 'T02:01:00+00:00', 'target': DAY,
                'quote': {'source': session.QUOTE_URL, 'raw_response': raw}}
    fingerprint = digest(original)
    (tmp_path / (fingerprint + '.json')).write_text(json.dumps(original))
    ref = {'source': session.QUOTE_URL + '+Tushare fund_div', 'symbol': session.SYMBOL,
           'path': 'older-store/' + fingerprint + '.json', 'sha256': fingerprint}
    payload = {'rows': [{'date': DAY}], 'symbol': session.SYMBOL, 'opening_receipt': ref}
    db = tmp_path / 'model.sqlite'
    initialize(db, symbol=session.SYMBOL)
    with sqlite3.connect(db) as conn:
        conn.execute('create table tracking_inputs(observed_at text, payload text)')
        conn.execute('insert into tracking_inputs values(?,?)', (DAY + 'T02:01:02+00:00', json.dumps(payload)))
    monkeypatch.setattr(session, 'fetch_etf_quote_raw', lambda sym: pytest.fail('Opening proof should be reused'))
    proof = session.read_session(tmp_path, DAY, observation_path=db, now=NOW)
    assert proof['raw'] == raw and proof['observed_at'] == original['collected_at']
