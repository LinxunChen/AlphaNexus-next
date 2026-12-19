import hashlib
import json
import os
from copy import deepcopy
from datetime import datetime
from urllib.error import HTTPError

import pytest

from investment_assistant import dividend_index, dividend_quality_model
from investment_assistant.dividend_index import DividendIndex as Index
from investment_assistant.pipeline import digest
from investment_assistant.source_errors import SourceReadError

DAYS = ['2026-12-03', '2026-12-04', '2026-12-07']
PRIOR, TARGET = DAYS[-2:]
PREFIX = {DAYS[0]: 6100.0}
NOW = '2026-12-07T18:25:04+08:00'
PRIMARY = [dict(stockCode='932315', date=day, r_cp=value)
           for day, value in zip(DAYS, [6100, 6309.53, None], strict=True)]


def reply(*pairs):
    return dict(code='200', success=True, data=[dict(indexCode=Index.code,
                tradeDate=d.replace('-', ''), close=v) for d, v in pairs])


def capture(monkeypatch, ranged, today, prior=None, primary=None, cache=None):
    calls = []
    responses = {(DAYS[0], TARGET):ranged, (TARGET, TARGET):today, (PRIOR, PRIOR):prior}
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return datetime.fromisoformat(NOW).astimezone(tz)

    def query(start, target):
        calls.append((start, target))
        value = responses[(start, target)]
        if isinstance(value, BaseException):
            raise value
        assert value is not None
        return value
    monkeypatch.setattr(dividend_index, 'datetime', Clock)
    monkeypatch.setattr(Index, 'query', query)
    rows = deepcopy(primary or PRIMARY)
    source = Index.capture(rows, TARGET, DAYS, [], single_day=True, cache=cache)
    return dict(target=TARGET, collected_at=NOW, index=rows, official_index=source), calls


def persist(path, macro):
    receipt = path / ('macro-' + digest(macro) + '.json')
    receipt.write_text(json.dumps(macro))
    stamp = datetime.fromisoformat(macro['collected_at']).timestamp()
    os.utime(receipt, (stamp, stamp))
    return dict(path=str(receipt), sha256=hashlib.sha256(receipt.read_bytes()).hexdigest(), kind='dividend_macro_v1')


@pytest.mark.parametrize('in_range', [True, False])
def test_source_selects_exact_day_with_verified_prior_and_replays(monkeypatch, tmp_path, in_range):
    anchor = reply((PRIOR,6309.53))
    ranged = anchor if in_range else reply()
    macro, calls = capture(monkeypatch, ranged, reply((TARGET,6420.25)), anchor)
    expected = [(DAYS[0],TARGET), (TARGET,TARGET)]
    if not in_range:
        expected.append((PRIOR,PRIOR))
    assert calls == expected
    assert macro['official_index']['response'] == ranged
    values, proof = Index.resolve(macro, DAYS, PREFIX, {})
    assert values[TARGET] == 6420.25 and proof['official_query'] == 'single_day'
    assert proof['status'] == 'fallback' and proof['anchor_date'] == PRIOR
    assert proof['matched_values'] == {PRIOR:6309.53}
    ref = persist(tmp_path, macro)
    monkeypatch.setattr(Index,'configured_caches',{tmp_path})
    real_sessions = dividend_index.sessions
    monkeypatch.setattr(dividend_index, 'sessions',
                        lambda start,end,market: DAYS if start=='2025-01-01' else real_sessions(start,end,market))
    bundle = tmp_path/'prefix.json'
    bundle.write_text(json.dumps(dict(index_rows=[dict(tradeDate='20261203', close=6100)])))
    monkeypatch.setattr(dividend_quality_model,'SOURCE_BUNDLE',bundle)
    monkeypatch.setattr(dividend_quality_model,'PREFIX_SHA256',hashlib.sha256(bundle.read_bytes()).hexdigest())
    item = dict(unit='points', object=Index.code, collected_at=NOW, index_delivery={**proof,'capture':ref},
                observations=[{'date':day,'value':values[day]} for day in DAYS])
    assert Index.verifier(item)['status'] == 'fallback'
    with pytest.raises(ValueError):
        Index.verifier({**item,'unit':'USD'})
    after = '2026-12-07T19:00:00+08:00'
    refs = Index.same_day_receipts(tmp_path,TARGET,after)
    assert refs == [ref]
    late = dict(target=TARGET, collected_at=after, earlier_official_receipts=refs, index=deepcopy(PRIMARY),
                official_index=dict(index_code=Index.code,target=TARGET,start=PRIOR,response=reply(),collected_at=after))
    assert Index.resolve(late,DAYS,PREFIX,{})[1]['status'] == 'retained_official'
    late['index'][-1]['r_cp'] = 6400
    with pytest.raises(SourceReadError) as changed:
        Index.resolve(late,DAYS,PREFIX,{})
    assert changed.value.evidence['classification'] == 'source_value_conflict'


