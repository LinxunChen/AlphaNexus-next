"""Complete official FRED captures with discovery separate from publication."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen
from zoneinfo import ZoneInfo

SERIES_UNITS = {
    "SOFR": "percent",
    "DGS1MO": "percent",
    "DGS2": "percent",
    "DGS5": "percent",
    "T10YIE": "percent",
    "VXNCLS": "points",
    "DFF": "percent",
    "DFII10": "percent",
    "BAMLH0A0HYM2": "percent",
    "DEXCHUS": "CNY/USD",
}
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class FredCaptureFailure(ValueError):
    """Safe structured evidence; response bodies never enter exception strings."""

    def __init__(self, evidence):
        self.evidence = evidence
        self.evidence_id = hashlib.sha256(canonical_json(evidence)).hexdigest()
        primary = evidence.get('primary', evidence)
        super().__init__('FRED[' + evidence['series_id'] + '] ' + primary['code'] +
                         '; evidence=' + self.evidence_id)


def capture_fred_evidenced(series_id, directory, *, collector=None):
    """Use the same collector; persist sanitized failure evidence at its owner."""
    try:
        return (collector or collect_fred_capture)(series_id)
    except (OSError, ValueError, RuntimeError) as exc:
        evidence = (exc.evidence if isinstance(exc, FredCaptureFailure) else
                    {'series_id': series_id, 'code': 'capture_failed', 'error_type': type(exc).__name__,
                     'stage': 'request', 'http_status': getattr(exc, 'code', None) if type(getattr(exc, 'code', None)) is int else None,
                     'finished_at': datetime.now(UTC).isoformat()})
        failure = exc if isinstance(exc, FredCaptureFailure) else FredCaptureFailure(evidence)
        directory = Path(directory)
        target = directory / (failure.evidence_id + '.json')
        try:
            directory.mkdir(parents=True, exist_ok=True)
            with target.open('x') as stream:
                stream.write(canonical_json(evidence).decode() + '\n')
        except FileExistsError:
            try:
                if target.read_bytes() != canonical_json(evidence) + b'\n':
                    failure.args = (str(failure) + '; evidence_store_failed',)
            except OSError:
                failure.args = (str(failure) + '; evidence_store_failed',)
        except OSError:
            failure.args = (str(failure) + '; evidence_store_failed',)
        raise failure from None


def canonical_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _instant(value):
    instant = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(instant, datetime) or instant.tzinfo is None:
        raise ValueError("timezone-aware knowledge time required")
    return instant.astimezone(UTC)


def parse_fred_capture(raw, series_id, *, completed_at, request_started_at):
    """Interpret CSV only; caller-supplied clocks are not historical disclosure."""
    if series_id not in SERIES_UNITS:
        raise ValueError("source identity is not declared")
    completed, started = _instant(completed_at), _instant(request_started_at)
    if started > completed:
        raise ValueError("capture completed before request")
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("complete bounded source bytes required")
    rows = csv.reader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
    header = next(rows, None)
    if header not in (["observation_date", series_id], ["DATE", series_id]):
        raise ValueError("CSV source identity does not match declared series")
    observations, missing, previous = [], [], None
    local_date = completed.astimezone(ZoneInfo("America/New_York")).date()
    for row in rows:
        if len(row) != 2:
            raise ValueError("exact source columns required")
        day = date.fromisoformat(row[0])
        if day.isoformat() != row[0] or day > local_date or (previous is not None and day <= previous):
            raise ValueError("canonical increasing nonfuture source dates required")
        previous = day
        if row[1] in {"", "."}:
            missing.append(row[0])
            continue
        value = float(row[1])
        if not math.isfinite(value) or (series_id == "VXNCLS" and value <= 0):
            raise ValueError("invalid source value")
        observations.append(
            {
                "observation_date": row[0],
                "value": value,
                "release_date": None,
                "release_time": None,
                "discovered_at": completed.isoformat(),
            }
        )
    if not observations:
        raise ValueError("source has no valid observations")
    receipt = {
        "receipt_version": "investment-assistant-fred-capture-v1",
        "provider_id": "fred",
        "source_name": "fred",
        "series_id": series_id,
        "unit": SERIES_UNITS[series_id],
        "url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + series_id,
        "definition_url": "https://fred.stlouisfed.org/series/" + series_id,
        "request_started_at": started.isoformat(),
        "fetched_at": completed.isoformat(),
        "raw_sha256": hashlib.sha256(raw).hexdigest(),
        "raw_bytes": len(raw),
        "historical_visibility": "unverified",
        "vintage_status": "captured_current_vintage",
        "observations": observations,
        "missing_dates": missing,
    }
    receipt["receipt_sha256"] = hashlib.sha256(canonical_json(receipt)).hexdigest()
    return receipt


def validate_source_capture(raw, receipt, *, expected_sha):
    """Reparse bytes and match the separately pinned approval receipt digest."""
    if not isinstance(receipt, dict) or receipt.get("receipt_sha256") != expected_sha:
        raise ValueError("receipt identity differs from approved capture")
    body = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
    if hashlib.sha256(canonical_json(body)).hexdigest() != expected_sha:
        raise ValueError("receipt metadata or knowledge time changed")
    if hashlib.sha256(raw).hexdigest() != receipt.get("raw_sha256") or len(raw) != receipt.get("raw_bytes"):
        raise ValueError("source fingerprint mismatch")
    if "transport" in receipt:
        from .fred_api import validate_api_capture
        return validate_api_capture(raw, receipt)
    actual = parse_fred_capture(
        raw, receipt["series_id"], completed_at=receipt["fetched_at"], request_started_at=receipt["request_started_at"]
    )
    if actual != receipt or actual["receipt_sha256"] != expected_sha:
        raise ValueError("receipt metadata or knowledge time changed")
    return actual


def _collect_csv(series_id, *, opener=None, clock=None):
    """Read official CSV without credentials; errors never include response bodies."""
    if series_id not in SERIES_UNITS:
        raise ValueError("source identity is not declared")
    clock = clock or (lambda: datetime.now(UTC))
    started = _instant(clock())
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + series_id
    with (opener or urlopen)(url, timeout=30) as response:
        destination = urlparse(response.geturl())
        if (
            destination.scheme != "https"
            or destination.netloc != "fred.stlouisfed.org"
            or destination.path != "/graph/fredgraph.csv"
            or parse_qs(destination.query) != {"id": [series_id]}
        ):
            raise ValueError("source redirected away from declared identity")
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        status = getattr(response, 'status', None)
        headers = getattr(response, 'headers', {})
        content_type = str(headers.get('Content-Type', '')).split(';', 1)[0].lower()
        content_type = content_type if content_type in {'text/html', 'application/csv', 'text/csv',
                                                       'text/plain', 'application/octet-stream'} else 'other'
    finished = _instant(clock())
    try:
        return raw, parse_fred_capture(raw, series_id, completed_at=finished, request_started_at=started)
    except (ValueError, csv.Error) as exc:
        # A recognizable non-data HTML document is an interface failure, never
        # a usable observation. Unknown text and wrong-series CSV stay blocked.
        prefix = raw.lstrip().lower()
        html = (status == 200 and 0 < len(raw) <= MAX_RESPONSE_BYTES
                and prefix.startswith((b'<!doctype html', b'<html')))
        code = ('non_data_html' if html else 'csv_identity' if
                str(exc) == 'CSV source identity does not match declared series' else 'invalid_data')
        try:
            header = next(csv.reader(io.StringIO(raw.decode('utf-8-sig'))), [])
        except (UnicodeError, csv.Error):
            header = []
        evidence = {'series_id': series_id, 'code': code, 'stage': 'csv_validation',
                    'request_started_at': started.isoformat(), 'finished_at': finished.isoformat(),
                    'http_status': status if type(status) is int else None, 'content_type': content_type,
                    'raw_bytes': len(raw), 'raw_sha256': hashlib.sha256(raw).hexdigest(),
                    'header': [h if h in {*SERIES_UNITS, 'observation_date', 'DATE'} else '[unrecognized]'
                               for h in header[:3]], 'error_type': type(exc).__name__}
        raise FredCaptureFailure(evidence) from None


def collect_fred_capture(series_id, *, opener=None, clock=None):
    """One qualified backup after network failure or confirmed non-data HTML."""
    from .fred_api import collect_api, error_identity, network_failure
    try:
        return _collect_csv(series_id, opener=opener, clock=clock)
    except FredCaptureFailure as exc:
        if exc.evidence['code'] != 'non_data_html':
            raise
        failure = exc.evidence
    except (OSError, TimeoutError) as exc:
        if not network_failure(exc):
            raise
        failure = error_identity(exc)
    try:
        return collect_api(series_id, primary_error=failure, clock=clock)
    except (OSError, ValueError, RuntimeError) as exc:
        from .source_errors import failure_detail
        raise FredCaptureFailure({'series_id': series_id, 'code': 'backup_rejected',
                                  'primary': {**failure, 'code': failure.get('code', 'network_failure')},
                                  'stage': 'api_backup', 'error_type': type(exc).__name__, 'failure': failure_detail(exc),
                                  'finished_at': datetime.now(UTC).isoformat()}) from None
