"""Read Berkshire B's vendor PB from the local Futu OpenD quote service."""

import hashlib
import json
import logging
import logging.handlers
import os
import re
import socket
import subprocess
import sys
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from .futu_pb import parse_pb
from .source_errors import SourceReadError

SYMBOL = 'US.BRK.B'
ENDPOINT = ('127.0.0.1', 11111)
DOC = 'https://openapi.futunn.com/futu-api-doc/quote/get-valuation-detail.html'


def _failure(stage, reason, *, sdk_return=None, provider_code=None):
    retryable = reason in {'opend_unavailable', 'timeout', 'rate_limit', 'connection_failed'}
    evidence = dict(source='futu', transport='opend', stage=stage, classification=reason, retryable=retryable)
    if type(sdk_return) is int:
        evidence['sdk_return'] = sdk_return
    if type(provider_code) is int:
        evidence['provider_code'] = provider_code
    return SourceReadError(evidence, message=f'富途 OpenD {stage} 失败（{reason}）')


def _reason(error):
    message = str(error).lower()
    for reason, phrases in (
        ('login_required', ('未登录', '需要登录', '重新登录', 'not logged', 'not login', 'login required')),
        ('permission', ('权限', '授权', '未订阅', 'permission', 'entitlement', 'no right', 'no authority', 'not authorized', 'access denied', 'not subscribed')),
        ('rate_limit', ('频繁', '频率', '限频', 'too many requests', 'too frequent', 'rate limit')),
        ('timeout', ('超时', 'timed out', 'timeout')),
        ('unsupported_protocol', ('不支持', '版本过低', 'not supported', 'unsupported')),
        ('connection_failed', ('连接', 'connect', 'socket', 'disconnected')),
    ):
        if any(phrase in message for phrase in phrases):
            return reason
    return 'provider_rejected'


def _collect(sdk, ctx, progress):
    requests = (
        ('identity', lambda: ctx.get_stock_basicinfo(sdk.Market.US, sdk.SecurityType.STOCK, [SYMBOL])),
        ('snapshot', lambda: ctx.get_market_snapshot([SYMBOL])),
        ('valuation', lambda: ctx.get_valuation_detail(SYMBOL, sdk.ValuationType.PB, sdk.ValuationIntervalType.YEAR_10)),
    )
    result, calls = {}, {}
    for name, request in requests:
        progress(name)
        started = datetime.now(UTC)
        try:
            ret, raw = request()
        except Exception as exc:
            raise _failure(name, _reason(exc)) from None
        finished = datetime.now(UTC)
        if ret != sdk.RET_OK:
            # RET_ERROR (-1) is the SDK status. Only an explicitly labelled code
            # in the vendor message is evidence of a separate business code.
            vendor = re.search(r'(?:error[_ ]?code|ret[_ ]?code|错误(?:代)?码)\s*[:：=]\s*(-?\d{1,8})\b', str(raw), re.I)
            raise _failure(name, _reason(raw), sdk_return=ret, provider_code=int(vendor[1]) if vendor else None) from None
        if name != 'valuation':
            raw = json.loads(raw.to_json(orient='records', double_precision=15))
        else:
            # Preserve SDK non-finite floats as explicit diagnostic strings in
            # JSON. A bad vendor percentile must not discard valid PB history.
            raw = json.loads(json.dumps(raw, ensure_ascii=False), parse_constant=str)
        # Digest the original SDK data before adapting it to the common PB parser.
        content = json.dumps(raw, ensure_ascii=False, allow_nan=False).encode()
        calls[name] = dict(started_at=started.isoformat(), finished_at=finished.isoformat(),
                           sdk_return=ret, raw_sha256=hashlib.sha256(content).hexdigest())
        result[name] = raw
    return {**result, 'calls': calls, 'sdk_version': version('futu-api')}


