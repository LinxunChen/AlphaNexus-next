"""Use a US session early only after the dashboard has published its verified close."""
import json
from datetime import datetime, timedelta
from time import monotonic

from .storage import connection


def early_window(clock, now):
    if clock.get('market') != 'US' or clock.get('eligible') or not clock.get('closed_session'):
        return False
    from .us_core_schedule import core_target
    return core_target(now) == clock['closed_session'] != clock['expected_session']


def _verified_close(symbol, day, publication, now, close_at):
    if not publication:
        return False
    proof = publication.get('source_admission') or {}
    receipt = publication.get('source_receipt') or {}
    price = receipt.get('prices') or {}
    binding = 'price/QQQM/tiingo' if symbol == 'QQQM' else 'dashboard/price:BRK-B/tiingo'
    try:
        return (publication['source'] == 'tiingo' and publication['symbol'] == symbol
                and proof.get('binding') == binding and proof.get('prices_sha256')
                and proof['prices_sha256'] == price.get('raw_sha256')
                and receipt.get('target') == receipt.get('history_through', day) == day
                and publication['rows'][-1]['date'] == day
                and not (publication.get('revision_assessment') or {}).get('blocked')
                and datetime.fromisoformat(close_at) <= datetime.fromisoformat(price['received_at']) <= now
                and datetime.fromisoformat(publication['collected_at']) <= now)
    except (IndexError, KeyError, TypeError, ValueError):
        return False


def publication_clock(clock, now, symbol, publication):
    if early_window(clock, now) and _verified_close(symbol, clock['closed_session'], publication, now, clock['actual_close']):
        return {**clock, 'expected_session': clock['closed_session']}
    return clock


def _publication(conn, symbol):
    if symbol == 'QQQM':
        row = conn.execute('SELECT payload FROM publications ORDER BY id DESC LIMIT 1').fetchone()
    elif conn.execute("SELECT 1 FROM sqlite_master WHERE name='dashboard_publications'").fetchone():
        row = conn.execute("SELECT payload FROM dashboard_publications WHERE key='price:BRK-B' ORDER BY id DESC LIMIT 1").fetchone()
    else:
        row = None
    return json.loads(row[0]) if row else None


def visible_publication(conn, symbol, publication, clock, now):
    """An older as-of read cannot use a later revision's prices or adjustment factors."""
    if not publication or not clock.get('closed_session') or clock['closed_session'] == clock['expected_session']:
        return publication

    def visible(item):
        try:
            received = ((item.get('source_receipt') or {}).get('prices') or {}).get('received_at')
            if (datetime.fromisoformat(item['collected_at']) > now
                    or (received and datetime.fromisoformat(received) > now)):
                return False
            if item['rows'][-1]['date'] <= clock['expected_session']:
                return True
            return bool(early_window(clock, now) and _verified_close(
                symbol, clock['closed_session'], item, now, clock['actual_close']))
        except (IndexError, KeyError, TypeError, ValueError):
            return False

    if visible(publication):
        return publication
    if symbol == 'QQQM':
        query = 'SELECT payload FROM publications WHERE julianday(published_at)<=julianday(?) ORDER BY id DESC'
    else:
        query = """SELECT payload FROM dashboard_publications WHERE key='price:BRK-B'
                   AND julianday(published_at)<=julianday(?) ORDER BY id DESC"""
    for row in conn.execute(query, (now.isoformat(),)):
        item = json.loads(row[0])
        if visible(item):
            return item
    return None


def navigation_clocks(path, now, clock, *, symbols=("QQQM", "BRK-B")):
    if not early_window(clock, now):
        return {}
    with connection(path, readonly=True) as conn:
        return {symbol: publication_clock(clock, now, symbol, _publication(conn, symbol))
                for symbol in symbols}


def refresh_us_dashboard(args, symbol, target, now, *, ai_observations=None):
    from .market_clock import timing
    started = monotonic()
    clock = timing(now, 'US')
    if symbol not in ('QQQM', 'BRK-B') or target != clock['closed_session']:
        return False
    with connection(args.db, readonly=True) as conn:
        ready = _verified_close(symbol, target, _publication(conn, symbol), now, clock['actual_close'])
    if not ready and symbol == 'BRK-B':
        from .asset_catalog import DATASETS
        from .dashboard_store import _collect_key
        from .tiingo_sources import TiingoDashboard
        source = TiingoDashboard(args.db.parent / 'dashboard-inputs', secrets_file=args.secrets_file, price_db=args.db)
        source = source.for_confirmed_close(target, now)
        if source is None:
            return False
        key = 'price:BRK-B'
        result = _collect_key(args.db, source, key, DATASETS[key], now, True, None, confirmed_close=target)
        if result['status'] in {'complete', 'current'}:
            with connection(args.db, readonly=True) as conn:
                committed = _publication(conn, symbol)
            as_of = now + timedelta(seconds=monotonic() - started)
            ready = _verified_close(symbol, target, committed, as_of, clock['actual_close'])
    if ready and ai_observations is not None:
        ai_observations.dashboard_refreshed()
    return bool(ready)
