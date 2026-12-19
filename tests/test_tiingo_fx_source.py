import copy
import hashlib
import json
from datetime import datetime

import pytest

from investment_assistant import tiingo_fx as fx
from investment_assistant.dashboard_sources import DashboardSources
from investment_assistant.dashboard_store import update_dashboard
from investment_assistant.display_source_admission import admit, recheck
from investment_assistant.storage import connection, initialize


def bar(day='2026-12-04', value=6.67065):
    return dict(date=day+'T00:00:00.000Z', ticker='usdcny', open=value, high=value, low=value, close=value)


def receipt(rows=None, received='2026-12-04T08:50:00+00:00'):
    raw = json.dumps([bar()] if rows is None else rows)
    return dict(http_status=200, url=fx.request_window('2026-12-04')[1],
                requested_at=received, received_at=received, raw_text=raw,
                raw_sha256=hashlib.sha256(raw.encode()).hexdigest())


def capture(r):
    return fx.capture('2026-12-04', lambda url: r)


def test_intraday_reference_committed_normal_entry_preserves_prior_publication(tmp_path, monkeypatch):
    db = tmp_path/'runtime.sqlite'
    initialize(db)
    source = DashboardSources(tmp_path/'cache')
    first = receipt()
    revised = receipt([bar(value=6.68065)], '2026-12-04T09:30:00+00:00')
    for original in (first, revised):
        monkeypatch.setattr(fx, 'read_daily', lambda url, original=original: original)
        result = update_dashboard(db, source, datetime.fromisoformat(original['received_at']),
                                  keys=[fx.KEY], scheduled=False, pause=lambda _: None)
        assert result['results'][fx.KEY]['status'] == 'complete', result
    with connection(db, readonly=True) as conn:
        results = conn.execute('select p.payload,p.published_at,d.attempt_log from dashboard_publications p '
                               'join dashboard_runs d using(run_id) where p.key=? order by p.id',(fx.KEY,)).fetchall()
    assert len(results) == 2
    for row, original in zip(results, (first, revised), strict=True):
        saved = json.loads(row['payload'])
        proof = saved.pop('source_admission')
        assert recheck(proof, saved) == proof
        assert saved['published_at'] == row['published_at']
        assert datetime.fromisoformat(saved['published_at']) >= datetime.fromisoformat(original['received_at'])
        assert saved['collected_at'] == original['received_at']
        assert saved['source_available_at'] is None
        assert json.loads(row['attempt_log'])[-1]['payload']['tiingo_fx_receipt'] == original
        assert proof['publication_proof'] == original['raw_sha256']
        assert saved['observations'][-1]['value'] == json.loads(original['raw_text'])[-1]['close']


@pytest.mark.parametrize('patch', [{'ticker':'usdcnh'},{'date':'2026-12-04T16:30:00+08:00'},
                                   {'date':'2026-12-05T00:00:00Z'}, {'date':'2026-11-28T00:00:00Z'},
                                   {'high':0.1},{'close':True},{'low':float('nan')}])
def test_invalid_symbol_timestamp_or_raw_ohlc_rejected(patch):
    with pytest.raises(ValueError):
        capture(receipt([{**bar(),**patch}]))


def test_admission_rejects_changed_fields_and_receipt():
    saved = capture(receipt())
    binding = 'dashboard/'+fx.KEY
    assert admit(binding, saved)['publication_proof'] == saved['tiingo_fx_receipt']['raw_sha256']
    for key, value in [('collected_at','2026-12-03T10:00:00Z'),('source_available_at','2026-12-04T00:00:00Z'),
                       ('observations',[{'date':'2026-12-04','value':6.6710}]),
                       ('published_at','2026-12-04T08:49:00Z')]:
        with pytest.raises(ValueError):
            fx.verify({**saved,key:value})
    for key, value in [('raw_sha256','0'*64),('url','https://example.org/usdcny'),
                       ('requested_at','2026-12-04T09:00:00Z'),('http_status',304)]:
        changed=copy.deepcopy(saved)
        changed['tiingo_fx_receipt'][key] = value
        with pytest.raises(ValueError):
            fx.verify(changed)
    with pytest.raises(ValueError):
        capture(receipt([bar(),bar()]))


def test_tiingo_actual_quote_grid_and_weekend_probe():
    assert fx.quote_days('2026-11-26','2026-11-30') == ['2026-11-26','2026-11-27','2026-11-29','2026-11-30']
    for instant, target in [('2026-11-28T20:00Z','2026-11-27'),('2026-11-29T21:59Z','2026-11-27'),
                            ('2026-11-29T22:00Z','2026-11-29'),('2026-11-30T00:01Z','2026-11-30')]:
        assert fx.target_day(datetime.fromisoformat(instant)) == target


def test_empty_and_future_or_injected_receipt():
    with pytest.raises(ValueError):
        capture(receipt([]))
    with pytest.raises(ValueError):
        capture(receipt(received='2026-12-03T22:00:00Z'))
    with pytest.raises(ValueError):
        capture(receipt([{**bar(), 'date':'2026-12-04T00:00:00'}]))


def test_missing_requested_day_keeps_last_actual_day_without_claiming_publication_time():
    saved = capture(receipt([bar('2026-12-03', 6.66035)]))
    assert saved['tiingo_fx_target'] == '2026-12-04'
    assert saved['observations'] == [{'date':'2026-12-03','value':6.66035}]
    assert saved['source_available_at'] is None
    assert fx.verify(saved) == saved['tiingo_fx_receipt']['raw_sha256']


def test_explicit_provider_denial_is_not_a_missing_day_or_an_immediate_retry(monkeypatch):
    from urllib.error import HTTPError

    from investment_assistant.source_errors import SourceReadError

    class Denied:
        def open(self, req, timeout):
            raise HTTPError(req.full_url, 403, 'Forbidden', {}, None)
    monkeypatch.setattr(fx.Token, 'load', lambda self: {'token':'dummy00'})
    monkeypatch.setattr(fx, 'build_opener', lambda *args: Denied())
    with pytest.raises(SourceReadError) as info:
        fx.capture('2026-12-04')
    assert info.value.evidence['classification'] == 'permission'
    assert info.value.evidence['http_status'] == 403
    assert info.value.evidence['immediate_retry'] is False
    assert 'dummy00' not in str(info.value)
