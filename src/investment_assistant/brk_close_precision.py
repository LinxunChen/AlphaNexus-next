"""Berkshire OpenD close validation with the witnessed three-decimal PB representation."""

import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from zoneinfo import ZoneInfo

from . import brk_close_evidence as previous
from . import factor_catalog as catalog
from .market_clock import session_close_at


def active(release):
    return 'brk_close_precision' in (release or {}).get('files', {})


def verified_pb(futu, tiingo, session, cutoff):
    cutoff = catalog._timestamp(cutoff)
    try:
        rebuilt, quote = previous._futu_session(futu, session, cutoff)
    except (AttributeError, KeyError, IndexError, TypeError) as exc:
        raise ValueError('富途估值原件或收件记录不完整') from exc
    stamp = datetime.strptime(quote['update_time'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=ZoneInfo('America/New_York'))
    closing_price = quote['last_price']
    price_evidence = None
    if tiingo is None:
        closed = session_close_at(session, 'US')
        if closed is None or stamp < closed:
            raise ValueError('富途快照早于收盘，截止时缺少该日 Tiingo 独立收盘原件')
    else:
        try:
            closing_price, price_evidence = previous._tiingo_close(tiingo, session, cutoff)
        except (AttributeError, KeyError, IndexError, TypeError) as exc:
            raise ValueError('Tiingo 收盘原件或收件记录不完整') from exc
        if closing_price != quote['last_price']:
            raise ValueError('富途快照价与该日 Tiingo 未复权收盘价不一致')

    book, reported = (Decimal(str(quote[key])) for key in ('net_asset_per_share', 'pb_ratio'))
    implied = Decimal(str(closing_price)) / book
    if implied.quantize(Decimal('0.001'), rounding=ROUND_DOWN) != reported:
        raise ValueError('收盘价除以富途每股净资产按三位小数截取后与原报 PB 不符')
    result, windows = previous.verify_windows(futu, rebuilt, session)
    result['close_evidence'] = {
        'method': 'brk-close-v3', 'price': price_evidence, 'futu_snapshot_ny': quote['update_time'],
        'futu_valuation_updated_at': futu['provider_updated_at'], 'futu_received_at': futu['collected_at'],
        'futu_valuation_sha256': futu['source_receipt']['calls']['valuation']['raw_sha256'],
        'pb_precision': {'implied': str(implied), 'reported': str(reported), 'book': str(book),
                         'rule': 'truncate_positive_to_0.001'}, **windows,
    }
    return result


def verify_registered(release, saved, price, session, cutoff):
    from .factor_catalog_values import _verify_calculation

    _verify_calculation(release, 'brk_pb_pair_close_v3')
    result = verified_pb(saved, price, session, cutoff)
    try:
        _verify_calculation(release, 'brk_pb_ten_year_close_v3')
    except ValueError as exc:
        result.pop('provider_percentiles', None)
        result['close_evidence'].pop('ten_year', None)
        result['provider_percentile_error'] = str(exc)
    return result


def earlier_window(db, saved, cutoff, release):
    """Read the last publication actually available by the original scoring deadline."""
    from .factor_catalog_values import _bindings, _open, _publication
    from .market_notifications import score_deadline

    if not active(release) or not saved or saved.get('transport') != 'opend':
        return None
    session = saved.get('target')
    if not session or (saved.get('source_window') or {}).get('as_of', '') <= session:
        return None
    at = min(catalog._timestamp(cutoff), score_deadline('US', session))
    try:
        with closing(_open(db)) as conn:
            return _publication(conn, 'BRK-B', 'brkb_pb', at, _bindings(release))
    except (ValueError, KeyError, OSError, sqlite3.Error):
        return None


def dated_window(release, current, prior, price, session, cutoff):
    """Select a whole, same-close receipt only when the vendor merely advanced its window."""
    if (not prior or 'ten_year' in current['close_evidence']
            or 'five_year' not in current['close_evidence'] or current['source_window']['as_of'] <= session):
        return current
    earlier, info = prior
    if (earlier.get('target') != session or (earlier.get('source_window') or {}).get('as_of') != session
            or any(current.get(k) != earlier.get(k) for k in ('source', 'source_version', 'subject', 'transport'))):
        return current
    raw = current['provider_response']
    old = earlier['provider_response']
    quote = raw['snapshot']['data']['snapshot_list'][0]
    old_quote = old['snapshot']['data']['snapshot_list'][0]
    if any(quote[k] != old_quote[k] for k in ('last_price', 'net_asset_per_share', 'pb_ratio', 'update_time')):
        return current
    rows = raw['valuation']['data']['trend']['historical_items']
    old_rows = old['valuation']['data']['trend']['historical_items']
    if not rows or old_rows[-len(rows):] != rows:
        return current
    try:
        checked = verify_registered(release, earlier, price, session, cutoff)
    except (ValueError, KeyError, TypeError, OSError):
        return current
    if 'ten_year' not in checked['close_evidence']:
        return current
    checked['close_evidence']['window_receipt'] = {
        'publication_id': info['evidence']['publication_id'], 'revision': info['revision'],
        'payload_sha256': info['evidence']['payload_sha256'], 'collected_at': earlier['collected_at'],
        'rolled_valuation_sha256': current['close_evidence']['futu_valuation_sha256'],
    }
    return checked


def collect_if_active(db, raw, session):
    received = catalog._timestamp(raw['collected_at'])
    release = catalog._release(received)
    if not active(release):
        return raw
    try:
        price = previous.price_publication(db, session, received)
        return verify_registered(release, raw, price, session, received)
    except (OSError, ValueError, KeyError, IndexError, TypeError, RuntimeError, sqlite3.Error) as exc:
        result = dict(raw)
        result.pop('provider_percentiles', None)
        result['provider_percentile_error'] = str(exc)
        result['close_evidence'] = {'method': 'brk-close-v3', 'reason': str(exc)}
        return result
