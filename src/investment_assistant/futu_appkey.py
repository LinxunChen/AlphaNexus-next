"""AppKey authentication for the admitted Futu REST quote requests."""

import base64
import hashlib
import secrets
import time
from urllib.parse import urlsplit

from .source_errors import SourceReadError


def sign_request(request, identity):
    """Sign the exact request already prepared by the quote transport."""
    url = urlsplit(request.full_url)
    timestamp = str(time.time_ns() // 1_000_000)
    body_hash = hashlib.sha256(request.data).hexdigest() if request.data is not None else ''
    payload = '\n'.join((timestamp, request.get_method(), url.path, url.query, body_hash)).encode()
    try:
        key_id = identity.app_key
        if not isinstance(key_id, str) or not key_id or not all('!' <= char <= '~' for char in key_id):
            raise ValueError
        signature = identity.sign(payload)
        if not isinstance(signature, bytes) or not signature:
            raise ValueError
    except SourceReadError:
        raise
    except Exception:
        raise SourceReadError({'source': 'futu', 'stage': 'appkey_sign',
                               'classification': 'credential_unavailable', 'retryable': False}) from None
    request.add_header('X-Api-Key', key_id)
    request.add_header('X-Timestamp', timestamp)
    request.add_header('X-Nonce', secrets.token_urlsafe(24))
    request.add_header('Authorization', base64.b64encode(signature).decode('ascii'))


def rejection(path, status, body):
    code = None
    if isinstance(body, dict):
        for field in ('ret_code', 'code'):
            if type(body.get(field)) is int:
                code = body[field]
                break
    if status == 429 or code == -12011:
        classification = 'rate_limit'
    elif status in {401, 403, 439} or code in {-12006, -12009}:
        classification = 'permission'
    else:
        classification = 'provider_rejected'
    message = ('富途只读 AppKey 验证失败（-12006），请核对富途实际出口的 IP 白名单、'
               '请求签名及本机与富途服务器的时钟差。') if code == -12006 else None
    return SourceReadError({'source': 'futu', 'api': path, 'stage': 'appkey_http',
                            'classification': classification, 'provider_code': code, 'http_status': status,
                            'retryable': classification == 'rate_limit' or status >= 500 or code == -12301},
                           message=message)
