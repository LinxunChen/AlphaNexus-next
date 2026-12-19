"""Bounded reuse of original Tushare fund bars with a fresh overlapping tail."""
import fcntl
import hashlib
import json
import math
import time
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError

from .artifact_store import write_json
from .market_clock import sessions
from .pipeline import digest
from .source_errors import SourceReadError, failure_detail
from .static_data_sources import ResearchSources, SourceRejected
from .tushare_gateway import TUSHARE_ENDPOINT

APIS = {
    'fund_daily': ('open', 'high', 'low', 'close', 'vol'),
    'fund_adj': ('adj_factor',),
}


def _rate_limit(exc):
    evidence = failure_detail(exc)
    if (evidence['classification'] == 'rate_limit' or evidence.get('provider_code') == 429
            or str(exc) == 'source rejected request code=429'):
        seconds = max(60, int(evidence.get('retry_after_seconds', 60)))
        root = exc
        seen = set()
        while root is not None and id(root) not in seen:
            seen.add(id(root))
            if isinstance(root, HTTPError) and root.headers:
                header = root.headers.get('Retry-After', '')
                if str(header).isdecimal():
                    return max(seconds, int(header))
                try:
                    until = parsedate_to_datetime(header)
                    return max(seconds, math.ceil((until - datetime.now(UTC)).total_seconds()))
                except (ValueError, TypeError, OverflowError):
                    break
            root = root.__cause__ or root.__context__
        return seconds
    return None


