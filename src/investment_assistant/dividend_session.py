"""Verify that 159209 actually traded without waiting for its adjusted account prices."""
import hashlib
import json
import math
import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from .artifact_store import write_json
from .cn_fund_history import APIS, _bars
from .market_clock import calendar
from .pipeline import digest
from .source_errors import SourceReadError, failure_detail
from .storage import connection
from .tushare_gateway import TUSHARE_ENDPOINT

SYMBOL = '159209'
CODE = '159209.SZ'
VERSION = '159209-native-session-v1'
ZONE = ZoneInfo('Asia/Shanghai')
QUOTE_URL = 'https://qt.gtimg.cn/q=sz159209'
DAILY_FIELDS = ','.join(('ts_code', 'trade_date', *APIS['fund_daily']))
READ_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, RuntimeError, sqlite3.Error)


class NoTrades(SourceReadError, ValueError):
    """A rejected session for validators and a classified acquisition result for the worker."""
    def __init__(self, receipt):
        evidence = dict(source=receipt['source'], symbol=SYMBOL, target=receipt['target'], stage='values',
                        classification='confirmed_no_trades', retryable=False,
                        observed_at=receipt['observed_at'], receipt_sha256=receipt['sha256'])
        super().__init__(evidence, message='159209收盘后原件确认当日成交量为零')
        self.receipt = receipt


def _pack(provider, target, observed_at, raw):
    return dict(object=SYMBOL, unit='traded_session', target=target, source=provider,
                source_version=VERSION, observed_at=observed_at, raw=raw, sha256=digest(raw))


def fetch_etf_quote_raw(symbol):
    if symbol != SYMBOL:
        raise ValueError('交易证明仅适用于159209')
    with urlopen(QUOTE_URL, timeout=10) as response:
        raw = response.read(65537)
    if len(raw) > 65536:
        raise ValueError('159209腾讯即时行情响应超限')
    return raw


def _quote_trade(raw):
    # Tencent fields 2, 6 and 30 are the symbol, cumulative traded volume and exchange time.
    # Open/previous-close can be zero on a full-day suspension; prices are not used here.
    prefix = 'v_sz159209="'
    if not isinstance(raw, str):
        raise ValueError('159209腾讯原件类型错误')
    raw = raw.strip()
    if not raw.startswith(prefix) or not raw.endswith('";'):
        raise ValueError('159209腾讯交易证明标的不符')
    fields = raw[len(prefix):-2].split('~')
    if len(fields) < 35 or fields[2] != SYMBOL:
        raise ValueError('159209腾讯交易证明代码或字段不符')
    stamp = datetime.strptime(fields[30], '%Y%m%d%H%M%S').replace(tzinfo=ZONE)
    volume = float(fields[6])
    if not math.isfinite(volume) or volume < 0:
        raise ValueError('159209腾讯交易证明成交量无效')
    return stamp, volume


def verify_session(receipt, target, now):
    """Reparse the stored response, including original dates and positive volume."""
    if (receipt['object'] != SYMBOL or receipt['unit'] != 'traded_session' or receipt['target'] != target
            or receipt['source_version'] != VERSION or digest(receipt['raw']) != receipt['sha256']):
        raise ValueError('159209交易证明身份、日期或指纹不符')
    observed = datetime.fromisoformat(receipt['observed_at'])
    cal = calendar('CN')
    if (observed.tzinfo is None or now.tzinfo is None or observed > now
            or not cal.is_session(target) or target < '2025-03-25'):
        raise ValueError('159209交易证明取得时刻或目标日无效')
    close = cal.session_close(target).to_pydatetime()
    raw = receipt['raw']
    if receipt['source'] == 'tushare/fund_daily':
        if raw['api'] != 'fund_daily' or raw['fetched_at'] != receipt['observed_at'] or observed < close:
            raise ValueError('159209日线尚未收盘或来源时间不符')
        row = _bars([raw], CODE, observed)['fund_daily'].get(target)
        if row is None:
            raise ValueError('159209日线缺少目标日')
        if row['vol'] == 0:
            raise NoTrades(receipt)
    elif receipt['source'] == 'tencent/spot':
        stamp, volume = _quote_trade(raw)
        if (stamp.date().isoformat() != target or stamp > observed
                or stamp < cal.session_open(target).to_pydatetime()):
            raise ValueError('159209快照日期或时刻与目标交易日不符')
        if volume == 0:
            if stamp >= close:
                raise NoTrades(receipt)
            raise ValueError('159209盘中快照尚未确认成交')
    else:
        raise ValueError('159209交易证明来源未登记')


