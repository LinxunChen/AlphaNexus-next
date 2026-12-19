"""Official 10-year par real yield for display; DFII10 is the matching H.15 series."""

import csv
import gzip
import hashlib
import io
import json
import math
import os
import tempfile
from datetime import UTC, date, datetime, time, timedelta
from http.client import HTTPException
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, build_opener
from zoneinfo import ZoneInfo

from .fred_api import NoRedirect, backup_transport, error_identity, network_failure
from .source_errors import SourceReadError
from .source_inputs import FredCaptureFailure

HOST = 'https://home.treasury.gov'
TYPE = 'daily_treasury_real_yield_curve'
VERSION = 'daily-par-real-yield-10y-v1'
CURRENT = f'/api/rates/{TYPE}/current.json'
MANIFEST = '/api/rates/manifest.json'
BASE = '/resource-center/data-chart-center/interest-rates'
ANNUAL = BASE + '/daily-treasury-rate-archives/par-real-yield-curve-rates-{}.csv'
NY = ZoneInfo('America/New_York')


def read_official(url):
    """Bounded, exact-host HTTPS. Bypass only a verified refused loopback proxy."""
    if not url.startswith(HOST + '/') or not (url == HOST + MANIFEST or url == HOST + CURRENT
            or url.startswith(HOST + ANNUAL.split('{}')[0]) and url.endswith('.csv')):
        raise ValueError('非财政部正式实际利率文件')
    headers = {'Accept-Encoding':'gzip','User-Agent':'AlphaNexus-next personal research'}
    try:
        response = build_opener(NoRedirect()).open(Request(url, headers=headers), timeout=30)
    except URLError as exc:
        fetch, route = backup_transport(error_identity(exc))
        if not route:
            raise
        # urllib marks the first Request with its proxy tunnel. A direct retry must start clean.
        response = fetch(Request(url, headers=headers), timeout=30)
    document = 'manifest' if url == HOST + MANIFEST else 'curve' if url == HOST + CURRENT else 'annual_csv'
    # The global manifest describes all rate series and decades of individual files.
    limit = (64 if document == 'manifest' else 8) * 1024**2

    def check_size(data, stage):
        if len(data) > limit:
            raise SourceReadError(
                {'source': 'us-treasury', 'stage': stage, 'document': document,
                 'classification': 'response_size_limit', 'limit_bytes': limit,
                 'observed_at_least_bytes': len(data), 'retryable': False, 'immediate_retry': False},
                message=f'财政部发布文件 {document} 超过 {limit // 1024**2} MiB 的读取上限',
            )
    with response:
        if response.geturl() != url:
            raise ValueError('财政部正式发布地址不符')
        try:
            data = response.read(limit + 1)
        except HTTPException as exc:
            # A truncated chunked HTTP response never counts as a document.
            raise ConnectionError('财政部HTTP响应中断，原件未完整取得') from exc
        encoding = response.headers.get('Content-Encoding', 'identity').lower()
    check_size(data, 'fetch')
    if encoding not in ('identity','gzip'):
        raise SourceReadError(
            {'source': 'us-treasury', 'stage': 'decode', 'document': document,
             'classification': 'unsupported_content_encoding', 'retryable': False, 'immediate_retry': False},
            message='财政部正式文件使用了不支持的传输编码',
        )
    if encoding == 'gzip':
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
                data = compressed.read(limit + 1)
        except (EOFError, gzip.BadGzipFile) as exc:
            raise ConnectionError('财政部压缩响应残缺，原件未完整取得') from exc
        check_size(data, 'decode')
    return data


def quote_grid(start, end, rows):
    """Count actual exceptional quotes and documented bond-market closures."""
    from .dashboard_metrics import expected_dates
    expected = set(expected_dates(start, end, 'US_FED'))
    # SIFMA's US government bond market closure and the Treasury annual file agree.
    # https://www.newyorkfed.org/markets/opolicy/operating_policy_181204
    expected.discard('2018-12-05')
    return sorted(expected | {r['date'] for r in rows if start <= r['date'] <= end and r.get('value') is not None})


def real_yield_due(target):
    """First check, not a promise about the federal publisher's exact release time."""
    return datetime.combine(date.fromisoformat(target), time(16), NY)


