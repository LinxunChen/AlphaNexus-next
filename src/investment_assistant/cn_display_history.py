"""Checkpoint each dashboard request independently of model OHLCV and deep rereads."""
import fcntl
import json
from datetime import UTC, date, datetime, timedelta

from .artifact_store import write_json
from .cn_fund_history import guarded_request
from .cn_prices import _positive, _records, fetch_cn_prices
from .market_clock import sessions
from .pipeline import digest
from .source_errors import SourceReadError
from .tushare_gateway import TUSHARE_ENDPOINT


def _values(receipt, identity):
    api, code, start, fields = identity
    query = receipt['params']
    if (receipt['gateway'] != TUSHARE_ENDPOINT or receipt['api'] != api or query['ts_code'] != code
            or query['start_date'] < start or receipt['sha256'] != digest(receipt['response'])
            or receipt['response']['data']['fields'] != fields.split(',')):
        raise ValueError('仪表盘行情分段回执身份、字段或摘要不符')
    rows = _records(receipt['response'], code)
    if set(rows) != set(sessions(query['start_date'],query['end_date'],'CN')):
        raise ValueError('Tushare fund daily/factor dates do not match full native trading calendar')
    for row in rows.values():
        _positive(row[fields.split(',')[-1]])
    return rows


def _combine(parts, identity, end, now):
    bars = {}  # type: dict
    for part in parts:
        stamp = datetime.fromisoformat(part['collected_at'])
        if not stamp.tzinfo or stamp > now:
            raise ValueError('仪表盘分段回执时间无效')
        rows = _values(part, identity)
        if any(bars[d] != rows[d] for d in bars.keys() & rows.keys()):
            raise ValueError('仪表盘历史开收行情或复权因子已修订；需全量复核')
        bars.update(rows)
    if set(bars) != set(sessions(identity[2],end,'CN')):
        raise ValueError('Tushare fund daily/factor dates do not match full native trading calendar')
    return bars


def fetch(asset, target, request, directory, *, use_cache=True, clock=None):
    """Only physical provider replies appear in raw_response, also for assembled tails."""
    directory.mkdir(parents=True, exist_ok=True)
    if not use_cache:
        return fetch_cn_prices(asset, target, lambda api,p,f: guarded_request(
            directory, api, lambda: request(api,p,f)))
    symbol = asset['symbol']
    prefix = directory / 'display'
    prefix.mkdir(exist_ok=True)
    now = clock or (lambda: datetime.now(UTC))
    originals, used = [], []  # type: tuple[list, list[dict]]
    force = prefix / (symbol + '.recheck')
    with (prefix / (symbol + '.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        full_check = force.exists()

        def chunk(api, params, fields):
            code, first, end = (params[k] for k in ('ts_code', 'start_date', 'end_date'))
            identity = [api, code, first, fields]
            path = prefix / (digest(identity) + '.json')
            old = {}  # type: dict
            if path.is_file():
                try:
                    saved = json.loads(path.read_bytes())
                    entry = saved['entry']
                    if saved['sha256'] != digest(entry) or entry['identity'] != identity:
                        raise ValueError('仪表盘分段来源已变')
                    _combine(entry['parts'], identity, entry['end'], now())
                    old = entry
                except (ValueError, KeyError, TypeError, OverflowError):
                    old = {}
            stamp = now()
            closed_chunk = end < target.replace('-', '')
            full = full_check or not old or end < old['end'] or (
                stamp - datetime.fromisoformat(old['full_at']) >= timedelta(days=7))
            ttl = timedelta(days=7) if closed_chunk else timedelta(hours=6)
            exact = not full and old['end'] == end and stamp-datetime.fromisoformat(old['checked_at']) < ttl
            if exact:
                parts = old['parts']
            else:
                start = first if full else max(first, (date.fromisoformat(old['end'])-timedelta(days=7)).strftime('%Y%m%d'))
                query = {**params, 'start_date':start}
                try:
                    value = guarded_request(directory, api, lambda: request(api,query,fields))
                except SourceReadError as exc:
                    if exc.evidence.get('network_attempted') is False and any(c['fresh_requests'] for c in used):
                        raise SourceReadError({**exc.evidence, 'network_attempted':True,
                                               'stage':'cooldown_after_partial_capture'}) from exc
                    raise
                part = {'api':api, 'params':query, 'response':value, 'gateway':TUSHARE_ENDPOINT,
                        'sha256':digest(value),'collected_at':now().isoformat()}
                _values(part, identity)
                parts = [part] if full else [*old['parts'],part]
                try:
                    bars = _combine(parts, identity, end, now())
                except ValueError:
                    force.touch()
                    raise
                if not old or end >= old['end']:
                    record = {'identity':identity,'parts':parts,'end':end, 'checked_at':part['collected_at'],
                              'full_at':part['collected_at'] if full else old['full_at']}
                    write_json(path, {'entry':record,'sha256':digest(record)})
            if exact:
                bars = _combine(parts, identity, end, now())
            originals.extend(parts)
            used.append({'api':api, 'start':first, 'end':end, 'fresh_requests':0 if exact else 1,
                         'received_at':[r['collected_at'] for r in parts]})
            columns = fields.split(',')
            return {'code':0,'data':{'fields':columns,'items':[[r[k] for k in columns] for r in bars.values()]}}

        result = fetch_cn_prices(asset, target, chunk)
        result['raw_response'] = originals
        result['history_chunks'] = used
        force.unlink(missing_ok=True)
        return result
