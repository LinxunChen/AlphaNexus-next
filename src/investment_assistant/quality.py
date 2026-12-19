"""Bounded, evidence-bound audits; never repair observations or accounts."""

import hashlib
import json
import math
import sqlite3
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from .asset_catalog import ASSETS, DATASETS
from .daily_scoring import UNITS
from .dashboard_metrics import expected_dates, project_metric, series_freshness
from .dashboard_store import read_dashboard
from .explanation import additive_explanation
from .market_clock import timing
from .pipeline import digest, reserved_qqqm_retry
from .quality_baselines import _recovered_baseline, observation_baseline_recoveries
from .quality_dimensions import DIMENSIONS, checked_dxy_quote_days, dimension, superseded_monitor
from .quality_rereads import Rereads, inspection_round, receipt_payloads, validate_receipts
from .quality_store import SCHEMA, input_fingerprint, save_report
from .score_effect_monitor import VERSION as EFFECT_MONITOR_VERSION
from .score_refresh import input_freshness
from .scoring import read_scores
from .source_calendars import (
    FRED_SERIES,
    completed_dxy_capture,
    dxy_expected_day,
    fred_coverage,
    fred_row_dates,
    source_day,
    source_target,
)
from .source_errors import failure_detail
from .source_revision_receipts import display_wait, expire_wait
from .source_release import (
    publication_wait,
    read_release_checks,
    refresh_release_checks,
    release_candidates,
    release_recheck_at,
    release_status,
    with_release_check,
)
from .storage import assert_symbol, connection, latest
from .technical import indicators

VERSION = 'six-assets-quality-v6'
SCORE_QUALITY_MONITOR_VERSION = 'active-score-history-monitor-v5'
DXY_ENDPOINT_EXPECTATION = 'Yahoo 报价日的期初和期末收盘点位，美国感恩节不计入这两个窗口，窗口内其他缺日单独保留'

PROTECTED = ('score_history_reconstructions', 'score_history_archives', 'observations', 'publications', 'raw_batches', 'dashboard_publications', 'score_records', 'score_snapshots', 'tracking_versions', 'tracking_inputs',
             'tracking_accounts', 'tracking_decisions', 'tracking_executions', 'tracking_events', 'score_effect_archives')


def protection(conn):
    result = {}
    for table in PROTECTED:
        if conn.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone():
            # rowid is stable in these append-only tables and identifies every retained row.
            result[table] = {str(row[0]): digest(tuple(row)[1:]) for row in conn.execute(f'SELECT rowid,* FROM {table}')}
    return result


class Audit:
    def __init__(self, target):
        self.target, self.checks = target, []

    def add(self, dataset, field, rule, status, actual=None, expected=None, *, assets=None, source=None, evidence=None, impact='展示/统计', period=None):
        key = digest([dataset, field, rule])
        target = period or self.target
        self.checks.append({'key': key, 'issue_id': digest([key, target, source]), 'dataset': dataset,
                            'field': field, 'rule': rule, 'status': status, 'actual': actual, 'expected': expected,
                            'assets': assets or [], 'source': source, 'target': target,
                            'impact': impact, 'evidence': evidence, 'evaluated_in_run': True, 'dimension': dimension(rule)})


def reread_basis(item):
    """Ignore fetch/release receipt timestamps; only a changed comparison input retries."""
    if not item:
        return None
    return digest({key: item.get(key) for key in
                   ('source', 'source_version', 'subject', 'unit', 'rows', 'observations')})


def pending_rereads(previous, saved, model_snapshot, required_series):
    """One automatic recheck per changed baseline, within the existing light run."""
    keys = set()
    for check in previous.get('checks', []):
        if check['rule'] != 'source_reread' or check.get('historical_source_followup'):
            continue
        if check['status'] not in {'action', 'unknown'} and not (
                check['status'] == 'wait' and (check.get('evidence') or {}).get('display_wait')):
            continue
        dataset = check['dataset']
        if dataset == 'model':
            if check['field'] not in required_series or not model_snapshot:
                continue
            key, basis = 'model:QQQM', digest(model_snapshot)
        else:
            key, basis = dataset, reread_basis(saved.get(dataset))
        if basis and basis != check.get('comparison_basis'):
            keys.add(key)
    return keys


def fred_rolled_prefix(key, current, fresh, old, new):
    """Only the documented three-year ICE prefix can roll out, never interior rows."""
    if (key != 'BAMLH0A0HYM2' or current.get('source') != 'fred' or fresh.get('source') != 'fred'
            or not old or not new or max(old) not in new):
        return set()
    window = fresh.get('source_window', {})
    captured = datetime.fromisoformat(fresh['collected_at']).astimezone(ZoneInfo('America/Chicago')).date()
    try:
        lower = captured.replace(year=captured.year - 3)
    except ValueError:
        lower = captured.replace(year=captured.year - 3, day=28)
    if (captured.isoformat() < '2026-04-01' or window.get('kind') != 'rolling'
            or window.get('years') != 3 or window.get('as_of') != captured.isoformat()
            or window.get('lower_bound_exclusive') != lower.isoformat()
            or window.get('policy_url') != 'https://fred.stlouisfed.org/series/BAMLH0A0HYM2'):
        return set()
    return {day for day in old.keys() - new.keys() if day <= lower.isoformat() and day < min(new)}


