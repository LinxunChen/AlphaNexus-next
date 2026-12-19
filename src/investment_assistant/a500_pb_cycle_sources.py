"""Historical CSI 800 PB plus same-provider updates for A500 cycle scoring."""
import csv
import fcntl
import gzip
import hashlib
import io
import json
import math
import re
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from . import a500_pb_cycle_model as model
from .artifact_store import write_json
from .dashboard_sources import DashboardSources, _http_bytes
from .market_clock import sessions
from .pipeline import digest
from .source_errors import SourceReadError, provider_rejection
from .source_vintages import RevisionLimitError
from .x0599_sources import X0599Inputs, _TushareCN

SEED = Path(__file__).resolve().parents[2] / "config/a500-pb-cycle-history.csv.gz"
SEED_HASH = "8c5907c63a0956dab03d8ac8087e8e62cfc64f2147a6d00401b1546160f877cb"
SEED_END = "2026-10-23"


ENDPOINT = 'cn/index/fundamental'
MAX_OBJECT = 256 * 1024
MAX_JOURNAL_BYTES = 16 * 1024 * 1024
POINT_SPAN = Decimal('0.00002')
WINDOW_SPAN = Decimal('0.00006')
APPEND_SCHEMA = 'a500-pb-frozen-append-v1'
LATEST_SCHEMA = 'a500-pb-latest-v2'
CORRECTION_POLICY = 'latest-relative-to-last-accepted-v1'


def latest_policy():
    from .factor_catalog import _part, _release
    return _part(_release('2026-12-12T10:00:00+08:00'), 'a500_revision_policy')

DATE = re.compile(r'\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})?)?\Z')
SCHEMA = (
    'CREATE TABLE IF NOT EXISTS objects (sha256 TEXT PRIMARY KEY, body_gzip BLOB NOT NULL)',
    'CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, sha256 TEXT UNIQUE NOT NULL, target TEXT NOT NULL, evidence TEXT NOT NULL)',
)


class PBSource(DashboardSources):
    def read_pb_batch(self, params):
        # This adapter always requests this single public metric. The request body is never archived.
        secret = self._credential('lixinger_api_token', 'LIXINGER_API_TOKEN')
        start = datetime.now(UTC).isoformat()
        raw = _http_bytes('https://open.lixinger.com/api/' + ENDPOINT, body={**params, 'token': secret})
        end = datetime.now(UTC).isoformat()
        duplicated_key = False
        def object_from_pairs(pairs):
            nonlocal duplicated_key
            obj = dict(pairs)
            if len(obj) != len(pairs):
                duplicated_key = True
            return obj
        try:
            payload = json.loads(raw, object_pairs_hook=object_from_pairs)
        except (ValueError, UnicodeDecodeError):
            raise ValueError('source returned invalid JSON') from SourceReadError({
                'stage': 'decode', 'classification': 'invalid_json', 'retryable': False})
        if not isinstance(payload, dict) or payload.get('code') != 1 or not isinstance(payload.get('data'), list):
            detail = (provider_rejection(payload.get('code'), payload.get('message', '')) if isinstance(payload, dict)
                      else {'stage': 'decode', 'classification': 'invalid_json', 'retryable': False})
            raise RuntimeError('Lixinger rejected display source request') from SourceReadError(dict(
                detail, source='lixinger', api=ENDPOINT))
        rows = payload['data']
        # Vendor additions or arbitrary text cannot go to disk, even on an otherwise valid response.
        allowed = (not duplicated_key and len(raw) <= MAX_OBJECT and set(payload) <= {'code', 'message', 'msg', 'data'}
                   and all(payload.get(k) in (None, '', 'success', 'Success', '成功') for k in ('message','msg'))
                   and not (secret and secret.encode() in raw)
                   and all(isinstance(r, dict) and set(r) <= {'date','stockCode','pb.mcw'}
                           and isinstance(r.get('stockCode'),str) and re.fullmatch(r'[0-9]{6}',r['stockCode']) and isinstance(r.get('date'), str)
                           and DATE.fullmatch(r['date']) for r in rows)
                   and all(r.get('pb.mcw') is None or type(r['pb.mcw']) in (int,float) for r in rows))
        return rows, dict(requested_at=start, received_at=end, provider_code=1,
                          decoded_body_sha256=hashlib.sha256(raw).hexdigest(),
                          original=raw if allowed else None)


def batch(provider, query):
    if hasattr(provider, 'read_pb_batch'):
        return provider.read_pb_batch(query)
    # Legacy in-process readers expose decoded rows only. Keep this provenance explicit.
    start = datetime.now(UTC).isoformat()
    rows = provider._lixinger(ENDPOINT, query)
    return rows, dict(requested_at=start, received_at=datetime.now(UTC).isoformat(),
                      provider_code=None, decoded_body_sha256=None, original=None)


