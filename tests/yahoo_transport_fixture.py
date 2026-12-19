"""Generate controlled Yahoo daily HTTP bodies for tests that supply a price frame."""

import inspect
import json
from datetime import datetime, time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd


def yahoo_chart_bytes(symbol, frame, metadata=None):
    market = ZoneInfo("America/New_York")
    meta = {
        "symbol": symbol, "currency": "USD", "exchangeTimezoneName": market.key,
        "instrumentType": "EQUITY" if symbol == "BRK-B" else "ETF",
        "exchangeName": "NYQ" if symbol == "BRK-B" else "NGM", "dataGranularity": "1d",
        "validRanges": ["1d", "1mo"], **(metadata or {}),
    }
    dates = [int(datetime.combine(stamp.date(), time(9, 30), market).timestamp()) for stamp in frame.index]
    def values(column):
        return [None if pd.isna(v) else float(v) for v in frame[column]]
    quote = {col.lower(): values(col) for col in ("Open", "High", "Low", "Close", "Volume") if col in frame}
    indicators = {"quote": [quote]}
    if "Adj Close" in frame:
        indicators["adjclose"] = [{"adjclose": values("Adj Close")}]
    events = {"dividends": {}, "splits": {}}
    for pos, stamp in enumerate(dates):
        if "Dividends" in frame and (amount := frame["Dividends"].iloc[pos]) > 0:
            events["dividends"][str(stamp)] = {"date": stamp, "amount": float(amount)}
        if "Stock Splits" in frame and (ratio := frame["Stock Splits"].iloc[pos]) > 0:
            events["splits"][str(stamp)] = {"date": stamp, "numerator": float(ratio), "denominator": 1.0}
    result = {"meta": meta, "timestamp": dates, "indicators": indicators, "events": events}
    return json.dumps({"chart": {"error": None, "result": [result]}}, allow_nan=False).encode()


def ticker_with_daily_response(ticker_class, *, already_retains=False):
    """Route the private parser's fresh read through the fixture's source and the real retention code."""
    parameters = inspect.signature(ticker_class).parameters.values()
    takes_session = any(p.name == "session" or p.kind == p.VAR_KEYWORD for p in parameters)

    class FixtureTicker:
        def __init__(self, symbol, **kwargs):
            self.symbol = symbol
            self.session = kwargs.get("session")
            self.source = ticker_class(symbol, **kwargs) if takes_session else ticker_class(symbol)

        def __getattr__(self, key):
            return getattr(self.source, key)

        def _lazy_load_price_history(self):
            def get(**options):
                frame = self.source.history(**options)
                if not already_retains:
                    raw = yahoo_chart_bytes(self.symbol, frame, self.source.history_metadata)
                    self.session.retain(SimpleNamespace(content=raw, status_code=200))
                return frame

            def old_cached_get(**options):
                raise AssertionError("The live adapter reused a cached HTTP request")

            parser = SimpleNamespace(_data=SimpleNamespace(get=get, cache_get=old_cached_get))
            parser.history = lambda **options: parser._data.cache_get(**options)
            return parser

    return FixtureTicker
