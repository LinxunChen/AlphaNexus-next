"""Bounded FRED interface redundancy; canonical CSV retains original API evidence."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import socket
import ssl
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener, getproxies, proxy_bypass
from zoneinfo import ZoneInfo

API_URL = "https://api.stlouisfed.org/fred/series/observations"
POLICY_PATH = Path(__file__).resolve().parents[2] / "config/fred-interface-fallback.json"
SETTINGS_PATH = Path(__file__).resolve().parents[2] / "data/runtime-settings.json"
API_LIMIT = 100000
MAX_API_BYTES = 8 * 1024 * 1024
TRANSPORT_VERSION = "fred-observations-api-to-canonical-csv-v1"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Refuse before sending any credential to a redirected destination.
        return None


def network_failure(error):
    if isinstance(error, HTTPError):
        return error.code in {408, 429, 500, 502, 503, 504}
    if isinstance(error, URLError):
        return isinstance(error.reason, (OSError, TimeoutError)) and not isinstance(
            error.reason, ssl.SSLCertVerificationError
        )
    return isinstance(error, (ConnectionError, TimeoutError))


def error_identity(error):
    result = {"type": type(error).__name__, **({"http_status": error.code} if isinstance(error, HTTPError) else {})}
    from .source_errors import failure_detail
    detail = failure_detail(error)
    if len(detail.get('error_chain', [])) > 1:
        result.update(root_type=detail.get('error_type', detail['error_chain'][-1]), error_chain=detail['error_chain'])
    return result


def backup_transport(primary_error):
    """Isolate one known local proxy outage; never retry bad data or TLS errors."""
    route = None
    proxy = urlparse(getproxies().get('https', ''))
    refused = primary_error.get('root_type', primary_error.get('type')) == 'ConnectionRefusedError'
    if (refused and not proxy_bypass('fred.stlouisfed.org') and proxy.scheme in {'http','https'}
            and proxy.hostname in {'localhost','127.0.0.1','::1'} and proxy.port):
        try:
            with socket.create_connection((proxy.hostname,proxy.port),timeout=.3):
                pass
        except ConnectionRefusedError:
            route = {'kind':'direct_https','reason':'configured_loopback_proxy_refused'}
        except OSError:
            pass  # No diagnosis of a closed local proxy from a generic timeout.
    return (build_opener(ProxyHandler({}),NoRedirect()).open if route else build_opener(NoRedirect()).open), route


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate FRED API field")
        result[key] = value
    return result


def qualification(series_id):
    """Local reviewed evidence only, never a flag supplied by the provider."""
    from .source_admission import implementation_hash

    try:
        raw_policy = POLICY_PATH.read_bytes()
        policy = json.loads(raw_policy, object_pairs_hook=_unique)
        rule = policy["series"][series_id]
        if (
            policy["version"] != "fred-interface-fallback-v1"
            or rule["status"] != "enabled"
            or policy["transport_version"] != TRANSPORT_VERSION
            or not policy["implementation"]
        ):
            raise ValueError("unapproved interface")
        root = POLICY_PATH.parent.parent.resolve()
        for name, expected in policy["module_sha256"].items():
            if (
                name not in {"fred_api.py", "source_inputs.py"}
                or hashlib.sha256((Path(__file__).parent / name).read_bytes()).hexdigest() != expected
            ):
                raise ValueError("interface module changed")
        if set(policy["module_sha256"]) != {"fred_api.py", "source_inputs.py"}:
            raise ValueError("interface module coverage incomplete")
        for reference, expected in policy["implementation"].items():
            if implementation_hash(reference) != expected:
                raise ValueError("interface implementation changed")
        for relative, expected in rule["evidence"].items():
            path = (root / relative).resolve()
            if not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise ValueError("interface qualification evidence changed")
        if len(rule["evidence"]) < 3:
            raise ValueError("complete paired evidence required")
        result_path = root / policy["comparison_report"]
        report = json.loads(result_path.read_bytes())["series"][series_id]
        if report["status"] != "equal_current_capture" or report["pagination_complete"] is not True:
            raise ValueError("paired interface comparison did not pass")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, StopIteration):
        raise ValueError("FRED API interface not qualified for this series") from None
    return hashlib.sha256(raw_policy).hexdigest()


def _api_key():
    key = os.getenv("FRED_API_KEY")
    if key:
        return key
    try:
        settings = json.loads(SETTINGS_PATH.read_bytes())
        path = Path(settings["lixinger_secrets_file"]).expanduser()
        if not path.is_absolute():
            path = SETTINGS_PATH.parent / path
        key = json.loads(path.read_bytes())["api_keys"]["fred_api_key"]
        if not isinstance(key, str) or not key.strip():
            raise ValueError("empty key")
        return key
    except (OSError, ValueError, TypeError, KeyError):
        raise RuntimeError("configured FRED API credential unavailable") from None


def parameters(series_id, vintage):
    return {
        "series_id": series_id,
        "file_type": "json",
        "units": "lin",
        "output_type": "1",
        "sort_order": "asc",
        "limit": str(API_LIMIT),
        "offset": "0",
        "realtime_start": vintage,
        "realtime_end": vintage,
        "observation_start": "1900-01-01",
        "observation_end": vintage,
    }


def normalize(raw, series_id, params):
    """Reject partial/transformed payloads; never replace a null or invent a row."""
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_API_BYTES:
        raise ValueError("bounded complete FRED API response required")
    body = json.loads(raw, object_pairs_hook=_unique)
    expected = {
        k: params[k]
        for k in ("units", "sort_order", "realtime_start", "realtime_end", "observation_start", "observation_end")
    }
    expected.update(output_type=1, offset=0, limit=API_LIMIT, file_type="json", order_by="observation_date")
    if any(type(body.get(k)) is not type(v) or body.get(k) != v for k, v in expected.items()):
        raise ValueError("FRED API method or coverage mismatch")
    rows, count = body.get("observations"), body.get("count")
    if not isinstance(rows, list) or type(count) is not int or not 0 < count <= API_LIMIT or count != len(rows):
        raise ValueError("FRED API pagination incomplete")
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["observation_date", series_id])
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("date"), str)
            or not isinstance(row.get("value"), str)
            or row.get("realtime_start") != params["realtime_start"]
            or row.get("realtime_end") != params["realtime_end"]
            or not params["observation_start"] <= row["date"] <= params["observation_end"]
        ):
            raise ValueError("FRED API observation identity mismatch")
        writer.writerow([row["date"], row["value"]])
    return out.getvalue().encode()


def api_receipt(raw_api, series_id, *, started, finished, primary_error, network_route=None):
    from .source_inputs import canonical_json, parse_fred_capture

    vintage = started.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    if finished.astimezone(ZoneInfo("America/New_York")).date().isoformat() != vintage:
        raise ValueError("FRED API capture crossed vintage boundary")
    params = parameters(series_id, vintage)
    raw = normalize(raw_api, series_id, params)
    receipt = parse_fred_capture(raw, series_id, completed_at=finished, request_started_at=started)
    receipt.pop("receipt_sha256")
    receipt["url"] = API_URL + "?" + urlencode(params)
    receipt["transport"] = {
        "version": TRANSPORT_VERSION,
        "interface": "fred-observations-api",
        "parameters": params,
        "primary_failure": primary_error,
        "raw_response": raw_api.decode("utf-8"),
        "raw_sha256": hashlib.sha256(raw_api).hexdigest(),
        "raw_bytes": len(raw_api),
        "returned_bytes": "normalized_csv; original API JSON preserved in raw_response",
    }
    if network_route is not None:
        if network_route != {'kind':'direct_https','reason':'configured_loopback_proxy_refused'}:
            raise ValueError('unrecognized FRED backup network route')
        receipt['transport']['network_route'] = network_route
    receipt["receipt_sha256"] = hashlib.sha256(canonical_json(receipt)).hexdigest()
    return raw, receipt


def collect_api(series_id, *, primary_error, opener=None, clock=None, api_key=None):
    from .source_inputs import _instant

    qualification_sha = qualification(series_id)
    key = api_key or _api_key()
    clock = clock or (lambda: datetime.now(UTC))
    started = _instant(clock())
    vintage = started.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    params = parameters(series_id, vintage)
    url = API_URL + "?" + urlencode({**params, "api_key": key})
    try:
        fetch, route = (opener, None) if opener else backup_transport(primary_error)
        with fetch(url, timeout=30) as response:
            destination = urlparse(response.geturl())
            if (
                destination.scheme != "https"
                or destination.netloc != "api.stlouisfed.org"
                or destination.path != "/fred/series/observations"
                or parse_qs(destination.query) != parse_qs(urlparse(url).query)
            ):
                raise ValueError("FRED API redirect refused")
            raw_api = response.read(MAX_API_BYTES + 1)
        if key.encode() in raw_api:
            raise ValueError("credential echoed in FRED API response")
        finished = _instant(clock())
        result = api_receipt(raw_api, series_id, started=started, finished=finished, primary_error=primary_error, network_route=route)
        if qualification(series_id) != qualification_sha:
            raise ValueError("FRED API qualification changed during capture")
        return result
    except Exception as exc:
        from .source_errors import SourceReadError, failure_detail
        raise SourceReadError({**failure_detail(exc), 'stage': 'api_backup', 'source': 'fred'},
                              message='FRED API backup rejected ('+type(exc).__name__+')') from None


def validate_api_capture(raw, receipt):
    from .source_inputs import _instant

    transport = receipt["transport"]
    if transport.get("version") != TRANSPORT_VERSION or transport.get("interface") != "fred-observations-api":
        raise ValueError("unknown FRED capture interface")
    original = transport["raw_response"].encode("utf-8")
    expected_raw, expected = api_receipt(
        original,
        receipt["series_id"],
        started=_instant(receipt["request_started_at"]),
        finished=_instant(receipt["fetched_at"]),
        primary_error=transport["primary_failure"], network_route=transport.get("network_route"),
    )
    if raw != expected_raw or receipt != expected:
        raise ValueError("FRED API original response or normalization changed")
    return receipt


def capture_proof(payload):
    """Bind API qualification again at the publisher's transaction boundary."""
    from .source_inputs import validate_source_capture

    receipts = [
        payload[k]
        for k in ("receipt", "source_receipt", "source_capture")
        if isinstance(payload.get(k), dict) and "transport" in payload[k]
    ]
    if not receipts:
        return None
    if len(receipts) != 1:
        raise ValueError("ambiguous FRED API capture identity")
    receipt = receipts[0]
    if payload.get("source") != "fred" or receipt["series_id"] != payload.get("object", payload.get("subject")):
        raise ValueError("FRED API capture differs from consumer identity")
    raw_api = receipt["transport"]["raw_response"].encode("utf-8")
    raw = normalize(raw_api, receipt["series_id"], receipt["transport"]["parameters"])
    validate_source_capture(raw, receipt, expected_sha=receipt["receipt_sha256"])
    return qualification(receipt["series_id"])