def guarded_request(directory, api, call):
    """Share a reported fund quota cooldown without sharing credentials or raw data."""
    hold = directory / 'tushare-fund-cooldown.json'
    with (directory / 'tushare-request.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if hold.exists():
            resume = datetime.fromisoformat(json.loads(hold.read_bytes())['retry_at'])
            if datetime.now(UTC) < resume:
                raise SourceReadError({'source': 'tushare', 'api': api, 'classification': 'source_cooldown',
                                       'stage': 'cooldown', 'retry_at': resume.isoformat(), 'immediate_retry': False,
                                       'network_attempted': False, 'retryable': True})
        try:
            return call()
        except (SourceReadError, SourceRejected) as exc:
            seconds = _rate_limit(exc)
            if seconds is None:
                raise
            evidence = failure_detail(exc)
            resume = datetime.now(UTC) + timedelta(seconds=seconds)
            write_json(hold, {'retry_at': resume.isoformat()})
            raise SourceReadError({**evidence, 'source': 'tushare', 'api': api, 'classification': 'rate_limit',
                                   'retry_at': resume.isoformat(), 'retryable': True, 'immediate_retry': False,
                                   'network_attempted': True}) from exc


def fund_request(source, directory, api, params, fields):
    def attempt_request():
        for attempt in range(2):
            time.sleep(3 if attempt else 1)
            try:
                return source._tushare_once(api, params, fields)
            except SourceRejected as exc:
                if attempt or isinstance(exc, SourceReadError) or _rate_limit(exc) is not None:
                    raise
        raise RuntimeError('unreachable fund request retry')

    def fetch():
        try:
            return guarded_request(directory, api, attempt_request)
        except SourceReadError as exc:
            if (exc.evidence.get('network_attempted') is False and
                    getattr(source, 'requests', 0) > getattr(source, 'fund_request_start', 0)):
                raise SourceReadError({**exc.evidence, 'network_attempted': True,
                                       'stage': 'cooldown_after_partial_capture'}) from exc
            raise

    pending = getattr(source, 'pending_fund_requests', None)
    if pending is None:
        return fetch()
    path, scope = pending
    key = digest([TUSHARE_ENDPOINT, api, params, fields])
    entries = {}
    if path.exists():
        try:
            saved = json.loads(path.read_bytes())
            if saved['scope'] == scope and saved['sha256'] == digest(saved['items']):
                entries = saved['items']
            if key in entries:
                prior = entries[key]
                when = datetime.fromisoformat(prior['fetched_at'])
                now = datetime.now(UTC)
                if now-timedelta(hours=6) <= when <= now:
                    values = _bars([prior],params['ts_code'],now)[api]
                    if set(values) == set(sessions(params['start_date'],params['end_date'],'CN')):
                        source.receipts.append(prior)
                        return list(values.values())
        except (KeyError, TypeError, ValueError, OverflowError):
            entries = {}
    rows = fetch()
    prior = source.receipts[-1]
    values = _bars([prior],params['ts_code'],datetime.now(UTC))[api]
    if set(values) == set(sessions(params['start_date'],params['end_date'],'CN')):
        entries[key] = prior
        write_json(path, {'scope':scope,'items':entries,'sha256':digest(entries)})
    return rows


def _bars(receipts, code, now, *, volume_bounds=None, open_bounds=None, revised=False):
    times = {}  # type: dict[tuple[str, str], datetime]
    values = {api: {} for api in APIS}  # type: dict[str, dict]
    for r in receipts:
        api, params, raw = r['api'], r['params'], r['body']
        when = datetime.fromisoformat(r['fetched_at'])
        if (when.tzinfo is None or when > now or params['ts_code'] != code or api not in APIS
                or hashlib.sha256(raw.encode()).hexdigest() != r['sha256']):
            raise ValueError('ETF行情回执的来源、取得时间或指纹不匹配')
        payload = json.loads(raw)
        if type(payload.get('code')) is not int or payload['code'] != 0:
            raise ValueError('ETF行情回执不成功')
        fields, items = payload['data']['fields'], payload['data']['items']
        if (len(fields) != len(set(fields)) or set(fields) != {'ts_code', 'trade_date', *APIS[api]}
                or len(items) >= 2000):
            raise ValueError('ETF行情回执字段或覆盖错误')
        seen = set()
        for item in items:
            row = dict(zip(fields, item, strict=True))
            day = date.fromisoformat(row['trade_date']).isoformat()
            if (row['ts_code'] != code or day in seen or
                    not params['start_date'] <= row['trade_date'] <= params['end_date']):
                raise ValueError('ETF行情回执标的或交易日错误')
            if any(type(row[k]) not in (int, float) or not math.isfinite(row[k])
                   or (row[k] < 0 if k == 'vol' else row[k] <= 0) for k in APIS[api]):
                raise ValueError('ETF行情回执存在无效价格、数量或复权因子')
            seen.add(day)
            if revised and day in values[api]:
                if when < times[api, day] or (when == times[api, day] and row != values[api][day]):
                    raise ValueError('ETF行情回执版本倒序或同一时间有冲突')
            elif (day in values[api] and row != values[api][day] and
                    not (api == 'fund_daily' and _daily_revision(values[api][day], row,
                         (open_bounds or {}).get(day), (volume_bounds or {}).get(day)))):
                raise ValueError('ETF行情回执重叠日期不一致')
            times[api, day] = when
            values[api][day] = row
    return values


def _grid(values, start, end):
    expected = set(sessions(start, end, 'CN'))
    if not expected or end not in expected or any(set(rows) != expected for rows in values.values()):
        raise ValueError('Tushare fund daily/factor dates do not match full native trading calendar')


class _Replay(ResearchSources):
    """Call the original normalizer with the verified original rows and no HTTP."""
    def __init__(self, values):
        self.values = values
        self.receipts = []

    def _tushare(self, api, params, fields):
        return [row for row in self.values[api].values()
                if params['start_date'] <= row['trade_date'] <= params['end_date']]


def _volume_only(old, new, bounds):
    """Bound all observed vintages to one per mille of the lowest positive volume."""
    return (old.keys() == new.keys() and all(old[k] == new[k] for k in old if k != 'vol')
            and 0 < bounds[0] <= min(old['vol'], new['vol']) <= max(old['vol'], new['vol']) <= bounds[1]
            and bounds[1] - bounds[0] <= .001 * bounds[0])


def _open_precision(before, after, bounds):
    from decimal import Decimal
    return (before.keys() == after.keys() and all(before[k] == after[k] for k in before if k != 'open')
            and bounds[0] <= min(before['open'], after['open']) <= max(before['open'], after['open']) <= bounds[1]
            and Decimal(str(bounds[1])) - Decimal(str(bounds[0])) <= Decimal('0.000001'))


def _daily_revision(before, after, open_span, volume_span):
    if before.keys() != after.keys() or any(before[k] != after[k] for k in before if k not in ('open','vol')):
        return False
    return ((before['open'] == after['open'] or open_span is not None
             and _open_precision({**before, 'vol':after['vol']}, after, open_span))
            and (before['vol'] == after['vol'] or volume_span is not None
                 and _volume_only({**before, 'open':after['open']}, after, volume_span)))


def _revision_receipt(directory, code, target, old, fresh, changes, outcome):
    """Bind unchanged prices and the two distinct provider bodies before old state can be replaced."""
    days = sorted(changes)
    def bodies(receipts):
        return [r for r in receipts if r['api'] in APIS and any(
            r['params']['start_date'] <= d.replace('-', '') <= r['params']['end_date'] for d in days)]
    before, after = bodies(old), bodies(fresh)
    event = dict(symbol=code, target=target, outcome=outcome, changes=changes,
                 endpoint=TUSHARE_ENDPOINT,
                 old_bodies=[{k:r[k] for k in ('api','params','sha256')} for r in before],
                 new_bodies=[{k:r[k] for k in ('api','params','sha256')} for r in after])
    ident = digest(event)
    folder = directory / 'revisions' / code
    for r in [*before, *after]:
        path = folder / 'bodies' / (r['sha256'] + '.json')
        if not path.exists():
            write_json(path, {k:r[k] for k in ('body','sha256')})
        saved = json.loads(path.read_bytes())
        if hashlib.sha256(saved['body'].encode()).hexdigest() != r['sha256']:
            raise ValueError('ETF历史修订原件指纹不符')
    path = folder / 'events' / (ident + '.json')
    if not path.exists():
        write_json(path, dict(event=event, first_seen=max(r['fetched_at'] for r in after),
                              old_received=[r['fetched_at'] for r in before],
                              new_received=[r['fetched_at'] for r in after]))
    if digest(json.loads(path.read_bytes())['event']) != ident:
        raise ValueError('ETF历史修订回执指纹不符')
    return ident


def _validate_overlap(old, new, *, full, target=None, bounds=None, open_bounds=None):
    overlap = old['fund_daily'].keys() & new['fund_daily'].keys()
    if not overlap:
        raise ValueError('ETF行情新旧回执没有重叠')
    scale = None
    updates = {}
    for day in sorted(overlap):
        if old['fund_daily'][day] != new['fund_daily'][day]:
            before, after = old['fund_daily'][day], new['fund_daily'][day]
            prior = (bounds or {}).get(day, [before['vol'], before['vol']])
            span = [min(prior[0], before['vol'], after['vol']), max(prior[1], before['vol'], after['vol'])]
            prior_open = (open_bounds or {}).get(day, [before['open'], before['open']])
            prices = [min(*prior_open, after['open']), max(*prior_open, after['open'])]
            if (target is None or day >= target or old['fund_adj'][day] != new['fund_adj'][day]
                    or not _daily_revision(before, after, prices if open_bounds is not None else None, span)):
                raise ValueError('ETF历史行情发生修订；须核验来源后再采用')
            if before['open'] != after['open']:
                open_bounds[day] = prices
            if before['vol'] != after['vol']:
                updates[day] = span
        ratio = new['fund_adj'][day]['adj_factor'] / old['fund_adj'][day]['adj_factor']
        scale = ratio if scale is None else scale
        if (not full and ratio != 1) or not math.isclose(ratio, scale, rel_tol=1e-10, abs_tol=0):
            raise ValueError('ETF历史复权因子发生修订；须全量核验')
    if updates and any(old['fund_adj'][d] != new['fund_adj'][d] for d in overlap):
        raise ValueError('复权基准与成交量同时变化，须分别核验')
    if updates:
        # A fresh tail or repeated small changes cannot reset prior discrepancies.
        # For any 20 source sessions, bound the sum of full vintage spreads.
        pool = {**(bounds or {}), **updates}
        recent = []
        for day in sorted(old['fund_daily']):
            low, high = pool.get(day, (1, 1))
            recent.append((high-low)/low)
            recent = recent[-20:]
            if math.fsum(recent) > .002:
                raise ValueError('多个日期累计成交量修订须单独核验')
    return updates


def _retain_wait(directory, symbol, first, end, fresh, observed):
    # The retry cache intentionally drops incomplete windows. Retain both
    # successful provider responses separately, including any reused chunks.
    receipts = [{key: row[key] for key in ('api', 'params', 'body', 'sha256', 'fetched_at')} for row in fresh]
    document = dict(version='cn-fund-wait-v1', symbol=symbol, endpoint=TUSHARE_ENDPOINT,
                    start=first, target=end, observed_at=observed.isoformat(), receipts=receipts)
    key = digest(document)
    try:
        write_json(directory / 'wait-receipts' / (key + '.json'), document)
    except OSError:
        # Keep the retryable decision. L3 must report the missing proof.
        return {'wait_receipt_error': 'unavailable'}
    return {'wait_receipt': key}


def prices(source, asset, start, end, directory, clock=None):
    """Only called by the live model/tracking route. Independent deep checks stay cold."""
    symbol = asset['symbol']
    if symbol not in {'159361', '159209', '518850', '563020'} or asset['market'] != 'CN':
        raise ValueError('ETF行情留存标的不匹配')
    now = clock or (lambda: datetime.now(UTC))
    code = symbol + ('.SH' if symbol.startswith('5') else '.SZ')
    identity = [TUSHARE_ENDPOINT, code, start, asset['source'], 'fund_daily+fund_adj/qfq-v1']
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (symbol + '.json')
    force = directory / (symbol + '.recheck')
    with (directory / (symbol + '.lock')).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old, bars = {}, {}  # type: tuple[dict, dict]
        if path.is_file():
            try:
                stored = json.loads(path.read_bytes())
                state = stored['state']
                if stored['digest'] != digest(state) or state['identity'] != identity:
                    raise ValueError('ETF行情留存身份或摘要不符')
                bars = _bars(state['receipts'], code, now(), volume_bounds=state.get('volume_bounds'),
                             open_bounds=state.get('open_bounds'), revised=bool(state.get('revision_receipts')))
                _grid(bars, start, state['end'])
                old = state
            except (KeyError, TypeError, ValueError, OverflowError):
                old, bars = {}, {}
        observed = now()
        if old and end < old['end']:
            # A historical/manual request cannot replace a more recent state.
            return source.prices(asset, start, end)
        full = (not old or force.exists() or observed - datetime.fromisoformat(old['full_at']) >= timedelta(days=7)
                or date.fromisoformat(end) - date.fromisoformat(old['end']) > timedelta(days=7))
        same = old and end == old['end'] and not full and (
            observed - datetime.fromisoformat(old['checked_at']) < timedelta(hours=6))
        if same:
            receipts = old['receipts']
            source.receipts.extend(receipts)
            result = _Replay(bars).prices(asset, start, end)
        else:
            first = start if full else max(start, (date.fromisoformat(old['end']) - timedelta(days=7)).isoformat())
            pending = directory / (symbol + '.pending.json')
            scope = digest([identity, first, end, force.stat().st_mtime_ns if force.exists() else None])
            source.pending_fund_requests = (pending, scope)
            count = len(source.receipts)
            try:
                source.prices(asset, first, end)
                fresh = source.receipts[count:]
                incoming = _bars(fresh, code, now())
                _grid(incoming, first, end)
            except ValueError as exc:
                if str(exc) not in {'Tushare price/factor history differs',
                                    'Tushare fund daily/factor dates do not match full native trading calendar'}:
                    raise
                fresh = source.receipts[count:]
                incoming = _bars(fresh, code, now())
                expected = set(sessions(first, end, 'CN'))
                if (end not in expected or {r['api'] for r in fresh} != set(APIS)
                        or any(set(rows) not in (expected, expected - {end}) for rows in incoming.values())):
                    raise
                missing = sorted(api for api, rows in incoming.items() if end not in rows)
                if not missing:
                    raise
                raise SourceReadError(dict(source='tushare', api='+'.join(missing), provider_code=0,
                    stage='calendar', classification='target_not_published', retryable=True, target=end,
                    symbol=symbol, received_through={api:max(rows, default=None) for api,rows in incoming.items()},
                    receipt_sha256=[r['sha256'] for r in fresh],
                    **_retain_wait(directory, symbol, first, end, fresh, now())),
                    message='等待 ETF 当日收盘行情和复权因子') from exc
            bounds = dict((old or {}).get('volume_bounds', {}))
            evidence = list((old or {}).get('volume_revision_receipts', []))
            open_bounds = dict((old or {}).get('open_bounds', {}))
            open_receipts = list((old or {}).get('open_revision_receipts', []))
            recovered_opens = dict((old or {}).get('recovered_open_baselines', {}))
            if old and force.is_file() and force.stat().st_size:
                refusal = json.loads(force.read_bytes())
                entry = directory / 'revisions' / code / 'events' / (refusal['event'] + '.json')
                held = json.loads(entry.read_bytes())
                if (refusal['accepted'] != digest(old) or digest(held['event']) != refusal['event']
                        or held['event']['outcome'] != 'held' or held['event']['symbol'] != code
                        or not full):
                    raise ValueError('ETF历史修订回执与上次合格行情不一致')
                if min(datetime.fromisoformat(r['fetched_at']) for r in fresh) > max(
                        datetime.fromisoformat(t) for t in held['new_received']):
                    recovered_opens.update({d:{'event':refusal['event'], 'open':bars['fund_daily'][d]['open']}
                                            for d in open_bounds})
                    bounds, open_bounds = {}, {}
            revisions = list(old.get('revision_receipts', []))
            if old:
                changed = {d:{api:[bars[api][d], incoming[api][d]] for api in APIS if bars[api][d] != incoming[api][d]}
                           for d in bars['fund_daily'].keys() & incoming['fund_daily'].keys()
                           if any(bars[api][d] != incoming[api][d] for api in APIS)}
                try:
                    if changed and end >= '2026-12-15':
                        # Compare independent, complete deliveries only. Never splice incompatible bases.
                        if not full:
                            _bars([*old['receipts'], *fresh], code, now(), revised=True)
                        revision = _revision_receipt(directory, code, end, old['receipts'], fresh, changed, 'latest_valid')
                        if revision not in revisions:
                            revisions.append(revision)
                        updates = {}
                    else:
                        updates = _validate_overlap(bars, incoming, full=full, target=end, bounds=bounds, open_bounds=open_bounds)
                    opens = {d: change for d, change in changed.items() if 'fund_daily' in change
                             and change['fund_daily'][0]['open'] != change['fund_daily'][1]['open']}
                    if opens and end < '2026-12-15':
                        receipt = _revision_receipt(directory, code, end, old['receipts'], fresh, opens, 'open_precision')
                        if receipt not in open_receipts:
                            open_receipts.append(receipt)
                    if updates:
                        receipt = _revision_receipt(directory, code, end, old['receipts'], fresh, {d:changed[d] for d in updates},
                                                    'volume_and_open_precision' if opens.keys() & updates.keys() else
                                                    'volume_only;open_close_factors_unchanged')
                        if receipt not in evidence:
                            evidence.append(receipt)
                        bounds.update(updates)
                except ValueError:
                    if changed:
                        held_id = _revision_receipt(directory, code, end, old['receipts'], fresh, changed, 'held')
                        write_json(force, {'event':held_id, 'accepted':digest(old)})
                    else:
                        force.touch()
                    raise
            receipts = fresh if full else [*old['receipts'], *fresh]
            bars = incoming if full else {api: {**bars[api], **incoming[api]} for api in APIS}
            _grid(bars, start, end)
            if not full:
                source.receipts[count:count] = old['receipts']
            result = _Replay(bars).prices(asset, start, end)
            stamp = now().isoformat()
            state = {'identity': identity, 'receipts': receipts, 'end': end, 'checked_at': stamp,
                     'full_at': min(r['fetched_at'] for r in fresh) if full else old['full_at']}
            if revisions:
                state['revision_receipts'] = revisions
            if recovered_opens:
                state['recovered_open_baselines'] = recovered_opens
            if open_receipts:
                state.update(open_bounds=open_bounds, open_revision_receipts=open_receipts)
            if evidence:
                state.update(volume_bounds=bounds, volume_revision_receipts=evidence)
            write_json(path, {'state': state, 'digest': digest(state)})
            force.unlink(missing_ok=True)
            pending.unlink(missing_ok=True)
        # Preserve the original observation time for each bar when rebuilding its normalized units.
        for row in result['rows']:
            day = row['trade_date'].replace('-', '')
            row['source_timestamp'] = max(r['fetched_at'] for r in receipts
                                          if r['params']['start_date'] <= day <= r['params']['end_date'])
        result['raw']['responses'] = receipts
        result['price_capture'] = {
            'mode': 'retained_target' if same else 'full' if full else 'overlapping_tail',
            'full_at': old['full_at'] if same else state['full_at'],
            'latest_response_at': max(r['fetched_at'] for r in receipts),
            'response_sha256': [r['sha256'] for r in receipts],
        }
        active = old if same else state
        if active.get('recovered_open_baselines'):
            result['price_capture']['recovered_open_baselines'] = active['recovered_open_baselines']
        if active.get('revision_receipts'):
            result['price_capture']['revision_receipts'] = active['revision_receipts']
        if active.get('open_revision_receipts'):
            result['price_capture']['open_revision_receipts'] = active['open_revision_receipts']
        if active.get('volume_revision_receipts'):
            result['price_capture']['volume_revision_receipts'] = active['volume_revision_receipts']
        return result
