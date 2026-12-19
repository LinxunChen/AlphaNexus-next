import hashlib
import json
from datetime import datetime, timedelta

from investment_assistant import tiingo_fx as fx
from investment_assistant.asset_catalog import DATASETS
from investment_assistant.dashboard_metrics import project_metric
from investment_assistant.dashboard_presentation import render_observation
from investment_assistant.dashboard_schedule import refresh_due
from investment_assistant.dashboard_store import _validate
from investment_assistant.display_refresh import validate_keys
from investment_assistant.quality import Audit, _dataset


def when(stamp):
    return datetime.fromisoformat(stamp)


def quote(target, through, captured, *, value=6.67065):
    days = fx.quote_days('2026-10-21', through)
    raw = json.dumps([{'ticker':'usdcny', 'date':d+'T00:00:00.000Z', 'close':value,
                       'open':value, 'high':value, 'low':value} for d in days])
    packet = fx.capture(target, reader=lambda url: {
        'url':url, 'http_status':200, 'received_at':captured.isoformat(), 'requested_at':captured.isoformat(),
        'raw_text':raw, 'raw_sha256':hashlib.sha256(raw.encode()).hexdigest()})
    return {**packet, 'key':fx.KEY, 'target':target, 'published_at':(captured+timedelta(seconds=5)).isoformat()}


def metric(packet, clock):
    return project_metric(fx.KEY, DATASETS[fx.KEY], packet, None,
                          {'closed_session':'2026-12-03','read_at':clock.isoformat()})


def test_only_gold_uses_new_reference_quote_and_utc_sessions():
    key, target = fx.KEY, '2026-12-04'
    assert DATASETS[key]['assets'] == ['518850']
    assert not DATASETS['DEXCHUS']['assets'] and not DATASETS['CFETS_USDCNY_1630']['assets']
    assert validate_keys([key]) == [key]
    now = when('2026-12-04T00:01:00+00:00')
    packet = quote(target, target, now)
    assert _validate(packet, DATASETS[key], target, now)['current_date'] == target
    item = metric(packet, now + timedelta(seconds=5))
    assert item['value'] == 6.67065 and item['date'] == target and item['status'] == 'current'
    days = fx.quote_days('2026-10-21', target)
    for n in (1, 5, 20):
        change = item['changes'][str(n)]
        assert change['value'] == 0 and change['start_date'] == days[-n-1] and change['end_date'] == target
    html = render_observation(item, reference=now.isoformat())
    assert '日度参考价' in html and '可随报价修订' in html and '6.67065' in html
    assert metric({**packet, 'subject':'USDCNH'}, now)['value'] is None
    assert metric({**packet, 'subject':'EURCNY'}, now)['value'] is None
    assert metric(packet, now - timedelta(seconds=1))['value'] is None
    assert metric(packet, now + timedelta(seconds=3))['value'] is None
    assert item['source_available_at'] is None and item['published_at'] == packet['published_at']


def test_late_quote_keeps_last_real_day_and_records_an_unfilled_gap():
    target = '2026-12-04'
    captured = when('2026-12-04T08:55:00+00:00')
    packet = quote(target, '2026-12-03', captured)
    item = metric(packet, captured + timedelta(minutes=1))
    assert item['date'] == '2026-12-03' and item['value'] == 6.67065
    assert item['freshness']['publication_state'] == 'scheduled_wait'
    for clock, expected in [(captured+timedelta(minutes=1),'wait'), (captured+timedelta(hours=2),'action')]:
        audit = Audit(target)
        _dataset(audit, fx.KEY, DATASETS[fx.KEY], packet, clock, mode='light')
        actual = {r['rule']: r for r in audit.checks}
        assert actual['raw_catchup']['status'] == expected
        assert actual['raw_catchup']['actual'] == '2026-12-03'
        assert actual['tiingo_delivery']['status'] == 'pass'
    malformed = {**packet, 'observations':[dict(row) for row in packet['observations']]}
    malformed['observations'][-1]['value'] += 1
    audit = Audit(target)
    _dataset(audit, fx.KEY, DATASETS[fx.KEY], malformed, captured+timedelta(minutes=1), mode='light')
    assert next(r for r in audit.checks if r['rule']=='tiingo_delivery')['status'] == 'action'


def test_bounded_pre_freeze_revision_probes_coalesce_across_restarts():
    target = '2026-12-04'
    captured = when('2026-12-04T00:00:00+00:00')
    current = quote(target, target, captured)
    runs = []
    assert not refresh_due(fx.KEY, target, captured-timedelta(seconds=1), runs, None)
    for minutes in (0, 535, 585, 720, 1455):
        clock = captured + timedelta(minutes=minutes)
        assert refresh_due(fx.KEY, target, clock, runs, current)
        runs.append({'started_at':clock.isoformat()})
        assert not refresh_due(fx.KEY, target, clock+timedelta(minutes=1), list(runs), current)
    assert not refresh_due(fx.KEY, target, captured+timedelta(days=2), runs, None)
    latest = {'started_at': (captured+timedelta(minutes=600)).isoformat()}
    assert not refresh_due(fx.KEY, target, captured+timedelta(minutes=610), [latest], current)
    assert fx.target_day(when('2026-12-05T10:00:00+00:00')) == target
    sunday = '2026-12-06'
    assert fx.target_day(fx.first_check(sunday)-timedelta(minutes=1)) == target
    assert fx.target_day(fx.first_check(sunday)) == sunday


