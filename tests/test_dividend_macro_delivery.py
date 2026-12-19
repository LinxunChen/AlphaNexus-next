import hashlib
import json
from datetime import datetime, timedelta

from investment_assistant.dividend_macro_delivery import MacroDelivery
from investment_assistant.pipeline import digest

TARGET = '2026-11-27'
PARAMS = {'startDate': '2025-01-01', 'endDate': '2026-11-28', 'metricsList': ['cdnaaa_y1'], 'areaCode': 'cn'}
PRE = datetime.fromisoformat('2026-11-27T17:05:00+08:00')
POST = PRE.replace(hour=17, minute=32)


def capture(folder, now, *, scheduled):
    events = []
    def fetch(endpoint, params):
        events.append(endpoint)
        return [{'date': '2026-11-26T00:00:00+08:00', 'cdnaaa_y1': .0142}]
    delivery = MacroDelivery(folder, TARGET, scheduled=scheduled)
    rows = delivery.get('rates', 'macro/interest-rates', PARAMS, TARGET, fetch, clock=lambda: now)
    saved = dict(target=TARGET, rates=rows, macro_receipts=delivery.receipts)
    path = folder / ('macro-' + digest(saved) + '.json')
    raw = json.dumps(saved).encode()
    path.write_bytes(raw)
    if scheduled:
        delivery.remember(path, hashlib.sha256(raw).hexdigest())
    return len(events), delivery


def test_close_window_actual_receipt_and_independent_reread(tmp_path):
    calls, first = capture(tmp_path, PRE, scheduled=True)
    assert calls == 1 and first.rate_status('rates')['collection_status'] == 'waiting_release'
    assert capture(tmp_path, PRE + timedelta(minutes=10), scheduled=True)[0] == 0
    calls, post = capture(tmp_path, POST, scheduled=True)
    assert calls == 1 and post.rate_status('rates')['collection_status'] == 'pending'
    calls, later = capture(tmp_path, POST + timedelta(minutes=45), scheduled=True)
    assert calls == 0 and later.rate_status('rates')['latest_date'] == '2026-11-26'
    assert later.receipts['rates']['received_at'] == POST.isoformat()
    assert capture(tmp_path, POST + timedelta(hours=1), scheduled=True)[0] == 1
    assert capture(tmp_path, POST + timedelta(hours=1, minutes=1), scheduled=False)[0] == 1


def test_corrupt_bound_receipt_never_reused(tmp_path):
    capture(tmp_path, PRE, scheduled=True)
    path, = tmp_path.glob('macro-*.json')
    path.write_text('{}')
    assert capture(tmp_path, PRE + timedelta(minutes=1), scheduled=True)[0] == 1


def test_ppi_clock_and_pinned_calendar_boundary():
    events = {'2026-09': {'scheduled_ppi': '2026-10-14'}, '2026-10': {'scheduled_ppi': '2026-11-09'}}
    before = datetime.fromisoformat('2026-11-09T09:29:59+08:00')
    assert MacroDelivery.expected_ppi(events, '2026-11-09', before) == '2026-09'
    assert MacroDelivery.expected_ppi(events, '2026-11-09', before + timedelta(seconds=1)) == '2026-10'
    assert MacroDelivery.expected_ppi(events, '2026-12-15', datetime.fromisoformat('2026-12-15T18:00+08:00')) is None


def test_pending_source_usable_only_inside_frozen_pair_window(tmp_path):
    delivery = MacroDelivery(tmp_path, TARGET, scheduled=True)
    released = [{'date': '2026-11-11', 'value': .057}]
    rows = [{'date': '2026-11-25', 'cdnaaa_y1': .0142}]
    gov = [{'date': '2026-11-25', 'tcm_y1': .011788}, {'date': TARGET, 'tcm_y1': .011838}]
    assert delivery.can_reuse_inputs(rows, gov, released)
    assert not delivery.can_reuse_inputs(rows, gov[1:], released)
    assert not delivery.can_reuse_inputs([{'date':'2026-11-02','cdnaaa_y1':.014}],
                                         [{'date':'2026-11-02','tcm_y1':.0118}], released)
    assert not delivery.can_reuse_inputs([{'date':'2026-11-24','cdnaaa_y1':.014}],
                                         [{'date':'2026-11-24','tcm_y1':.0118}], released)
