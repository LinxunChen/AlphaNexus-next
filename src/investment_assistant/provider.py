"""Selected Yahoo semantics from main; never substitutes Close for Adj Close."""

import math
from pathlib import Path
from typing import Any

import yfinance as yf

from .source_errors import SourceReadError
from .yahoo_cooldown import YahooCooldown, YahooDeferred, state_directory
from .yahoo_history import DailyHistory


class YahooPrices:
    name = "yfinance"
    version = f"yfinance-{yf.__version__};auto_adjust=false;repair=false"

    def __init__(self, cache_dir: Path, symbol: str = "QQQM", *, include_open: bool = False, yahoo_state_dir: Path | None = None):
        if symbol not in {"QQQ", "QQQM"}:
            raise ValueError("only Nasdaq research symbols supported")
        self.chart_directory = cache_dir / "chart-evidence"
        self.symbol = symbol
        self.include_open = include_open
        self.yahoo_cooldown = YahooCooldown(yahoo_state_dir or state_directory(cache_dir))
        cache_dir.mkdir(parents=True, exist_ok=True)
        yf.set_tz_cache_location(str(cache_dir.resolve()))

    def check_ready(self):
        self.yahoo_cooldown.check_ready()

    def check_history_ready(self, start, end):
        if not DailyHistory(self.yahoo_cooldown, self.chart_directory).reusable(self.symbol, start, end):
            if self.symbol == 'QQQM' and not self.include_open:
                self.yahoo_cooldown.check_core_ready('history:QQQM')
            else:
                self.check_ready()

    def fetch_shared(self, start, end):
        return self._fetch(start, end, share=True)

    def fetch_shared_range(self, start, end, *, combined_start):
        return self._fetch(start, end, share=True, combined_start=combined_start)

    def fetch(self, start: str, end: str) -> list[dict[str, Any]]:
        return self._fetch(start, end, share=False)

    def _fetch(self, start, end, *, share, combined_start=None):
        self.source_receipt = None
        try:
            frame, metadata = DailyHistory(self.yahoo_cooldown, self.chart_directory).read(
                self.symbol, start, end, share=share, combined_start=combined_start,
                purpose="account" if self.include_open else "daily")
            if metadata.get("currency") != "USD" or metadata.get("symbol") != self.symbol:
                raise ValueError("Yahoo symbol/currency does not match requested Nasdaq asset/USD")
            if "Close" not in frame or "Adj Close" not in frame:
                raise ValueError("Yahoo missing raw or adjusted closing prices")
            rows = [
                {
                    "date": stamp.date().isoformat(),
                    "close": float(row["Close"]),
                    "adj_close": float(row["Adj Close"]),
                    **(
                        {"open": float(row["Open"]), "adj_open": float(row["Open"] * row["Adj Close"] / row["Close"])}
                        if self.include_open
                        else {}
                    ),
                    "source_available_at": None,
                    "dividend": float(row.get("Dividends", 0)),
                    "split": float(row.get("Stock Splits", 0)),
                }
                for stamp, row in frame.iterrows()
            ]
            invalid = [{'date': row['date'], 'fields': [key for key in
                        ('close', 'adj_close', 'open', 'adj_open') if key in row
                        and (not math.isfinite(row[key]) or row[key] <= 0)]} for row in rows]
            invalid = [row for row in invalid if row['fields']]
            if invalid:
                error = SourceReadError({'source': 'yahoo', 'stage': 'adapter_values',
                    'classification': 'incomplete_price_bar', 'symbol': self.symbol,
                    'invalid': invalid, 'chart_receipts': metadata['capture_receipts'], 'retryable': True,
                    'immediate_retry': False}, message='Yahoo行情含无效价格；保留原响应，等待后续计划重试')
                error.raw_rows = rows
                raise error
            if metadata["capture_receipts"]:
                self.source_receipt = {"chart_captures": metadata["capture_receipts"],
                                       "acquisition": metadata["acquisition"], "start": start, "target": end}
            return rows
        except (YahooDeferred, SourceReadError):
            raise
        except Exception as exc:
            # No credentials are used. Keep only a concise source error.
            raise RuntimeError(f"Yahoo {self.symbol} failed: {type(exc).__name__}: {str(exc)[:300]}") from exc
