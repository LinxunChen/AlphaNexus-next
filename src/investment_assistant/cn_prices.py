"""Same-fund Tushare close and adjustment factors, following the existing daily lane."""

from collections.abc import Callable
from datetime import date, timedelta
from math import isfinite
from typing import Any

from .market_clock import sessions


def _records(payload: dict, symbol: str) -> dict[str, dict]:
    if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
        raise ValueError("Tushare request rejected")
    data = payload["data"]
    fields, items = data.get("fields"), data.get("items")
    if not isinstance(fields, list) or not isinstance(items, list) or len(items) >= 2000:
        raise ValueError("Tushare invalid or possibly truncated response")
    result = {}
    for values in items:
        row = dict(zip(fields, values, strict=True))
        if row.get("ts_code") != symbol:
            raise ValueError("Tushare fund identity mismatch")
        day = date.fromisoformat(str(row["trade_date"])).isoformat()
        if day in result:
            raise ValueError("Tushare duplicate fund date")
        result[day] = row
    return result


def _positive(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not isfinite(value) or value <= 0:
        raise ValueError("Tushare nonpositive or nonfinite price/factor")
    return float(value)


def fetch_cn_prices(asset: dict, target: str, request: Callable[[str, dict, str], dict]) -> dict:
    """Fetch bounded chunks and reject missing factors, dates, or mixed identities."""
    symbol = asset["symbol"] + (".SH" if asset["symbol"].startswith(("5", "6")) else ".SZ")
    start, end = date.fromisoformat(asset["history_start"]), date.fromisoformat(target)
    closes: dict[str, dict] = {}
    factors: dict[str, dict] = {}
    captures = []
    cursor = start
    while cursor <= end:
        stop = min(end, cursor + timedelta(days=365 * 3))
        params = {"ts_code": symbol, "start_date": cursor.strftime("%Y%m%d"), "end_date": stop.strftime("%Y%m%d")}
        for api, fields, destination in (("fund_daily", "ts_code,trade_date,close", closes),
                                         ("fund_adj", "ts_code,trade_date,adj_factor", factors)):
            payload = request(api, params, fields)
            records = _records(payload, symbol)
            if any(day < cursor.isoformat() or day > stop.isoformat() for day in records):
                raise ValueError("Tushare response outside requested interval")
            if destination.keys() & records.keys():
                raise ValueError("Tushare duplicate chunk date")
            destination.update(records)
            captures.append({"api": api, "params": params, "response": payload})
        cursor = stop + timedelta(days=1)
    expected = set(sessions(start.isoformat(), target, "CN"))
    if not expected or set(closes) != expected or set(factors) != expected:
        raise ValueError("Tushare fund daily/factor dates do not match full native trading calendar")
    latest_factor = _positive(factors[max(expected)]["adj_factor"])
    rows = [{"date": day, "close": _positive(closes[day]["close"]),
             "adj_close": _positive(closes[day]["close"]) * _positive(factors[day]["adj_factor"]) / latest_factor,
             "adj_factor": _positive(factors[day]["adj_factor"]), "source_available_at": None}
            for day in sorted(expected)]
    return {"rows": rows, "raw_response": captures, "identity": {"symbol": symbol, "currency": "CNY", "instrumentType": "ETF"},
            "adjustment": "Tushare同ETF、同交易日fund_daily.close×fund_adj.adj_factor/目标日最新因子；目标日基准前复权。缺因子不以未复权价兜底。",
            "adjustment_base_date": max(expected), "adjustment_base_factor": latest_factor}
