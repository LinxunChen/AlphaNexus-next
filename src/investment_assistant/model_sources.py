"""Configured provider credentials stay in memory; snapshots contain only source data."""

import gzip
import io
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.request import Request, urlopen

import pandas as pd

from .research import shared_inputs
from .source_inputs import capture_fred_evidenced, collect_fred_capture
from .source_release import collect_fred_release

VALUATION_FIELDS = {"pe_ratio": "pe_ttm.mcw", "pb_ratio": "pb.mcw", "pe_percentile_5y": "pe_ttm.y5.mcw.cvpos"}


def collect_valuation(target: str, token: str | None = None) -> dict:
    token = token or os.getenv("LIXINGER_API_TOKEN")
    if not token:
        raise ValueError("LIXINGER_API_TOKEN not configured in independent runtime; mandatory valuation unavailable")
    parameters = {
        "stockCodes": [".NDX"],
        "startDate": (datetime.fromisoformat(target) - timedelta(days=45)).date().isoformat(),
        "endDate": target,
        "metricsList": list(VALUATION_FIELDS.values()),
    }
    request = Request(
        "https://open.lixinger.com/api/us/index/fundamental",
        data=json.dumps({**parameters, "token": token}).encode(),
        headers={"Content-Type": "application/json", "Accept-Encoding": "gzip"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            if response.geturl() != "https://open.lixinger.com/api/us/index/fundamental":
                raise ValueError("valuation source redirected")
            raw = response.read(4 * 1024 * 1024 + 1)
            encoding = response.headers.get("Content-Encoding", "identity").lower()
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError("valuation response exceeds limit")
        if encoding == "gzip":
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as compressed:
                raw = compressed.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError("decoded valuation response exceeds limit")
        elif encoding != "identity":
            raise ValueError("unsupported valuation response encoding")
        payload = json.loads(raw)
        if payload.get("code") != 1:
            raise ValueError("valuation provider rejected request")
    except Exception as exc:
        # Do not expose requests, credentials or provider response/error bodies.
        raise RuntimeError(f"Lixinger valuation capture failed ({type(exc).__name__})") from None
    rows = []
    for row in payload["data"]:
        if row.get("stockCode") != ".NDX":
            raise ValueError("valuation source object mismatch")
        rows.append({"date": row["date"][:10], **{key: row[value] for key, value in VALUATION_FIELDS.items()}})
    rows.sort(key=lambda row: row["date"])
    if not rows or len({row["date"] for row in rows}) != len(rows):
        raise ValueError("valuation empty/duplicate source dates")
    return {
        "symbol": ".NDX",
        "source": "lixinger",
        "source_version": "us/index/fundamental;mcw-v1",
        "collected_at": datetime.now(UTC).isoformat(),
        "parameters": parameters,
        "source_available_at": None,
        "rows": rows,
    }


class NasdaqInputs:
    """One bounded capture batch, reusing immutable historical input prefixes."""

    def __init__(self, bundle: Path, captures: Path, token: str | None = None, *, secrets_file: Path | None = None):
        self.bundle, self.captures, self.token = bundle, captures, token
        self.secrets_file = secrets_file

    def fetch(self, target: str) -> dict:
        admission = self.bundle / "admission.json"
        if admission.exists() and json.loads(admission.read_text()).get('model_version')in {'QQQM-RD-SIMPLE-NEUTRAL-v1', 'QQQM-RD-CAL-v2', 'QQQM-RD-CAL-v3'}:
            from .qqqm_rd_sources import capture
            return capture(self.bundle,self.captures,target)
        if admission.exists() and json.loads(admission.read_text()).get("model_version") == "QQQM-EWPRICE-MACRO4-v1":
            from .qqqm_synthesis_sources import capture
            return capture(self.bundle, self.captures, target)
        capture_dir = self.captures / str(uuid.uuid4())
        capture_dir.mkdir(parents=True, exist_ok=False)
        token = self.token
        if token is None and self.secrets_file is not None:
            try:
                token = json.loads(self.secrets_file.read_text())["api_keys"]["lixinger_api_token"]
                if not isinstance(token, str) or not token.strip():
                    raise ValueError("credential must be nonempty text")
            except (OSError, ValueError, KeyError, TypeError):
                raise RuntimeError("configured Lixinger credential unavailable; check authorized file") from None
        valuation = collect_valuation(target, token)
        (capture_dir / "valuation.json").write_text(json.dumps(valuation, ensure_ascii=False, indent=2) + "\n")
        receipts = {}
        for name in ["DGS1MO", "DGS2", "DGS5", "T10YIE"]:
            raw, receipt = capture_fred_evidenced(name, capture_dir / "failures", collector=collect_fred_capture)
            (capture_dir / (name + ".csv")).write_bytes(raw)
            (capture_dir / (name + ".receipt.json")).write_text(json.dumps(receipt, indent=2) + "\n")
            receipts[name] = receipt
        values = shared_inputs(self.bundle, capture_dir, include_cash=False)
        series = {}
        for key, items in values.items():
            is_valuation = key in VALUATION_FIELDS
            series[key] = {
                "object": ".NDX" if is_valuation else key,
                "unit": "倍" if key in {"pe_ratio", "pb_ratio"} else "ratio" if is_valuation else "percent",
                "source": "lixinger" if is_valuation else "fred",
                "source_version": valuation["source_version"] if is_valuation else receipts[key]["receipt_version"],
                "historical_prefix_manifest": "research/qqq-r006-v1/manifest.json",
                "collected_at": valuation["collected_at"] if is_valuation else receipts[key]["fetched_at"],
                "source_available_at": None,
                "vintage": "current capture plus pinned historical prefix; historical PIT unverified",
                "observations": [
                    {
                        "date": str(date.date()),
                        "value": float(value) if pd.notna(value) else None,
                        "source_available_at": None,
                    }
                    for date, value in items[items.index <= pd.Timestamp(target)].items()
                ],
            }
            if not is_valuation and 'transport' in receipts[key]:
                series[key]['source_capture'] = receipts[key]
            if not is_valuation:
                series[key]['release_evidence'] = collect_fred_release(key)
        return {"series": series, "captured_at": datetime.now(UTC).isoformat()}