def _finite(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _endpoint_status(item, valid, saved, target, periods):
    dates = checked_dxy_quote_days(item, target, periods)
    if not dates:
        return 'action'
    if item.get('status') == 'unavailable' and item.get('value') is None:
        return 'unknown'
    captured = datetime.fromisoformat(saved['collected_at'])
    complete_through = min(target, saved.get('target') or target, source_target(captured, 'ICE_DXY_WEEKDAYS'))
    values = {r['date']: r['value'] for r in valid if dates[0] <= r['date'] <= complete_through}
    gaps = [day for day in dates if day not in values]
    endpoints = [day for day in (dates[0], dates[-1]) if day not in values]
    start, end = values.get(dates[0]), values.get(dates[-1])
    if ((item.get('start_value'), item.get('end_value')) != (start, end)
            or item.get('missing_dates') != gaps or item.get('missing_endpoint_dates') != endpoints
            or item.get('expected_observations') != len(dates) or item.get('observations') != len(dates) - len(gaps)):
        return 'action'
    if endpoints:
        return 'limit' if item['value'] is None and item.get('status') == 'incomplete_history' else 'action'
    if start is None or end is None or item.get('status') != 'available' or not _finite(item.get('value')) or not math.isclose(item['value'], end - start):
        return 'action'
    return 'limit' if gaps else 'pass'


def _dataset(audit, key, contract, saved, now, *, mode, brk_price=None, brk_window=None, qqqm_revision=None):
    assets = contract.get('assets', ['QQQM'])
    native = contract.get('calendar') in {'US_FED', 'ICE_DXY_WEEKDAYS'}
    if key == 'TIINGO_USDCNY_DAILY':
        from .tiingo_fx import target_day
        native = True
        target = target_day(now)
    else:
        target = source_target(now, contract['calendar']) if native else timing(now, contract['market'])['expected_session']
    if key == 'CFETS_USDCNY_1630':
        from .cfets_usdcny import target_session
        target = target_session(now)
    if key == 'DFII10':
        from .treasury_real_yield import real_yield_target
        target = real_yield_target(now)
    if native:
        start = (datetime.fromisoformat(target) - timedelta(days=14)).date().isoformat()
        grid = fred_row_dates(key, start, target) if key in FRED_SERIES else expected_dates(start, target, contract['calendar'])
        target = grid[-1] if grid else target
    def add(field, rule, status, actual=None, expected=None, evidence=None):
        if rule in {'finite_values', 'unique_order', 'history'}:
            rule += ':' + mode
        audit.add(key, field, rule, status, actual, expected, assets=assets,
                  source=saved.get('source') if saved else None, evidence=evidence,
                  period='source-time-evidence' if rule == 'provenance' and field == 'source_available_at' else target,
                  impact='行情/技术面及QQQM模型和账户' if key == 'price:QQQM' else '行情/技术面' if contract['kind'] == 'price' else '展示/统计')
    add('dataset', 'presence', 'pass' if saved else 'action', bool(saved), True)
    revision = (saved or {}).get('revision_assessment')
    if revision:
        status = 'action' if revision['classification'] == 'unexplained_revision' else 'limit' if revision['classification'] == 'precision' else 'pass'
        evidence = {'current_calculation_affected':revision.get('current_calculation_affected', True),
                    'dataset_revision':saved.get('revision')}
        if key == 'price:QQQM' and revision.get('qqqm_raw_close_review'):
            if qqqm_revision and qqqm_revision == revision['qqqm_raw_close_review']:
                status = 'pass'
                evidence['qqqm_raw_close_review'] = qqqm_revision
            else:
                status = 'action'
                evidence['current_calculation_affected'] = True
        add('history','source_revision',status,revision,'完整同源版本；复权变化有可核验依据',evidence)
    fields = ('kind', 'market', 'unit', 'subject', 'currency', 'symbol')
    for field in fields:
        expected = contract.get(field)
        if expected is not None:
            actual = saved.get(field) if saved else None
            if field == 'subject' and saved and contract['kind'] == 'price':
                actual = saved.get('subject', saved.get('symbol'))
            if field == 'unit' and saved and contract['kind'] == 'price':
                actual = saved.get('unit', saved.get('currency', '') + '/share')
            if field == 'kind' and key == 'price:QQQM' and saved:
                actual = 'price'  # Primary price publications predate the display kind field.
            add(field, 'identity', 'pass' if actual == expected else 'action', actual, expected)
    for field in ('source_version', 'collected_at', 'source_available_at'):
        value = saved.get(field) if saved else None
        status = 'pass' if value else 'unknown'
        if value and field.endswith('_at'):
            try:
                stamp = datetime.fromisoformat(value)
                status = 'pass' if stamp.tzinfo and stamp <= now else 'action'
            except (ValueError, TypeError):
                status = 'action'
        add(field, 'provenance', status, value, '真实来源版本/带时区取得时间；可用时刻未知须保留')
    rows = (saved or {}).get('rows' if contract['kind'] == 'price' else 'observations', [])
    selected = rows if mode == 'deep' else rows[-3:]
    dates = [r.get('date') for r in selected]
    valid_dates = all(isinstance(d, str) for d in dates) and dates == sorted(set(dates))
    if valid_dates:
        try:
            # Old raw captures may contain a Sunday tail. A newly completed
            # Friday close is also valid before the generic FRED cutoff.
            date_limit = max(source_day(now), target) if contract.get('calendar') == 'ICE_DXY_WEEKDAYS' else target
            valid_dates = all(datetime.fromisoformat(d).date().isoformat() == d and d <= date_limit for d in dates)
        except (ValueError, TypeError):
            valid_dates = False
    add('date', 'unique_order', 'pass' if selected and valid_dates else 'action', dates if not valid_dates else len(dates), '升序、唯一')
    if contract.get('calendar') == 'ICE_DXY_WEEKDAYS':
        rows = completed_dxy_capture(saved, target) if saved else []
        selected = rows if mode == 'deep' else rows[-3:]
        dates = [r['date'] for r in selected]
    value_fields = ('close', 'adj_close') if contract['kind'] == 'price' else ('value',)
    for field in value_fields:
        invalid = [r.get('date') for r in selected if not _finite(r.get(field)) or (contract['kind'] == 'price' and r[field] <= 0)]
        unknown_nulls = set()
        if contract['kind'] == 'series' and saved and saved.get('calendar') in {'US', 'CN'} and valid_dates and dates:
            session_dates = set(expected_dates(dates[0], dates[-1], saved['calendar']))
            normal_nulls = {r['date'] for r in selected if r.get(field) is None and r['date'] not in session_dates}
            invalid = [d for d in invalid if d not in normal_nulls]
        # Explicit FRED holiday nulls are checked against their own receipt below.
        if saved and saved.get('source') == 'fred' and key in FRED_SERIES:
            calendar_evidence = fred_coverage(saved)
            confirmed = calendar_evidence.get('scheduled_non_observation_dates', [])
            invalid = [d for d in invalid if d not in confirmed]
            unknown_nulls = {r['date'] for r in selected if r.get(field) is None and r['date'] not in confirmed}
        elif contract['kind'] == 'series' and saved and saved.get('calendar') not in {'US', 'CN'}:
            unknown_nulls = {r['date'] for r in selected if r.get(field) is None}
            if saved.get('calendar') == 'ICE_DXY_WEEKDAYS' and valid_dates:
                outside_frequency = {d for d in unknown_nulls if not dxy_expected_day(datetime.fromisoformat(d).date())}
                invalid = [d for d in invalid if d not in outside_frequency]
                unknown_nulls -= outside_frequency
        confirmed_invalid = [day for day in invalid if day not in unknown_nulls]
        state = 'action' if confirmed_invalid or not selected else 'unknown' if unknown_nulls else 'pass'
        accepted_gap = None
        if state == 'action' and contract.get('group') == 'valuation' and saved and invalid:
            metric = project_metric(key, contract, saved, None, {**timing(now, contract['market']), 'read_at': now.isoformat()})
            reference = metric['display_percentiles'].get('10', {})
            bad_rows = [r for r in selected if r['date'] in invalid]
            if (reference.get('method') == 'provider_precomputed' and reference.get('status') == 'incomplete_history'
                    and reference.get('coverage_fraction', 0) >= .995 and reference.get('verification', {}).get('matched')
                    and set(invalid).isdisjoint(r['date'] for r in rows[-3:])
                    and all(r.get(field) is None for r in bad_rows)
                    and set(invalid) <= set(reference.get('missing_dates', []))):
                state, accepted_gap = 'limit', reference.get('reason')
        add(field, 'finite_values', state, invalid, {'checked_rows': len(selected), 'mode': mode},
            {'unverified_null_dates': sorted(unknown_nulls), 'accepted_history_gap': accepted_gap,
             'reason': '缺值事实保留；未核验例行休市/有效观察发布依据' if unknown_nulls else accepted_gap})
    valid = [r for r in rows if _finite(r.get(value_fields[-1]))]
    day = valid[-1]['date'] if valid else None
    # Raw catch-up is deliberately separate from display allowance (H.10 included).
    if native and saved and valid:
        fresh = series_freshness(key, {**contract, 'publication_lag_sessions': 0}, saved, rows, target, now=now)
        caught = fresh['raw_market_current']
    else:
        caught = day is not None and day >= target
    state = 'pass' if caught else 'action'
    if not caught and saved and valid and contract.get('publication_lag_sessions'):
        allowance = series_freshness(key, contract, saved, rows, target, now=now)
        if allowance['current']:
            state = 'wait'
    release = None
    release_check = None
    if key in {'DX-Y.NYB', 'TIINGO_USDCNY_DAILY'} and saved and valid and fresh.get('publication_state') == 'scheduled_wait':
        state, release = 'wait', fresh['release_evidence']
    if key == 'DFII10' and saved and saved.get('source') == 'us-treasury' and valid:
        if fresh.get('publication_state') == 'conditional_session':
            state = 'wait'
            release = {'source':'us-treasury','status':'conditional_session','target':target,
                       'reason':'该日可能有特别报价，已按真实发布核对，保留原值并继续有限复核'}
        elif fresh.get('publication_state') == 'scheduled_wait':
            from .treasury_real_yield import real_yield_due
            state = 'wait'
            release = {'source':'us-treasury', 'status':'normal_publication_window',
                       'target':target, 'valid_until':(real_yield_due(target) + timedelta(hours=2)).isoformat()}
    if saved and saved.get('source') == 'fred':
        release = publication_wait(saved, key, now, day)
        release_check = release_status(saved, key, now, day)
        if release and not caught:
            state = 'wait'
        elif not caught and release_check and release_check['status'] == 'verification_due':
            state = 'unknown'
    add('observation_date', 'raw_catchup', state, day, target, release or release_check)
    if not saved or not valid:
        add('coverage', 'history', 'unknown', None, '应有来源日历覆盖')
        if contract.get('group') in {'valuation', 'sentiment'}:
            for years in ('5', '10'):
                add('percentile:' + years, 'window', 'unknown', None, '同口径日历年覆盖')
                if contract.get('group') == 'valuation':
                    add('provider_percentile:' + years, 'numeric_verification', 'unknown', None, '来源/对象/日期/窗口和本地数值核验')
        if contract.get('group') == 'macro':
            for periods in ('1', '5', '20'):
                expected = DXY_ENDPOINT_EXPECTATION if key == 'DX-Y.NYB' and periods in ('5', '20') else str(int(periods)+1) + '个有效来源观察'
                add('change:' + periods, 'observation_window', 'unknown', None, expected)
        return
    assert day is not None
    grid_start = rows[0]['date'] if mode == 'deep' else (selected[0]['date'] if selected else target)
    if saved.get('source') == 'fred' and key in FRED_SERIES:
        cov = fred_coverage(saved, grid_start, day)
        missing = cov.get('missing_dates', [])
        status = 'pass' if cov['complete'] else 'unknown' if cov['status'] == 'unknown_calendar' else 'limit' if mode == 'deep' else 'action'
    else:
        grid = expected_dates(grid_start, day, saved.get('calendar', contract['market']))
        if key == 'DFII10' and saved.get('source') == 'us-treasury':
            from .treasury_real_yield import quote_grid
            grid = quote_grid(grid_start, day, valid)
        missing = sorted(set(grid) - {r['date'] for r in valid})
        status = 'unknown' if not grid else 'limit' if missing and mode == 'deep' else 'action' if missing else 'pass'
    add('coverage', 'history', status, {'missing_dates': missing, 'checked_rows': len(selected), 'start': grid_start, 'end': day}, '本地全历史' if mode == 'deep' else '最近3个来源观察；源间缺行另查')
    if key == 'DFII10' and saved.get('source') == 'us-treasury':
        from .treasury_real_yield import verify
        try:
            primary = verify(saved)
        except (KeyError, ValueError, TypeError):
            primary = None
        add('10_year_real', 'treasury_delivery', 'pass' if primary else 'action', primary, '财政部正式清单和原始年表与采用值逐日一致')
        reference = saved.get('treasury_crosscheck') or {}
        add('10_year_real', 'same_series_crosscheck', 'pass' if reference.get('status') == 'matched' else 'unknown',
            reference, '美国财政部与FRED同日同期限的实际利率，保留核对截至日')
    if key == 'DX-Y.NYB':
        add('calendar', 'independent_basis', 'limit', 'ICE完整休市日历未核验', '保守工作日网格不证明独立日历')
    if key == 'TIINGO_USDCNY_DAILY':
        from .tiingo_fx import verify
        try:
            primary = verify(saved)
        except (ValueError, TypeError, KeyError):
            primary = None
        add('daily_reference', 'tiingo_delivery', 'pass' if primary else 'action', primary,
            'Tiingo 美元兑人民币日线原件及哈希与采用值一致；日内版本按收件时间留存')
    if (key == 'brkb_pb' and saved.get('transport') == 'opend' and day == target
            and saved.get('target') == target):
        from . import brk_close_evidence, brk_close_precision, factor_catalog

        if brk_price and (brk_price.get('target') != target or brk_price.get('source') != 'tiingo'):
            brk_price = None
        try:
            release = factor_catalog._release(now)
            if brk_close_precision.active(release):
                saved = brk_close_precision.verify_registered(release, saved, brk_price, target, now)
                saved = brk_close_precision.dated_window(release, saved, brk_window, brk_price, target, now)
            else:
                saved = brk_close_evidence.verified_pb(saved, brk_price, target, now)
        except (ValueError, KeyError, TypeError, IndexError, OSError) as exc:
            reason = str(exc)
            add('value', 'numeric_verification', 'action', {'reason': reason}, '同日收盘的市净率原件')
            saved = {**saved, 'provider_percentiles': {}, 'provider_percentile_error': reason}
        else:
            evidence = saved['close_evidence']
            add('value', 'numeric_verification', 'pass', valid[-1]['value'], '同日收盘的市净率原件', evidence)
            if evidence.get('five_year_error'):
                add('percentile:5', 'numeric_verification', 'action', {'reason': evidence['five_year_error']},
                    '同一份原件的完整五年交易日窗口')
    if contract['kind'] == 'series':
        metric = project_metric(key, contract, saved, None, {**timing(now, contract['market']), 'read_at': now.isoformat()})
        add('value', 'display_eligibility', 'pass' if metric['status'] == 'current' else 'unknown' if metric.get('freshness', {}).get('publication_state') == 'verification_due' else 'action', metric['status'], 'current', metric['reason'])
        for years, item in metric['percentiles'].items():
            add('percentile:' + years, 'window', 'pass' if item['status'] == 'available' else 'limit',
                {k: item.get(k) for k in ('value', 'status', 'samples', 'expected_samples', 'actual_start', 'missing_dates')}, '完整日历年；短历史不冒充')
        for years, item in metric['provider_percentiles'].items():
            add('provider_percentile:' + years, 'numeric_verification', 'action' if item['status'] == 'unverified' else 'pass' if item['status'] == 'available' else 'limit', item, '同对象/日期/原值/窗口并独立复算')
        if contract.get('group') == 'valuation':
            required = ('10',) if key == 'brkb_pb' else ('5', '10')
            for years in required:
                if years not in metric['provider_percentiles']:
                    detail = saved.get('provider_percentile_error') if key == 'brkb_pb' else None
                    add('provider_percentile:' + years, 'numeric_verification', 'action',
                        {'reason': detail} if detail else None, '供应商统计需取得并核验；本地回退不表示已取得')
        for periods, item in (metric.get('changes') or ({'1': metric['change']} if metric['change'] else {})).items():
            if key == 'DX-Y.NYB' and periods in ('5', '20'):
                status = _endpoint_status(item, valid, saved, target, int(periods))
                if (status == 'limit' and metric.get('freshness', {}).get('publication_state') == 'scheduled_wait'
                        and item.get('missing_dates') == [target] and item.get('missing_endpoint_dates') == [target]):
                    status = 'wait'
                expected = DXY_ENDPOINT_EXPECTATION
            else:
                status = 'pass' if item['status'] == 'available' else 'limit'
                expected = str(int(periods) + 1) + '个有效来源观察'
            add('change:' + periods, 'observation_window', status, item, expected)
    # No independent cross-source comparison is claimed by a same-source audit.
    add('dataset', 'independent_crosscheck', 'limit', '缺少已核验同语义独立来源', '无此依据不报告独立互校通过')


def _tiingo_history_verdict(asset, points, target):
    """Use the Web reader's verified report and independently check new daily points."""
    from collections import Counter

    from .market_clock import sessions
    from .score_check_display import NAMES

    display = asset['score_history'].get('four_check_display') or {}
    receipt = display.get('report_receipt') or {}
    cutoff = display.get('distribution_through')
    version = asset['tracking'].get('model_version')
    definition = asset['tracking'].get('model_definition_id')
    if (display.get('source') != 'report' or display.get('standard_id') != 'asset-score-quality-v8'
            or display.get('error') or not cutoff or not target or cutoff > target
            or not receipt.get('sha256') or not definition or receipt.get('model_definition_id') != definition
            or receipt.get('model_version') != version or receipt.get('asset') != asset['symbol']
            or (asset['score'].get('explanation') or {}).get('model_definition_id') != definition):
        return None
    checks = {key: (display.get('checks', {}).get(key) or {}).get('status') for key in NAMES}
    distribution = display.get('daily_distribution') or {}
    dated = [p for p in points if isinstance(p, dict) and isinstance(p.get('date'), str)]
    duplicates = sorted(day for day, count in Counter(p['date'] for p in dated).items() if count > 1)
    available = {p['date'] for p in dated if p.get('score') is not None}
    missing = sorted(set(display.get('missing_score_dates', [])) |
                     {day for day in sessions(cutoff, target) if day > cutoff and day not in available})
    status = 'unverified'
    if '不通过' in checks.values() or distribution.get('invalid_n', 0) or duplicates:
        status = 'failed'
    elif (all(v == '通过' for v in checks.values()) and not missing and distribution.get('end') == target
          and distribution.get('n', 0) > 0 and distribution.get('missing_n') == 0
          and not (distribution.get('concentration_review') or {}).get('review_triggered')):
        status = 'passed'
    return {'status': status, 'standard_id': display['standard_id'], 'receipt': receipt,
            'checks': checks, 'frozen_distribution_through': cutoff,
            'current_distribution': {**distribution, 'missing_dates': missing, 'duplicate_dates': duplicates}}


def _score_history_check(audit, asset):
    """Bind the historical verdict to the active curve, version and target on every inspection."""
    from .qqqm_rd_model import VERSION as rd_version
    from .qqqm_synthesis_model import VERSION as synthesis_version
    history = asset.get('score_history') or {}
    tracking = asset.get('tracking') or {}
    score = asset.get('score') or {}
    if asset['symbol']!='BRK-B' and not {synthesis_version,rd_version,'QQQM-RD-CAL-v2', 'QQQM-RD-CAL-v3'}&{tracking.get('model_version'), history.get('model_version'), score.get('model_version')}:
        return
    diagnostic = history.get('diagnostics') or {}
    points = history.get('points') or []
    target = asset['market_timing'].get('expected_session')
    if tracking.get('history_source') == 'tiingo':
        rule = 'score_quality_v8'
        quality = _tiingo_history_verdict(asset, points, target)
        contract: str | None = 'asset-score-quality-v8'
    else:
        rule = next(('score_quality_v' + v for v in ('8','7','6','5','3','2') if diagnostic.get('quality_v' + v)),
                    'score_quality_v2')
        quality = diagnostic.get(rule.removeprefix('score_'))
        contract = diagnostic.get('quality_contract')
    identity = (history.get('model_version') == tracking.get('model_version') == score.get('model_version')
                and bool(history.get('archive_id')) and bool(tracking.get('tracking_id')))
    current = bool(points and points[-1]['date'] == target)
    state = ('unknown' if history.get('display_review_error') or not identity or not quality else 'action' if quality['status'] == 'failed'
             else 'pass' if quality['status'] == 'passed' and current else 'unknown')
    audit.add(asset['symbol'], 'score_history', rule, state,
              {'quality': quality, 'model_version': history.get('model_version'),
               'model_definition_id':(score.get('explanation') or {}).get('model_definition_id'),
               'tracking_id': tracking.get('tracking_id'), 'archive_id': history.get('archive_id'),
               'start': points[0]['date'] if points else None, 'end': points[-1]['date'] if points else None,
               'target': target, 'version_binding': identity, 'current_coverage': current,
               'history_status': history.get('status'), 'reason': history.get('display_review_error') or history.get('reason'),
               'current_score_status': score.get('status'),
               'missing_dates': (quality or {}).get('current_distribution', {}).get('missing_dates', []),
               'display_review_failure': history.get('display_review_failure'),
               'original_observations': history.get('original_observations'),
               'reconstructions': history.get('reconstructions', []),
               'original_missing_dates': history.get('original_missing_dates', [])},
              {'contract': contract, 'required_status': 'passed',
               'scope': 'active model only; full history and every complete year; latest target included'},
              assets=[asset['symbol']], source=asset['symbol']+'分数质量', period=target,
              evidence={'monitor_version': SCORE_QUALITY_MONITOR_VERSION},
              impact='评分历史质量；异常复核，不自动调参或改写评分与账户')


def _model_checks(audit, product, scores, now, release_checks=None):
    asset = product['assets'][0]
    score = asset['score']
    from . import qqqm_models
    model = qqqm_models.for_version(score.get('model_version'))
    definition = model.algorithm_definition()
    required_series = model.REQUIRED_SERIES
    args = {'assets': ['QQQM'], 'impact': 'QQQM评分/拆解/账户', 'period': asset['market_timing'].get('expected_session')}
    from .notification_evidence import clean
    audit.add('QQQM', 'score', 'current_score', 'pass' if score['status'] == 'current' and not score.get('reason') else 'action',
              score.get('date'), asset['market_timing'].get('expected_session'),
              evidence={'score_status': score['status'], 'score_reason': clean(score.get('reason')),
                        'model_version': score.get('model_version')}, **args)
    decision = score.get('admission')
    if decision:
        audit.add('model', 'publication', 'publication_admission', 'pass' if decision['status'] == 'passed' else 'action',
                  decision, '通过当前必需质检才发布评分', **args)
    records = scores['records']
    record = next((r for r in records if r['id'] == (score.get('explanation') or {}).get('record_id')), None)
    snapshot: dict[str, Any] = next((r['payload'] for r in scores['snapshots'] if record and r['id'] == record['snapshot_id']), {})
    for key in sorted(required_series):
        item = snapshot.get('series', {}).get(key, {})
        rows = snapshot.get('prices', []) if key == 'adj_close' else item.get('observations', [])
        value_field = 'adj_close' if key == 'adj_close' else 'value'
        valid = bool(rows) and any(_finite(r.get(value_field)) for r in rows[-3:]) and all(
            _finite(r.get(value_field)) or (value_field == 'value' and r.get('value') is None) for r in rows[-3:])
        unit = item.get('unit') if key != 'adj_close' else 'USD/份' if rows else None
        audit.add('model', key, 'input_contract', 'pass' if valid and unit == UNITS[key] else 'action',
                  {'rows': len(rows), 'date': rows[-1]['date'] if rows else None, 'unit': unit}, UNITS[key], **args)
    factors = (score.get('explanation') or {}).get('factors', [])
    for factor_id, weight in definition['coefficients'].items():
        factor = next((f for f in factors if f['id'] == factor_id), None)
        valid = bool(factor and _finite(factor.get('subscore')) and _finite(factor.get('contribution'))
                 and factor.get('coefficient') == weight
                 and abs(factor['contribution'] - weight * (factor['subscore'] - 5)) < 1e-9)
        audit.add('model', factor_id, 'contribution', 'pass' if valid else 'action', factor, {'weight': weight}, **args)
    if score.get('model_version') == 'QQQM-EWPRICE-MACRO4-v1':
        macro: dict[str, Any] = next((f for f in factors if f['id'] == model.STATE), {})
        members = {f['id']: f for f in macro.get('components', [])}
        for key, weight in model.MACRO.items():
            member = members.get(key, {})
            valid = (_finite(member.get('subscore')) and member.get('coefficient') == weight
                     and _finite(member.get('centered_contribution'))
                     and abs(member['centered_contribution']-weight*(member['subscore']-5)) < 1e-9)
            audit.add('model', key, 'raw_component', 'pass' if valid else 'action', member,
                      {'weight': weight, 'role': 'inside macro clip and causal state'}, **args)
    if factors:
        total = min(10.0, max(0.0, 5 + sum(f.get('contribution', 0) for f in factors)))
        audit.add('model', 'score', 'contribution_sum', 'pass' if abs(total - score['value']) < 1e-8 else 'action', total, score['value'], **args)
    if snapshot.get('prices') and snapshot.get('series'):
        try:
            days = pd.DatetimeIndex([r['date'] for r in snapshot['prices']])
            inputs = {k: pd.Series({r['date']: r['value'] for r in item['observations']}, dtype=float)
                      for k, item in snapshot['series'].items()}
            for series in inputs.values():
                series.index = pd.DatetimeIndex(series.index)
            inputs['adj_close'] = pd.Series([r['adj_close'] for r in snapshot['prices']], index=days)
            if hasattr(model, 'bind_capture'):
                model.bind_capture(inputs, snapshot, score['date'])
            mapped = qqqm_models.map_inputs(model, inputs, days)
            expected_factors = additive_explanation({}, qqqm_models.explain(model, inputs, days, mapped, score['date']))['factors']
            for expected in expected_factors:
                actual = next((f for f in factors if f['id'] == expected['id']), None)
                matches = actual is not None and all(abs(actual[k]-expected[k]) < 1e-8 for k in ('subscore', 'coefficient', 'contribution'))
                audit.add('model', expected['id'], 'snapshot_recompute', 'pass' if matches else 'action', actual,
                          {k: expected[k] for k in ('subscore', 'coefficient', 'contribution')}, evidence={'snapshot_id': record['snapshot_id'] if record else None}, **args)
                for member in expected.get('components', []):
                    actual_member = next((c for c in (actual or {}).get('components', []) if c['id'] == member['id']), None)
                    matches = actual_member is not None and all(abs(actual_member[k]-member[k]) < 1e-8 for k in ('subscore', 'coefficient', 'centered_contribution'))
                    audit.add('model', member['id'], 'snapshot_recompute', 'pass' if matches else 'action', actual_member,
                              member, evidence={'snapshot_id': record['snapshot_id'] if record else None}, **args)
        except (ValueError, KeyError, TypeError, IndexError):
            audit.add('model', 'factors', 'snapshot_recompute', 'unknown', '绑定原始输入无法复算；原记录保留', **args)
    usage = score.get('input_usage', {})
    audit.add('model', 'mapping', 'lag_carry', 'unknown' if usage.get('unknown', True) else 'pass', usage, definition['mapping']['lag'], **args)
    if snapshot.get('series') and score.get('date'):
        attempts = [r['payload'] for r in scores['attempts'] if r['target'] == score['date'] and r['payload'].get('input_refresh')]
        refresh = attempts[-1]['input_refresh'] if attempts else input_freshness(snapshot, score['date'], now=now)
        for key, item in refresh['series'].items():
            if key not in required_series:
                continue
            release_item = with_release_check({'release_evidence': item.get('release_evidence'),
                                              'observations': [{'date': item['date'], 'value': item.get('value')}]}, key, release_checks or {})
            release = publication_wait(release_item, key, now, item['date'])
            state = release_status(release_item, key, now, item['date'])
            raw_current = item['date'] is not None and item['date'] >= item['expected_date']
            audit.add('model', key, 'raw_catchup', 'pass' if raw_current else 'wait' if release else 'unknown' if state and state['status'] == 'verification_due' else 'action', item['date'], item['expected_date'], evidence={**{k: refresh.get(k) for k in ('checked_at', 'data_revision')}, **({'release_evidence': release} if release else {'release_verification': state} if state else {})}, **{**args, 'impact': '原始来源更新；当期评分资格单独判断'})
    for asset in product['assets']:
        for item in asset['technical']:
            audit.add('technical:' + asset['symbol'], item['key'], 'technical_window',
                      'pass' if item['status'] == 'available' else 'limit' if item['status'] in {'no_completed_cycle', 'insufficient_history'} else 'action',
                      item, '自身行情MA60/MA250/前高/最近≥5%完成周期/Wilder RSI14', assets=[asset['symbol']], impact='技术面', period=asset['market_timing'].get('expected_session'))
    for scenario in product['assets'][0]['tracking'].get('scenarios', []):
        point = scenario['points'][-1] if scenario['points'] else None
        audit.add('account', str(scenario['friction']) + ':' + scenario['strategy'], 'latest_observation',
                  _account_observation_state(point, product['assets'][0]['market_timing'].get('expected_session')),
                  point, product['assets'][0]['market_timing'].get('expected_session'), **args)


def _account_observation_state(point, target):
    nav = point.get('nav') if point else None
    valid = (point and point.get('date') == target and point.get('gap') is None
             and point.get('cash_valid', True) and nav is not None and type(nav) in (int, float)
             and math.isfinite(nav) and nav >= 0)
    return 'pass' if valid else 'action'


def _current_calculation_affected(key, contract, before, fresh, now, *, required_series=None):
    # Conservatively retain current impact for QQQM model inputs. Other
    # historical revisions are scoped to history only after recomputing the
    # displayed current values/windows with the fresh source, without saving.
    if key == 'price:QQQM':
        return True  # actual price/settlement history is independently protected
    dependencies = {'ndx_pe': {'pe_ratio','pe_percentile_5y'}, 'ndx_pb': {'pb_ratio'}, 'T10YIE': {'T10YIE'}}
    if key in dependencies and (required_series is None or dependencies[key].intersection(required_series)):
        return True
    if contract['kind'] == 'price':
        return indicators(before['rows'], before['history_start'], symbol=contract['symbol'], market=contract['market']) != indicators(
            fresh['rows'], before['history_start'], symbol=contract['symbol'], market=contract['market'])
    clock = {**timing(now, contract['market']), 'read_at': now.isoformat()}
    old, new = (project_metric(key, contract, value, None, clock) for value in (before, fresh))
    fields = ('value', 'date', 'percentiles', 'display_percentiles', 'provider_percentiles', 'changes', 'change', 'trend')
    if any(old.get(field) != new.get(field) for field in fields):
        return True
    if key in dependencies:
        from .factor_catalog import eligible_fields
        from .factor_catalog_values import _metric_values
        expected = clock['expected_session']
        for rule in eligible_fields(now, 'QQQM', 'AI评分'):
            if rule['card'] != key:
                continue
            if (before.get('source'),before.get('source_version')) != (rule['source'],rule['source_version']):
                return True
            if _metric_values(rule,before,key,expected,now,{key:old}) != _metric_values(rule,fresh,key,expected,now,{key:new}):
                return True
    return False


def _inspection_worker(path, cutoff):
    """Capture the operating worker at the inspection clock, independently of the frozen market image."""
    from .worker_liveness import independent_heartbeat

    empty = {'status': 'unverified', 'latest': None, 'heartbeat_at': None, 'progress': None}
    try:
        with connection(path, readonly=True) as conn:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('runtime_ticks','runtime_progress','runtime_liveness')")}
            if 'runtime_ticks' not in tables:
                return empty
            # SQLite julianday rounds to milliseconds. Check the exact instant before accepting a row.
            ticks = conn.execute("""SELECT id,pid,started_at,finished_at,mode,status,target,NULL AS payload
                FROM runtime_ticks WHERE mode='scheduled' AND julianday(started_at)<=julianday(?)
                ORDER BY rowid DESC""", (cutoff.isoformat(),))
            tick = next((dict(r) for r in ticks if datetime.fromisoformat(r['started_at']) <= cutoff), None)
            if tick is None:
                return {**empty, 'status':'overdue'}
            tick['target'] = json.loads(tick['target'])
            start = datetime.fromisoformat(tick['started_at'])
            end = datetime.fromisoformat(tick['finished_at']) if tick['finished_at'] else None
            if end is not None and end > cutoff:
                tick.update(finished_at=None, status='running')
                end = None
            last_seen = end or start
            heartbeat = progress = None
            if tick['status'] == 'running':
                if 'runtime_progress' in tables:
                    r = conn.execute('SELECT checked_at,stage FROM runtime_progress WHERE tick_id=?',
                                     (tick['id'],)).fetchone()
                    if r and start <= datetime.fromisoformat(r[0]) <= cutoff:
                        progress = dict(r)
                        last_seen = max(last_seen, datetime.fromisoformat(r[0]))
                beats = [independent_heartbeat(path, tick['pid'], cutoff)]
                if 'runtime_liveness' in tables:
                    r = conn.execute('SELECT checked_at FROM runtime_liveness WHERE pid=?', (tick['pid'],)).fetchone()
                    if r:
                        beats.append(r[0])
                beats = [datetime.fromisoformat(b) for b in beats if b]
                seen = max((b for b in beats if start <= b <= cutoff), default=None)
                if seen is not None:
                    heartbeat = seen.isoformat()
                    last_seen = max(last_seen, seen)
            status = 'overdue' if cutoff-last_seen > timedelta(minutes=10) else tick['status']
            return dict(status=status, latest=tick, heartbeat_at=heartbeat, progress=progress)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return empty


def run_quality(path: Path, now: datetime, *, mode='light', source=None, price_source=None, model_source=None, scheduled=False, clock=None, reread_keys=None, resume_rereads=False, weekly_request=None) -> dict:
    from .quality_checkpoint_recovery import execution_lock
    from .quality_permission_followup import scheduled_request

    if mode == 'light' and scheduled and weekly_request is None:
        weekly_request = scheduled_request(path, now)
        if weekly_request:
            reread_keys = weekly_request['reread_keys']
    args = dict(mode=mode,source=source,price_source=price_source,model_source=model_source,scheduled=scheduled,
                clock=clock,reread_keys=reread_keys,resume_rereads=resume_rereads,weekly_request=weekly_request)
    if not weekly_request or not weekly_request.get('recovered_publications'):
        return _run_quality(path,now,**args)
    with execution_lock(path,weekly_request['attempt_id']) as acquired:
        if not acquired:
            return {'status':'writer_busy','claim':'not_acquired','mode':mode}
        return _run_quality(path,now,**args)


def _run_quality(path: Path, now: datetime, *, mode='light', source=None, price_source=None, model_source=None, scheduled=False, clock=None, reread_keys=None, resume_rereads=False, weekly_request=None) -> dict:
    """Capture a consistent snapshot, audit it, atomically publish report + events.

    Deep source rereads are evidence only. They cannot publish observations,
    change scores, or modify any tracking record.
    """
    if now.tzinfo is None or mode not in {'light', 'deep'}:
        raise ValueError('aware audit time and light/deep mode required')
    path = Path(path).resolve(strict=True)
    baseline_status = None
    if mode == 'deep':
        if scheduled:
            from .x0599_runtime import reserved_berkshire_retry
            gate = getattr(price_source, 'yahoo_cooldown', None)
            price_retry = reserved_qqqm_retry(path, now, gate) or reserved_berkshire_retry(path, now, gate)
            if price_retry:
                return {'status': 'waiting_for_us_price_retry', 'mode': mode, **price_retry}
        from .runtime import deep_baseline_status, deep_can_start
        baseline_status = deep_baseline_status(path, now)
        if scheduled and not deep_can_start(path, now):
            return {'status': 'waiting_for_baseline', 'mode': mode, 'baseline': baseline_status}
    started_at = now
    historical = bool(weekly_request and weekly_request.get('recovered_publications'))
    run_id = weekly_request['attempt_id'] if weekly_request else str(uuid.uuid4())
    resume = (weekly_request or {}).get('resume_claim')
    if resume:
        started_at = datetime.fromisoformat(resume['started_at'])
    target = resume['target'] if resume else now.date().isoformat()
    from .weekly_inspection import UnclaimedWriterBusy
    try:
        with connection(path) as conn:
            assert_symbol(conn, 'QQQM')
            from .qqqm_models import active_version, for_version
            model_version = active_version(conn, now) or 'QQQM-R006-v1'
            model = for_version(model_version)
            definition = model.algorithm_definition()
            required_series = model.REQUIRED_SERIES
            try:
                conn.executescript(SCHEMA)
                conn.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError as exc:
                if weekly_request is None or (getattr(exc, 'sqlite_errorcode', 0) & 255) not in {
                        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise
                raise UnclaimedWriterBusy from exc
            if weekly_request is not None:
                from .weekly_inspection import check_claim
                blocked = check_claim(conn, weekly_request, now, owns_lock=historical)
                if blocked:
                    if blocked == 'writer_busy':
                        raise UnclaimedWriterBusy
                    return {'status': blocked, 'mode': mode}
            from .inspection_failure import retry_basis, retry_receipt, retry_wait
            failure_basis = retry_basis(conn)
            release_checks = read_release_checks(conn)
            release_due = None
            if scheduled and not historical:
                previous = conn.execute('SELECT payload FROM quality_reports WHERE mode=? ORDER BY rowid DESC LIMIT 1', (mode,)).fetchone()
                # New revisions trigger rechecks; unchanged state has a 6-hour ceiling.
                old_report = json.loads(previous[0]) if previous else {}
                deferred = retry_wait(old_report, failure_basis, now)
                if deferred:
                    return {'status': 'waiting_for_inspection_retry', 'mode': mode, 'execution_status': 'failed',
                            'failure': old_report['failure'], 'failure_retry': deferred}
                if (old_report.get('failure') or {}).get('classification') == 'disk_space':
                    from .inspection_failure import snapshot_space
                    space = snapshot_space(path)
                    if space['free_bytes'] < space['required_bytes']:
                        return {'status': 'waiting_for_disk_space', 'mode': mode, 'execution_status': 'failed',
                                'failure': {**old_report['failure'], **space}}
                minimum = timedelta(hours=6 if mode == 'light' else 1)
                recheck = old_report.get('release_recheck_at')
                expires = (old_report.get('daily_health') or {}).get('valid_until')
                if (old_report.get('input_fingerprint') == input_fingerprint(conn)
                        and old_report.get('version') == VERSION
                        and old_report.get('score_quality_monitor_version') == SCORE_QUALITY_MONITOR_VERSION
                        and old_report.get('score_effect_monitor_version') == EFFECT_MONITOR_VERSION
                        and now - datetime.fromisoformat(old_report['finished_at']) < minimum
                        and not (expires and now >= datetime.fromisoformat(expires))
                        and not (recheck and now >= datetime.fromisoformat(recheck))):
                    return {'status': 'already_checked', 'mode': mode}
            if weekly_request is None:
                conn.execute("UPDATE runs SET status='interrupted',reason='writer lease expired' WHERE status='running' AND started_at<?", ((now-timedelta(minutes=10)).isoformat(),))
            try:
                if resume:
                    from .quality_checkpoint_recovery import original_writer
                    original_writer(path,resume,preserve=True)
                    # The shared writer's ten-minute lease starts at the reconstruction,
                    # while the source receipts stay bound to their original acquisition.
                    conn.execute("UPDATE runs SET status='running',started_at=?,finished_at=NULL WHERE id=? AND status IN ('running','interrupted','failed')",
                                 (now.isoformat(),run_id))
                else:
                    conn.execute("INSERT INTO runs(id,target,started_at,status,mode) VALUES (?,?,?,'running',?)",
                                 (run_id, target, now.isoformat(), 'quality_' + mode))
            except sqlite3.IntegrityError:
                return {'status': 'busy', 'mode': mode}
    except UnclaimedWriterBusy:
        return {'status': 'writer_busy', 'claim': 'not_acquired', 'mode': mode}
    snapshot_dir = path.parent / 'quality-snapshots'
    snapshot_dir.mkdir(exist_ok=True)
    from time import perf_counter

    from .inspection_progress import mark

    stage = None
    stage_started = perf_counter()
    stage_seconds: dict[str, float] = {}

    def progress(next_stage):
        nonlocal stage, stage_started
        stamp = perf_counter()
        if stage is not None:
            stage_seconds[stage] = round(stamp - stage_started, 3)
        stage, stage_started = next_stage, stamp
        mark(path, run_id, stage, datetime.now(UTC))

    from . import factor_weekly
    factor_due = mode == 'deep' and factor_weekly.required(started_at)
    if factor_due:
        # Source rereads and the existing weekly writer proceed independently of the read-only factor scan.
        factor_weekly.start_inspection(path, started_at, run_id)
    progress('snapshot_copy')
    try:
        # SQLite backup takes one coherent WAL-aware image; every calculation below reads it.
        with tempfile.TemporaryDirectory(dir=snapshot_dir) as directory:
            copy_path = Path(directory) / 'snapshot.sqlite'
            from .inspection_failure import copy_snapshot
            copy_snapshot(path, copy_path)
            snapshot_checked_at = max(now, (clock or (lambda: datetime.now(UTC)))())
            # Take the operational receipt before slow snapshot decoding and outside the projection cache.
            worker_at_snapshot = _inspection_worker(path, snapshot_checked_at)
            progress('snapshot_read')
            with connection(copy_path, readonly=True) as conn:
                saved = {'price:QQQM': latest(conn), **read_dashboard(conn)['publications']}
                from .price_revisions import checked_qqqm_revision
                try:
                    qqqm_revision = checked_qqqm_revision(conn, saved['price:QQQM'])
                except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
                    qqqm_revision = None
                from . import brk_close_precision, factor_catalog
                brk_window = brk_close_precision.earlier_window(copy_path, saved.get('brkb_pb'), now, factor_catalog._release(now))
                scores = read_scores(conn)
                fingerprint = input_fingerprint(conn)
                protected = protection(conn)
                prior = conn.execute('SELECT payload FROM quality_reports ORDER BY rowid DESC LIMIT 1').fetchone()
                previous = json.loads(prior[0]) if prior else {}
                observer_recoveries = observation_baseline_recoveries(conn, previous.get('checks', []), now)
                prior_deep = conn.execute("SELECT payload FROM quality_reports WHERE mode='deep' ORDER BY rowid DESC LIMIT 1").fetchone()
                from .inspection_recovery import verified_gap_recoveries
                prior_recoveries = verified_gap_recoveries(conn, snapshot_checked_at, primary=path)
                from .runtime_activity import activity_for_gap
                observed_intervals = {}
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_gaps'").fetchone():
                    for gap_row in conn.execute('SELECT payload FROM runtime_gaps ORDER BY rowid DESC LIMIT 30'):
                        candidate_gap = json.loads(gap_row[0])
                        activity = activity_for_gap(conn, candidate_gap, primary=path)
                        if activity:
                            observed_intervals[candidate_gap['id']] = activity

            progress('source_release')
            candidates = release_candidates(saved, scores, required_series=required_series)
            if not DATASETS['DEXCHUS']['assets']:
                candidates.pop('DEXCHUS', None)
            previous_release_checks = json.loads(prior[0]).get('release_checks', {}) if prior else {}
            targeted = weekly_request is not None and mode == 'light'
            release_checks = (previous_release_checks if targeted else
                              refresh_release_checks(candidates, previous_release_checks, now, source, clock=clock))
            now = max([now, *(datetime.fromisoformat(r['checked_at']) for r in release_checks.values() if r.get('checked_at'))])
            release_due = release_recheck_at(candidates, release_checks, now)
            saved = {key: with_release_check(item, key, release_checks) if item else item for key, item in saved.items()}
            from .product import read_product
            progress('product_projection')
            projection_error = None
            try:
                from .web_read_cache import projected_reads
                with projected_reads(path, copy_path):
                    product = read_product(copy_path, now, include_overview=False, include_evidence=False)
                # Inspect data, scores and accounts without rebuilding the UI's
                # entire historical issue timeline inside every inspection.
                from .runtime import read_runtime
                with connection(copy_path, readonly=True) as runtime_conn:
                    product['data_overview']['runtime'] = read_runtime(runtime_conn, snapshot_checked_at, include_payloads=False)
            except (ValueError, TypeError, KeyError, IndexError, ZeroDivisionError):
                product, projection_error = None, '保存数据无法生成完整产品投影；逐数据集核验继续'
            from .tracking_metric_audit import ROOT, inspect, monitor_checks, rendered, served_pages
            prior_metrics = json.loads(prior[0]).get('tracking_metric_monitor', {}) if prior else {}
            tracking_metrics = prior_metrics
            if product:
                progress('tracking_metric_pages')
                deployed = path.resolve() == (ROOT / 'data/runtime.sqlite').resolve()
                page = served_pages('http://127.0.0.1:8767') if deployed else rendered
                tracking_metrics = inspect(product, copy_path, previous=prior_metrics, page=page, require_active=deployed)
        progress('dataset_checks')
        audit = Audit(target)
        external = {}
        if product:
            monitor_checks(audit, tracking_metrics, prior_metrics)
        model_target = timing(now)['expected_session']
        model_record = next((r for r in reversed(scores['records'])
                             if r['date'] == model_target and r['model_version'] == model_version), None)
        model_baseline: dict[str, Any] = next((r['payload'] for r in scores['snapshots']
                               if model_record and r['id'] == model_record['snapshot_id']), {})
        effective_rereads = set(reread_keys or [])
        if not targeted:
            effective_rereads |= pending_rereads(previous, saved, model_baseline, required_series)
        contracts = {'price:QQQM': {**ASSETS[0], 'kind': 'price', 'assets': ['QQQM'], 'subject': 'QQQM', 'unit': 'USD/share'},
                     **{key: spec for key, spec in DATASETS.items() if spec.get('assets')}}
        effective_rereads.intersection_update({*contracts, 'model'})
        source_scope = {
            'planned': sorted([*contracts, 'model'] if mode == 'deep' else effective_rereads),
            'excluded': {key: '无当前展示消费者，保留其他用途及历史记录'
                         for key, spec in DATASETS.items() if not spec.get('assets')},
        }
        # Recalculate all checks from this run's coherent saved snapshot. Only
        # accepted source responses with the exact scope may skip another HTTP read.
        from .quality_checkpoint_recovery import SavedResponses
        rereads: SavedResponses | Rereads | None = None
        if mode == 'deep' or targeted:
            implementation = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(__file__).parent.glob('*.py')}
            implementation_id = digest([VERSION, implementation, contracts, definition])
            previous_deep = json.loads(prior_deep[0]) if prior_deep else {}
            if resume:
                from .quality_checkpoint_recovery import checkpoint_round
                round_info, context, states = checkpoint_round(path,weekly_request,started_at,
                    since=datetime.fromisoformat(previous_deep['finished_at']),now=now)
                round_id, implementation_id = round_info['round_id'],round_info['implementation']
                rereads = SavedResponses(context,states)
            else:
                round_id = inspection_round(path.parent/'quality-rereads', implementation_id, run_id, started_at,
                                            resume=resume_rereads, previous=previous_deep)
                rereads = Rereads(path.parent/'quality-rereads', digest([implementation_id, round_id]),
                                  run_id, started_at, clock=clock,
                                  comparison_bases=weekly_request['comparison_bases'] if targeted else None)
        historical_inputs, historical_links = {}, {}
        if historical:
            from .quality_permission_followup import original_inputs
            historical_inputs, historical_links = original_inputs(path, previous_deep, weekly_request, digest(definition))
        for key, contract in contracts.items():
            if not contract.get('assets'):
                continue
            try:
                _dataset(audit, key, contract, saved.get(key), now, mode=mode, brk_price=saved.get('price:BRK-B'),
                         brk_window=brk_window, qqqm_revision=qqqm_revision)
            except (ValueError, TypeError, KeyError, IndexError, ZeroDivisionError):
                audit.add(key, 'dataset', 'evaluation', 'unknown', '字段结构不合格，未完成该数据集计算', assets=contract['assets'])
            if mode == 'deep' or key in effective_rereads:
                current = historical_inputs.get(key) or saved.get(key)
                comparison_target = ((current.get('target') or (current.get('rows') or [{}])[-1].get('date')) if current else None) or timing(now, contract['market'])['expected_session']
                try:
                    if current is None:
                        raise ValueError('no saved comparison dataset')
                    expected = current['target'] if 'target' in current else current['rows'][-1]['date']
                    def retrieve(key=key, current=current, expected=expected):
                        if key == 'DFII10' and current.get('source') == 'fred' and hasattr(source, '_fred'):
                            return source._fred(key, expected)  # Recheck the source used by the frozen publication.
                        return (price_source.fetch(current['history_start'], expected) if key == 'price:QQQM' and price_source else
                                getattr(source, 'fetch_for_audit', source.fetch)(key, expected) if key != 'price:QQQM' and source else None)
                    fresh = rereads.fetch(key, digest([reread_basis(current), expected]), retrieve) if rereads else retrieve()
                    if fresh is None:
                        raise ValueError('source reread not configured')
                    if key == 'DFII10' and fresh.get('source') != current.get('source'):
                        raise ValueError('独立重读未获得原发布的实际利率来源')
                    if key in historical_inputs:
                        from .quality_permission_followup import index_rows
                        index_rows(key, fresh, current)
                    external[key] = fresh
                    rows = fresh if isinstance(fresh, list) else fresh.get('rows' if contract['kind'] == 'price' else 'observations', [])
                    old_rows = current['rows' if contract['kind'] == 'price' else 'observations']
                    if contract.get('calendar') == 'ICE_DXY_WEEKDAYS':
                        cutoff = source_target(now, contract['calendar'])
                        rows = completed_dxy_capture(fresh, cutoff)
                        old_rows = completed_dxy_capture(current, cutoff)
                    fields = ('close', 'adj_close') if contract['kind'] == 'price' else ('value',)
                    old = {r['date']: r for r in old_rows}
                    new = {r['date']: r for r in rows}
                    retained_only = []
                    if key == 'TIINGO_USDCNY_DAILY':
                        from .tiingo_fx import verify
                        verify(current)
                        verify(fresh)
                    if key == 'CFETS_USDCNY_1630':
                        from .cfets_usdcny import verify as verify_cfets
                        verify_cfets(fresh)
                        verify_cfets(current)
                        if set(new) != {expected} or expected not in old:
                            raise ValueError('CFETS fresh response does not cover the compared day')
                        retained_only = sorted(set(old) - {expected})
                    missing = sorted(set(old) - set(new) - set(retained_only))
                    changed, precision = [], []
                    max_delta = 0.0
                    for day in sorted(old.keys() & new.keys()):
                        for field in fields:
                            before, after = old[day].get(field), new[day].get(field)
                            if before == after:
                                continue
                            if (field == 'adj_close' and current['source'] == 'yfinance' and _finite(before) and _finite(after)
                                    and math.isclose(before, after, rel_tol=1e-6, abs_tol=1e-8)):
                                precision.append(day)
                                max_delta = max(max_delta, abs(after-before))
                            else:
                                changed.append(day)
                    window = fresh.get('source_window', {}) if isinstance(fresh, dict) else {}
                    intraday_revisions = []
                    if key == 'TIINGO_USDCNY_DAILY':
                        captured_day = datetime.fromisoformat(current['collected_at']).astimezone(UTC).date().isoformat()
                        if captured_day == max(old) and captured_day in changed:
                            intraday_revisions = [captured_day]
                            changed = [d for d in changed if d != captured_day]
                    verified_window = False
                    if (isinstance(fresh, dict) and current['source'] == fresh.get('source') == 'futu'
                            and fresh.get('source_version') == 'quote-valuation-pb-year10-v1'
                            and window.get('kind') == 'rolling' and window.get('years') == 10):
                        ny_day = datetime.fromisoformat(fresh['collected_at']).astimezone(ZoneInfo('America/New_York')).date()
                        try:
                            lower = ny_day.replace(year=ny_day.year-10)
                        except ValueError:
                            lower = ny_day.replace(year=ny_day.year-10, day=28)
                        verified_window = window.get('lower_bound_exclusive') == lower.isoformat() and max(old) in new
                    rolled = [d for d in missing if verified_window and d <= window['lower_bound_exclusive']]
                    if isinstance(fresh, dict):
                        rolled = sorted(set(rolled) | fred_rolled_prefix(key, current, fresh, old, new))
                    missing = [d for d in missing if d not in rolled]
                    impact_evidence = None
                    if (changed or missing) and key in historical_inputs:
                        from .quality_permission_followup import revision_impact
                        impact_evidence = revision_impact(key, saved.get(key), current, new, changed, missing)
                    elif (changed or missing) and isinstance(fresh, dict):
                        try:
                            affected = _current_calculation_affected(key, contract, current, {**current, **fresh}, now, required_series=required_series)
                            impact_evidence = {'current_calculation_affected': affected}
                        except (ValueError, KeyError, TypeError, IndexError, ZeroDivisionError):
                            impact_evidence = {'current_calculation_affected': True, 'reason': '当前影响未能完整复核，保守提醒；已确认修订事实不降级'}
                    from .source_revision_receipts import verified_history_only
                    history_only = (impact_evidence is not None and key not in historical_inputs and isinstance(fresh,dict) and
                                    verified_history_only(key,current,fresh,changed,missing,
                                        (impact_evidence or {}).get('current_calculation_affected'),
                                        getattr(source,'cache_dir',None)))
                    if history_only and impact_evidence is not None:
                        impact_evidence.update(verified_history_only=True,
                            current_publication_id=current.get('run_id'), published_target=expected,
                            current_model_version=model_version, required_series=sorted(required_series))
                    state = 'limit' if history_only else 'action' if changed or missing else 'limit' if precision or rolled else 'pass'
                    if state == 'action' and key not in historical_inputs and isinstance(fresh, dict):
                        checked_at = (clock or (lambda: datetime.now(UTC)))()
                        pending = display_wait(key, current, fresh, changed, missing, checked_at)
                        if pending:
                            impact_evidence = {**(impact_evidence or {}), 'display_wait': pending}
                            state = 'wait'
                    audit.add(key, 'history', 'source_reread', state,
                              {'changed_dates': sorted(set(changed)), 'missing_dates': missing, 'precision_drift_count': len(precision),
                               'precision_max_abs': max_delta, 'precision_relative_tolerance': 1e-6 if precision else None,
                               'rolled_out_dates': rolled, 'source_window': window,
                               **({'intraday_quote_revised': intraday_revisions} if intraday_revisions else {}),
                               **({'local_receipt_only_dates':retained_only} if key == 'CFETS_USDCNY_1630' else {}),
                               'reference_values': {d: {f: new[d].get(f) for f in fields} for d in sorted(set(changed))},
                               'checked_rows': len(old.keys() & new.keys()), 'fresh_sha256': digest(fresh)},
                              {'saved_rows': len(old), 'fields': fields}, assets=contract['assets'], source=current['source'], period=comparison_target, evidence=impact_evidence)
                    if rereads:
                        rereads.acknowledge(key, accepted=state in {'pass', 'limit', 'wait'})
                except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
                    if rereads:
                        rereads.acknowledge(key, accepted=False)
                    audit.add(key, 'history', 'source_reread', 'unknown', '外部重新读取失败或未配置；未核验，不自动恢复', assets=contract['assets'], source=current.get('source') if current else None, period=comparison_target,
                              evidence={'failure': failure_detail(exc), 'reread': rereads.receipts.get(key) if rereads else None})
                audit.checks[-1]['comparison_basis'] = reread_basis(current)
                if key in historical_inputs:
                    audit.checks[-1]['historical_source_followup'] = historical_links[key]
        from .brk_pb_input_monitor import audit_sessions
        brk_ai_receipts = []
        if not historical:
            try:
                brk_ai_receipts = audit_sessions(path, model_target, now, audit, deep=mode == 'deep')
            except (OSError, RuntimeError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                from .brk_ai_inputs import active
                field = 'brkb_pb' if active('BRK-B', model_target) else 'brkb_pb.display_p10'
                audit.add('BRK-B:ai', field, 'ai_factor_input', 'unknown',
                          {'reason': '富途市净率评分输入核验未完成（' + type(exc).__name__ + '）'},
                          assets=['BRK-B'], period=model_target, impact='BRK-B AI评分')
        if product:
            progress('model_checks')
            _model_checks(audit, product, scores, now, release_checks)
            audit.add('product', 'inspection', 'evaluation', 'pass', '完整检查计算已执行',
                      assets=[a['symbol'] for a in ASSETS], impact='当期检查执行')
        else:
            audit.add('product', 'projection', 'read', 'action', projection_error, assets=[a['symbol'] for a in ASSETS])
        if mode == 'deep' or 'model:QQQM' in effective_rereads:
            try:
                if model_source is None:
                    raise ValueError('no external model input reread configured')
                def retrieve_model():
                    return model_source.fetch(model_target)
                fresh_model = rereads.fetch('model:QQQM', digest([model_version, model_target, model_baseline]), retrieve_model) if rereads else retrieve_model()
                external['model'] = fresh_model
                baseline = model_baseline
                for key in sorted(required_series - {'adj_close'}):
                    item = fresh_model.get('series', {}).get(key, {})
                    rows = item.get('observations', [])
                    old_rows = baseline.get('series', {}).get(key, {}).get('observations', [])
                    old = {r['date']: r['value'] for r in old_rows}
                    new = {r['date']: r['value'] for r in rows}
                    changed_dates = sorted(d for d in old.keys() & new.keys() if old[d] != new[d])
                    missing_dates = sorted(old.keys() - new.keys())
                    valid = rows and item.get('unit') == UNITS[key] and all(r.get('value') is None or _finite(r.get('value')) for r in rows)
                    audit.add('model', key, 'source_reread', 'action' if not valid or changed_dates or missing_dates else 'pass' if old else 'unknown',
                              {'changed_dates': changed_dates, 'missing_dates': missing_dates,
                               'reference_values': {d: {'value': new[d]} for d in changed_dates},
                               'checked_rows': len(old.keys() & new.keys()), 'fresh_sha256': digest(item),
                               'reason': '当期同版本比较基准尚未形成' if valid and not old else None},
                              {'unit': UNITS[key], 'original_preserved': True}, assets=['QQQM'], impact='QQQM输入/修订复核', period=model_target,
                              source=item.get('source'))
                if rereads:
                    rereads.acknowledge('model:QQQM', accepted=all(c['status'] == 'pass' for c in audit.checks
                        if c['dataset'] == 'model' and c['rule'] == 'source_reread' and c.get('evaluated_in_run', True)))
            except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
                if rereads:
                    rereads.acknowledge('model:QQQM', accepted=False)
                for key in sorted(required_series - {'adj_close'}):
                    audit.add('model', key, 'source_reread', 'unknown', '模型外部重读失败或未配置', assets=['QQQM'], impact='QQQM输入/修订复核', period=model_target,
                              source=model_baseline.get('series', {}).get(key, {}).get('source'),
                              evidence={'failure': failure_detail(exc), 'reread': rereads.receipts.get('model:QQQM') if rereads else None})
            for check in audit.checks:
                if check['dataset'] == 'model' and check['rule'] == 'source_reread':
                    check.update(model_version=model_version,
                                 comparison_basis=digest(model_baseline) if model_baseline else None)
        from .x0599_quality import inspect_observation
        progress('observation_checks')
        from .observation_models import registered_symbols
        from .web_read_cache import projected_reads
        from .x0599_runtime import read_observation
        symbols = registered_symbols(path)
        with projected_reads(path):
            observations = {symbol: read_observation(path, now, include_tracking=False, symbol=symbol)
                            for symbol in dict.fromkeys(('563020', *symbols))}
        x0599_evidence = inspect_observation(audit, path, now, mode='deep' if 'model:563020' in (reread_keys or []) else mode, source=source, rereads=rereads, observation=observations['563020'])
        cn_evidence={symbol:inspect_observation(audit,path,now,mode='deep' if 'model:' + symbol in (reread_keys or []) else mode,source=source,symbol=symbol,rereads=rereads, observation=observations[symbol])
                     for symbol in symbols if symbol!="563020"}
        from .score_promotion_monitor import inspect as inspect_promotion
        for effect_asset in (product or {}).get('assets', []):
            if (effect_asset.get('score') or {}).get('qualification') == 'research_observation_unqualified':
                from .research_observation import inspect as inspect_research_observation
                inspect_research_observation(audit, effect_asset)
            if not inspect_promotion(audit, path, effect_asset, now) and effect_asset['symbol'] in {'QQQM', 'BRK-B'}:
                _score_history_check(audit, effect_asset)
            for check in effect_asset.get('score_effect_monitor', {}).get('checks', []):
                audit.add('score-effect:' + effect_asset['symbol'], check['field'], 'effect_evidence', check['status'],
                          check['actual'], check['expected'], assets=[effect_asset['symbol']],
                          impact='评分效果跟踪；不自动改变模型或账户',
                          period=effect_asset.get('tracking', {}).get('tracking_id'))
        old_protected = previous.get('protected', {})
        protected_changes = {table: [key for key, sha in rows.items() if protected.get(table, {}).get(key) != sha]
                   for table, rows in old_protected.items()}
        audit.add('runtime', 'originals_accounts', 'append_only', 'action' if any(protected_changes.values()) else 'pass' if old_protected else 'limit',
                  {'changed_or_removed': protected_changes, 'rows': {t: len(v) for t, v in protected.items()}}, '所有既有行不改写；首次只建立基线', assets=['QQQM'], impact='原始评分/账户保护', period='immutable-originals-baseline')
        if product:
            runtime = product['data_overview']['runtime']
            worker_status = worker_at_snapshot['status']
            audit.add('runtime', 'worker', 'heartbeat', 'pass' if worker_status in {'running', 'complete', 'degraded'} else 'unknown' if worker_status == 'unverified' else 'action',
                      {**worker_at_snapshot, 'checked_at': snapshot_checked_at.isoformat()}, '10分钟内的持久运行记录；来源检查和执行状态分别判断',
                      assets=[a['symbol'] for a in ASSETS], impact='自动运行/巡检', period='runtime-heartbeat')
            readiness = {}
            for asset in product['assets']:
                if (asset.get('score') or {}).get('status') == 'model_pending':
                    continue
                scenarios = asset.get('tracking', {}).get('scenarios', [])
                readiness[asset['symbol']] = {
                    'model': asset['data_status'] == 'current' and asset['score']['status'] == 'current',
                    'accounts': len(scenarios) == 9 and all(s['points'] and
                        s['points'][-1]['date'] == asset['market_timing']['expected_session'] and
                        s['points'][-1].get('gap') is None for s in scenarios)}
            model_ready = bool(readiness) and all(r['model'] for r in readiness.values())
            accounts_ready = bool(readiness) and all(r['accounts'] for r in readiness.values())
            recovery_targets = {m: timing(now, m)['expected_session'] for m in ('CN','US')}
            from .inspection_recovery import complete_after_gap
            for gap in runtime.get('gaps', []):
                complete_tick = runtime.get('last_complete')
                recovered = bool(old_protected and model_ready and accounts_ready and not any(protected_changes.values())
                                 and complete_after_gap(complete_tick, gap, recovery_targets, snapshot_checked_at))
                # A reviewed pause has its own stricter verification of the degraded tick.
                evidence_tick = complete_tick if model_ready else runtime.get('last_finished')
                actual = {'gap': gap, 'completion': evidence_tick['finished_at'] if evidence_tick else None,
                          'tick_id': evidence_tick['id'] if evidence_tick else None,
                          'asset_readiness': readiness, 'model_ready': model_ready, 'accounts_ready': accounts_ready,
                          'originals_preserved': not any(protected_changes.values())}
                prior = prior_recoveries.get(gap['id'])
                retained = prior if prior and prior['gap'] == gap and not any(protected_changes.values()) else None
                recovered = recovered or bool(retained)
                if (not recovered and not model_ready and old_protected and gap['resume_targets'] == recovery_targets):
                    from .inspection_recovery import reviewed_pause_recovery
                    with connection(path, readonly=True) as receipts:
                        reviewed = reviewed_pause_recovery(receipts, {'run_id':run_id, 'finished_at':snapshot_checked_at.isoformat()},
                                                         audit.checks, actual, recovery_targets, snapshot_checked_at)
                    if reviewed:
                        actual['reviewed_pause_recovery'] = reviewed
                        recovered = True
                observed = observed_intervals.get(gap['id']) if old_protected and not any(protected_changes.values()) else None
                continuous = observed and not observed.get('planned_handoff')
                audit.add('runtime', gap['id'], 'resume_verification', 'pass' if recovered else 'limit' if continuous else 'action',
                          {**actual, **({'observed_activity': observed} if observed else {}), 'retained_recovery': retained},
                          '恢复时完整执行及行情/评分/九账户核验＋持续原始行保护；已核验的历史恢复不因新缺数重开',
                          assets=[a['symbol'] for a in ASSETS], impact='漏跑/恢复', period=gap['id'])
                if any(gap['unobserved_targets'].values()):
                    audit.add('runtime', gap['id'], 'unobserved_periods', 'limit', gap['unobserved_targets'],
                              '停机期间没有原始观察，不补造分数或模拟成交', assets=[a['symbol'] for a in ASSETS], impact='历史运行证据', period=gap['id'])
        baseline_protected = {table: {**rows, **old_protected.get(table, {})} for table, rows in protected.items()}
        for table, rows in old_protected.items():
            baseline_protected.setdefault(table, rows)
        if baseline_status:
            for missing in baseline_status['missing']:
                audit.add(missing['symbol'] + ':model', 'comparison_baseline', 'evaluation', 'unknown',
                          missing, '当期同版本评分及输入快照；其他消费者继续检查',
                          assets=[missing['symbol']], period=missing['target'], impact='本资产深检比较缺口')
        present = {c['key'] for c in audit.checks}
        # Preserve unresolved deep checks in later light reports. They retain
        # their original target/snapshot and never count as rechecked here.
        for check in previous.get('checks', []):
            if check['key'] not in present and check['status'] != 'pass':
                recovered = observer_recoveries.get(check['key']) or _recovered_baseline(
                    check, scores, now, model_version, digest(definition))
                if recovered:
                    audit.add(check['dataset'], check['field'], check['rule'], 'pass', recovered,
                              check.get('expected'), assets=check['assets'], period=check['target'],
                              impact=check['impact'], evidence={'previous_run_id': previous['run_id'],
                                  'original_run_id': check.get('last_evaluated_run_id') or previous['run_id'],
                                  'original_snapshot_sha256': check.get('last_snapshot_sha256') or previous['snapshot_sha256'],
                                  'presence_only': True, 'original_missing_check_preserved': True})
                    present.add(check['key'])
                    continue
                carried = {**check, 'evaluated_in_run': False,
                                     'last_evaluated_run_id': check.get('last_evaluated_run_id') or previous['run_id'],
                                     'last_snapshot_sha256': check.get('last_snapshot_sha256') or previous['snapshot_sha256']}
                if (check['dataset'] == 'model' and check['rule'] in {'source_reread', 'raw_catchup', 'input_contract'}
                        and check['field'] not in required_series):
                    carried.update(applicability='retired_model', applicability_reason='不属于当前模型必需输入；旧核验事实保留')
                if check['dataset'] == 'DEXCHUS' and not DATASETS['DEXCHUS']['assets']:
                    carried.update(applicability='retired_display', applicability_reason='原FRED黄金展示已更替；旧回执和其他用途保留')
                carried.update(superseded_monitor(check, audit.checks, run_id))
                audit.checks.append(expire_wait(carried, now))
        if brk_ai_receipts:
            from .brk_pb_input_monitor import review_past_blocks
            review_past_blocks(path, audit.checks, model_target, now)
        factor_summary, factor_detail = factor_weekly.collect_inspection(path, started_at) if factor_due else (None, None)
        finished_at = (clock or (lambda: datetime.now(UTC)))().isoformat()
        capture = {'version': VERSION, 'score_quality_monitor_version': SCORE_QUALITY_MONITOR_VERSION,
                   'score_effect_monitor_version': EFFECT_MONITOR_VERSION,
                   'tracking_metric_monitor': tracking_metrics, 'as_of': now.isoformat(), 'datasets': saved, 'scores': scores, 'x0599': x0599_evidence,'cn_observations':cn_evidence,
                   'protected': protected, 'external': external, 'source_scope': source_scope,
                   'release_checks': release_checks, 'checks': audit.checks}
        if resume:
            capture['source_checkpoint_recovery'] = {'original_writer':resume,'reconstruction_as_of':now.isoformat(),
                                                      'network_requests_during_reconstruction':0}
        if historical_links:
            capture['historical_source_followups'] = historical_links
        if rereads:
            capture['source_rereads'] = rereads.receipts
            capture['source_reread_context'] = rereads.context
            capture['source_round_id'] = round_id
            try:
                validate_receipts(receipt_payloads(capture), rereads.receipts, rereads.context, run_id, started_at.isoformat(), finished_at)
            except (ValueError, KeyError, TypeError):
                audit.add('runtime', 'source_receipts', 'evaluation', 'unknown',
                          '来源核验响应版本、时间或绑定不合格；未完成，不沿用为通过', assets=[a['symbol'] for a in ASSETS])
        snapshot_path = snapshot_dir / (run_id + '.json.gz')
        if factor_due:
            capture['factor_library'] = factor_detail
            capture['factor_library_summary'] = factor_summary
        code_digest = digest({p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(__file__).parent.glob('*.py')})
        counts = {state: sum(c['status'] == state for c in audit.checks) for state in ('pass', 'action', 'wait', 'unknown', 'limit')}
        report = {'dimensions': DIMENSIONS, 'run_id': run_id, 'mode': mode, 'target': target, 'target_at': now.isoformat(), 'started_at': started_at.isoformat(),
                  'finished_at': finished_at, 'version': VERSION,
                  'score_quality_monitor_version': SCORE_QUALITY_MONITOR_VERSION,
                   'tracking_metric_monitor': tracking_metrics, 'score_effect_monitor_version': EFFECT_MONITOR_VERSION, 'code_sha256': code_digest,
                  'model_definition_id': digest(definition), 'snapshot_sha256': None,
                  'input_fingerprint': fingerprint,
                  'release_checks': release_checks, 'release_recheck_at': release_due,
                  'snapshot_path': str(snapshot_path), 'protected': baseline_protected, 'checks': audit.checks,
                  'targets': {m: timing(now, m) for m in ('CN', 'US')},
                  'source_scope': source_scope,
                  'coverage': {'planned': len(audit.checks), 'evaluated': sum(c['evaluated_in_run'] for c in audit.checks),
                               'checked': sum(c['evaluated_in_run'] and c['status'] != 'unknown' for c in audit.checks),
                               'carried_unresolved': sum(not c['evaluated_in_run'] for c in audit.checks),
                               'external_checked': len(external), 'external_planned': len(contracts)+1 if mode == 'deep' else len(effective_rereads)},
                  'counts': counts, 'execution_status': 'partial' if (
                      (mode == 'deep' and len(external) != len(contracts)+1)
                      or any(c['evaluated_in_run'] and c['status'] == 'unknown' and c['rule'] in {'evaluation', 'snapshot_recompute', 'source_reread'} for c in audit.checks)) else 'complete',
                  'conclusion': 'issues' if counts['action'] else 'unverified' if counts['unknown'] else 'limited' if counts['limit'] else 'clear',
                  'retry_policy': '来源由既有worker有限补取；巡检不自动覆盖历史/评分/账户；深检失败另留证',
                  'scheduled': scheduled}
        if brk_ai_receipts:
            report['brk_ai_receipts'] = brk_ai_receipts
        if factor_due:
            if factor_summary is None:
                raise ValueError('缺少因子库巡检结果')
            report['factor_library'] = factor_summary
            if factor_summary['execution_status'] != 'complete':
                report['execution_status'] = 'partial'
            factor_counts = factor_summary['coverage'].values()
            if any(row['failed'] or row['unexpected'] for row in factor_counts):
                report['conclusion'] = 'issues'
            elif report['conclusion'] != 'issues' and (report['execution_status'] == 'partial' or
                    any(row['insufficient'] for row in factor_counts)):
                report['conclusion'] = 'unverified'
        if resume:
            report['source_checkpoint_recovery'] = capture['source_checkpoint_recovery']
            report['coverage']['external_checkpoint_replayed'] = len(external)
        if historical_links:
            report['historical_source_followups'] = historical_links
        if rereads:
            report['source_rereads'] = rereads.receipts
            report['source_reread_context'] = rereads.context
            report['source_round_id'] = round_id
            report['source_implementation_sha256'] = implementation_id
            external_keys = {'model:QQQM' if k == 'model' else k for k in external}
            report['coverage']['external_fetched'] = sum(rereads.receipts[k]['mode'] == 'fetched' for k in external_keys)
            report['coverage']['external_reused'] = sum(rereads.receipts[k]['mode'] == 'reused' for k in external_keys)
            model_keys = {k for k in rereads.receipts if k.startswith('model:') and k != 'model:QQQM'}
            report['coverage']['observation_model_fetched'] = sum(rereads.receipts[k]['mode'] == 'fetched' for k in model_keys)
            report['coverage']['observation_model_reused'] = sum(rereads.receipts[k]['mode'] == 'reused' for k in model_keys)
        from .daily_health import build_daily_health
        report["daily_health"] = build_daily_health(product, report, primary=path)
        progress('report_save')
        report['stage_seconds'] = stage_seconds
        return save_report(path, report, run_id, capture=capture)
    except Exception as exc:
        if historical and stage == 'report_save' and isinstance(exc,sqlite3.OperationalError) and (
                getattr(exc,'sqlite_errorcode',0) & 255) in {sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED}:
            return {'status':'report_save_pending','claim':'acquired','run_id':run_id,'mode':mode,
                    'reason':'原始回源回执已保留，等待复用同一认领重新落库'}
        # A failed check is itself an immutable, notifyable result. It cannot
        # inherit a previous green conclusion or claim a successful snapshot.
        failed_at = datetime.now(UTC).isoformat()
        from .inspection_failure import inspection_failure
        failure = {**inspection_failure(exc, stage, path=path), 'run_id': run_id}
        failed_retry = retry_receipt(failure_basis, failure, datetime.fromisoformat(failed_at))
        with connection(path, readonly=True) as conn:
            row = conn.execute('SELECT payload FROM quality_reports ORDER BY rowid DESC LIMIT 1').fetchone()
        previous = json.loads(row[0]) if row else {}
        failed = Audit(target)
        failed.add('product', 'inspection', 'evaluation', 'unknown', failure,
                   '完整检查完成后才能判断正常', assets=[a['symbol'] for a in ASSETS], impact='当期检查未完成')
        current_keys = {c['key'] for c in failed.checks}
        carried = {c['key']: c for c in previous.get('checks', []) if c['status'] != 'pass' and c['key'] not in current_keys}
        failed.checks.extend({**c, 'evaluated_in_run': False} for c in carried.values())
        snapshot_path = snapshot_dir / (run_id + '.json.gz')
        capture = {'version': VERSION, 'run_id': run_id, 'failure': failure, 'checks': failed.checks}
        report = {'dimensions': DIMENSIONS, 'run_id': run_id, 'mode': mode, 'target': target, 'target_at': now.isoformat(),
                  'started_at': started_at.isoformat(), 'finished_at': failed_at, 'version': VERSION,
                  'code_sha256': digest({p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(__file__).parent.glob('*.py')}),
                  'model_definition_id': digest(definition),
                  'snapshot_sha256': None, 'snapshot_path': str(snapshot_path),
                  'tracking_metric_monitor': previous.get('tracking_metric_monitor', {}),
                  'input_fingerprint': None, 'protected': previous.get('protected', {}), 'checks': failed.checks,
                  'release_checks': release_checks, 'release_recheck_at': release_due,
                  'targets': {m: timing(now, m) for m in ('CN', 'US')},
                  'coverage': {'planned': len(failed.checks), 'evaluated': 1, 'checked': 0,
                               'carried_unresolved': len(failed.checks)-1, 'external_checked': 0, 'external_planned': 0},
                  'counts': {state: sum(c['status'] == state for c in failed.checks) for state in ('pass', 'action', 'wait', 'unknown', 'limit')},
                  'execution_status': 'failed', 'conclusion': 'unverified', 'scheduled': scheduled, 'failure': failure,
                  'failure_retry': failed_retry,
                  'retry_policy': '检查失败单独留证；后台维持有限重试，不改写既有评分账户'}
        if factor_due:
            summary, detail = factor_weekly.collect_inspection(path, started_at)
            report['factor_library'] = summary
            capture.update(factor_library=detail, factor_library_summary=summary)
        from .daily_health import build_daily_health
        report['daily_health'] = build_daily_health(None, report)
        return save_report(path, report, run_id, capture=capture)
    except BaseException:
        with connection(path) as conn:
            conn.execute("UPDATE runs SET status='failed',finished_at=?,reason='quality evaluation interrupted' WHERE id=? AND status='running'", (datetime.now(UTC).isoformat(), run_id))
        raise
