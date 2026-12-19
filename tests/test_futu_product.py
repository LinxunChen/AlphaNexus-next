"""Futu wire data -> the actual publication/read-only product seam."""
from copy import deepcopy
from datetime import UTC, datetime

import pytest

from investment_assistant.asset_catalog import DATASETS
from investment_assistant.dashboard_sources import DashboardSources
from investment_assistant.dashboard_store import update_dashboard
from investment_assistant.futu_opend import _normalize
from investment_assistant.futu_pb import parse_pb
from investment_assistant.market_clock import sessions
from investment_assistant.presentation import render_product
from investment_assistant.product import read_product, read_records
from investment_assistant.storage import initialize

NOW = datetime(2026, 10, 16, 12, tzinfo=UTC)


def captures():
    days = sessions('2016-10-15', '2026-10-15', 'US')
    values = [round(.5 + 2 * i / len(days), 3) for i in range(len(days))]
    values[-1] = 1.504
    count = sum(v < 1.504 for v in values)
    identity = {'ret_code': 0, 'data': {'basic_list': [{'code': 'US.BRK.B', 'stock_id': 203520, 'stock_type': 'STOCK', 'name': 'Berkshire Hathaway-B'}]}}
    snapshot = {'ret_code': 0, 'data': {'snapshot_list': [{'code': 'US.BRK.B', 'equity_valid': True, 'pb_ratio': 1.504, 'last_price': 525.68, 'net_asset_per_share': 349.375, 'issued_shares': 2140710161, 'update_time': 1792149350543}]}}
    valuation = {'ret_code': 0, 'data': {'valuation_type': 2, 'last_update_time': 1792149367, 'last_update_time_str': '2026-10-16 07:16:07',
                 'trend': {'current_value': 1.504, 'valuation_percentile': (count+1)/len(values)*100,
                           'historical_items': [{'time_str': d, 'value': v} for d, v in zip(days, values, strict=True)]}}}
    return identity, snapshot, valuation


def replay_opend(a, b, c, target, now):
    # Re-express our synthetic vendor fixture as the SDK's records/dict tuple.
    # REST captures and old publications retain their original transport.
    history = c['data']['trend']['historical_items']
    day = history[-1]['time_str'] if isinstance(history[-1], dict) else target
    quote = [{**row, 'update_time': day + ' 16:00:00'} for row in b['data']['snapshot_list']]
    valuation = dict(c['data'])
    if valuation['valuation_type'] == 2:
        valuation['valuation_type'] = 'PB'
    return _normalize(dict(identity=a['data']['basic_list'], snapshot=quote, valuation=valuation,
                           calls={}, sdk_version='controlled'), target, now)


class CapturedClient:
    def fetch(self, target):
        return replay_opend(*captures(), target, NOW)


def test_futu_flows_through_saved_public_product_and_source_page(tmp_path):
    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    source = DashboardSources(tmp_path, futu_client=CapturedClient())
    source.datasets = {'brkb_pb': DATASETS['brkb_pb']}
    assert update_dashboard(db, source, NOW, scheduled=True, pause=lambda _: None)['status'] == 'complete'
    before = read_records(db)
    metric = read_product(db, NOW)['assets'][1]['dashboard'][0]
    assert metric['value'] == 1.504 and metric['source'] == 'futu'
    assert metric['date'] == '2026-10-15'
    stat = metric['display_percentiles']['10']
    assert stat['method'] == 'provider_precomputed' and stat['source'] == 'futu'
    assert stat['samples'] is None and metric['percentiles']['10']['samples'] == 2513
    assert stat['verification']['local_difference_pp'] == pytest.approx(stat['value']-metric['percentiles']['10']['value'])
    html = render_product(read_product(db, NOW), symbol="BRK-B")
    assert '供应商预计算 · 富途' in html and '本地复算' in html
    assert read_records(db) == before
    assert update_dashboard(db, source, NOW, scheduled=True, pause=lambda _: None)['status'] == 'complete'
    assert read_records(db) == before  # same automatic target never appends again


@pytest.mark.parametrize('fault', ['identity', 'type', 'zero', 'duplicate', 'future_update', 'malformed_row', 'malformed_identity', 'timestamp_overflow'])
def test_invalid_futu_data_cannot_overwrite_last_good_pb(tmp_path, fault):
    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    source = DashboardSources(tmp_path, futu_client=CapturedClient())
    source.datasets = {'brkb_pb': DATASETS['brkb_pb']}
    update_dashboard(db, source, NOW, scheduled=False, pause=lambda _: None)
    saved = read_records(db)['dashboard']['publications']['brkb_pb']
    class Broken:
        def fetch(self, target):
            a,b,c = deepcopy(captures())
            if fault == 'identity':
                a['data']['basic_list'][0]['code'] = 'US.BRK.A'
            if fault == 'type':
                c['data']['valuation_type'] = 1
            if fault == 'zero':
                c['data']['trend']['historical_items'][-1]['value'] = 0
            if fault == 'duplicate':
                c['data']['trend']['historical_items'].append(c['data']['trend']['historical_items'][-1])
            if fault == 'future_update':
                c['data']['last_update_time'] += 86400
            if fault == 'malformed_row':
                c['data']['trend']['historical_items'][-1] = None
            if fault == 'malformed_identity':
                a['data']['basic_list'][0] = None
            if fault == 'timestamp_overflow':
                c['data']['last_update_time'] = 1e100
            return replay_opend(a,b,c,target,NOW)
    source.futu_client = Broken()
    assert update_dashboard(db, source, NOW, scheduled=False, pause=lambda _: None)['status'] == 'failed'
    assert read_records(db)['dashboard']['publications']['brkb_pb'] == saved


