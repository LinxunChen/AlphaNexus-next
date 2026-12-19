"""Bounded Futu quote transport using the active AppKey or the existing OAuth grant."""

import json
import re
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import futu_appkey
from .credential_store import KeychainGrant
from .futu_appkey_store import load_active_appkey

HOST = "https://webapi.futunn.com"
VALUATION = "/api/v1.0/quote/US.BRK.B/valuation/detail"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def quote_scope(scope):
    return isinstance(scope, str) and "quote:read" in scope.split() and all(
        part == "quote:read" or re.fullmatch(r"accid:(?:[0-9]+|\*)", part) for part in scope.split())


def validate_token(payload):
    if (not isinstance(payload, dict) or "error" in payload or not isinstance(payload.get("access_token"), str)
            or not payload["access_token"] or str(payload.get("token_type", "")).lower() != "bearer"
            or not quote_scope(payload.get("scope", "quote:read"))):
        raise RuntimeError("富途授权不是有效的行情只读授权")
    return payload["access_token"]


def request_json(path, params, *, token=None, form=False, appkey=None):
    method = "POST" if form or path in {"/api/v1.0/quote/snapshot", "/api/v1.0/quote/stock-basicinfo", "/oauth2/register"} else "GET"
    allowed = {"/oauth2/register", "/oauth2/token", "/oauth2/revoke", VALUATION,
               "/api/v1.0/quote/snapshot", "/api/v1.0/quote/stock-basicinfo"}
    if path not in allowed:
        raise RuntimeError("富途请求不在只读采集范围")
    if appkey is not None and (token is not None or form or not path.startswith("/api/")
            or path == "/api/v1.0/quote/stock-basicinfo" and params != {"code_list": ["US.BRK.B"]}):
        raise RuntimeError("富途 AppKey 仅用于已准入的行情请求")
    if path.startswith("/api/") and method == "POST" and params not in (
        {"code_list": ["US.BRK.B"]}, {"code_list": ["SH.563020"]}, {"code_list": ["SH.518850"]}, {"code_list": ["SZ.159361"]}, {"code_list": ["SZ.159209"]}
    ):
        raise RuntimeError("富途查询对象不符")
    if path == VALUATION and params != {"valuation_type": 2, "interval_type": 7}:
        raise RuntimeError("富途估值类型或十年窗口不符")
    headers = {"Accept": "application/json", "User-Agent": "AlphaNexus personal quote research"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None
    url = HOST + path
    if method == "POST":
        data = (urlencode(params) if form else json.dumps(params)).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    elif params:
        url += "?" + urlencode(params)
    request = Request(url, data=data, headers=headers, method=method)
    if appkey is not None:
        futu_appkey.sign_request(request, appkey)
    try:
        with build_opener(NoRedirect()).open(request, timeout=25) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
            status = getattr(response, 'status', 200)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError
        body = json.loads(raw)
    except HTTPError as exc:
        from .source_errors import SourceReadError
        code = None
        body = None
        try:
            body = json.loads(exc.read(8192))
            candidate = body.get('error') if isinstance(body, dict) else None
            if candidate in {'invalid_grant', 'invalid_client', 'unauthorized_client', 'access_denied', 'invalid_scope'}:
                code = candidate
        except (OSError, ValueError, TypeError):
            pass
        if appkey is not None:
            raise futu_appkey.rejection(path, exc.code, body) from None
        raise SourceReadError({'source': 'futu', 'api': path,
            'stage': 'oauth_refresh' if path == '/oauth2/token' else 'http',
            'classification': 'permission' if code or exc.code in {401, 403} else 'rate_limit' if exc.code == 429 else 'provider_rejected',
            'provider_code': code, 'http_status': exc.code, 'retryable': exc.code == 429 or exc.code >= 500}) from None
    except Exception:
        raise RuntimeError("富途接口读取失败；未更新数据") from None
    if appkey is not None and isinstance(body, dict) and type(body.get('ret_code')) is int and body['ret_code'] != 0:
        raise futu_appkey.rejection(path, status, body)
    return body


class FutuClient:
    def __init__(self, store=None, *, auth_state_path=None, appkey=None):
        self.store = store
        self.appkey = appkey
        from .futu_auth_health import DEFAULT_PATH
        self.auth_state_path = auth_state_path if auth_state_path is not None else (DEFAULT_PATH if store is None else None)
        self._token = None
        self._expires = datetime.min.replace(tzinfo=UTC)

    def _access(self):
        from .futu_auth_health import LOCK
        with LOCK:
            return self._refresh_access()

    def _quote_credentials(self):
        identity = self.appkey
        if identity is None and self.store is None:
            identity = load_active_appkey()
        if identity is not None:
            return {"appkey": identity}
        return {"token": self._access()}

    def _refresh_access(self):
        if self._token and datetime.now(UTC) < self._expires:
            return self._token
        store = self.store or KeychainGrant()
        grant = store.load()
        from .futu_auth_health import refresh
        result = refresh(grant, lambda: request_json("/oauth2/token", {"grant_type": "refresh_token", "client_id": grant["client_id"],
                              "refresh_token": grant["refresh_token"], "scope": "quote:read"}, form=True), self.auth_state_path)
        self._token = validate_token(result)
        seconds = result.get("expires_in")
        if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 120:
            self._token = None
            raise RuntimeError("富途令牌有效期无效")
        try:
            expires = datetime.now(UTC) + timedelta(seconds=seconds - 60)
        except OverflowError:
            self._token = None
            raise RuntimeError("富途令牌有效期无效") from None
        renewal = result.get("refresh_token", grant["refresh_token"])
        if not isinstance(renewal, str) or not renewal:
            self._token = None
            raise RuntimeError("富途刷新授权格式无效")
        if renewal != grant["refresh_token"]:
            store.save({"client_id": grant["client_id"], "refresh_token": renewal})
        self._expires = expires
        return self._token

    def fetch(self, target):
        from .futu_pb import parse_pb

        credentials = self._quote_credentials()
        try:
            identity = request_json("/api/v1.0/quote/stock-basicinfo", {"code_list": ["US.BRK.B"]}, **credentials)
            snapshot = request_json("/api/v1.0/quote/snapshot", {"code_list": ["US.BRK.B"]}, **credentials)
            valuation = request_json(VALUATION, {"valuation_type": 2, "interval_type": 7}, **credentials)
            return parse_pb(identity, snapshot, valuation, target, datetime.now(UTC))
        except RuntimeError:
            self._token = None
            raise

    def fund_snapshot(self, symbol="563020"):
        """The explicitly admitted CN ETF, quote-only and without trading endpoints."""
        if symbol not in {"563020", "518850", "159361", "159209"}:
            raise ValueError("未准入CN ETF行情")
        prefix = "SH." if symbol.startswith("5") else "SZ."
        return request_json("/api/v1.0/quote/snapshot", {"code_list": [prefix+symbol]}, **self._quote_credentials())