def test_no_extra_request_with_primary_or_official_and_no_anchor_query_for_empty_target(monkeypatch):
    available = reply((PRIOR,6309.53),(TARGET,6420.25))
    assert len(capture(monkeypatch, available, None)[1]) == 1
    primary = deepcopy(PRIMARY)
    primary[-1]['r_cp'] = 6420.25
    assert len(capture(monkeypatch, reply(), None, primary=primary)[1]) == 1
    macro, calls = capture(monkeypatch, reply(), reply())
    assert len(calls) == 2
    with pytest.raises(SourceReadError) as e:
        Index.resolve(macro,DAYS,PREFIX,{})
    assert e.value.evidence['index_delivery']['status'] == 'both_missing'


@pytest.mark.parametrize('bad', ['identity','date','duplicate','business','zero','no_anchor','wrong_anchor',
                                  'before_close','future','order','unit','market_closed','wrong_prior','disputed',
                                  'wire_rejected','anchor_rejected'])
def test_rejects_invalid_single_day_and_unverified_anchor(monkeypatch, bad):
    today, anchor = reply((TARGET,6420.25)), reply((PRIOR,6309.53))
    row = today['data'][0]
    if bad == 'identity':
        row['indexCode'] = '932315'
    if bad == 'date':
        row['tradeDate'] = '20261204'
    if bad == 'duplicate':
        today['data'].append(row.copy())
    if bad == 'business':
        today['code'] = '403'
    if bad == 'zero':
        row['close'] = 0
    if bad == 'no_anchor':
        anchor = reply()
    if bad == 'wrong_anchor':
        anchor['data'][0]['close'] = 999
    if bad == 'wire_rejected':
        today = HTTPError('https://example.invalid',403,'Forbidden',{},None)
    if bad == 'anchor_rejected':
        anchor = HTTPError('https://example.invalid',403,'Forbidden',{},None)
    macro, _ = capture(monkeypatch,reply(),today,anchor)
    off = macro['official_index']
    days = DAYS
    if bad == 'before_close':
        off['collected_at'] = '2026-12-07T14:59:59+08:00'
    if bad == 'future':
        off['previous_session']['collected_at'] = '2026-12-07T23:59:00+08:00'
    if bad == 'order':
        off['previous_session']['collected_at'] = '2026-12-07T18:20:00+08:00'
    if bad == 'unit':
        off['single_day']['unit'] = 'USD'
    if bad == 'disputed':
        off['disputed_dates'] = [TARGET]
    if bad in ('market_closed','wrong_prior'):
        days = [DAYS[0], '2026-12-06' if bad=='market_closed' else '2026-12-02', TARGET]
        macro['index'][1]['date'] = days[-2]
        off['start'] = off['previous_session']['start'] = off['previous_session']['target'] = days[-2]
        off['previous_session']['response']['data'][0]['tradeDate'] = days[-2].replace('-','')
    with pytest.raises((SourceReadError,ValueError)) as error:
        Index.resolve(macro,days,PREFIX,{})
    evidence = getattr(error.value,'evidence',{})
    assert evidence.get('index_delivery',{}).get('status') != 'both_missing'
    if bad == 'wrong_anchor':
        assert evidence['classification'] == 'source_value_conflict'
    if bad == 'disputed':
        assert evidence['classification'] == 'index_conflict_pending'
    if bad in ('wire_rejected','anchor_rejected'):
        assert evidence['retryable'] is False and evidence['query_failure']['http_status'] == 403


