"""PushPlus outbox. Acceptance, channel result and human receipt are distinct."""

import http.client
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from .notification_presentation import quality_notification_content
from .notification_receipts import valid_serial
from .quality_notification_policy import prepare_notification
from .storage import connection

SEND_URL = 'https://www.pushplus.plus/send'
RESULT_URL = 'https://www.pushplus.plus/api/open/message/sendMessageResult'
CONNECT_TIMEOUT = 20
SEND_RESPONSE_TIMEOUT = 45


class _SendConnection(http.client.HTTPSConnection):
    """Retain urllib's proxy/TLS handling and keep the single POST observable."""

    def __init__(self, *args, trace, **kwargs):
        super().__init__(*args, **kwargs)
        self.trace = trace

    def request(self, *args, **kwargs):
        # Explicit connect includes DNS, TCP, proxy CONNECT (if used) and TLS.
        self.trace.update(stage='connect_or_tls', request_state='not_started', connect_attempts=1)
        started = time.monotonic()
        try:
            self.connect()
        except (TimeoutError, ConnectionResetError) as exc:
            # No POST headers or body have been handed to the connection yet.
            # Re-open only this transport setup, never a started HTTP request.
            self.close()
            self.trace.update(connect_attempts=2, first_connect_reason=_transport_reason(exc, {}),
                              first_connect_ms=round((time.monotonic() - started) * 1000))
            self.connect()
        self.trace.update(stage='write_request', request_state='may_be_written',
                          connect_ms=round((time.monotonic() - started) * 1000))
        started = time.monotonic()
        super().request(*args, **kwargs)
        self.trace.update(write_ms=round((time.monotonic() - started) * 1000), request_state='written')

    def getresponse(self):
        self.trace.update(stage='wait_response_headers', response_timeout_seconds=SEND_RESPONSE_TIMEOUT)
        self.sock.settimeout(SEND_RESPONSE_TIMEOUT)
        started = time.monotonic()
        try:
            return super().getresponse()
        finally:
            self.trace['wait_headers_ms'] = round((time.monotonic() - started) * 1000)


class _SendHandler(urllib.request.HTTPSHandler):
    _context: ssl.SSLContext
    def __init__(self, context, trace):
        super().__init__(context=context)
        self.trace = trace

    def https_open(self, request):
        return self.do_open(partial(_SendConnection, trace=self.trace), request, context=self._context)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open(request, *, context, trace):
    handler = (_SendHandler(context, trace) if request.full_url == SEND_URL and request.get_method() == 'POST'
               else urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(handler, _NoRedirect()).open(request, timeout=CONNECT_TIMEOUT)


def _request(url, *, body=None, headers=None, trace=None):
    import certifi
    trace = {} if trace is None else trace
    request = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode() if body else None,
                                     headers={'Content-Type': 'application/json', **(headers or {})})
    context = ssl.create_default_context(cafile=certifi.where())
    trace['stage'] = 'request_or_headers'
    with _open(request, context=context, trace=trace) as response:
        trace.update(stage='read_response_body', http_status=response.status)
        if response.headers.get('Content-Type'):
            media_type = response.headers.get_content_type()
            trace['response_type'] = media_type if media_type in {'application/json', 'text/html', 'text/plain'} else 'other'
        length = response.headers.get('Content-Length', '')
        if re.fullmatch(r'[0-9]{1,18}', length) and not response.headers.get('Transfer-Encoding'):
            trace['content_length'] = int(length)
        raw = response.read(65537)
    trace['response_bytes'] = len(raw)
    if len(raw) > 65536:
        raise ValueError('oversized notification response')
    if len(raw) < trace.get('content_length', 0):
        raise http.client.IncompleteRead(b'', trace['content_length'] - len(raw))
    trace['stage'] = 'decode_response'
    return json.loads(raw)


def _transport_reason(exc, trace):
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
        exc = exc.reason
    for field in ('errno', 'verify_code'):
        value = getattr(exc, field, None)
        if type(value) is int:
            trace[field] = value
    if trace.get('response_bytes', 0) > 65536:
        return 'response_too_large'
    causes = (
        (socket.gaierror, 'dns_lookup_failed'), (ssl.SSLCertVerificationError, 'tls_certificate_failed'),
        (ssl.SSLError, 'tls_error'), (TimeoutError, 'timeout'),
        (http.client.RemoteDisconnected, 'remote_disconnected'), (http.client.IncompleteRead, 'incomplete_response'),
        (ConnectionRefusedError, 'connection_refused'), (ConnectionResetError, 'connection_reset'),
        (BrokenPipeError, 'broken_pipe'), (http.client.HTTPException, 'http_protocol_error'),
        (UnicodeDecodeError, 'invalid_response_encoding'), (json.JSONDecodeError, 'invalid_json'),
        (RecursionError, 'response_nesting_limit'), (OSError, 'transport_error'),
    )
    return next((reason for kind, reason in causes if isinstance(exc, kind)), 'invalid_response')


