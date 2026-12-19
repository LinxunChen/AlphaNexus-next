"""Tiingo's USD/CNY daily reference quote. The current day's bar can change."""

import hashlib
import json
import math
from datetime import UTC, date, datetime, time, timedelta
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener
from zoneinfo import ZoneInfo

from .source_errors import SourceReadError
from .tiingo_prices import NoRedirect, Token

KEY = 'TIINGO_USDCNY_DAILY'
VERSION = 'tiingo-fx-usdcny-daily-v1'
CALENDAR = 'TIINGO_FX_DAILY'
URL = 'https://api.tiingo.com/tiingo/fx/usdcny/prices'
DOCUMENTATION = 'https://www.tiingo.com/documentation/forex'
MAX_BYTES = 1_000_000
NY = ZoneInfo('America/New_York')


def first_check(target):
    day = date.fromisoformat(target)
    if day.weekday() == 6:
        # A local first probe, not a claim about this feed's first tick.
        return datetime.combine(day, time(17), NY).astimezone(UTC)
    return datetime.combine(day, time.min, UTC)


def target_day(now):
    if now.tzinfo is None:
        raise ValueError('Tiingo FX requires an aware clock')
    day = now.astimezone(UTC).date()
    if day.weekday() == 6 and now < first_check(day.isoformat()):
        day -= timedelta(days=1)
    if day.weekday() == 5:
        day -= timedelta(days=1)
    return day.isoformat()


def quote_days(start, end):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    days = (first + timedelta(days=n) for n in range((last - first).days + 1))
    return [day.isoformat() for day in days if day.weekday() != 5]


def request_window(target):
    day = date.fromisoformat(target)
    start = (day - timedelta(days=365)).isoformat()
    return start, URL + '?' + urlencode({'startDate': start, 'endDate': target, 'resampleFreq': '1day'})


def read_daily(url):
    # Only send the existing grant to the documented FX endpoint, never through a redirect.
    if not url.startswith(URL + '?'):
        raise ValueError('unexpected Tiingo FX endpoint')
    token = Token().load()['token']
    request = Request(url, headers={'Authorization': 'Token ' + token, 'Accept': 'application/json',
                                    'User-Agent': 'AlphaNexus personal FX research'})
    started = datetime.now(UTC)
    try:
        with build_opener(NoRedirect()).open(request, timeout=18) as response:
            if response.status != 200 or response.geturl() != url:
                raise ValueError('unexpected Tiingo FX response')
            raw = response.read(MAX_BYTES + 1)
            received = datetime.now(UTC)
    except HTTPError as exc:
        with exc:
            status = exc.code
        reason = {401: 'authentication', 403: 'permission', 429: 'rate_limit'}.get(status, 'http_error')
        raise SourceReadError({'source': 'tiingo-fx', 'classification': reason, 'http_status': status,
                               'retryable': status == 429 or status >= 500, 'immediate_retry': False}) from None
    except (URLError, OSError, HTTPException) as exc:
        raise SourceReadError({'source': 'tiingo-fx', 'classification': 'transport',
                               'error_type': type(exc).__name__, 'retryable': True}) from None
    if not raw or len(raw) > MAX_BYTES or token.encode() in raw:
        raise ValueError('Tiingo FX response size invalid')
    return {'url': url, 'http_status': 200, 'requested_at': started.isoformat(), 'received_at': received.isoformat(),
            'raw_text': raw.decode('utf-8'), 'raw_sha256': hashlib.sha256(raw).hexdigest()}


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError('duplicate Tiingo FX original field')
        result[name] = value
    return result


def _rows(receipt, target):
    start, url = request_window(target)
    acquired = datetime.fromisoformat(receipt['received_at'])
    started = datetime.fromisoformat(receipt['requested_at'])
    if (not acquired.tzinfo or not started.tzinfo or acquired < started or target > target_day(acquired)
            or receipt['http_status'] != 200 or receipt['url'] != url):
        raise ValueError('Tiingo FX receipt target, identity or acquisition time mismatch')
    raw = receipt['raw_text'].encode('utf-8')
    if len(raw) > MAX_BYTES or hashlib.sha256(raw).hexdigest() != receipt['raw_sha256']:
        raise ValueError('Tiingo FX original checksum mismatch')
    source = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(source, list) or not source:
        raise ValueError('Tiingo FX has no verified quote within requested window')
    rows = []
    for item in source:
        stamp = datetime.fromisoformat(item['date'])
        day = stamp.date().isoformat()
        values = [item[field] for field in ('open', 'high', 'low', 'close')]
        if (item['ticker'] != 'usdcny' or stamp.utcoffset() != timedelta(0) or stamp.time() != time.min
                or not start <= day <= target or stamp.weekday() == 5 or stamp > acquired
                or any(type(v) not in (float, int) or not math.isfinite(v) or v <= 0 for v in values)
                or not values[2] <= min(values[0], values[3]) <= max(values[0], values[3]) <= values[1]):
            raise ValueError('Tiingo FX original currency, date or OHLC invalid')
        rows.append({'date': day, 'value': item['close']})
    dates = [row['date'] for row in rows]
    if dates != sorted(set(dates)):
        raise ValueError('Tiingo FX duplicate or unordered quote date')
    return rows


def capture(target, reader=None):
    start, url = request_window(target)
    receipt = (reader or read_daily)(url)
    rows = _rows(receipt, target)
    return {'kind': 'series', 'source': 'tiingo-fx', 'source_version': VERSION, 'subject': 'USDCNY',
            'unit': 'CNY/USD', 'market': 'US', 'calendar': CALENDAR, 'source_url': URL,
            'definition_url': DOCUMENTATION, 'terms': 'Tiingo Forex，授权账户个人内部使用。https://app.tiingo.com/tos/',
            'source_available_at': None, 'collected_at': receipt['received_at'], 'history_start': start,
            'tiingo_fx_target': target, 'tiingo_fx_receipt': receipt, 'observations': rows,
            'calculation': 'Tiingo 聚合外汇日线的最近参考价，按 UTC 日期归档，当日数值可能修订。'}


def verify(payload):
    target = payload['tiingo_fx_target']
    start, _ = request_window(target)
    receipt = payload['tiingo_fx_receipt']
    if (payload.get('target', target) != target or payload.get('source') != 'tiingo-fx'
            or payload.get('source_version') != VERSION or payload.get('subject') != 'USDCNY'
            or payload.get('unit') != 'CNY/USD' or payload.get('market') != 'US'
            or payload.get('calendar') != CALENDAR or payload.get('source_url') != URL
            or payload.get('history_start') != start or 'source_available_at' not in payload
            or payload['source_available_at'] is not None or payload.get('collected_at') != receipt['received_at']
            or payload.get('observations') != _rows(receipt, target)):
        raise ValueError('Tiingo FX publication differs from source identity, raw quotes or receipt')
    published = payload.get('published_at')
    if published and datetime.fromisoformat(published) < datetime.fromisoformat(receipt['received_at']):
        raise ValueError('Tiingo FX local publication predates receipt')
    return receipt['raw_sha256']