def _daily_receipts(directory, target, now, *, pending):
    path = Path(directory) / (SYMBOL + ('.pending.json' if pending else '.json'))
    if not path.is_file():
        return []
    saved = json.loads(path.read_bytes())
    if pending:
        records = saved['items']
        if saved['sha256'] != digest(records):
            raise ValueError('159209暂存日线摘要不符')
        raws = []
        for key, raw in records.items():
            if raw['api'] != 'fund_daily':
                continue
            if key != digest([TUSHARE_ENDPOINT, 'fund_daily', raw['params'], DAILY_FIELDS]):
                raise ValueError('159209暂存日线原请求身份不符')
            raws.append(raw)
    else:
        state = saved['state']
        if (saved['digest'] != digest(state) or state['identity'] != [
                TUSHARE_ENDPOINT, CODE, '2025-03-25', 'tushare_cn_fund_market', 'fund_daily+fund_adj/qfq-v1']):
            raise ValueError('159209原始日线缓存身份或摘要不符')
        raws = state['receipts']
    day = target.replace('-', '')
    return [_pack('tushare/fund_daily', target, raw['fetched_at'], raw) for raw in raws
            if raw['api'] == 'fund_daily' and raw['params']['start_date'] <= day <= raw['params']['end_date']
            and datetime.fromisoformat(raw['fetched_at']) <= now]