@pytest.mark.parametrize('bad', [-1, 10**1000, float('inf'), float('nan'), None, True])
def test_bad_percentile_preserves_external_pb_and_local_comparison(tmp_path, bad):
    class BadPercentile:
        def fetch(self, target):
            a,b,c = captures()
            c['data']['trend']['valuation_percentile'] = bad
            return replay_opend(a,b,c,target,NOW)
    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    source = DashboardSources(tmp_path, futu_client=BadPercentile())
    result = update_dashboard(db, source, NOW, keys=['brkb_pb'], pause=lambda _: None)
    assert result['status'] == 'complete'
    item = read_product(db, NOW)['assets'][1]['dashboard'][0]
    assert item['value'] == 1.504 and item['source'] == 'futu'
    assert item['display_percentiles']['10']['method'] == 'local_empirical'
    assert item['display_percentiles']['10']['selection_reason']


def test_historical_cutoff_cannot_reuse_current_supplier_statistic():
    payload = parse_pb(*captures(), '2026-10-14', NOW)
    assert payload['observations'][-1]['date'] == '2026-10-14'
    assert not payload.get('provider_percentiles')
    assert payload['provider_percentile_error']


def test_next_day_outage_retains_previous_value_and_date(tmp_path):
    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    source = DashboardSources(tmp_path, futu_client=CapturedClient())
    update_dashboard(db, source, NOW, scheduled=True, keys=['brkb_pb'], pause=lambda _: None)
    before = read_records(db)['dashboard']['publications']['brkb_pb']
    class Offline:
        def fetch(self, target):
            raise RuntimeError('controlled source outage')
    source.futu_client = Offline()
    next_day = datetime(2026, 10, 17, 12, tzinfo=UTC)
    failed = update_dashboard(db, source, next_day, scheduled=True, keys=['brkb_pb'], pause=lambda _: None)
    assert failed['results']['brkb_pb']['attempts'] == 3
    assert read_records(db)['dashboard']['publications']['brkb_pb'] == before
    after_failure = read_records(db)
    repeat = update_dashboard(db, source, next_day, scheduled=True, keys=['brkb_pb'], pause=lambda _: None)
    assert repeat['results']['brkb_pb']['status'] == 'already_attempted'
    assert read_records(db) == after_failure
    item = read_product(db, next_day)['assets'][1]['dashboard'][0]
    assert item['value'] == 1.504 and item['date'] == '2026-10-15' and item['status'] == 'stale'


def test_next_scheduled_session_publishes_new_pb_date(tmp_path):
    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    source = DashboardSources(tmp_path, futu_client=CapturedClient())
    update_dashboard(db, source, NOW, scheduled=True, keys=['brkb_pb'], pause=lambda _: None)
    next_day = datetime(2026, 10, 17, 12, tzinfo=UTC)
    class NextSession:
        def fetch(self, target):
            a,b,c = captures()
            c['data']['last_update_time'] = int(next_day.timestamp())
            c['data']['last_update_time_str'] = '2026-10-17 08:00:00'
            rows = c['data']['trend']['historical_items']
            rows.append({'time_str': '2026-10-16', 'value': 1.504})
            c['data']['trend']['valuation_percentile'] = (sum(row['value'] < 1.504 for row in rows)+1)/len(rows)*100
            return replay_opend(a,b,c,target,next_day)
    source.futu_client = NextSession()
    result = update_dashboard(db, source, next_day, scheduled=True, keys=['brkb_pb'], pause=lambda _: None)
    assert result['results']['brkb_pb']['status'] == 'complete'
    item = read_product(db, next_day)['assets'][1]['dashboard'][0]
    assert item['date'] == '2026-10-16'
    assert item['display_percentiles']['10']['method'] == 'provider_precomputed'
    assert len(read_records(db)['dashboard']['history']) == 2


def test_existing_http_publication_remains_readable_after_switch_and_cannot_be_republished(tmp_path, monkeypatch):
    from investment_assistant import source_admission

    class Legacy:
        def fetch(self, target):
            return parse_pb(*captures(), target, NOW)

    db = tmp_path / 'history.sqlite'
    initialize(db)
    legacy = DashboardSources(tmp_path, futu_client=Legacy())
    current, _ = source_admission.load_contract()
    previous = deepcopy(current)
    rule = previous['bindings']['dashboard/brkb_pb']
    del rule['expected']['transport']
    rule['implementation'] = {key: val for key, val in rule['implementation'].items() if key.startswith('futu_pb.py:')}
    key = 'futu_client.py:FutuClient.fetch'
    rule['implementation'][key] = source_admission.implementation_hash(key)
    with monkeypatch.context() as old_version:
        old_version.setattr(source_admission, 'load_contract', lambda: (previous, 'controlled-prior-contract'))
        assert update_dashboard(db, legacy, NOW, scheduled=False, keys=['brkb_pb'], pause=lambda _: None)['status'] == 'complete'
    saved = read_records(db)['dashboard']['publications']['brkb_pb']
    assert 'transport' not in saved and saved['source'] == 'futu'
    refused = update_dashboard(db, legacy, NOW, scheduled=False, keys=['brkb_pb'], pause=lambda _: None)['results']['brkb_pb']
    assert refused['status'] == 'failed' and 'transport' in refused['reason']
    assert read_records(db)['dashboard']['publications']['brkb_pb'] == saved
    metric = read_product(db, NOW)['assets'][1]['dashboard'][0]
    assert metric['value'] == 1.504 and metric['display_percentiles']['10']['method'] == 'provider_precomputed'