@pytest.mark.parametrize('bad', ['wrong_identity','wrong_anchor'])
def test_rejected_single_day_is_not_reused_after_sources_reconcile(monkeypatch, tmp_path, bad):
    today = reply((TARGET,6420.25))
    if bad == 'wrong_identity':
        today['data'][0]['indexCode'] = '932315'
    anchor = reply((PRIOR,999 if bad == 'wrong_anchor' else 6309.53))
    early, _ = capture(monkeypatch,reply(),today,anchor)
    with pytest.raises((SourceReadError,ValueError)):
        Index.resolve(early,DAYS,PREFIX,{})
    persist(tmp_path,early)
    monkeypatch.setattr(Index,'configured_caches',{tmp_path})
    later = '2026-12-07T19:00:00+08:00'
    recovered = dict(index=deepcopy(PRIMARY),collected_at=later,
                     earlier_official_receipts=Index.same_day_receipts(tmp_path,TARGET,later),
                     official_index=dict(index_code=Index.code,target=TARGET,start=PRIOR,collected_at=later,
                                         disputed_dates=[PRIOR],response=reply((PRIOR,6309.53),(TARGET,6420.25))))
    recovered['index'][-1]['r_cp'] = 6420.25
    values, proof = Index.resolve(recovered,DAYS,PREFIX,{})
    assert values[TARGET] == 6420.25 and proof['reconciled_index_dates'] == [PRIOR]


def earlier_range(at='2026-12-07T18:10:00+08:00', value=6309.53):
    primary = deepcopy(PRIMARY)
    primary[1]['r_cp'] = value
    return dict(target=TARGET, index=primary, collected_at=at, index_collected_at=at,
                official_index=dict(index_code=Index.code, target=TARGET, start=PRIOR,
                                    response=reply((PRIOR,value)), collected_at=at))


def test_uses_time_bound_original_anchor_and_rechecks_both_raw_responses(monkeypatch,tmp_path):
    ref = persist(tmp_path, earlier_range())
    monkeypatch.setattr(Index,'configured_caches',{tmp_path})
    macro, calls = capture(monkeypatch,reply(),reply((TARGET,6420.25)),cache=tmp_path)
    assert calls == [(DAYS[0],TARGET),(TARGET,TARGET)]
    assert macro['official_index']['previous_session_receipt'] == ref
    assert Index.resolve(macro,DAYS,PREFIX,{})[0][TARGET] == 6420.25
    macro['index'][1]['r_cp'] = None
    assert Index.resolve(macro,DAYS,PREFIX,{})[0][PRIOR] == 6309.53
    macro['official_index']['previous_session_receipt'] = dict(ref,sha256='0'*64)
    with pytest.raises(ValueError,match='丢失或变化'):
        Index.resolve(macro,DAYS,PREFIX,{})


@pytest.mark.parametrize('bad',['before_close','future','wrong_day','disputed','wrong_scale','wrong_identity','wrong_unit','no_raw'])
def test_invalid_earlier_receipt_requires_new_verified_prior(monkeypatch,tmp_path,bad):
    old = earlier_range()
    raw = old['official_index']
    if bad=='before_close':
        old['collected_at'] = old['index_collected_at'] = raw['collected_at'] = '2026-12-07T14:55:00+08:00'
    if bad=='future':
        old['collected_at'] = old['index_collected_at'] = raw['collected_at'] = '2026-12-07T19:00:00+08:00'
    if bad=='wrong_day':
        old['target'] = PRIOR
    if bad=='disputed':
        raw['disputed_dates'] = [PRIOR]
    if bad=='wrong_scale':
        old['index'][1]['r_cp'] = 42
    if bad=='wrong_identity':
        raw['response']['data'][0]['indexCode'] = '932315'
    if bad=='wrong_unit':
        raw['unit'] = 'USD'
    if bad=='no_raw':
        raw['response']['data'] = []
    persist(tmp_path,old)
    monkeypatch.setattr(Index,'configured_caches',{tmp_path})
    current,calls = capture(monkeypatch,reply(),reply((TARGET,6420.25)),reply((PRIOR,6309.53)),cache=tmp_path)
    assert calls[-1] == (PRIOR,PRIOR) and 'previous_session_receipt' not in current['official_index']
    assert Index.resolve(current,DAYS,PREFIX,{})[0][TARGET] == 6420.25


def test_conflicting_paired_anchor_witnesses_block(monkeypatch,tmp_path):
    persist(tmp_path,earlier_range())
    persist(tmp_path,earlier_range('2026-12-07T17:55:00+08:00',6200))
    monkeypatch.setattr(Index,'configured_caches',{tmp_path})
    macro,calls=capture(monkeypatch,reply(),reply((TARGET,6420.25)),cache=tmp_path)
    assert calls == [(DAYS[0],TARGET),(TARGET,TARGET)]
    with pytest.raises(SourceReadError) as conflict:
        Index.resolve(macro,DAYS,PREFIX,{})
    assert conflict.value.evidence['classification']=='source_value_conflict'
    assert set(conflict.value.evidence['conflicts'][PRIOR].values()) == {6200,6309.53}
