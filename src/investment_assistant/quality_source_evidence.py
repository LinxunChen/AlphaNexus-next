"""Read only receipt-bound, hash-verified source rows; no arbitrary file capability."""
import hashlib
import json
import math
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .storage import connection

CAPTURE_DIRS = ('dashboard-inputs/yahoo-evidence', 'quality-inputs/yahoo-evidence')


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def source_capture(primary, evidence, args):
    dataset = args.get('dataset')
    allowed = {d for i in evidence.get('incidents', []) for d in
               [*i.get('datasets', []), *i.get('repair_keys', []),
                *(c.get('dataset') for c in i.get('checks', []))]}
    if dataset not in allowed or not isinstance(dataset, str):
        raise ValueError('dataset is outside current investigation')
    if dataset.endswith(':model'):
        from .model_source_evidence import model_capture
        return model_capture(primary, evidence, args)
    with connection(primary, readonly=True) as conn:
        latest = conn.execute('SELECT run_id,payload FROM dashboard_publications WHERE key=? ORDER BY id DESC LIMIT 1', (dataset,)).fetchone()
        known = {a.get('run_id') or a.get('id') for a in evidence.get('attempts', []) if a.get('dataset') == dataset}
        if latest:
            known.add(latest['run_id'])
        run_id = args.get('run_id') or (latest['run_id'] if latest else None)
        if run_id and run_id not in known:
            raise ValueError('capture run is outside current dataset evidence')
        row = conn.execute('SELECT payload FROM dashboard_publications WHERE key=? AND run_id=?', (dataset, run_id)).fetchone()
    if not row:
        return {'dataset': dataset, 'run_id': run_id, 'status': 'not_retained',
                'reason': '该采集批次没有可读取的已发布来源记录；不能据此判断供应商是否缺数。'}
    publication = json.loads(row[0])
    end = date.fromisoformat(args.get('end') or publication['target'])
    start = date.fromisoformat(args.get('start') or (end-timedelta(days=3)).isoformat())
    if not 0 <= (end-start).days <= 6:
        raise ValueError('date window must be at most seven calendar days')
    dates = [start+timedelta(days=i) for i in range((end-start).days+1)]
    result = {'dataset': dataset, 'run_id': run_id, 'target': publication['target'],
              'start': start.isoformat(), 'end': end.isoformat(), 'status': 'available',
              'window_basis': '自然日窗口；没有时间戳不等于应有交易日缺失，需结合交易日历判断。',
              'parsed_rows': [{k: (r[k] if k == 'date' else _number(r[k])) for k in ('date', 'close', 'adj_close', 'value', 'dividend', 'split') if k in r}
                              for r in publication.get('rows', []) if start.isoformat() <= r.get('date', '') <= end.isoformat()],
              'captures': []}
    if len(result['parsed_rows']) > 14:
        raise ValueError('publication has unexpected duplicate daily rows')
    if publication.get("source") == "tiingo":
        from .tiingo_prices import CACHE, raw_response, verify
        digest = verify(publication)
        if args.get("capture_id") and args["capture_id"] != digest:
            raise ValueError("capture is not bound to this Tiingo publication")
        receipt = publication["source_receipt"]["prices"]
        rows = raw_response(CACHE, receipt)
        result.update(available_capture_ids=[digest], captures=[dict(source="tiingo", raw_sha256=digest,
                      received_at=receipt["received_at"], rows=[r for r in rows if start.isoformat() <= r["date"][:10] <= end.isoformat()])])
        return result
    receipts = publication.get('source_receipt', {}).get('chart_captures', [])
    # Only this source currently retains a defined, credential-free chart schema.
    if not receipts:
        result.update(status='not_retained', reason='该发布版本未留存可核对的原始 chart 回执；仅能核对入库行。')
        return result
    if publication.get('source') != 'yfinance' or not publication.get('symbol'):
        raise ValueError('unsupported capture format')
    selected = [r for r in receipts if r.get('interval') == '1d' and r.get('symbol') == publication['symbol']]
    if args.get('capture_id'):
        selected = [r for r in selected if r.get('raw_sha256') == args['capture_id']]
        if not selected:
            raise ValueError('capture is not bound to this publication')
    result['available_capture_ids'] = list(dict.fromkeys(r['raw_sha256'] for r in selected))
    for receipt in selected[-3:]:
        fingerprint = receipt.get('raw_sha256', '')
        if not re.fullmatch('[a-f0-9]{64}', fingerprint):
            raise ValueError('invalid capture fingerprint')
        raw = None
        for folder in CAPTURE_DIRS:
            base = Path(primary).resolve().parent
            path = base/folder/(fingerprint+'.json')
            if path.is_symlink() or any(p.is_symlink() for p in path.parents if p != base.parent):
                raise ValueError('capture symlink refused')
            if not path.exists():
                continue
            if path.stat().st_size > 8*1024*1024:
                raise ValueError('capture exceeds byte limit')
            raw = path.read_bytes()
            if len(raw) != receipt.get('raw_bytes') or hashlib.sha256(raw).hexdigest() != fingerprint:
                raise ValueError('capture integrity mismatch')
            break
        item = {k: receipt[k] for k in ('raw_sha256', 'raw_bytes', 'symbol', 'interval', 'http_status', 'captured_at') if k in receipt}
        result['captures'].append(item)
        if raw is None:
            item.update(status='body_not_retained', reason='回执存在，但原始响应文件未保留。')
            continue
        try:
            chart = json.loads(raw)['chart']['result'][0]
            meta = chart['meta']
            if meta.get('symbol') != publication['symbol'] or meta.get('dataGranularity') != '1d':
                raise ValueError('capture identity mismatch')
            zone = ZoneInfo(meta['exchangeTimezoneName'])
            timestamps = chart.get('timestamp', [])
            quotes = (chart.get('indicators', {}).get('quote') or [{}])[0]
            adjusted = (chart.get('indicators', {}).get('adjclose') or [{}])[0].get('adjclose', [])
            rows = []
            for index, stamp in enumerate(timestamps):
                day = datetime.fromtimestamp(stamp, UTC).astimezone(zone).date()
                if start <= day <= end:
                    def at(values, index=index):
                        return _number(values[index]) if index < len(values) else None
                    rows.append({'date': day.isoformat(), 'timestamp': stamp,
                                 'close': at(quotes.get('close', [])), 'adj_close': at(adjusted)})
            if len(rows) > 14:
                raise ValueError('daily capture has unexpected duplicate dates')
            item.update(status='verified', rows=rows,
                absent_dates=[d.isoformat() for d in dates if d.isoformat() not in {r['date'] for r in rows}],
                date_basis=meta['exchangeTimezoneName'])
        except (KeyError, TypeError, IndexError, OverflowError) as exc:
            raise ValueError('unsupported or malformed chart capture') from exc
    if not selected:
        result.update(status='not_retained', reason='本批没有与标的绑定的日行情 chart 留证。')
    return result
