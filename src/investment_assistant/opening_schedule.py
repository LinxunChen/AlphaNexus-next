"""Reserve month-opening deadlines before ordinary collection and inspections."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .market_clock import calendar
from .notification_store import model_routes
from .storage import connection


def opening_window(now, market):
    cal = calendar(market)
    day = cal.date_to_session(now.astimezone(cal.tz).date().isoformat(), direction='next')
    if day.month == cal.previous_session(day).month:
        return None
    opening = cal.session_open(day).to_pydatetime()
    closing = cal.session_close(day).to_pydatetime()
    if opening - timedelta(minutes=30) <= now < opening + timedelta(seconds=60):
        return {'date': day.date().isoformat(), 'open': opening, 'close': closing}
    return None


def pending(primary, now):
    result = []
    for symbol, path in model_routes(primary).items():
        if not path.is_file():
            continue  # The ordinary consumer audit reports an unavailable DB.
        with connection(path, readonly=True) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='tracking_versions'").fetchone():
                continue
            row = conn.execute('SELECT id,payload FROM tracking_versions ORDER BY rowid DESC LIMIT 1').fetchone()
            if not row:
                continue
            metadata = json.loads(row['payload'])
            try:
                window = opening_window(now, metadata.get('market', 'US'))
            except ValueError:
                # Never infer an opening from another exchange's calendar.
                continue
            from .offline_settlement import applies
            if not window or window['date'] <= metadata['boundary'] or applies(symbol, window['date']):
                continue
            done = conn.execute('SELECT count(*) FROM tracking_executions WHERE version=? AND execution_date=?',
                                (row['id'], window['date'])).fetchone()[0]
            if done < 6:
                result.append({'symbol': symbol, 'path': path, 'window': window, 'metadata': metadata})
    return result


def poll(primary, now, *, secrets_file=None, runner=None):
    routes = pending(primary, now)
    if not routes:
        return {'active': False, 'results': {}}
    ready = [r for r in routes if now >= r['window']['open']]
    if not ready:
        return {'active': True, 'results': {}, 'reason': 'month-opening reservation'}

    from .futu_client import FutuClient
    # FutuClient serializes grant renewal only. Share its token while keeping
    # independent quote HTTP requests concurrent within the opening deadline.
    quotes = FutuClient()

    def run(route):
        if runner:
            return runner(route, now)
        from .observation_models import inputs_for_active_model as inputs_for
        from .tiingo_sources import TiingoTracking as TrackingInputs
        from .tracking import advance_tracking
        from .x0599_runtime import _TrackingSource, activation_valid, retain_checkpoint
        symbol, path = route['symbol'], route['path']
        source: TrackingInputs | _TrackingSource
        if symbol == 'QQQM':
            source = TrackingInputs(Path(primary).parent/'tracking-inputs')
        else:
            with connection(path, readonly=True) as conn:
                activation_valid(conn)
            inputs = inputs_for(Path(primary), secrets_file=secrets_file, symbol=symbol)
            # Reuse the admitted previous close instead of downloading years of
            # history before the time-critical opening quote.
            with connection(path, readonly=True) as conn:
                saved = conn.execute('SELECT s.payload FROM score_records r JOIN score_snapshots s ON s.id=r.snapshot_id WHERE r.model_version=? ORDER BY r.date DESC,r.rowid DESC LIMIT 1',
                                     (route['metadata']['model_version'],)).fetchone()
            if saved:
                inputs.snapshot = json.loads(saved[0])
            if hasattr(inputs, 'futu'):
                inputs.futu = quotes
            source = _TrackingSource(inputs, path)
        result = advance_tracking(path, source, now, symbol=symbol, scheduled=True,
            model_version=route['metadata']['model_version'],
            model_definition_id=route['metadata']['model_definition_id'])
        if symbol != 'QQQM' and result.get('status') == 'complete':
            retain_checkpoint(path, datetime.now(UTC))
        return result

    # Each registered asset has its own DB/writer. Start captures together inside
    # the existing 60-second rule; do not let the first source consume every slot.
    results = {}
    with ThreadPoolExecutor(max_workers=len(ready)) as pool:
        futures = {r['symbol']: pool.submit(run, r) for r in ready}
        for symbol, future in futures.items():
            try:
                results[symbol] = future.result()
            except Exception as exc:
                results[symbol] = {'status': 'failed', 'reason': type(exc).__name__}
    return {'active': True, 'results': results}
