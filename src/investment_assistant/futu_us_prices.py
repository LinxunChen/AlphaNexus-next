"""Read-only US equity/ETF price evidence from Futu. A capture grants no source admission."""

import hashlib
import json
import math
import os
import re
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener
from zoneinfo import ZoneInfo

from . import futu_appkey
from .futu_appkey_store import load_active_appkey
from .futu_client import HOST, NoRedirect
from .market_clock import session_close_at, sessions
from .source_errors import SourceReadError

CODES = {"QQQM": "US.QQQM", "BRK-B": "US.BRK.B"}
SECURITIES = {
    "QQQM": ("Invesco NASDAQ 100 ETF", 79658758657839, "ETF"),
    "BRK-B": ("Berkshire Hathaway-B", 203520, "STOCK"),
}
NEW_YORK = ZoneInfo("America/New_York")
VERSION = "futu-webapi-us-daily-v1"


def _archive(directory, raw, fingerprint):
    # Opaque continuation tokens belong to a particular account and should never be archived.
    if re.search(rb'"(?:[^"]*token|authorization|app_key|api_key|client_secret)"\s*:\s*"[^"]+"', raw, re.I):
        raise ValueError("Futu response contains a private field and cannot be archived")
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder/(fingerprint + '.json')
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    pass
            finally:
                temporary.unlink(missing_ok=True)
    if hashlib.sha256(path.read_bytes()).hexdigest() != fingerprint:
        raise ValueError("Futu archived response digest mismatch")
    return str(path.resolve())


