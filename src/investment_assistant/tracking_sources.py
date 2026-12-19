"""Actual opening/closing bars and official DFF captures for the continuous account."""

import json
import math
from datetime import UTC, datetime
from pathlib import Path

from .market_clock import sessions, timing
from .provider import YahooPrices
from .source_errors import SourceReadError
from .source_inputs import capture_fred_evidenced, collect_fred_capture


class TrackingInputs:
    def __init__(self, cache: Path):
        self.cache = cache

    def fetch(self, start, end):
        errors = []
        provider = YahooPrices(self.cache / "prices", include_open=True,
                               yahoo_state_dir=self.cache.parent / 'provider-state')
        # A failed acquisition is not an observed closing-price gap. Propagate
        # the original failure so the writer preserves accounts and can retry.
        closed = min(end, timing(datetime.now(UTC))['closed_session'])
        fetch = getattr(provider, 'fetch_shared', provider.fetch) if end == closed else provider.fetch
        rows = fetch(start, end)
        if not rows:
            raise SourceReadError({'source': 'yahoo', 'stage': 'records',
                                   'classification': 'empty_tracking_prices', 'retryable': True})
        bars = {row['date']: row for row in rows}
        missing = [day for day in sessions(start, closed) if day not in bars]
        invalid = [day for day in sessions(start, closed) if day in bars and any(
            type(bars[day].get(key)) not in (int, float)
            or not math.isfinite(bars[day][key]) or bars[day][key] <= 0
            for key in ('close', 'adj_close'))]
        if missing or invalid:
            raise SourceReadError({'source': 'yahoo', 'stage': 'records',
                'classification': 'incomplete_tracking_prices', 'retryable': True,
                'missing_dates': missing, 'invalid_dates': invalid})
        saved = self.cache / "DFF.receipt.json"
        try:
            raw, receipt = capture_fred_evidenced("DFF", self.cache / "failures", collector=collect_fred_capture)
            saved.parent.mkdir(parents=True, exist_ok=True)
            (self.cache / "DFF.csv").write_bytes(raw)
            saved.write_text(json.dumps(receipt))
        except (OSError, ValueError, RuntimeError) as exc:
            errors.append("DFF: " + str(exc)[:300] if hasattr(exc, "evidence") else "DFF: " + type(exc).__name__)
            receipt = (
                json.loads(saved.read_text())
                if saved.exists()
                else {"fetched_at": datetime.now(UTC).isoformat(), "observations": []}
            )
        return {
            "symbol": "QQQM",
            "source": "yfinance",
            "source_version": "yfinance-adjusted-open-close-v1",
            "collected_at": datetime.now(UTC).isoformat(),
            "source_available_at": None,
            "rows": rows,
            **({"price_receipt": provider.source_receipt} if getattr(provider, 'source_receipt', None) else {}),
            "dff": {
                "object": "DFF",
                "unit": "percent",
                "source": "fred",
                "source_version": receipt.get("receipt_version"),
                "collected_at": receipt["fetched_at"],
                "receipt": receipt,
                "observations": [{"date": r["observation_date"], "value": r["value"]} for r in receipt["observations"]],
            },
            "source_errors": errors,
        }