def _opening_receipts(cache, database, target, now):
    if not database or not Path(database).is_file():
        return []
    start = calendar('CN').session_open(target).to_pydatetime().astimezone(UTC).isoformat()
    next_midnight = datetime.combine(date.fromisoformat(target) + timedelta(days=1), time.min, ZONE)
    end = min(now, next_midnight).astimezone(UTC).isoformat()
    with connection(Path(database), readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='tracking_inputs'").fetchone():
            return []
        rows = conn.execute("""SELECT observed_at,json_extract(payload,'$.opening_receipt') FROM tracking_inputs
            WHERE observed_at>=? AND observed_at<=? AND json_extract(payload,'$.symbol')=?
            AND json_extract(payload,'$.rows[#-1].date')=? AND json_type(payload,'$.opening_receipt')='object'
            ORDER BY observed_at LIMIT 2""", (start, end, SYMBOL, target)).fetchall()
    receipts = []
    for recorded, encoded in rows:
        ref = json.loads(encoded)
        if ref.get('source') != QUOTE_URL + '+Tushare fund_div' or ref.get('symbol') != SYMBOL:
            continue
        fingerprint = ref['sha256']
        if Path(ref['path']).name != fingerprint + '.json' or len(fingerprint) != 64 or not all(c in '0123456789abcdef' for c in fingerprint):
            raise ValueError('历史开盘原件文件名与原指纹不符')
        raw = json.loads((Path(cache) / (fingerprint + '.json')).read_bytes())
        if (digest(raw) != fingerprint or raw['target'] != target or raw['quote']['source'] != QUOTE_URL
                or datetime.fromisoformat(raw['collected_at']) > datetime.fromisoformat(recorded)):
            raise ValueError('159209留存开盘行情指纹、日期或时点不符')
        receipts.append(_pack('tencent/spot', target, raw['collected_at'], raw['quote']['raw_response']))
    return receipts


def read_session(cache, target, *, price_cache=None, source=None, observation_path=None, now=None):
    def clock():
        return now if now is not None else datetime.now(UTC)

    cal = calendar('CN')
    if not cal.is_session(target) or target < '2025-03-25' or clock() < cal.session_close(target).to_pydatetime():
        raise ValueError('159209交易日无效或尚未收盘')
    path = Path(cache) / 'traded-sessions' / (target + '.json')
    failures = {}
    block = path.parent / 'zero-volume' / path.name
    if block.is_file():
        # A positive cache from another concurrent request must never erase a confirmed zero.
        verify_session(json.loads(block.read_bytes()), target, clock())
        raise ValueError('159209收盘零量原件状态与记录不一致')

    def check(receipt):
        try:
            verify_session(receipt, target, clock())
        except NoTrades as exc:
            # Persist the final zero even on a disagreement. A later retry must see the same block.
            write_json(block, exc.receipt)
            raise
        return receipt

    local = []
    cached = None
    if path.is_file():
        stored = path.read_bytes()
        try:
            cached = check(json.loads(stored))
            local.append(cached)
        except NoTrades:
            raise
        except READ_ERRORS as exc:
            # Keep the exact damaged receipt when a verified alternate replaces the daily cache.
            archive = path.parent / 'rejected' / (target + '-' + hashlib.sha256(stored).hexdigest() + '.json')
            archive.parent.mkdir(exist_ok=True)
            if not archive.exists():
                archive.write_bytes(stored)
            failures['retained_session'] = failure_detail(exc)
    sources = [('retained_open', lambda: _opening_receipts(cache, observation_path, target, clock()))]
    if price_cache:
        sources.extend([('fund_daily', lambda: _daily_receipts(price_cache, target, clock(), pending=False)),
                        ('pending_fund_daily', lambda: _daily_receipts(price_cache, target, clock(), pending=True))])
    for label, read in sources:
        try:
            records = read()
        except READ_ERRORS as exc:
            failures[label] = failure_detail(exc)
            continue
        for receipt in records:
            try:
                local.append(check(receipt))
            except NoTrades:
                raise
            except READ_ERRORS as exc:
                failures[label] = failure_detail(exc)

    if local:
        receipt = min(local, key=lambda item: datetime.fromisoformat(item['observed_at']))
    else:
        receipt = None
        try:
            raw = fetch_etf_quote_raw(SYMBOL).decode('gbk')
            receipt = check(_pack('tencent/spot', target, clock().isoformat(), raw))
        except NoTrades:
            raise
        except READ_ERRORS as exc:
            failures['tencent'] = failure_detail(exc)
        if receipt is None and source is not None:
            try:
                provider = source()
                if price_cache:
                    provider.price_request_state = Path(price_cache)
                    provider.price_request_state.mkdir(exist_ok=True, parents=True)
                    provider.fund_request_start = provider.requests
                day = target.replace('-', '')
                provider._tushare('fund_daily', dict(ts_code=CODE, start_date=day, end_date=day), DAILY_FIELDS)
                raw = provider.receipts[-1]
                receipt = check(_pack('tushare/fund_daily', target, raw['fetched_at'], raw))
            except NoTrades:
                raise
            except READ_ERRORS as exc:
                failures['tushare'] = failure_detail(exc)
        if receipt is None:
            raise SourceReadError(dict(source='159209_trade_session', target=target, symbol=SYMBOL,
                                       classification='traded_session_unconfirmed', stage='values',
                                       retryable=True, providers=failures),
                                  message='159209当日交易未获确认：缺少该ETF当日正成交量原件')
    if block.is_file():
        verify_session(json.loads(block.read_bytes()), target, clock())
        raise ValueError('159209收盘零量原件状态与记录不一致')
    if cached != receipt:
        write_json(path, receipt)
    return receipt