def _capture(symbol, endpoint, params, client, evidence_dir):
    if symbol not in CODES:
        raise ValueError("Unsupported Futu price review symbol")
    if endpoint == "stock-basicinfo":
        route = "/api/v1.0/quote/stock-basicinfo"
        request = Request(HOST + route, data=json.dumps({"code_list": [CODES[symbol]]}).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
    else:
        route = "/api/v1.0/quote/" + CODES[symbol] + "/" + endpoint
        request = Request(HOST + route + "?" + urlencode(params))
    request.add_header("Accept", "application/json")
    request.add_header("User-Agent", "AlphaNexus personal quote research")
    if client is None:
        key = load_active_appkey()
        if key is None:
            raise SourceReadError({"source": "futu", "classification": "credential_unavailable",
                                   "stage": "appkey_configuration", "retryable": False})
        futu_appkey.sign_request(request, key)
        client = build_opener(NoRedirect()).open
    started = datetime.now(UTC).isoformat()
    try:
        with client(request, timeout=20) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
            status = response.status
            received = datetime.now(UTC).isoformat()
    except HTTPError as exc:
        try:
            with exc:
                body = json.loads(exc.read(8192))
        except (ValueError, OSError):
            body = None
        raise futu_appkey.rejection(route, exc.code, body) from None
    except OSError as exc:
        raise SourceReadError({"source": "futu", "stage": "http", "classification": "transport",
                               "retryable": True, "error_type": type(exc).__name__}) from None
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("Futu price response too large")
    body = json.loads(raw)
    if not isinstance(body, dict) or type(body.get("ret_code")) is not int or body["ret_code"] != 0:
        raise futu_appkey.rejection(route, status, body)
    if not isinstance(body.get("data"), dict):
        raise ValueError("Futu price response has no data")
    fingerprint = hashlib.sha256(raw).hexdigest()
    raw_path = _archive(evidence_dir, raw, fingerprint) if evidence_dir is not None else None
    return body["data"], {
        "symbol": symbol, "source": "futu", "source_version": VERSION, "requested_security": CODES[symbol],
        "request_started_at": started, "collected_at": received, "raw_sha256": fingerprint, "raw_path": raw_path,
        "http_status": status, "provider_code": 0,
    }


def capture_identity(symbol, *, client=None, evidence_dir=None):
    data, receipt = _capture(symbol, "stock-basicinfo", {}, client, evidence_dir)
    records = data.get("basic_list")
    if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
        raise ValueError("Futu security identity absent")
    item = records[0]
    identity = (item.get("name"), item.get("stock_id"), item.get("stock_type"))
    if item.get("code") != CODES[symbol] or identity != SECURITIES[symbol] or item.get("currency") not in (None, "USD"):
        raise ValueError("Futu security identity mismatch")
    return {**receipt, "identity": {k: item.get(k) for k in ("code", "name", "stock_id", "stock_type", "currency")}}


def capture_daily(symbol, start, end, *, adjustment="none", client=None, evidence_dir=None):
    """Capture one complete page of regular session bars. Missing dates fail this window."""
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if start != first.isoformat() or end != last.isoformat() or first > last or (last-first).days > 550:
        raise ValueError("Invalid or oversized Futu price window")
    if symbol not in CODES or adjustment not in {"none", "forward"}:
        raise ValueError("Unsupported Futu price request")
    expected = sessions(start, end)
    if not 1 <= len(expected) <= 370:
        raise ValueError("Futu price review requires 1–370 trading sessions per page")
    required_close = session_close_at(expected[-1], "US")
    if required_close is None or required_close > datetime.now(UTC):
        raise ValueError("Futu session has not closed")
    data, receipt = _capture(symbol, "history-kline", {
        "start": start, "end": end, "num": 370, "ktype": 2,
        "autype": 0 if adjustment == "none" else 1, "extended_time": 0,
    }, client, evidence_dir)
    bars = data.get("kline_list")
    if not isinstance(bars, list) or not bars or data.get("volume_precision", 0) != 0:
        raise ValueError("Futu returned no valid US equity bars")
    rows = []
    names = set()
    for bar in bars:
        if not isinstance(bar, dict) or bar.get("code", CODES[symbol]) != CODES[symbol] or bar.get("currency", "USD") != "USD":
            raise ValueError("Futu bar identity or currency conflicts with requested security")
        stamp = bar.get("time_key")
        if type(stamp) is not int:
            raise ValueError("Futu bar timestamp missing")
        day = datetime.fromtimestamp(stamp / 1000, NEW_YORK).date()
        if str(bar.get("date")) != day.strftime("%Y%m%d"):
            raise ValueError("Futu bar date and New York timestamp disagree")
        item: dict = {"date": day.isoformat()}
        for key in ("open", "close"):
            value = bar.get(key)
            if value is None or type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError("Futu bar contains an invalid price")
            item[key] = value
        rows.append(item)
        if bar.get("name") != SECURITIES[symbol][0]:
            raise ValueError("Futu bar security name conflicts with registered identity")
        names.add(bar["name"])
    if [r["date"] for r in rows] != expected:
        raise ValueError("Futu bars do not cover the requested exchange sessions in order")
    return {**receipt, "market": "US", "currency": "USD", "unit": "USD/share", "adjustment": adjustment,
            "requested_start": start, "requested_end": end, "session_scope": "regular",
            "source_available_at": None, "identity_basis": "requested_endpoint_and_returned_security_names",
            "currency_basis": "USD quote convention for registered US security; daily API does not attest currency",
            "response_names": sorted(names), "rows": rows}


def capture_actions(symbol, *, client=None, evidence_dir=None):
    data, receipt = _capture(symbol, "corporate-actions/rehab", {"divi_mode": "include_divi"}, client, evidence_dir)
    events = data.get("rehabs")
    if not isinstance(events, list):
        raise ValueError("Futu corporate actions missing")
    for event in events:
        if (not isinstance(event, dict) or not isinstance(event.get("action_types"), list)
                or not isinstance(event.get("ex_div_date"), str)
                or date.fromisoformat(event["ex_div_date"]).isoformat() != event["ex_div_date"]):
            raise ValueError("Invalid Futu corporate action")
    return {**receipt, "dividend_mode": "include_divi", "events": events}
