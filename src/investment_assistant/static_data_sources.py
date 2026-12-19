"""Canonical public-source adapters for original research inputs only."""

import hashlib
import json
import math
import os
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

from .source_errors import SourceReadError, provider_rejection
from .source_inputs import collect_fred_capture
from .tiingo_prices import LISTINGS, HistoryUnavailable, TiingoPrices, raw_response, trading_dates
from .tushare_gateway import TUSHARE_ENDPOINT


class SourceRejected(ValueError):
    """Sanitized, explicitly authored transport failure."""


class TushareRejection(SourceReadError, SourceRejected):
    """Preserve the ValueError and safe structured transport interfaces."""


class ResearchSources:
    def __init__(self, cache: Path, settings: dict):
        self.cache = Path(cache)
        self.settings = settings
        self.requests = 0
        self.receipts: list[dict] = []
        # Process-local transport, never a change to system or launchd settings.
        if proxy := settings.get("proxy"):
            for key in ["http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"]:
                os.environ[key] = proxy

    def _budget(self):
        self.requests += 1
        if self.requests > 120:
            raise ValueError("research source request budget exhausted")

    def _tushare(self, api, params, fields):
        # Bounded pacing/retry, never repair thousands of absent dates one by one.
        for attempt in range(2):
            time.sleep(1 if attempt == 0 else 3)
            try:
                return self._tushare_once(api, params, fields)
            except TushareRejection:
                raise
            except SourceRejected:
                if attempt:
                    raise
        raise RuntimeError("unreachable source retry")

    def _tushare_once(self, api, params, fields):
        self._budget()
        endpoint = TUSHARE_ENDPOINT
        token = self.settings.get("tushare_api_token") or os.getenv("TUSHARE_API_TOKEN")
        if not token or urlparse(endpoint).scheme not in {"http", "https"}:
            raise SourceRejected("independent Tushare credential/endpoint unavailable")
        body = json.dumps({"api_name": api, "token": token, "params": params, "fields": fields}).encode()
        request = Request(
            endpoint, data=body, headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
        )
        try:
            with build_opener(ProxyHandler({})).open(request, timeout=25) as response:
                if urlparse(response.geturl()).netloc != urlparse(endpoint).netloc:
                    raise SourceRejected("source redirect rejected")
                raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise SourceRejected("source response too large")
            payload = json.loads(raw)
            if payload.get("code") != 0:
                rejection = provider_rejection(payload.get('code'), payload.get('msg'))
                if payload.get('code') == 429:
                    rejection.update(classification='rate_limit', retryable=True, retry_after_seconds=60)
                raise TushareRejection({**rejection, 'source': 'tushare', 'api': api,
                                        'http_status': getattr(response, 'status', None)},
                                       message='Tushare请求被供应商拒绝：' + rejection['classification'])
            if str(token).encode() in raw:
                raise SourceRejected("credential unexpectedly echoed in response")
            self.receipts.append(
                {
                    "api": api,
                    "params": params,
                    "fetched_at": datetime.now(UTC).isoformat(),
                    "body": raw.decode(),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
            )
            data = payload["data"]
            if len(data["items"]) >= 2000:
                raise SourceRejected("possibly truncated source response")
            return [dict(zip(data["fields"], row, strict=True)) for row in data["items"]]
        except SourceRejected:
            raise
        except Exception as exc:
            # Never retain an endpoint response/error which might echo a token.
            raise SourceRejected(
                "Tushare request failed: " + type(exc).__name__ + "; HTTP=" + str(getattr(exc, "code", "none"))
            ) from None

    @staticmethod
    def _windows(start, end, years):
        cursor, finish = date.fromisoformat(start), date.fromisoformat(end)
        while cursor <= finish:
            stop = min(finish, cursor + timedelta(days=365 * years - 1))
            yield cursor, stop
            cursor = stop + timedelta(days=1)

    def prices(self, asset, start, end):
        if asset["market"] == "US":
            return self._us_prices(asset, start, end)
        stamp = datetime.now(UTC).isoformat()
        captures, rows = [], []
        receipt_start = len(self.receipts)
        code = asset["symbol"] + (".SH" if asset["symbol"].startswith("5") else ".SZ")
        daily: dict[str, dict] = {}
        factors: dict[str, dict] = {}
        for first, last in self._windows(start, end, 3):
            params = {"ts_code": code, "start_date": first.strftime("%Y%m%d"), "end_date": last.strftime("%Y%m%d")}
            for api, fields, dest in [
                ("fund_daily", "ts_code,trade_date,open,high,low,close,vol", daily),
                ("fund_adj", "ts_code,trade_date,adj_factor", factors),
            ]:
                values = self._tushare(api, params, fields)
                captures.append({"api": api, "params": params, "rows": values})
                for row in values:
                    day = date.fromisoformat(row["trade_date"]).isoformat()
                    if row["ts_code"] != code or not first.isoformat() <= day <= last.isoformat() or day in dest:
                        raise ValueError("Tushare identity/date/duplicate mismatch")
                    dest[day] = row
        if not daily or daily.keys() != factors.keys():
            raise ValueError("Tushare price/factor history differs")
        base = float(factors[max(factors)]["adj_factor"])
        if not math.isfinite(base) or base <= 0:
            raise ValueError("invalid latest adjustment factor")
        for day, row in sorted(daily.items()):
            factor = float(factors[day]["adj_factor"])
            if not math.isfinite(factor) or factor <= 0:
                raise ValueError("invalid historical adjustment factor")
            rows.append(
                {
                    "symbol": asset["symbol"],
                    "market": "CN",
                    "trade_date": day,
                    **{key: float(row[key]) for key in ["open", "high", "low", "close"]},
                    "adj_close": float(row["close"]) * factor / base,
                    "volume": float(row["vol"]) * 100,
                    "source_name": asset["source"],
                    "source_timestamp": stamp,
                }
            )
        return {
            "rows": rows,
            "raw": {"captures": captures, "responses": self.receipts[receipt_start:]},
            "source": asset["source"],
            "version": "fund_daily+fund_adj;target-normalized-qfq;shares;v1",
        }

    def _us_prices(self, asset, start, end):
        symbol = asset["symbol"]
        if symbol not in LISTINGS or asset.get("currency", "USD") != "USD":
            raise SourceRejected("unsupported Tiingo US listing")
        if asset.get("source", "tiingo") != "tiingo":
            raise SourceRejected("US research requires Tiingo price inputs")
        days = trading_dates(max(str(start), LISTINGS[symbol][1]), str(end))
        if not days:
            raise ValueError("no Tiingo sessions in requested range")
        provider = TiingoPrices(symbol=symbol, include_open=True)
        try:
            normalized = provider.read_history(days[0], days[-1])
        except HistoryUnavailable:
            self._budget()
            normalized = provider.fetch(days[0], days[-1], retained=True)
        receipt = provider.source_receipt
        if receipt is None:
            raise ValueError("缺少 Tiingo 行情回执")
        absent = [d for d in receipt.get("missing_sessions", []) if days[0] <= d <= days[-1]]
        if absent:
            raise SourceRejected(f"{symbol} Tiingo has no daily prices for {', '.join(absent)}")
        original = {r["date"][:10]: r for r in raw_response(provider.cache, receipt["prices"])}
        rows = []
        stamp = receipt["prices"]["received_at"]
        for bar in normalized:
            raw = original[bar["date"]]
            factor = raw["close"] / bar["close"]
            rows.append(dict(symbol=symbol, market="US", trade_date=bar["date"], open=bar["open"],
                             high=raw["high"] / factor, low=raw["low"] / factor, close=bar["close"],
                             adj_close=bar["adj_close"], volume=raw["volume"] * factor, dividend=bar["dividend"],
                             split=bar["split"], source_name=provider.name, source_timestamp=stamp))
        return dict(rows=rows, source=provider.name, version=provider.version,
                    raw=dict(identity=dict(symbol=symbol, currency="USD"), rows=rows, receipt=receipt))

    def macro(self, series, start, end):
        stamp = datetime.now(UTC).isoformat()
        capture: Any
        receipt_start = len(self.receipts)
        if series["source"] == "fred":
            self._budget()
            raw, receipt = collect_fred_capture(series["id"])
            values = [{"observation_date": r["observation_date"], "value": r["value"]} for r in receipt["observations"]]
            capture = {"csv": raw.decode(), "receipt": receipt}
        else:
            values, captures = [], []
            for first, last in self._windows(start, end, 3):
                params = {"start_date": first.strftime("%Y%m%d"), "end_date": last.strftime("%Y%m%d")}
                records = self._tushare("shibor", params, "date,3m")
                captures.append({"api": "shibor", "params": params, "rows": records})
                values.extend(
                    {"observation_date": date.fromisoformat(r["date"]).isoformat(), "value": r["3m"]} for r in records
                )
            capture = {"captures": captures, "responses": self.receipts[receipt_start:]}
        rows = [
            {
                "market": series["market"],
                "series_key": series["key"],
                "observation_date": row["observation_date"],
                # Original research compatibility marker, not a verified historical publication time.
                "release_date": row["observation_date"],
                "observation_value": float(row["value"]),
                "source_name": series["source"],
                "source_timestamp": stamp,
            }
            for row in values
            if start <= row["observation_date"] <= end and row["value"] is not None
        ]
        return {
            "rows": rows,
            "raw": capture,
            "source": series["source"],
            "version": "original-static-date-compatibility-v1;PIT-unverified",
        }


# Compatibility for existing CLI and programmatic callers.
StaticResearchSources = ResearchSources
