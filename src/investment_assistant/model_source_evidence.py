"""Bounded model-source evidence from an actual failed scoring attempt."""
import hashlib
import json
import math
from datetime import date, timedelta
from pathlib import Path

from .notification_store import model_routes
from .observation_models import model_for_path
from .storage import connection


def model_capture(primary, evidence, args):
    symbol = args['dataset'].removesuffix(':model')
    routes = model_routes(primary)
    if symbol not in routes or symbol == 'QQQM':
        return {'status': 'not_retained', 'reason': '此模型尚无可读取的失败来源回执。'}
    target = evidence['session']
    with connection(routes[symbol], readonly=True) as conn:
        row = conn.execute('SELECT id,target,attempted_at,payload FROM score_attempts WHERE target=? ORDER BY id DESC LIMIT 1',
                           (target,)).fetchone()
    if not row:
        return {'status': 'not_retained', 'reason': '本目标期没有评分尝试记录。'}
    identity = 'attempt:' + str(row['id'])
    if args.get('run_id') and args['run_id'] != identity:
        raise ValueError('capture attempt is outside current model evidence')
    failure = json.loads(row['payload']).get('source_failure') or {}
    ref = failure.get('capture') or {}
    result = {'dataset': args['dataset'], 'run_id': identity, 'target': target,
              'attempted_at': row['attempted_at'], 'classification': failure.get('classification')}
    if not ref:
        return {**result, 'status': 'not_retained', 'reason': '该次失败没有绑定原始响应，不能推断供应商未发布。'}
    if args.get('capture_id') and args['capture_id'] != ref.get('sha256'):
        raise ValueError('capture is not bound to this scoring attempt')
    end = date.fromisoformat(args.get('end') or target)
    start = date.fromisoformat(args.get('start') or (end - timedelta(days=3)).isoformat())
    if not 0 <= (end - start).days <= 6 or end > date.fromisoformat(target):
        raise ValueError('date window must be at most seven days within target')
    path = Path(ref['path'])
    model = model_for_path(routes[symbol], symbol=symbol)
    base = Path(primary).resolve().parent
    cache_names = {model.VERSION + '-inputs', model.VERSION + '-quality-inputs',
                   getattr(model, 'SOURCE_CACHE_KEY', model.VERSION) + '-inputs'}
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file() or path.parent.name not in cache_names or path.parent.resolve().parent != base:
        raise ValueError('model capture path is outside its bound cache')
    if path.stat().st_size > 8 * 1024 * 1024:
        raise ValueError('model capture exceeds byte limit')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != ref['sha256']:
        raise ValueError('model capture fingerprint mismatch')
    content = json.loads(raw)
    if content.get('target') != target:
        raise ValueError('model capture target mismatch')
    if ref.get('kind') == 'issuer_discovery_v1':
        return {**result, 'status': 'verified', 'capture_id': ref['sha256'],
                'report_date': content['report_date'], 'candidate_count': len(content['candidates']),
                'matched_count': content['matched_count'], 'parse_failures': content['parse_failures']}
    if ref.get('kind') != 'dividend_macro_v1':
        raise ValueError('unsupported model capture format')
    rows = []
    for series, field in [('index', 'r_cp'), ('rates', 'cdnaaa_y1'), ('gov', 'tcm_y1')]:
        for value in content[series]:
            day = value['date'][:10]
            if start.isoformat() <= day <= end.isoformat():
                number = value.get(field)
                valid = type(number) in (float, int) and math.isfinite(number)
                rows.append({'series': series, 'date': day, 'field': field, 'present': field in value,
                             'value': number if valid else None})
    official = content.get('official_index') or {}
    queries = [('official_index', official)]
    queries.extend((k, official[k]) for k in ('single_day', 'previous_session') if k in official)
    for query_name, query in queries:
        response = query.get('response')
        data = response.get('data') if isinstance(response, dict) else None
        for value in data if isinstance(data, list) else []:
            if not isinstance(value, dict):
                continue
            day = str(value.get('tradeDate', ''))
            if len(day) != 8 or not day.isdigit():
                continue
            day = day[:4]+'-'+day[4:6]+'-'+day[-2:]
            if start.isoformat() <= day <= end.isoformat() and value.get('indexCode') == '932315CNY010':
                number = value.get('close')
                rows.append(dict(series=query_name, date=day, field='close', present='close' in value,
                                 value=number if number is not None and type(number) in (float,int) and math.isfinite(number) else None))
    if len(rows) > 49:
        raise ValueError('unexpected duplicate model source rows')
    field_receipts = {name: {key: item.get(key) for key in ('received_at', 'acquisition', 'latest', 'expected')}
                      for name, item in content.get('macro_receipts', {}).items()
                      if name in {'rates', 'gov', 'ppi'} and isinstance(item, dict)}
    return {**result, 'status': 'verified', 'capture_id': ref['sha256'], 'rows': rows,
            'macro_receipts': field_receipts,
            'ppi_latest_source_date': max((r['date'] for r in content['ppi']), default=None),
            'collected_at': content['collected_at']}