def _business_code(data):
    code = data.get('code') if isinstance(data, dict) else None
    return code if type(code) is int and -1_000_000 < code < 1_000_000 else None


def _post_receipt(token, title, content):
    started = time.monotonic()
    trace: dict = {'stage': 'prepare_request', 'send_started_at': datetime.now(UTC).isoformat()}
    try:
        response = _request(SEND_URL, body={'token': token, 'title': title, 'content': content, 'template': 'html'},
                            trace=trace)
        trace['stage'] = 'validate_response'
        code = _business_code(response)
        if code is not None:
            trace['code'] = code
        if not isinstance(response, dict):
            receipt: dict = {'acceptance': 'unknown', 'reason': 'invalid_response_object'}
        elif code is None:
            receipt = {'acceptance': 'unknown', 'reason': 'invalid_business_code'}
        elif code != 200:
            receipt = {'acceptance': 'rejected', 'reason': 'provider_rejected'}
        else:
            serial = response.get('data')
            if not valid_serial(serial) or serial == token:
                receipt = {'acceptance': 'unknown', 'reason': 'missing_message_serial'}
            else:
                receipt = {'acceptance': 'accepted', 'serial': serial, 'channel_status': 'unknown',
                           'human_receipt': 'unverified'}
    except urllib.error.HTTPError as exc:
        trace.update(stage='response_headers', http_status=exc.code)
        try:
            with exc:
                raw = exc.read(65537)
            trace['response_bytes'] = len(raw)
            if len(raw) <= 65536:
                code = _business_code(json.loads(raw))
                if code is not None:
                    trace['code'] = code
        except (OSError, ValueError, RecursionError, http.client.HTTPException):
            pass  # The HTTP status is reliable even when its error body cannot be decoded.
        rejected = 400 <= exc.code < 500 and exc.code not in (408, 499)
        receipt = {'acceptance': 'rejected' if rejected else 'unknown',
                   'reason': 'http_rejected' if rejected else 'http_acceptance_unknown'}
    except (OSError, ValueError, TypeError, RecursionError, http.client.HTTPException) as exc:
        receipt = {'acceptance': 'unknown', 'reason': _transport_reason(exc, trace)}
    return {**receipt, **trace, 'send_finished_at': datetime.now(UTC).isoformat(),
            'elapsed_ms': round((time.monotonic() - started) * 1000)}


class PushPlus:
    def __init__(self, credential_file: Path):
        self.credential_file = Path(credential_file)

    def delivery_status(self, serial):
        """Read an existing receipt without any route to the sending endpoint."""
        if not valid_serial(serial):
            return {'channel_status': 'unknown', 'reason': 'invalid_message_serial'}
        try:
            settings = json.loads(self.credential_file.read_text())
            access_key = settings.get('pushplus_access_key')
            if not isinstance(access_key, str) or not access_key:
                return {'channel_status': 'unknown', 'reason': 'access_key_not_configured'}
            result = _request(RESULT_URL + '?' + urllib.parse.urlencode({'shortCode': serial}),
                              headers={'access-key': access_key})
            if _business_code(result) != 200:
                return {'channel_status': 'unknown', 'reason': 'delivery_query_rejected',
                        'code': _business_code(result)}
            data = result['data']
            value = data.get('status')
            if type(value) is not int or value not in (0, 1, 2, 3):
                return {'channel_status': 'unknown', 'reason': 'invalid_delivery_result'}
            status = ('pending', 'sending', 'sent', 'failed')[value]
            from .notification_evidence import clean
            return {'channel_status': status, 'failure_reason': clean(data.get('errorMessage'), limit=240),
                    'human_receipt': 'unverified'}
        except urllib.error.HTTPError as exc:
            exc.close()
            reason = 'delivery_query_rejected' if 400 <= exc.code < 500 else 'delivery_query_unavailable'
            return {'channel_status': 'unknown', 'reason': reason, 'http_status': exc.code}
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError, http.client.HTTPException):
            return {'channel_status': 'unknown', 'reason': 'delivery_query_unavailable'}

    def send(self, title, content):
        # Keep secrets in memory; response text is deliberately not persisted.
        try:
            settings = json.loads(self.credential_file.read_text())
            if not isinstance(settings, dict):
                raise ValueError('invalid credential reference')
        except (OSError, ValueError):
            return {'acceptance': 'rejected', 'reason': 'credential_reference_unavailable'}
        token = settings.get('pushplus_token')
        if not isinstance(token, str) or not token:
            return {'acceptance': 'rejected', 'reason': 'credential_not_configured'}
        receipt = _post_receipt(token, title, content)
        if receipt['acceptance'] == 'accepted' and settings.get('pushplus_access_key'):
            delivery = self.delivery_status(receipt['serial'])
            if 'code' in delivery:
                receipt['delivery_query_code'] = delivery.pop('code')
            if 'http_status' in delivery:
                receipt['delivery_query_http_status'] = delivery.pop('http_status')
            receipt.update(delivery)
        return receipt


