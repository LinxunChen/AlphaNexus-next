"""Retain chart bodies and sanitized request counts. URLs, cookies and authentication headers stay out of logs."""

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlparse

from curl_cffi.requests import Session
from yfinance.exceptions import YFRateLimitError

from .yahoo_cooldown import retry_after_deadline


def start_policy_measurement(directory):
    marker = Path(directory) / "request-counts" / "policy-v2-started-at"
    marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        with marker.open("x") as stream:
            stream.write(datetime.now(UTC).isoformat())
    except FileExistsError:
        pass


def record_event(directory, symbol, target, kind, **detail):
    now = datetime.now(UTC)
    path = Path(directory) / "request-counts" / (now.date().isoformat() + ".jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    marker = path.parent / "started-at"
    if not marker.exists():
        try:
            with marker.open("x") as stream:
                stream.write(now.isoformat())
        except FileExistsError:
            pass
    encoded = json.dumps(dict(at=now.isoformat(), symbol=symbol, target=target, kind=kind, **detail)) + "\n"
    with path.open("ab", buffering=0) as stream:
        stream.write(encoded.encode())


class ChartSession(Session):
    def __init__(self, directory):
        super().__init__(impersonate="chrome")
        self.directory = Path(directory)
        self.receipts = []
        self.daily_metadata = None
        self.daily_result = None
        self.limited = None
        self.context = None
        self.purpose = "daily"
        self.requested_start = None

    def __exit__(self, *args):
        super().__exit__(*args)
        if self.limited is not None:
            raise self.limited

    def request(self, *args, **kwargs):
        if self.limited is not None:
            raise self.limited
        url = urlparse(str(kwargs.get("url") or (args[1] if len(args) > 1 else "")))
        chart = url.path.startswith("/v8/finance/chart/")
        phase = "chart" if chart else "session"
        status = None
        detail = {}
        try:
            response = super().request(*args, **kwargs)
            status = response.status_code
            if redirects := getattr(response, "redirect_count", 0):
                detail["redirect_hops"] = redirects
            returned = urlparse(str(response.url))
            if returned.hostname in {
                "query1.finance.yahoo.com",
                "query2.finance.yahoo.com",
            } and returned.path.startswith("/v8/finance/chart/"):
                try:
                    self.retain(response)
                except (OSError, ValueError):
                    if status != 429:
                        raise
                    detail["raw_unavailable"] = True
                else:
                    receipt = self.receipts[-1]
                    phase = receipt.get("interval") or "chart"
                    detail["raw_sha256"] = receipt["raw_sha256"]
            if status == 429 and self.context is not None:
                deadline = retry_after_deadline(response, datetime.now(UTC))
                if deadline is not None:
                    detail["server_retry_at"] = deadline.isoformat()
                # Some yfinance session helpers catch errors and try another strategy.
                # Refuse all further physical calls on this session after its first 429.
                self.limited = YFRateLimitError()
                self.limited.response = response
                raise self.limited
            return response
        finally:
            if self.context is not None:
                directory, symbol, target = self.context
                record_event(directory, symbol, target, "http", phase=phase, status=status, purpose=self.purpose, requested_start=self.requested_start, **detail)

    def retain(self, response):
        raw = response.content
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("Yahoo chart exceeds evidence limit")
        metadata = {}
        try:
            value = json.loads(raw)
            result = (value.get("chart", {}).get("result") or [{}])[0]
            metadata = result.get("meta", {})
        except (ValueError, TypeError, AttributeError, IndexError):
            pass
        fingerprint = hashlib.sha256(raw).hexdigest()
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / (fingerprint + ".json")
        if not path.exists():
            with NamedTemporaryFile(dir=self.directory, delete=False) as stream:
                stream.write(raw)
                temporary = Path(stream.name)
            try:
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        if metadata.get("dataGranularity") == "1d" and response.status_code == 200:
            self.daily_metadata = metadata
            self.daily_result = result
        self.receipts.append(
            {
                "raw_sha256": fingerprint,
                "raw_bytes": len(raw),
                "raw_path": str(path.resolve()),
                "symbol": metadata.get("symbol"),
                "interval": metadata.get("dataGranularity"),
                "http_status": response.status_code,
                "captured_at": datetime.now(UTC).isoformat(),
            }
        )