def _reader_main():
    # The SDK's synchronous handshake can reconnect indefinitely. Run only its
    # quote context in a disposable child; report which call hit the deadline.
    channel = sys.stdout
    stage = 'sdk'

    def progress(name):
        nonlocal stage
        stage = name
        print(name, file=channel, flush=True)

    try:
        progress('connect')
        try:
            with socket.create_connection(ENDPOINT, timeout=3):
                pass
        except OSError as exc:
            raise _failure(stage, 'timeout' if isinstance(exc, TimeoutError) else 'opend_unavailable') from None
        progress('sdk')
        with redirect_stdout(sys.stderr):
            # futu-api creates a per-user log directory and file while importing.
            # Suppress only its import-time log setup inside this quote subprocess.
            join = os.path.join

            def sdk_join(*parts):
                if parts[-1] == '.com.futunn.FutuOpenD/Log':
                    return str(Path(__file__).parent)
                return join(*parts)

            with patch('os.path.join', sdk_join), patch.object(logging.handlers, 'TimedRotatingFileHandler', return_value=logging.NullHandler()):
                import futu

            progress('handshake')
            with closing(futu.OpenQuoteContext(host=ENDPOINT[0], port=ENDPOINT[1])) as ctx:
                data = _collect(futu, ctx, progress)
                progress('close')
        answer = {'data': data}
    except SourceReadError as exc:
        answer = {'error': exc.evidence}
    except ImportError:
        answer = {'error': _failure(stage, 'sdk_unavailable').evidence}
    except Exception as exc:
        answer = {'error': _failure(stage, _reason(exc)).evidence}
    print(json.dumps(answer, ensure_ascii=False, allow_nan=False), file=channel, flush=True)


def _run_reader():
    try:
        proc = subprocess.run(
            [sys.executable, '-B', '-m', 'investment_assistant.futu_opend'],
            cwd=Path(__file__).resolve().parents[1], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=30, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stages = {b'sdk', b'connect', b'handshake', b'identity', b'snapshot', b'valuation', b'close'}
        known = [line for line in (exc.stdout or b'').splitlines() if line in stages]
        raise _failure(known[-1].decode() if known else 'reader', 'timeout') from None
    except OSError:
        raise _failure('reader', 'reader_unavailable') from None
    if proc.returncode or not proc.stdout:
        raise _failure('reader', 'reader_failed')
    try:
        response = json.loads(proc.stdout.splitlines()[-1])
    except (ValueError, IndexError):
        raise _failure('reader', 'invalid_sdk_output') from None
    if 'error' in response:
        error = response['error']
        raise _failure(error['stage'], error['classification'], sdk_return=error.get('sdk_return'),
                       provider_code=error.get('provider_code'))
    return response['data']


def _normalize(data, target, now):
    valuation = data['valuation']
    if not isinstance(valuation, dict) or valuation.get('valuation_type') != 'PB':
        raise ValueError('富途OpenD估值指标不符')
    payload = parse_pb({'ret_code': 0, 'data': {'basic_list': data['identity']}},
                       {'ret_code': 0, 'data': {'snapshot_list': data['snapshot']}},
                       {'ret_code': 0, 'data': {**valuation, 'valuation_type': 2}}, target, now)
    payload.update(transport='opend', source_url=DOC, definition_url=DOC,
                   source_receipt={'interface': 'opend', 'endpoint': 'opend://127.0.0.1:11111/Qot_GetValuationDetail',
                                   'security': SYMBOL, 'metric': valuation['valuation_type'], 'interval': 'YEAR_10',
                                   'sdk_version': data['sdk_version'], 'calls': data['calls']})
    from .market_clock import session_close_at

    observation_day = payload['observations'][-1]['date']
    close = session_close_at(observation_day, 'US')
    if close is None or now < close or datetime.fromisoformat(payload['provider_updated_at']) < close:
        raise ValueError('富途OpenD估值尚未覆盖该交易日收盘')
    # A later live quote can have the same rounded PB as yesterday. The SDK
    # supplies the last quote time in New York local time, independently of
    # the asynchronous valuation publication time.
    quote_time = data['snapshot'][0].get('update_time')
    try:
        quote_stamp = datetime.strptime(quote_time, '%Y-%m-%d %H:%M:%S').replace(tzinfo=ZoneInfo('America/New_York'))
    except (ValueError, TypeError):
        quote_stamp = None
    payload['source_receipt'].update(snapshot_updated_ny=quote_time, observation_close_utc=close.isoformat())
    if (payload.get('provider_percentiles') and (quote_stamp is None or quote_stamp.date().isoformat() != observation_day
                                                or quote_stamp < close or quote_stamp > now)):
        del payload['provider_percentiles']
        payload['provider_percentile_error'] = '富途OpenD快照时间与该日收盘不符，保留历史PB和本地复算。'
    for statistic in payload.get('provider_percentiles', {}).values():
        statistic['definition_url'] = DOC
    return payload


class FutuOpenDValuation:
    def fetch(self, target):
        return _normalize(_run_reader(), target, datetime.now(UTC))


if __name__ == '__main__':
    _reader_main()