def notification_content(report):
    from .daily_health import build_daily_health
    summary = report.get('daily_health') or build_daily_health(True, report)
    return quality_notification_content(report, summary)


def dispatch_notifications(path: Path, now: datetime, sender, *, limit=1):
    """Atomically claim before sending; abandoned claims become ambiguous, not resent."""
    results: list[dict[str, Any]] = []
    with connection(path) as conn:
        from .notification_store import legacy_disabled
        if legacy_disabled(conn):
            return results
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_outbox'").fetchone():
            return results
        for pending in conn.execute("SELECT id,run_id,receipt FROM quality_outbox WHERE status IN ('pending','failed')").fetchall():
            saved = json.loads(conn.execute('SELECT payload FROM quality_reports WHERE run_id=?', (pending['run_id'],)).fetchone()[0])
            if saved.get('daily_health') is None:
                # Legacy audit events are retained, but the next real daily
                # inspection decides whether a current actionable event exists.
                conn.execute("UPDATE quality_outbox SET status='suppressed',receipt=? WHERE id=?",
                             (json.dumps({'acceptance': 'not_sent', 'reason': 'daily_policy_migration_no_actionable_transition',
                                          'previous_receipt': json.loads(pending['receipt']) if pending['receipt'] else None}), pending['id']))
        for row in conn.execute("SELECT id,receipt FROM quality_outbox WHERE status='sending' AND next_at<?",
                                ((now-timedelta(minutes=5)).isoformat(),)).fetchall():
            receipt = json.loads(row['receipt'] or '{}')
            receipt.update(acceptance='unknown', reason='process_exited_during_send', human_receipt='unverified')
            conn.execute("UPDATE quality_outbox SET status='ambiguous',receipt=? WHERE id=? AND status='sending'",
                         (json.dumps(receipt, ensure_ascii=False), row['id']))
    for _ in range(limit):
        with connection(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            prepared = prepare_notification(conn, now)
            if prepared is None:
                break
            row, report = prepared
            attempt = row['attempts'] + 1
            claim = {'acceptance': 'unknown', 'checked_at': now.isoformat(),
                     'daily_health': report['daily_health']}
            conn.execute("UPDATE quality_outbox SET status='sending',attempts=?,next_at=?,receipt=? WHERE id=?",
                         (attempt, now.isoformat(), json.dumps(claim, ensure_ascii=False), row['id']))
        title, content = notification_content(report)
        try:
            receipt = sender.send(title, content)
        except (OSError, ValueError, RuntimeError):
            receipt = {'acceptance': 'unknown', 'reason': 'sender_failed_after_claim'}
        state = {'accepted': 'accepted', 'rejected': 'failed'}.get(receipt.get('acceptance'), 'ambiguous')
        receipt.update(attempt=attempt, checked_at=now.isoformat(), run_id=report['run_id'],
                       daily_health=report['daily_health'])
        with connection(path) as conn:
            conn.execute('UPDATE quality_outbox SET status=?,receipt=?,next_at=? WHERE id=? AND status=\'sending\'',
                         (state, json.dumps(receipt, ensure_ascii=False), (now+timedelta(seconds=(60, 300, 1800)[attempt-1])).isoformat(), row['id']))
        results.append({'id': row['id'], 'status': state, 'receipt': receipt})
    return results
