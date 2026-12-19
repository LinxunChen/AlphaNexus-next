"""Check Futu's dated Berkshire PB against the independently received US closing price."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from .dashboard_metrics import calendar_start, percentile
from .factor_catalog import _timestamp
from .futu_opend import DOC, _normalize
from .futu_pb import parse_pb
from .market_clock import calendar, session_close_at
from .source_admission import admit


def price_publication(db, session, cutoff):
    """Read the actual dated Tiingo publication visible at this cutoff, without collecting."""
    cutoff = _timestamp(cutoff)
    uri = Path(db).resolve().as_uri() + '?mode=ro'
    close = session_close_at(session, 'US')
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        # Filter sortable scalar metadata first. Only decode publications received between
        # this day's bell and cutoff, instead of extracting the date from every historical JSON.
        if close is None:
            return None
        rows = conn.execute("""SELECT id, published_at, revision FROM dashboard_publications
                               WHERE key='price:BRK-B' AND julianday(published_at)
                               BETWEEN julianday(?) AND julianday(?)""", (close.isoformat(), cutoff.isoformat()))
        # SQLite orders only to millisecond precision. Resolve ties at the actual publication microsecond.
        candidates = sorted(((_timestamp(stamp), row_id, stamp, rev) for row_id, stamp, rev in rows), reverse=True)
        for at, row_id, published_at, revision in candidates:
            if not close <= at <= cutoff:
                continue
            payload, = conn.execute('SELECT payload FROM dashboard_publications WHERE id=?', (row_id,)).fetchone()
            saved = json.loads(payload)
            if (saved.get('rows') or [{}])[-1].get('date') != session:
                continue
            if saved.get('published_at') != published_at or saved.get('revision') != revision:
                raise ValueError('Tiingo 收盘发布记录与原件版本不符')
            return saved
    return None


def _tiingo_close(price, session, cutoff):
    proof = price.get('source_admission') or {}
    expected = admit('dashboard/price:BRK-B/tiingo', {k: v for k, v in price.items() if k != 'source_admission'})
    if {k: v for k, v in proof.items() if k != 'contract_sha256'} != {
        k: v for k, v in expected.items() if k != 'contract_sha256'
    }:
        raise ValueError('Tiingo 收盘身份、原件或准入指纹不符')
    receipt = price['source_receipt']
    bar = price['rows'][-1]
    close = session_close_at(session, 'US')
    published, collected = map(_timestamp, (price['published_at'], price['collected_at']))
    if (bar['date'] != session or price.get('target') != session
            or receipt.get('target') != session or receipt.get('history_through', session) != session
            or (price.get('revision_assessment') or {}).get('blocked')
            or close is None or not close <= collected <= published <= cutoff):
        raise ValueError('Tiingo 未在截止前确认目标交易日收盘')
    for name in ('prices', 'identity'):
        call = receipt[name]
        if (call['http'] != 200 or not _timestamp(call['started_at']) <= _timestamp(call['received_at']) <= collected
                or name == 'prices' and _timestamp(call['received_at']) < close):
            raise ValueError('Tiingo 行情或身份收件时间不符')
    return bar['close'], {
        'source': 'tiingo', 'revision': price['revision'], 'session': session, 'close': bar['close'],
        'published_at': price['published_at'], 'received_at': receipt['prices']['received_at'],
        'raw_sha256': proof['prices_sha256'], 'identity_sha256': receipt['identity']['raw_sha256'],
    }


def _futu_session(saved, session, cutoff):
    from .factor_catalog_values import _numeric

    receipt = saved['source_receipt']
    vendor = saved['provider_response']
    if (saved.get('transport') != 'opend' or saved.get('source') != 'futu' or saved.get('subject') != 'BRK-B'
            or saved.get('source_metric') != 'PB' or saved.get('target', session) != session
            or vendor['valuation']['data']['valuation_type'] != 2
            or any(vendor[k]['ret_code'] != 0 for k in ('identity', 'snapshot', 'valuation'))):
        raise ValueError('富途估值的对象、指标或接口状态不符')
    raw = {'identity': vendor['identity']['data']['basic_list'], 'snapshot': vendor['snapshot']['data']['snapshot_list'],
           'valuation': {**vendor['valuation']['data'], 'valuation_type': 'PB'}}
    received = _timestamp(saved['collected_at'])
    for key, material in raw.items():
        call = receipt['calls'][key]
        digest = hashlib.sha256(json.dumps(material, ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        if (call['sdk_return'] != 0 or call['raw_sha256'] != digest
                or not _timestamp(call['started_at']) <= _timestamp(call['finished_at']) <= received):
            raise ValueError('富途原始回执指纹或收件时间不符')
    rebuilt = _normalize({**raw, 'calls': receipt['calls'], 'sdk_version': receipt['sdk_version']}, session, received)
    quote = raw['snapshot'][0]
    quote_time = datetime.strptime(quote['update_time'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=ZoneInfo('America/New_York'))
    close = session_close_at(session, 'US')
    trend = raw['valuation']['trend']
    latest = saved['observations'][-1]
    if any(saved.get(key) != rebuilt[key] for key in ('source_version', 'kind', 'unit', 'calendar', 'market')):
        raise ValueError('富途估值原件的来源版本、单位或市场不符')
    if (receipt != rebuilt['source_receipt'] or latest['date'] != session
            or latest != rebuilt['observations'][-1] or trend['historical_items'][-1]['time_str'] != session
            or not _numeric(latest['value']) or quote['pb_ratio'] != latest['value'] or trend['current_value'] != latest['value']):
        raise ValueError('富途当日日线、快照和估值原件中的 PB 不一致')
    if (close is None or quote_time.date().isoformat() != session
            or not calendar('US').session_open(session).to_pydatetime() <= quote_time <= _timestamp(receipt['calls']['snapshot']['finished_at'])
            or saved['provider_updated_at'] != rebuilt['provider_updated_at']
            or not close <= _timestamp(saved['provider_updated_at']) <= _timestamp(receipt['calls']['valuation']['finished_at'])
            or received > cutoff
            or saved.get('published_at') and not received <= _timestamp(saved['published_at']) <= cutoff):
        raise ValueError('富途快照交易日、收盘后估值发布时间或实际收件时间不符')
    return rebuilt, quote


def verify_windows(saved, rebuilt, session):
    """Verify the required five-year series and the independently optional ten-year reported statistic."""
    from .factor_catalog_values import _brk_five_year_window, _brk_ten_year_percentile

    start = calendar_start(session, 5)
    history = [r for r in rebuilt['observations'] if r['date'] >= start]
    published = [r for r in saved['observations'] if r['date'] >= start]
    evidence = {}  # type: dict
    try:
        _brk_five_year_window(session, history, published)
        p5 = percentile(history, 5, 'US')
        evidence['five_year'] = {'value': p5['value'], 'samples': p5['samples'], 'start': p5['actual_start'], 'end': session}
    except ValueError as exc:
        evidence['five_year_error'] = str(exc)

    result = dict(saved)
    try:
        if saved.get('source_window') != rebuilt['source_window']:
            raise ValueError('富途十年窗口与该次原件的覆盖不一致')
        # An old publication can lack the statistic solely because its quote preceded the bell.
        # Recover only the vendor number from this exact response, never a prior retained revision.
        vendor = saved['provider_response']
        parsed = parse_pb(vendor['identity'], vendor['snapshot'], vendor['valuation'], session, _timestamp(saved['collected_at']))
        if '10' not in (parsed.get('provider_percentiles') or {}):
            raise ValueError('缺少富途同一估值原件中的十年分位')
        ten = parsed['provider_percentiles']['10'] | {'definition_url': DOC}
        existing = (saved.get('provider_percentiles') or {}).get('10')
        if existing is not None and existing != ten:
            raise ValueError('富途发布的十年分位与原件不符')
        result['provider_percentiles'] = {'10': ten}
        value, _, window = _brk_ten_year_percentile(result, session)
        evidence['ten_year'] = {'value': value, 'samples': window['samples'], 'start': window['start'], 'end': session}
        result.pop('provider_percentile_error', None)
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        result.pop('provider_percentiles', None)
        result['provider_percentile_error'] = str(exc) or '富途十年分位原件或窗口不完整'
    return result, evidence


def verified_pb(futu, tiingo, session, cutoff):
    """Return a projection. Neither source, original timestamp, nor historical publication is rewritten."""
    cutoff = _timestamp(cutoff)
    try:
        rebuilt, quote = _futu_session(futu, session, cutoff)
    except (AttributeError, KeyError, IndexError, TypeError) as exc:
        raise ValueError('富途估值原件或收件记录不完整') from exc
    closed = session_close_at(session, 'US')
    quote_time = datetime.strptime(quote['update_time'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=ZoneInfo('America/New_York'))
    price_evidence = None
    if tiingo is None:
        if closed is None or quote_time < closed:
            raise ValueError('富途快照早于收盘，截止时缺少该日 Tiingo 独立收盘原件')
    else:
        try:
            closing_price, price_evidence = _tiingo_close(tiingo, session, cutoff)
        except (AttributeError, KeyError, IndexError, TypeError) as exc:
            raise ValueError('Tiingo 收盘原件或收件记录不完整') from exc
        if quote['last_price'] != closing_price:
            raise ValueError('富途快照价与该日 Tiingo 未复权收盘价不一致')
        implied_pb = Decimal(str(closing_price)) / Decimal(str(quote['net_asset_per_share']))
        if abs(implied_pb - Decimal(str(quote['pb_ratio']))) > Decimal('0.0005'):
            raise ValueError('收盘价除以富途每股净资产与三位小数 PB 不符')
    result, windows = verify_windows(futu, rebuilt, session)
    result['close_evidence'] = {
        'method': 'brk-close-v2', 'price': price_evidence, 'futu_snapshot_ny': quote['update_time'],
        'futu_valuation_updated_at': futu['provider_updated_at'], 'futu_received_at': futu['collected_at'],
        'futu_valuation_sha256': futu['source_receipt']['calls']['valuation']['raw_sha256'], **windows,
    }
    return result


def collect_close_evidence(db, saved, target):
    """Enrich a newly fetched Futu response using only independent evidence already published."""
    from . import factor_catalog as catalog
    from .factor_catalog_values import _verify_calculation

    received = _timestamp(saved['collected_at'])
    release = catalog._release(received)
    if not release or 'brk_pb_pair_close_v2' not in catalog._part(release, 'calculations'):
        return saved
    try:
        _verify_calculation(release, 'brk_pb_pair_close_v2')
        price = price_publication(db, target, received)
        result = verified_pb(saved, price, target, received)
    except (OSError, ValueError, KeyError, IndexError, TypeError, RuntimeError, sqlite3.Error) as exc:
        # Preserve source observations for review without borrowing a previously published statistic.
        result = dict(saved)
        result.pop('provider_percentiles', None)
        result['provider_percentile_error'] = str(exc)
        result['close_evidence'] = {'method': 'brk-close-v2', 'reason': str(exc)}
        return result
    try:
        _verify_calculation(release, 'brk_pb_ten_year_close_v2')
    except ValueError as exc:
        result.pop('provider_percentiles', None)
        result['close_evidence'].pop('ten_year', None)
        result['provider_percentile_error'] = str(exc)
    return result