def test_manual_refresh_distinguishes_missing_current_day_and_actual_intraday_revision(tmp_path, monkeypatch):
    from investment_assistant import dashboard_store
    from investment_assistant.display_refresh import enqueue_refresh, process_refresh_requests
    from investment_assistant.storage import initialize

    clock = when('2026-12-04T08:50:00+00:00')
    target = '2026-12-04'
    through, value = '2026-12-03', 6.66035

    class LocalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    class Source:
        datasets = {fx.KEY: DATASETS[fx.KEY]}

        def fetch(self, key, target):
            packet = quote(target, through, clock, value=value)
            for field in ('key', 'target', 'published_at'):
                packet.pop(field)
            return packet

    monkeypatch.setattr(dashboard_store, 'datetime', LocalClock)
    db = tmp_path/'runtime.sqlite'
    initialize(db)

    def run():
        enqueue_refresh(db, [fx.KEY], clock)
        return process_refresh_requests(db, Source, None, clock, pause=lambda _:None)['processed'][0]

    early = run()
    assert early['outcome'] == 'waiting_source' and early['observed_date'] == through
    clock += timedelta(minutes=5)
    through, value = target, 6.66901
    first = run()
    assert first['outcome'] == 'updated' and first['observed_date'] == target
    clock += timedelta(minutes=3)
    assert run()['outcome'] == 'unchanged'
    clock += timedelta(minutes=3)
    value = 6.67065
    assert run()['outcome'] == 'revised'
    clock += timedelta(minutes=3)
    through = '2026-12-03'
    assert run()['observed_date'] == target


def gold_macro_group(rate_day, dollar_day, fx_day, *, rate_source='us-treasury', fx_status='current'):
    from bs4 import BeautifulSoup

    from investment_assistant.dashboard_presentation import render_dashboard_groups

    captured = when('2026-12-05T05:27:00+00:00')
    item = metric(quote('2026-12-04', '2026-12-04', captured), captured + timedelta(seconds=5))
    fx_item = {**item, 'date': fx_day, 'status': fx_status}
    items = [
        {**item, 'key': key, 'source': source, 'label': DATASETS[key]['label'], 'date': day,
           'value': value, 'unit': unit, 'changes': {}, 'trend': []}
        for key, source, day, value, unit in [
            ('DFII10', rate_source, rate_day, 2.90, '%'),
            ('DX-Y.NYB', 'yahoo-chart', dollar_day, 100., '点'),
        ]
    ]
    rendered = render_dashboard_groups({'symbol': '518850', 'market': 'CN',
        'market_timing': {'read_at': captured.isoformat()}, 'dashboard': [*items, fx_item]})
    return BeautifulSoup(rendered, 'html.parser').select_one('.group.macro')


def test_same_macro_date_appears_once_in_heading_and_remains_in_fx_details():
    day = '2026-12-04'
    group = gold_macro_group(day, day, day)
    heading = group.select_one('h3 .group-date')
    assert heading.time['datetime'] == day and heading.time.text == '12-04'
    assert len(group.select('h3 time, article summary time')) == 1
    assert len(heading.select('[data-refresh-keys]')) == 1
    assert not group.select('article summary [data-refresh-keys]')
    assert [h4.get_text(' ', strip=True) for h4 in group.select('article summary h4')] == [
        '10年期实际利率 · 美国财政部 ⓘ', 'ICE美元指数 · Yahoo ⓘ', 'USD/CNY · Tiingo 日度参考价 ⓘ',
    ]
    fx_details = group.select_one(f'[data-dashboard-metric="{fx.KEY}"] details')
    assert not fx_details.has_attr('open') and '观察日期 ' + day in fx_details.select_one('.metric-notes').text
    assert fx_details.select_one('h4').find(string=True, recursive=False).strip() == 'USD/CNY · Tiingo 日度参考价'
    assert '越高人民币越弱' in fx_details.summary.text


def test_mixed_macro_dates_group_adopted_sources_and_keep_warning_on_affected_card():
    group = gold_macro_group('2026-12-04', '2026-12-04', '2025-12-31', rate_source='fred', fx_status='stale')
    assert group.select_one('h3 .group-date').get_text(' ', strip=True) == 'FRED、Yahoo 12-04 · Tiingo 2025-12-31'
    assert group.select_one('[data-dashboard-metric="DFII10"] h4').get_text(' ', strip=True) == '10年期实际利率 · FRED ⓘ'
    assert not group.select('article summary time')
    assert len(group.select('article summary [data-refresh-keys]')) == 3
    assert not group.select_one('h3 button')
    assert [e.text for e in group.select('article summary .metric-flag')] == ['更新延迟']
    assert group.select_one(f'[data-dashboard-metric="{fx.KEY}"] summary .metric-flag')


def test_missing_macro_date_has_no_shared_date_assigned_to_its_card():
    group = gold_macro_group('2026-12-04', '2026-12-04', None, fx_status='missing')
    assert group.select_one('h3 .group-date').get_text(' ', strip=True) == '美国财政部、Yahoo 12-04'
    fx_summary = group.select_one(f'[data-dashboard-metric="{fx.KEY}"] summary')
    assert not fx_summary.select('time') and '暂无日期' in fx_summary.text and '暂不可用' in fx_summary.text
    assert len(group.select('article summary [data-refresh-keys]')) == 3
