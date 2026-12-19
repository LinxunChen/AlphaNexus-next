"""Validate BRK vendor PB independently from quotes, scores, and SEC reconstruction."""

from datetime import UTC, date, datetime, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

from .futu_client import HOST, VALUATION


def _positive(value):
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError("富途PB或账面值无效")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError("富途PB或账面值无效") from None
    if not isfinite(number) or number <= 0:
        raise ValueError("富途PB或账面值无效")
    return number


def _data(payload):
    if not isinstance(payload, dict) or payload.get("ret_code") != 0 or not isinstance(payload.get("data"), dict):
        raise ValueError("富途未返回有效数据")
    return payload["data"]


def _timestamp(value):
    try:
        return datetime.fromtimestamp(_positive(value), UTC)
    except (OverflowError, OSError):
        raise ValueError("富途时间戳无效") from None


def parse_pb(identity, snapshot, valuation, target, now):
    basics = _data(identity).get("basic_list")
    snapshots = _data(snapshot).get("snapshot_list")
    data = _data(valuation)
    if (not isinstance(basics, list) or len(basics) != 1 or not isinstance(basics[0], dict) or basics[0].get("code") != "US.BRK.B"
            or basics[0].get("stock_id") != 203520 or basics[0].get("stock_type") != "STOCK"
            or not isinstance(snapshots, list) or len(snapshots) != 1 or not isinstance(snapshots[0], dict) or snapshots[0].get("code") != "US.BRK.B"
            or snapshots[0].get("equity_valid") is not True or data.get("valuation_type") != 2):
        raise ValueError("富途BRK-B身份或PB指标不符")
    updated = _timestamp(data.get("last_update_time"))
    if updated > now + timedelta(minutes=1):
        raise ValueError("富途更新时间来自未来")
    if updated.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S") != data.get("last_update_time_str"):
        raise ValueError("富途更新时间与市场时区不符")
    trend = data.get("trend")
    history = trend.get("historical_items") if isinstance(trend, dict) else None
    if not isinstance(history, list) or not history:
        raise ValueError("富途PB历史为空")
    rows = []
    for row in history:
        if not isinstance(row, dict):
            raise ValueError("富途历史行无效")
        day = row.get("time_str")
        if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
            raise ValueError("富途历史日期无效")
        if day > now.astimezone(ZoneInfo("America/New_York")).date().isoformat():
            raise ValueError("富途历史日期来自未来")
        if "time" in row and _timestamp(row["time"]).astimezone(ZoneInfo("America/New_York")).date().isoformat() != day:
            raise ValueError("富途历史日期与时间戳不符")
        rows.append({"date": day, "value": _positive(row.get("value"))})
    if [r["date"] for r in rows] != sorted({r["date"] for r in rows}):
        raise ValueError("富途历史日期重复或无序")
    raw_current = rows[-1]
    rows = [r for r in rows if r["date"] <= target]
    if not rows:
        raise ValueError("富途未返回目标日前PB")
    quote = snapshots[0]
    close, book, pb = (_positive(quote.get(k)) for k in ("last_price", "net_asset_per_share", "pb_ratio"))
    if abs(close / book - pb) > .002:
        raise ValueError("富途PB与自身价格/每股净资产不一致")
    result = {"kind": "series", "subject": "BRK-B", "unit": "times", "market": "US", "calendar": "US",
              "source": "futu", "source_version": "quote-valuation-pb-year10-v1", "source_metric": "PB",
              "source_url": HOST + VALUATION, "definition_url": "https://open.futunn.com/api/quote/valuation/detail",
              "terms": "富途授权行情，仅供个人内部研究；历史为当前可见版本，不宣称PIT。",
              "collected_at": now.isoformat(), "source_available_at": None, "history_start": rows[0]["date"],
              "historical_visibility": "current-vintage; historical PIT unverified", "observations": rows,
              "calculation": "富途BRK-B成品PB；同源历史本地经验分位复算，供应商统计单独核对。",
              "provider_updated_at": updated.isoformat(),
              "provider_response": {"identity": identity, "snapshot": snapshot, "valuation": valuation},
              "vendor_details": {"BRK-B每股净资产（美元）": book, "B等价发行股数": quote.get("issued_shares"),
                                 "供应商更新（纽约时间）": data["last_update_time_str"],
                                 "实际PB观察日": rows[-1]["date"], "历史时点资格": "当前可见修订；非完整PIT回测资格"}}
    local_day = now.astimezone(ZoneInfo('America/New_York')).date()
    try:
        lower = local_day.replace(year=local_day.year-10)
    except ValueError:
        lower = local_day.replace(year=local_day.year-10, day=28)
    result['source_window'] = {'kind': 'rolling', 'years': 10, 'as_of': local_day.isoformat(),
                               'lower_bound_exclusive': lower.isoformat(), 'basis': 'valuation interval_type=7'}
    value = trend.get("valuation_percentile")
    if (raw_current != rows[-1] or trend.get("current_value") != rows[-1]["value"]
            or pb != rows[-1]["value"]):
        result["provider_percentile_error"] = "供应商当前统计与目标收盘观察不一致，保留该日PB和本地复算。"
    elif isinstance(value, bool) or not isinstance(value, (float, int)) or not 0 <= value <= 100 or not isfinite(value):
        result["provider_percentile_error"] = "供应商十年分位无效，保留有效PB和本地复算。"
    else:
        result["provider_percentiles"] = {"10": {"value": value, "raw_value": value, "raw_unit": "percent",
            "source": "futu", "subject": "BRK-B", "date": rows[-1]["date"], "window": "y10", "metric": "PB.YEAR10.valuation_percentile",
            "current_value": rows[-1]["value"], "definition_url": result["definition_url"], "source_sample_count": None}}
    return result