def real_yield_target(now):
    from .source_calendars import _federal_holidays
    local = now.astimezone(NY)
    day = local.date() - timedelta(days=local.time() < time(16))
    holidays = _federal_holidays((day - timedelta(days=14)).isoformat(), day.isoformat())
    while day.weekday() >= 5 or day.isoformat() in holidays:
        day -= timedelta(days=1)
    # A Good Friday can have a real Treasury quote (including 2021, 2023 and
    # 2026). Check the source and keep an absent conditional session separate.
    return day.isoformat()


def awaiting_release(saved, target, now, latest, lag):
    """The Treasury usually publishes by 18:00 ET. Never extend a multi-day gap."""
    return bool(now and saved.get('source') == 'us-treasury' and lag == 1
                and (saved.get('treasury_receipt') or {}).get('effective_date') == latest
                and real_yield_due(target) <= now < real_yield_due(target) + timedelta(hours=2))


def _stamp(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('财政部发布时间缺少时区')
    return dt


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _check_file(raw, descriptor):
    if len(raw) != descriptor['bytes'] or _digest(raw) != descriptor['sha256']:
        raise ValueError('财政部原件与官方发布清单不符')


def _read_archive(year, descriptor, read, cache):
    path = cache / f'{year}.csv' if cache else None
    if path and path.exists():
        raw = path.read_bytes()
        if _digest(raw) == descriptor['sha256']:
            _check_file(raw, descriptor)
            return raw
    raw = read(HOST + ANNUAL.format(year))
    _check_file(raw, descriptor)
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
            try:
                output.write(raw)
                output.flush()
                os.replace(output.name, path)
            finally:
                Path(output.name).unlink(missing_ok=True)
    return raw


def _years(target):
    day = date.fromisoformat(target)
    try:
        first = day.replace(year=day.year - 10)
    except ValueError:
        first = day.replace(year=day.year - 10, day=28)
    start = first - timedelta(days=10)
    return start.isoformat(), range(start.year, day.year + 1)


def _curve(receipt, target, acquired):
    artifact = json.loads(receipt['current_json'])
    _check_file(receipt['current_json'].encode(), receipt['files'][CURRENT])
    stamp = _stamp(artifact['published_at'])
    effective = date.fromisoformat(artifact['effective_date'])
    if (stamp > acquired or effective > stamp.astimezone(NY).date() or artifact.get('complete') is not True
            or artifact.get('legacy_type') != TYPE or artifact.get('rate_type') != 'par_real_yield_curve'
            or artifact.get('render_mode') != 'rate_type' or artifact.get('slug') != 'par-real-yield-curve'
            or datetime.strptime(artifact['current']['Date'], '%m/%d/%Y').date() != effective
            or receipt['published_at'] != artifact['published_at'] or receipt['effective_date'] != effective.isoformat()):
        raise ValueError('财政部10年实际利率发布身份、日期或可用时刻不符')
    first, years = _years(target)
    values = {}
    for year in years:
        if year > effective.year:
            break  # The first current-year archive is not published before the first quote.
        key = ANNUAL.format(year)
        raw = receipt['archives'][str(year)]
        _check_file(raw.encode(), receipt['files'][key])
        reader = csv.DictReader(io.StringIO(raw))
        if not reader.fieldnames or not {'Date', '10 YR'} <= set(reader.fieldnames) or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError('财政部CSV缺少日期或10年实际利率列')
        for row in reader:
            day = datetime.strptime(row['Date'], '%m/%d/%Y').date()
            if day.year != year or day > effective or day.isoformat() in values:
                raise ValueError('财政部年表存在错年、重复或晚于发布目标的日期')
            value = float(row['10 YR'])
            if not math.isfinite(value):
                raise ValueError('财政部10年实际利率非有限值')
            values[day.isoformat()] = value
    if effective.year in years and values.get(effective.isoformat()) != float(artifact['current']['10 YR']):
        raise ValueError('财政部最新10年实际利率与独立年度CSV不符')
    return [{'date': d, 'value': v} for d,v in sorted(values.items()) if first <= d <= target]


def capture_treasury(read, target, cache, clock):
    manifest_raw = read(HOST + MANIFEST)
    manifest = json.loads(manifest_raw)
    if manifest.get('complete') is not True or manifest.get('pipeline') != 'dfu-rates-publisher':
        raise ValueError('财政部发布清单未完成或身份不符')
    _, years = _years(target)
    effective_year = date.fromisoformat(manifest['effective_date']).year
    years = [y for y in years if y <= effective_year]
    needed = {CURRENT, *(ANNUAL.format(y) for y in years)}
    files = {x['path']: {k: x[k] for k in ('bytes', 'sha256')} for x in manifest['artifacts'] if x['path'] in needed}
    if files.keys() != needed:
        raise ValueError('财政部正式清单缺少所需曲线或年度文件')
    current = read(HOST + CURRENT)
    _check_file(current, files[CURRENT])
    archives = {str(y): _read_archive(y, files[ANNUAL.format(y)], read, cache).decode() for y in years}
    receipt = {'current_json': current.decode(), 'archives': archives, 'files': files,
               'effective_date': manifest['effective_date'], 'published_at': manifest['published_at'],
               'manifest_transport': {'version': 'treasury-global-manifest-v2',
                                      'bytes': len(manifest_raw), 'sha256': _digest(manifest_raw)}}
    acquired = clock()
    rows = _curve(receipt, target, acquired)
    if not rows:
        raise ValueError('财政部没有目标期内实际利率')
    return {'kind':'series', 'market':'US', 'calendar':'US_FED', 'unit':'percent', 'subject':'DFII10',
            'source':'us-treasury', 'source_version':VERSION, 'source_url':HOST+CURRENT,
            'definition_url':HOST+BASE+'/TextView?type='+TYPE,
            'terms':'美国财政部官方每日实际收益率曲线，10年期恒定期限，百分数。',
            'history_start':rows[0]['date'], 'requested_start':_years(target)[0],
            'observations':rows, 'collected_at':acquired.isoformat(),
            'source_available_at':receipt['published_at'] if rows[-1]['date']==receipt['effective_date'] else None,
            'treasury_receipt':receipt, 'treasury_target':target,
            'historical_visibility':'当前版本历史；仅官网当期正式发布件提供发布时间。'}


def _reference(fred, target, now):
    receipt = fred['source_receipt']
    fetched = _stamp(fred['collected_at'])
    if (fred.get('source') != 'fred' or fred.get('subject') != 'DFII10' or fred.get('unit') != 'percent'
            or fred.get('calendar') != 'US_FED' or receipt.get('series_id') != 'DFII10' or fetched > now
            or fetched != _stamp(receipt['fetched_at']) or receipt.get('raw_sha256') != fred.get('raw_sha256')
            or not fred.get('raw_sha256') or not receipt.get('receipt_sha256')):
        raise ValueError('FRED实际利率回执身份或时间不符')
    rows = {r['date']: r['value'] for r in fred['observations'] if r['value'] is not None}
    if not rows or max(rows) > target:
        raise ValueError('FRED实际利率日期越过本次目标')
    return rows


def collect(read, read_fred, target, cache=None, clock=lambda: datetime.now(UTC)):
    primary_error = None
    manifest_limit = None
    try:
        primary = capture_treasury(read, target, cache, clock)
    except SourceReadError as exc:
        if (exc.evidence.get('classification'), exc.evidence.get('document')) != ('response_size_limit', 'manifest'):
            raise
        primary, primary_error, manifest_limit = None, 'manifest_size_limit', exc
    except (OSError, URLError) as exc:
        primary, primary_error = None, type(exc).__name__
        if not network_failure(exc):
            raise
    # A semantic mismatch, an unverified release or a future-dated receipt
    # must not be silently replaced by a different value.
    try:
        fred = read_fred('DFII10', target)
        reference = _reference(fred, target, clock())
    except (OSError, RuntimeError, FredCaptureFailure) as exc:
        if primary is None:
            if manifest_limit is not None:
                raise manifest_limit from exc
            raise
        primary['treasury_crosscheck'] = {'status':'unavailable', 'reference':'FRED:DFII10','reason':type(exc).__name__}
        return primary
    if not primary:
        if max(reference) != target:
            if manifest_limit is not None:
                raise SourceReadError({**manifest_limit.evidence, 'fallback_reference_date': max(reference),
                                       'target': target}, message=str(manifest_limit) + '，FRED 尚未交付本期原值')
            raise SourceReadError({'source':'us-treasury','stage':'delivery','classification':'primary_unavailable',
                                  'retryable':True}, message='财政部暂不可用，FRED还未给出本期实际利率；保留上次值待复核')
        return {**fred,'treasury_fallback':{'status':'same_period_fred', 'target':target, 'primary_error':primary_error}}
    observed = {r['date']:r['value'] for r in primary['observations']}
    if cache and 'transport' in (fred.get('source_receipt') or {}):
        # Direct API publications already contain their original reply. Keep it
        # once when this reference would otherwise be reduced to a comparison hash.
        from .fred_api import normalize
        from .macro_source_originals import save_fred
        receipt = fred['source_receipt']
        transport = receipt['transport']
        raw = normalize(transport['raw_response'].encode(), 'DFII10', transport['parameters'])
        fred['fred_original'] = save_fred(Path(cache).parent,raw,receipt)
    overlap = sorted(observed.keys() & reference.keys())
    start = max(min(observed), min(reference))
    through = min(max(observed), max(reference))
    differences = [{'date':d, 'treasury':observed.get(d), 'fred':reference.get(d)}
                   for d in sorted(observed.keys() | reference.keys())
                   if start <= d <= through and observed.get(d) != reference.get(d)]
    if not overlap or differences:
        evidence = {'source':'us-treasury','stage':'reconciliation','classification':'same_date_mismatch',
                    'retryable':False, 'immediate_retry':False, 'target':target, 'mismatch_count':len(differences),
                    'first_mismatch':differences[0] if differences else None,
                    'last_mismatch':differences[-1] if differences else None, 'overlap_rows':len(overlap),
                    'treasury_latest':max(observed), 'fred_latest':max(reference),
                    'difference_sha256':_digest(json.dumps(differences,sort_keys=True).encode())}
        if cache and fred.get('fred_original'):
            from .macro_source_originals import conflict
            try:
                evidence['comparison_object'] = conflict(Path(cache).parent, primary, fred, differences)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                evidence['evidence_store_error'] = type(exc).__name__
        raise SourceReadError(evidence, message='财政部与FRED同日10年实际利率核对不一致，保留原值')
    if max(observed) < target and max(reference) == target:
        return {**fred, 'treasury_fallback':{'status':'same_period_fred', 'target':target,
                                            'primary_last_date':max(observed), 'primary_error':'not_published'}}
    primary['treasury_crosscheck'] = {'status':'matched', 'reference':'FRED:DFII10','checked_rows':len(overlap),
                                      'from':overlap[0], 'through':overlap[-1], 'last_value':reference[overlap[-1]],
                                      'matched_sha256':_digest(json.dumps([(d,reference[d]) for d in overlap]).encode()),
                                      'reference_date':max(reference),'raw_sha256':fred['raw_sha256'],
                                      'receipt_sha256':fred['source_receipt']['receipt_sha256'],
                                      'fetched_at':fred['collected_at']}
    primary['collected_at'] = clock().isoformat()
    if fred.get('fred_original'):
        primary['treasury_crosscheck']['fred_original'] = fred['fred_original']
    return primary


def verify(payload):
    if payload.get('source') != 'us-treasury' or payload.get('source_version') != VERSION or payload.get('subject') != 'DFII10':
        raise ValueError('财政部实际利率来源身份错误')
    target = payload['treasury_target']
    if payload.get('target', target) != target:
        raise ValueError('财政部核验目标日期不符')
    receipt = payload['treasury_receipt']
    rows = _curve(receipt, target, _stamp(payload['collected_at']))
    available = receipt['published_at'] if rows[-1]['date'] == receipt['effective_date'] else None
    if rows != payload.get('observations') or payload.get('source_available_at') != available:
        raise ValueError('财政部正式原件与采用的日期、原值或发布时间不符')
    ref = payload.get('treasury_crosscheck') or {}
    if ref.get('status') == 'matched':
        matched = [(r['date'], r['value']) for r in rows if ref['from'] <= r['date'] <= ref['through']]
        if (not matched or not ref.get('receipt_sha256') or not ref.get('raw_sha256')
                or len(matched) != ref['checked_rows'] or matched[-1][1] != ref['last_value']
                or _digest(json.dumps(matched).encode()) != ref.get('matched_sha256')
                or _stamp(ref['fetched_at']) > _stamp(payload['collected_at'])):
            raise ValueError('FRED同日核对范围或原值发生变化')
    elif ref.get('status') != 'unavailable' or not ref.get('reason'):
        raise ValueError('财政部数据缺少FRED核对状态')
    return receipt['files'][CURRENT]['sha256']