def overlap_differences(overlap, combined, values, *, policy=APPEND_SCHEMA):
    diffs = []
    for day in overlap:
        old, new = combined[day], values.get(day)
        delta = None if new is None else Decimal(str(new)) - Decimal(str(old))
        # Match the established binary-float gate at its boundary. Decimal is for audit display.
        failed = (delta is None or abs(delta) > Decimal(latest_policy()['point_span']) if policy == LATEST_SCHEMA
                  else new is None or abs(new-old)>1e-5)
        diffs.append(dict(date=day, old=old, received=new, difference=str(delta) if delta is not None else None,
                          status=('row_absent' if day not in values else 'null' if new is None else
                                  'revision_exceeds_limit' if failed else 'matched')))
    return diffs


def append_journal(directory,target):
    day = date.fromisoformat(target)
    return directory / ('frozen-append-' + day.strftime('%Y-%m') + '.sqlite3')


def record(directory, target, baseline, diffs, deliveries, *, review=None, previous=None, refused=None):
    journal = append_journal(directory,target) if review else directory / 'rejected-pb.sqlite3'
    with closing(sqlite3.connect(journal, timeout=5)) as conn:
        page_size = conn.execute('PRAGMA page_size').fetchone()[0]
        conn.execute(f'PRAGMA max_page_count={MAX_JOURNAL_BYTES // page_size}')
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            for sql in SCHEMA:
                conn.execute(sql)
            if review:
                conn.execute('CREATE TABLE IF NOT EXISTS transitions(identity TEXT PRIMARY KEY,event_sha256 TEXT NOT NULL)')
                identity = digest([review['policy'],target,baseline['state_file_sha256'],
                                   [(q,m['decoded_body_sha256']) for q,_,m in deliveries],review])
                prior = conn.execute('SELECT event_sha256 FROM transitions WHERE identity=?',(identity,)).fetchone()
                if prior:
                    return {'target':target,'sha256':prior[0]}
            calls = []
            for query, rows, material in deliveries:
                body = material['original']
                form = 'decoded_http_body'
                if body is None:
                    form = 'allowlisted_rows'
                    safe = [{'stockCode':r.get('stockCode'),'date':str(r.get('date',''))[:10],'pb.mcw':r.get('pb.mcw')}
                            for r in rows if isinstance(r,dict) and re.fullmatch(r'[0-9]{6}',str(r.get('stockCode','')))
                            and DATE.fullmatch(str(r.get('date',''))) and (r.get('pb.mcw') is None or
                            type(r['pb.mcw']) in (float,int) and math.isfinite(r['pb.mcw']))]
                    body = json.dumps(safe, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
                if len(body) > MAX_OBJECT:
                    raise ValueError('拒收原件超过单件证据上限')
                sha = hashlib.sha256(body).hexdigest()
                packed = gzip.compress(body, mtime=0)
                conn.execute('INSERT OR IGNORE INTO objects VALUES (?,?)', (sha, packed))
                retained = conn.execute('SELECT body_gzip FROM objects WHERE sha256=?', (sha,)).fetchone()[0]
                if gzip.decompress(retained) != body:
                    raise ValueError('拒收原件存档指纹不符')
                calls.append({**{k:v for k,v in material.items() if k != 'original'},
                              'object_sha256': sha, 'representation': form,
                              'start_date':query['startDate'], 'end_date':query['endDate']})
            evidence = dict(schema=review['policy'] if review else 'a500-pb-rejected-v1', asset='159361', subject='000906', field='pb.mcw',
                            endpoint=ENDPOINT, target=target, baseline=baseline, limit=1e-5, overlap=diffs, calls=calls)
            if target >= latest_policy()['effective_from'][:10]:
                rule=latest_policy()
                evidence.pop('limit')
                evidence.update(rule=rule['schema'],limits={k:rule[k] for k in ('point_span','window_span')},
                                series=rule['series'])
            if review:
                for key, body in previous.items():
                    sha = hashlib.sha256(body).hexdigest()
                    conn.execute('INSERT OR IGNORE INTO objects VALUES (?,?)',(sha,gzip.compress(body,mtime=0)))
                    if gzip.decompress(conn.execute('SELECT body_gzip FROM objects WHERE sha256=?',(sha,)).fetchone()[0]) != body:
                        raise ValueError('冻结版本的原件指纹不符')
                    baseline[key] = sha
                evidence['review'] = review
            if refused:
                evidence['refused_ranges'] = refused
            event_id = digest(evidence)
            conn.execute('INSERT OR IGNORE INTO events(sha256,target,evidence) VALUES (?,?,?)',
                         (event_id,target,json.dumps(evidence,allow_nan=False)))
            if refused:
                conn.execute('CREATE TABLE IF NOT EXISTS refused_dates(day TEXT PRIMARY KEY,event_sha256 TEXT)')
                conn.executemany('INSERT OR REPLACE INTO refused_dates VALUES (?,?)', [(day,event_id) for day in refused])
            if review:
                conn.execute('INSERT INTO transitions VALUES (?,?)',(identity,event_id))
    return {'target':target,'sha256':event_id} if review else event_id


def refusal_bounds(directory, first, earlier, references=None):
    """A subsequent smaller edit cannot erase a verified excessive vintage from the decision window."""
    path = directory / 'rejected-pb.sqlite3'
    if references == [] or not path.is_file() and references is None:
        return earlier, []
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as conn:
        if references is None:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='refused_dates'").fetchone():
                return earlier, []
            references = sorted(row[0] for row in conn.execute(
                'SELECT DISTINCT event_sha256 FROM refused_dates WHERE day>=?',(first,)))
        bounds = dict(earlier)
        for reference in references:
            row = conn.execute('SELECT evidence FROM events WHERE sha256=?',(reference,)).fetchone()
            event = json.loads(row[0]) if row else {}
            if digest(event)!=reference or event.get('rule')!=LATEST_SCHEMA:
                raise ValueError('超限修订原件的回执缺失或损坏')
            for day,(lo,hi) in event['refused_ranges'].items():
                if day >= first:
                    old_lo,old_hi = bounds.get(day,(lo,hi))
                    bounds[day]=[min(old_lo,lo),max(old_hi,hi)]
        return bounds,references


def checked_refusal_bounds(directory, first, retained, references, previous_review, accepted, received, deliveries,
                           *, correction=False):
    """Reconstruct the baseline used to evaluate this delivery; older receipts retain their original rule."""
    closed = set(previous_review.get('restored_refusals', []))
    effective = dict(retained)
    pending = sorted(set(references) - closed)
    for ref in pending:
        span, _ = refusal_bounds(directory, first, {}, [ref])
        affected = [d for d, limits in span.items() if list(limits) != list(retained.get(d, []))]
        if correction and not affected:
            # The disputed dates have left the scoring window.
            closed.add(ref)
            continue
        if affected and all(accepted.get(d) is not None and received.get(d) is not None
                            and (correction or received[d] == accepted[d]) for d in affected):
            with closing(sqlite3.connect((directory/'rejected-pb.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as conn:
                event = json.loads(conn.execute('SELECT evidence FROM events WHERE sha256=?',(ref,)).fetchone()[0])
            last_refusal = max(datetime.fromisoformat(c['received_at']) for c in event['calls'])
            fresh = all(any(q['startDate'] <= d <= q['endDate'] and
                            datetime.fromisoformat(m['requested_at']) > last_refusal
                            for q, _, m in deliveries) for d in affected)
            if fresh:
                closed.add(ref)
                continue
        if correction:
            raise ValueError('先前超限的日期还没有全部收到拒收之后的新原件：' + '、'.join(affected))
        effective, _ = refusal_bounds(directory, first, effective, [ref])
    # compare_frozen checks every received change against the last accepted series, including the
    # sum over the scoring window. The new baseline is committed only after that full check succeeds.
    return ({} if correction and pending else effective), sorted(closed)


def frozen_review(directory, marker):
    """Read and authenticate the exact transition, precursor and original responses, without a writer."""
    path = append_journal(directory,marker['target']).resolve()
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as conn:
        row = conn.execute('SELECT evidence FROM events WHERE sha256=?',(marker['sha256'],)).fetchone()
        if not row:
            raise ValueError('冻结版本比较回执缺失')
        event = json.loads(row[0])
        if (digest(event) != marker['sha256'] or event['target'] != marker['target'] or
                event['schema'] not in (APPEND_SCHEMA, LATEST_SCHEMA)):
            raise ValueError('冻结版本比较回执指纹不符')
        keys = ([event['baseline'][k] for k in ('prior_state_bytes','prior_receipt_bytes')]
                if event['baseline']['previous_verified_receipt'] or event['schema'] == APPEND_SCHEMA else [])
        keys.extend(c['object_sha256'] for c in event['calls'])
        for key in keys:
            raw = conn.execute('SELECT body_gzip FROM objects WHERE sha256=?',(key,)).fetchone()
            if not raw or hashlib.sha256(gzip.decompress(raw[0])).hexdigest() != key:
                raise ValueError('历史状态或供应商原件指纹不符')
        return event


def impact_band(grid, adopted, bounds):
    """Bound any combination of retained supplier vintages using the registered model and its median."""
    future = sessions(grid[-1],(date.fromisoformat(grid[-1])+timedelta(days=32)).isoformat(),'CN')[1:model.LAG+2]
    if len(future) != model.LAG+1:
        raise ValueError('缺少用于对齐滞后和月末的后续交易日')
    days = grid + future
    def frame(which):
        rows = [dict(date=d,value=bounds.get(d,[adopted.get(d)]*2)[which] if which is not None else adopted.get(d)) for d in days]
        return model.components({'series':{'market800_pb':{'observations':rows}},'prices':[{'date':d} for d in days]})
    frozen, lower, upper = frame(None),frame(0),frame(1)
    def score(point, median):
        return 5 - 5 * math.tanh(math.log(point/median) / math.log(model.SCALE))
    checked = {}
    current_anchor = len(grid)-model.LAG-1
    first = min(current_anchor, grid.index(min(bounds))) if bounds else current_anchor
    for index in range(max(first,model.WINDOW-1),len(grid)):
        source_day, scoring_day = grid[index], days[index+model.LAG]
        lo, hi, base = (f.iloc[index+model.LAG] for f in (lower,upper,frozen))
        if not all(math.isfinite(n) and n>0 for n in (lo.pb,hi.pb,lo['median'],hi['median'],base.pb,base['median'])):
            raise ValueError('需采用的1260日窗口缺值')
        a, b = score(hi.pb,lo['median']), score(lo.pb,hi['median'])
        s = float(base.pb_cycle)
        if not math.isclose(s,score(base.pb,base['median']),abs_tol=1e-12,rel_tol=0):
            raise ValueError('实际模型与独立公式不符')
        month_end = scoring_day[:7] != days[index+model.LAG+1][:7]
        if not (f'{a:.2f}' == f'{s:.2f}' == f'{b:.2f}') or month_end and a!=b:
            raise ValueError('历史修订可能改变两位显示分数或月末模拟仓位')
        checked[scoring_day] = dict(source_day=source_day, frozen=s, low=a, high=b, month_end=month_end)
    target = grid[-1]
    return dict(points=len(checked), compared_sha256=digest(checked), through=max(checked),
                current=checked.get(target), max_score_span=max(r['high']-r['low'] for r in checked.values()),
                checked_month_ends=sum(r['month_end'] for r in checked.values()))


def _confirmed_revision(directory, references, grid, old, received, deliveries, state_sha, bounds):
    """Reopen a small revision only on two matching, separately timed original API replies."""
    from statistics import median
    from .market_clock import calendar
    from .market_notifications import score_deadline

    target = grid[-1]
    window = grid[-model.WINDOW-model.LAG:-model.LAG]
    cal = calendar('CN')
    limit = score_deadline('CN', target)
    close = cal.session_close(target).to_pydatetime()
    if (len(window) != model.WINDOW or not state_sha or not directory or len(references) != 1
            or cal.next_session(target).month != date.fromisoformat(target).month):
        return None
    ref, = references
    changed = {day for day in window if day in bounds and old.get(day) != received.get(day)}
    if not changed or any(received.get(day) is None for day in changed):
        return None
    with closing(sqlite3.connect((directory/'rejected-pb.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as conn:
        row = conn.execute('SELECT evidence FROM events WHERE sha256=?', (ref,)).fetchone()
        prior = json.loads(row[0]) if row else {}
        if (digest(prior) != ref or prior.get('schema') != 'a500-pb-rejected-v1'
                or prior.get('series') != latest_policy()['series'] or prior.get('target') != target
                or prior.get('baseline', {}).get('state_file_sha256') != state_sha
                or not changed.issubset(prior.get('refused_ranges', {}))):
            return None
        first = {}
        first_end = close
        for call in prior['calls']:
            key = call['object_sha256']
            packed = conn.execute('SELECT body_gzip FROM objects WHERE sha256=?', (key,)).fetchone()
            if not packed:
                raise ValueError('市净率首次收件原件缺失')
            raw = gzip.decompress(packed[0])
            body = json.loads(raw)
            stamp = datetime.fromisoformat(call['received_at'])
            if (call['representation'] != 'decoded_http_body' or call['provider_code'] != 1
                    or key != call['decoded_body_sha256'] or hashlib.sha256(raw).hexdigest() != key
                    or body.get('code') != 1 or not close <= datetime.fromisoformat(call['requested_at']) <= stamp <= limit):
                return None
            points = parse_rows(body['data'], call['start_date'], call['end_date'], set(grid))
            if first.keys() & points.keys():
                return None
            first.update(points)
            first_end = max(first_end, stamp)
    if not deliveries or not all(first_end + timedelta(minutes=10) <= datetime.fromisoformat(m['requested_at'])
                                 <= datetime.fromisoformat(m['received_at']) <= limit for _,_,m in deliveries):
        return None
    if any(first.get(d) != received[d] for d in changed):
        return None
    # A newly appended point is common to both windows only if both responses contain it.
    if any(old.get(d) is None and first.get(d) != received.get(d) for d in window):
        return None
    before = [old.get(d) if old.get(d) is not None else received.get(d) for d in window]
    after = [received.get(d, old.get(d)) for d in window]
    if any(type(v) not in (int,float) or not math.isfinite(v) or v <= 0 for v in before + after):
        return None

    def calculate(points):
        return 5 - 5 * math.tanh(math.log(points[-1]/median(points))/math.log(model.SCALE))

    delta = abs(calculate(before) - calculate(after))
    if not delta < .005:
        return None
    return dict(policy='matched-pb-impact-v1', first_receipt=ref, first_received_at=first_end.isoformat(),
                compared_days=sorted(changed), window_points=len(window), score_difference=delta,
                prior_window_sha256=digest(list(zip(window,before,strict=True))))


def receipt_model(version):
    from . import a500_pb_cycle_today_model as today
    definitions = {
        model.VERSION: (model, 'fa4f4e240ceff550d185f838e605cb33fece942fdef910eb0677991bac92522b'),
        today.VERSION: (today, '1b33609ce572494f5889e0d190aee3d208fc841cc7709dd05cf6567823d7619a'),
    }
    match = definitions.get(version)
    if not match or digest(match[0].definition()) != match[1]:
        raise ValueError('冻结修订比较尚未核准用于这个模型或用途')
    return match[0]


def compare_frozen(grid, combined, values, deliveries, earlier_bounds, *, policy=APPEND_SCHEMA, previous_review=None,
                   directory=None, prior_refusals=(), state_sha=None, latest_valid=False, scoring_model=model):
    active = receipt_model(scoring_model.VERSION)
    if active is not model and (not latest_valid or policy != LATEST_SCHEMA):
        raise ValueError('当日模型只接受最新有效版收件规则')
    if not all(m['original'] and m['provider_code']==1 and json.loads(m['original'])['data']==rows and
               hashlib.sha256(m['original']).hexdigest()==m['decoded_body_sha256'] for _,rows,m in deliveries):
        raise ValueError('缺少可核验的同一接口原始成功响应')
    requested = grid[grid.index(deliveries[0][0]['startDate']):]
    if policy == LATEST_SCHEMA:
        anchor = grid[-1-active.LAG]
        if any(values.get(d) is None for d in requested if d<=anchor):
            raise ValueError('采用窗口内的市净率缺值')
    elif (set(values)!=set(requested) or any(values[day] is None for day in requested)
            or sum(len(rows) for _,rows,_ in deliveries)!=len(requested)):
        raise ValueError('请求的交易日、数值或字段覆盖不完整')
    new = {}
    latest = max(day for day,v in combined.items() if v is not None)
    for i, day in enumerate(requested):
        if policy == LATEST_SCHEMA and values.get(day) is None:
            continue
        if combined.get(day) is None:
            if day <= latest and policy != LATEST_SCHEMA:
                raise ValueError('旧历史中间缺口须单独核验')
            prior_value = (combined.get(requested[i-1]) or values.get(requested[i-1])) if i else None
            if prior_value is None and policy == LATEST_SCHEMA:
                prior_value = next((values.get(d) or combined[d] for d in reversed(grid[:grid.index(day)])
                                    if values.get(d) or combined.get(d)),None)
            if prior_value is None or (not latest_valid and abs(values[day]/prior_value-1)>0.10):
                raise ValueError('新增市净率与前一交易日变动超过10%')
            new[day]=values[day]
    if policy == LATEST_SCHEMA:
        from .source_vintages import revised_values
        rule = latest_policy()
        if active is not model:
            rule = dict(rule, lag=active.LAG, scoring_model=active.VERSION)
        if (rule['schema'] != policy or rule['series'] != dict(source='lixinger', endpoint=ENDPOINT,
                subject='000906', field='pb.mcw', unit='倍') or (rule['window'],rule['lag']) != (active.WINDOW,active.LAG)):
            raise ValueError('新版市净率规则的来源、单位或评分窗口不一致')
        received = {d:v for d,v in values.items() if v is not None}
        first = grid[-active.WINDOW-active.LAG]
        extra = {}
        confirmed = None
        if latest_valid:
            extra['revision_mode'] = 'latest_valid'
        elif grid[-1] >= '2026-12-15':
            # Don't replace a retained point before its lagged scoring day.
            received = {d:v for d,v in received.items() if d <= anchor or combined.get(d) is None}
            # Separately retain the entire span of reviewed edits. A later small correction
            # must not reset either the daily or the rolling aggregate outer limit.
            prior = (previous_review or {}).get('impact_ranges', (previous_review or {}).get('retained_ranges', {}))
            _, spans, absolute = revised_values(combined, received, prior, since=first, through=anchor,
                point_limit=Decimal('0.0005'), window_limit=Decimal('0.001'))
            extra = dict(impact_ranges=spans, impact_total=str(absolute))
        try:
            changes, bounds, total = revised_values(combined, received, earlier_bounds,
                since=first, through=anchor, point_limit=None if latest_valid else Decimal(rule['point_span']),
                window_limit=None if latest_valid else Decimal(rule['window_span']))
        except RevisionLimitError as exc:
            if not extra:
                raise
            confirmed = _confirmed_revision(directory, prior_refusals, grid, combined, values, deliveries,
                                              state_sha, exc.bounds)
            if not confirmed:
                from .market_clock import calendar
                exc.awaiting_confirmation = (calendar('CN').next_session(grid[-1]).month
                                             == date.fromisoformat(grid[-1]).month)
                raise
            changes = {d:v for d,v in received.items() if v != combined.get(d)}
            # Historical spans remain independently capped in impact_ranges.
            bounds = {d:v for d,v in exc.bounds.items() if d > anchor}
            total = Decimal(0)
            extra['impact_review'] = confirmed
        import statistics
        adopted = {**combined, **changes}
        window = grid[-active.WINDOW-active.LAG:len(grid)-active.LAG]
        points = [adopted[day] for day in window if day in adopted]
        if len(points) != active.WINDOW or any(type(v) not in (int,float) or not math.isfinite(v) or v<=0 for v in points):
            raise ValueError('采用窗口缺少有效的中证800市净率')
        score = 5 - 5 * math.tanh(math.log(points[-1]/statistics.median(points))/math.log(active.SCALE))
        prior = (previous_review or {}).get('legacy_comparison', {})
        frozen = {**combined, **prior.get('overrides', {})}
        try:
            legacy = compare_frozen(grid,frozen,values,deliveries,prior.get('retained_ranges', earlier_bounds))
            frozen.update(legacy['appended'])
            comparison = dict(status='accepted',retained_ranges=legacy['retained_ranges'])
        except ValueError as exc:
            comparison = dict(status='blocked',reason=str(exc),retained_ranges=prior.get('retained_ranges',earlier_bounds))
        comparison['overrides'] = {d:frozen.get(d) for d in adopted if frozen.get(d)!=adopted[d]}
        return dict(policy=policy, legacy_comparison=comparison, **extra,
                    window_start=window[0],window_end=window[-1],points=len(points),
                    uses={'market800_pb':points[-1],'pb_cycle':score}, window_sha256=digest(list(zip(window,points, strict=False))),
                    rule_sha256=digest(rule), model_definition_id=digest(active.definition()),
                    retained_ranges=bounds, cumulative_span=str(total), appended=changes, series=rule['series'])
    if policy != APPEND_SCHEMA:
        raise ValueError('未知修订规则')
    adopted = {**combined,**new}
    first = grid[-model.WINDOW-model.LAG]
    bounds = {d:list(v) for d,v in earlier_bounds.items() if d>=first}
    for day in requested:
        old = adopted[day]
        if values[day]!=old:
            lo,hi=bounds.get(day,(old,old))
            bounds[day]=[min(lo,values[day]),max(hi,values[day])]
    spans = [Decimal(str(hi))-Decimal(str(lo)) for lo,hi in bounds.values()]
    if max(spans,default=Decimal(0))>POINT_SPAN or sum(spans)>WINDOW_SPAN:
        raise ValueError('供应商历版对冻结值的单日或跨窗口累计差额超限')
    return dict(policy=APPEND_SCHEMA, model_definition_id=digest(model.definition()), retained_ranges=bounds,
                cumulative_span=str(sum(spans)), appended=new, independent_source_accuracy='unverified',
                score_impact=impact_band(grid,adopted,bounds))


def frozen_pb():
    raw = gzip.decompress(SEED.read_bytes())
    if hashlib.sha256(raw).hexdigest() != SEED_HASH:
        raise ValueError("中证800市净率冻结输入指纹变化")
    return {r["date"]:float(r["pb.mcw"]) for r in csv.DictReader(io.StringIO(raw.decode()))}


def parse_rows(rows, start, end, calendar):
    values = {}
    for row in rows:
        day, value = row["date"][:10], row.get("pb.mcw")
        if row.get("stockCode") != "000906" or not start <= day <= end or day in values:
            raise ValueError("中证800市净率主体或返回日期不符")
        if day not in calendar and value is None:
            continue
        if day not in calendar or value is not None and (
                type(value) not in (int, float) or not math.isfinite(value) or value <= 0):
            raise ValueError("中证800市净率非交易日数据或数值无效")
        values[day] = value
    return values


def market_pb(provider, target, directory, *, scoring_model=model):
    if target < SEED_END:
        raise ValueError("实际采集时点早于本版冻结窗口末日")
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "incremental.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return refresh_pb(provider, target, directory, scoring_model=scoring_model)


LATEST_VALID_FROM = '2026-12-15'


def refresh_pb(provider, target, directory, *, scoring_model=model):
    grid = sessions(model.PB_START, target, "CN")
    calendar = set(grid)
    combined = frozen_pb()
    state = directory / "last-verified.json"
    cached_through, previous_evidence = SEED_END, None
    cached_sha = cached_file_sha = None
    marker, earlier, prior_bytes = None, {}, {}
    if state.exists():
        original_cache = state.read_bytes()
        cached_file_sha = hashlib.sha256(original_cache).hexdigest()
        cached = json.loads(original_cache)
        content = cached["content"]
        if cached["sha256"] != digest(content) or content["seed_sha256"] != SEED_HASH:
            raise ValueError("中证800市净率增量缓存指纹变化")
        cached_sha = cached["sha256"]
        cached_through = content["through"]
        previous_evidence = content["receipt"]
        prior_path = directory / (previous_evidence + ".json")
        if len(previous_evidence) != 64 or prior_path.parent != directory:
            raise ValueError("中证800市净率增量原始回执缺失或指纹变化")
        prior_bytes = {'prior_state_bytes':original_cache,'prior_receipt_bytes':prior_path.read_bytes()}
        prior = json.loads(prior_bytes['prior_receipt_bytes'])
        if digest(prior) != previous_evidence or prior.get('frozen_append') != content.get('frozen_append'):
            raise ValueError('旧收件及冻结比较链不一致')
        marker = content.get('frozen_append')
        if marker:
            earlier = frozen_review(directory,marker)
        combined.update(content["values"])
    # Start at the sixth most recent confirmed observation. Null trailing
    # values are retried, and earlier adopted vintages remain reproducible.
    verified = sorted(day for day, value in combined.items() if day <= target and value is not None)
    overlap = verified[-6:]
    if len(overlap) != 6:
        raise ValueError("中证800市净率增量历史不足以交叉核对")
    rule_start = grid[-scoring_model.WINDOW-scoring_model.LAG]
    prior_review = earlier.get('review') or {}
    pending_refs = []
    request_start = overlap[0]
    if target >= latest_policy()['effective_from'][:10]:
        _, pending_refs = refusal_bounds(directory, rule_start, {})
        unresolved = sorted(set(pending_refs) - set(prior_review.get('restored_refusals', [])))
        if unresolved:
            refused, _ = refusal_bounds(directory, rule_start, {}, unresolved)
            request_start = min([request_start, *refused])
    params = dict(stockCodes=["000906"], metricsList=["pb.mcw"], startDate=request_start, endDate=target)
    requested_days = grid[grid.index(request_start):]
    batches = [dict(params, startDate=part[0], endDate=part[-1])
               for i in range(0, len(requested_days), 240)
               if (part := requested_days[i:i+240])]
    result, values, deliveries = [], {}, []
    differences = []
    baseline = dict(seed_sha256=SEED_HASH, verified_through=cached_through, state_content_sha256=cached_sha,
                    state_file_sha256=cached_file_sha, previous_verified_receipt=previous_evidence)
    reuse = False
    try:
        for query in batches:
            rows, material = batch(provider, query)
            deliveries.append((query, rows, material))
            values.update(parse_rows(rows, query["startDate"], query["endDate"], calendar))
            result.extend(rows)
        policy = LATEST_SCHEMA if target >= latest_policy()['effective_from'][:10] else APPEND_SCHEMA
        differences = overlap_differences(overlap, combined, values,policy=policy)
        if target < cached_through:
            raise ValueError('仅接受当前或后续的自然追加')
        bounds=(earlier.get('review') or {}).get('retained_ranges',{})
        if policy == LATEST_SCHEMA:
            baseline['prior_refusals'] = pending_refs
            if scoring_model is not model:
                baseline['scoring_model'] = scoring_model.VERSION
            if target >= LATEST_VALID_FROM:
                baseline['revision_mode'] = 'latest_valid'
            if set(pending_refs) - set(prior_review.get('restored_refusals', ())):
                baseline['correction_policy'] = CORRECTION_POLICY
            bounds, restored = checked_refusal_bounds(directory, rule_start, bounds, pending_refs, prior_review,
                                                       combined, values, deliveries, correction=bool(baseline.get('correction_policy')))
        review = compare_frozen(grid,combined,values,deliveries,bounds,
                                policy=policy, previous_review=earlier.get('review'),
                                directory=directory, prior_refusals=unresolved if policy == LATEST_SCHEMA else (),
                                state_sha=baseline['state_file_sha256'], scoring_model=scoring_model,
                                latest_valid=baseline.get('revision_mode') == 'latest_valid')
        if policy == LATEST_SCHEMA and restored:
            review['restored_refusals'] = restored
        hashes = [m['decoded_body_sha256'] for _,_,m in deliveries]
        reuse = (bool(earlier) and earlier['baseline'].get('scoring_model') == baseline.get('scoring_model')
                 and policy == earlier['schema'] and target == earlier['target'] and
                 not baseline.get('correction_policy') and baseline.get('revision_mode') == prior_review.get('revision_mode') and hashes == [c['decoded_body_sha256'] for c in earlier['calls']])
        if not reuse and (policy == LATEST_SCHEMA or prior_bytes or review['retained_ranges']):
            if not prior_bytes and policy != LATEST_SCHEMA:
                raise ValueError('旧版没有可核验的原始收件')
            marker = record(directory,target,baseline,differences,deliveries,review=review,previous=prior_bytes)
            frozen_review(directory,marker)
    except (ValueError, KeyError, TypeError, sqlite3.Error, OSError) as exc:
        if not deliveries:
            raise
        reason = '中证800市净率比较未通过：' + str(exc)
        try:
            reference = record(directory, target, baseline, differences, deliveries,
                               refused=exc.bounds if isinstance(exc,RevisionLimitError) else None)
        except (OSError, ValueError, sqlite3.Error) as write_error:
            raise ValueError(f"{reason}；拒收证据写入失败（{type(write_error).__name__}），原缓存保留") from None
        if getattr(exc, 'awaiting_confirmation', False):
            raise ValueError(f"{reason}；拒收回执 {reference}") from SourceReadError({
                'source':'lixinger', 'stage':'revision', 'classification':'revision_confirmation',
                'retryable':True, 'target':target, 'receipt':reference})
        raise ValueError(f"{reason}；拒收回执 {reference}") from exc
    if policy == LATEST_SCHEMA:
        combined.update(review['appended'])
    for day, value in values.items():
        if day > SEED_END and combined.get(day) is None and value is not None:
            combined[day] = value
    stamp = datetime.now(UTC).isoformat()
    evidence = dict(parameters=params, requests=batches, endpoint="cn/index/fundamental", seed_sha256=SEED_HASH,
                    retained_seed_through=SEED_END, previous_verified_receipt=previous_evidence,
                    overlap_differences={day:(values[day]-combined[day] if values.get(day) is not None else None) for day in overlap},
                    rows=[{k:row[k] for k in ("date","stockCode","pb.mcw") if k in row} for row in result],
                    collected_at=stamp)
    if marker:
        evidence['frozen_append'] = marker
        evidence['comparison_policy'] = policy
        if policy == LATEST_SCHEMA:
            evidence['delivery_times'] = [{k:m[k] for k in ('requested_at','received_at','decoded_body_sha256')}
                                          for _,_,m in deliveries]
    receipt = digest(evidence)
    write_json(directory / (receipt + ".json"), evidence)
    if target >= cached_through and not reuse:
        seed = frozen_pb()
        content = dict(through=target, seed_sha256=SEED_HASH, receipt=receipt,
                       values={day:v for day,v in sorted(combined.items()) if day > SEED_END or seed.get(day) != v})
        if marker:
            content['frozen_append'] = marker
        write_json(state, dict(content=content, sha256=digest(content)))
    series = dict(object="000906", unit="times", source="lixinger", source_version="cn/index/fundamental;pb.mcw;v1",
                  collected_at=stamp, observations=[dict(date=day,value=combined.get(day)) for day in grid])
    return series, evidence


class A500PBInputs(X0599Inputs):
    def __init__(self, cache, *, scoring_model=model, **kwargs):
        self.scoring_model = receipt_model(scoring_model.VERSION)
        super().__init__(cache, symbol=model.SYMBOL, history_start=model.HISTORY_START,
                         cash_start="2023-12-01", required_series={"market800_pb","cash"}, **kwargs)

    def fetch(self, target):
        provider = PBSource(self.cache, secrets_file=self.secrets_file)
        pb, evidence = market_pb(provider, target, self.cache / "market800-pb", scoring_model=self.scoring_model)
        ts = _TushareCN(self.provider_settings())
        price = self.fund_prices(ts, target)
        prices = [dict(date=r["trade_date"], open=r["open"], close=r["close"], adj_close=r["adj_close"],
                       adj_open=r["open"]*r["adj_close"]/r["close"]) for r in price["rows"]]
        series, errors = {"market800_pb":pb}, {}
        try:
            series["cash"] = self.cash_capture(ts,target)
        except (OSError,ValueError,RuntimeError) as error:
            from .source_errors import failure_detail
            errors["cash"] = failure_detail(error)
        snap = dict(kind="current_capture",symbol=model.SYMBOL,market=model.MARKET,requested_target=target,
                    source=price["source"], source_version=price["version"], collected_at=datetime.now(UTC).isoformat(),
                    prices=prices,series=series,source_errors=errors,historical_pit="unverified",source_available_at=None)
        if "price_capture" in price:
            snap["price_capture"] = price["price_capture"]
        capture = dict(snapshot=snap,market800_pb=evidence,tushare_receipts=ts.receipts)
        self.cache.mkdir(parents=True,exist_ok=True)
        path=self.cache/(digest(capture)+".json")
        write_json(path,capture)
        snap["capture_path"]=str(path)
        self.snapshot=snap
        return snap
