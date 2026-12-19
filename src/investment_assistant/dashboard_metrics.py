"""Read-only display calculations; never imported by model or account execution."""

from datetime import date, datetime, time, timedelta
from functools import lru_cache
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from pandas.tseries.holiday import GoodFriday, USFederalHolidayCalendar

from .dxy_quote_calendar import DXY_CHANGE_POLICY, dxy_change_days
from .market_clock import sessions
from .percentile_policy import select_percentiles
from .source_calendars import (
    FRED_SERIES,
    completed_dxy_capture,
    completed_rows,
    dxy_expected_day,
    fred_coverage,
    fred_observation_change,
    fred_row_dates,
    source_target,
)
from .source_release import publication_wait, release_status


class TreasuryCalendar(USFederalHolidayCalendar):
    rules = [*USFederalHolidayCalendar.rules, GoodFriday]


@lru_cache(maxsize=64)
def _treasury_holidays(first_year, last_year):
    return frozenset(TreasuryCalendar().holidays(f'{first_year}-01-01', f'{last_year}-12-31').strftime('%Y-%m-%d'))


def expected_dates(start: str, end: str, calendar: str) -> list[str]:
    # Only immutable calendar labels are memoized, never source values/statuses.
    return list(_expected_dates(start, end, calendar))


@lru_cache(maxsize=512)
def _expected_dates(start: str, end: str, calendar: str) -> tuple[str, ...]:
    if start > end:
        return ()
    if calendar in {"US", "CN"}:
        return tuple(sessions(start, end, calendar))
    if calendar == "US_FED":
        holidays = _treasury_holidays(start[:4], end[:4])
        return tuple(day for day in pd.bdate_range(start, end).to_numpy(dtype='datetime64[D]').astype(str).tolist() if day not in holidays)
    if calendar == "ICE_DXY_WEEKDAYS":
        return tuple(stamp.date().isoformat() for stamp in pd.bdate_range(start, end) if dxy_expected_day(stamp.date()))
    if calendar == "TIINGO_FX_DAILY":
        from .tiingo_fx import quote_days
        return tuple(quote_days(start, end))
    return ()


def calendar_start(day: str, years: int) -> str:
    end = date.fromisoformat(day)
    try:
        return end.replace(year=end.year - years).isoformat()
    except ValueError:
        return end.replace(year=end.year - years, day=28).isoformat()


def percentile(rows: list[dict], years: int, calendar: str) -> dict:
    """Same-object calendar-year ECDF; coverage is independent of its arithmetic."""
    current = rows[-1]
    start = calendar_start(current["date"], years)
    window = [row for row in rows if start <= row["date"] <= current["date"] and row["value"] is not None]
    expected = expected_dates(start, current["date"], calendar)
    present = {row["date"] for row in window}
    missing = sorted(set(expected) - present)
    short = not expected or not window or window[0]["date"] > expected[0]
    status = "unknown_window" if not expected else "insufficient_history" if short else "incomplete_history" if missing else "available"
    return {
        "value": sum(row["value"] <= current["value"] for row in window) / len(window) * 100 if window else None,
        "status": status, "method": "本地经验分位：同对象同口径窗口内 ≤ 当前值的有效样本比例，包含当前点",
        "start": start, "end": current["date"], "actual_start": window[0]["date"] if window else None,
        "samples": len(window), "expected_samples": len(expected), "missing_dates": missing,
        "reason": None if status == "available" else "来源日历未知，窗口待核验" if status == "unknown_window" else f"历史覆盖不足完整{years}年，显示现有样本位置" if short else "窗口内存在缺口，非完整窗口分位",
    }


def observation_change(rows: list[dict], periods: int, calendar: str, multiplier: float, unit: str, *, treasury=False) -> dict:
    result: dict[str, Any] = {"value": None, "unit": unit, "periods": periods, "start_date": None, "end_date": rows[-1]["date"], "status": "insufficient_history", "reason": f"需要{periods + 1}个有效来源观察"}
    valid = [row for row in rows if row["value"] is not None]
    if len(valid) < periods + 1:
        return result
    window = valid[-periods - 1:]
    start, end = window[0]["date"], window[-1]["date"]
    expected = expected_dates(start, end, calendar)
    if treasury:
        from .treasury_real_yield import quote_grid
        expected = quote_grid(start, end, window)
    missing = sorted(set(expected) - {row["date"] for row in window})
    result.update(start_date=start, end_date=end, observations=len(window), missing_dates=missing)
    if not expected:
        result.update(status="unavailable", reason="来源日历未核验，不能确认观察间缺口")
    elif missing:
        result.update(status="incomplete_history", reason="观察区间存在异常缺口，暂停变化计算")
    else:
        result.update(value=(window[-1]["value"] - window[0]["value"]) * multiplier, status="available", reason=None)
    return result


def _dxy_calendar_changes(saved: dict, rows: list[dict], target: str) -> dict:
    """Use completed Yahoo daily closes at fixed quote-date endpoints."""
    days = dxy_change_days(target, 20)
    excluded = sorted(set(expected_dates(days[0], target, "ICE_DXY_WEEKDAYS")) - set(days))
    identity = saved.get("identity")
    qualified = (isinstance(identity, dict) and saved.get("source") == "yahoo-chart"
                 and saved.get("source_version") == "chart-v8;ICE-DXY-close-v1"
                 and saved.get("subject") == identity.get("symbol") == "DX-Y.NYB"
                 and saved.get("unit") == "points" and saved.get("calendar") == "ICE_DXY_WEEKDAYS"
                 and identity.get("currency") == "USD" and identity.get("exchangeTimezoneName") == "America/New_York"
                 and identity.get("instrumentType") in (None, "INDEX"))
    # A bar captured before the NY daily close remains provisional on later reads.
    try:
        captured = datetime.fromisoformat(saved["collected_at"])
        qualified = qualified and captured.tzinfo is not None
        last_close = min(saved.get("target") or target, source_target(captured, "ICE_DXY_WEEKDAYS"))
    except (KeyError, TypeError, ValueError):
        qualified, last_close = False, ""
    closes = {r["date"]: r["value"] for r in rows if days[0] <= r["date"] <= last_close and r["value"] is not None}
    changes = {}
    for periods in (5, 20):
        window = days[-(periods + 1):]
        start, end = window[0], window[-1]
        missing = [d for d in window if d not in closes] if qualified else []
        endpoints = [d for d in (start, end) if d in missing]
        start_value = closes.get(start) if qualified else None
        end_value = closes.get(end) if qualified else None
        change = {"method": "calendar_endpoints", "periods": periods, "unit": "点",
                  "calendar_policy": DXY_CHANGE_POLICY, "target_date": target,
                  "excluded_dates": [d for d in excluded if d >= start],
                  "start_date": start, "end_date": end, "start_value": start_value, "end_value": end_value,
                  "missing_dates": missing, "missing_endpoint_dates": endpoints, "expected_observations": len(window),
                  "observations": len(window) - len(missing) if qualified else 0, "value": None}
        if not qualified:
            change.update(status="unavailable", reason="无法核实 Yahoo 美元指数日收盘的来源口径。")
        elif endpoints:
            labels = [f"{label} {d}" for label, d in (("起点", start), ("终点", end)) if d in endpoints]
            change.update(status="incomplete_history", reason=f"缺少{'、'.join(labels)} 的收盘值，无法计算点差。")
        else:
            assert start_value is not None and end_value is not None
            change.update(status="available", value=end_value - start_value, reason=None)
        changes[str(periods)] = change
    return changes


def series_freshness(key: str, contract: dict, saved: dict, rows: list[dict], target: str, *, now: datetime | None = None) -> dict:
    """One source-calendar freshness rule for both display and late checks."""
    valid = [row for row in rows if row["value"] is not None]
    if not valid:
        return {"date": None, "lag": None, "current": False, 'raw_market_current': False,
                'publication_state': 'unavailable', 'release_evidence': None}
    day = valid[-1]["date"]
    source_calendar = saved.get("calendar", contract.get("calendar", contract["market"]))
    lag = max(0, len(expected_dates(day, target, source_calendar)) - 1)
    if key == 'TIINGO_USDCNY_DAILY' and now and day < target and lag == 1:
        from .tiingo_fx import first_check
        opening = first_check(target)
        # This is our evening-report window. Tiingo does not promise a publication time.
        end = opening + timedelta(hours=10)
        if opening <= now < end:
            return {'date':day, 'lag':lag, 'current':True, 'raw_market_current':False,
                    'publication_state':'scheduled_wait', 'release_evidence':{
                        'source':'tiingo-fx', 'target':target, 'reason':f'尚未收到 {target} 的参考价，沿用 {day} 的真实报价。'}}
    if key == 'DX-Y.NYB' and now and saved.get('source') == 'yahoo-chart' and lag == 1:
        from .source_calendars import dxy_probe_at
        target_day = date.fromisoformat(target)
        deadline = datetime.combine(target_day + timedelta(days=1), time(0, 15), ZoneInfo("America/New_York"))
        if dxy_probe_at(target_day) <= now < deadline:
            return {'date':day, 'lag':lag, 'current':True, 'raw_market_current':False,
                    'publication_state':'scheduled_wait', 'release_evidence':{
                        'source':'yahoo-chart', 'target':target, 'due_at':deadline.isoformat(),
                        'reason':'收盘后正在核对 Yahoo 当期日线，暂用上次已确认的收盘。'}}
    if saved.get("source") == "fred" and key in FRED_SERIES:
        evidence = fred_coverage({**saved, "observations": rows}, day, target)
        lag = max(0, len(fred_row_dates(key, day, target)) - 1 - len(evidence["scheduled_non_observation_dates"]))
    wait = publication_wait(saved, key, now, day) if now and saved.get('source') == 'fred' and saved.get('release_evidence') else None
    release = release_status(saved, key, now, day) if now and saved.get('source') == 'fred' else None
    if key == 'DFII10' and saved.get('source') == 'us-treasury':
        from .treasury_real_yield import awaiting_release
        if day < target and not expected_dates(target, target, 'US_FED') and lag == 0:
            return {'date':day, 'lag':lag, 'current':True, 'raw_market_current':False,
                    'publication_state':'conditional_session', 'release_evidence':None}
        if awaiting_release(saved, target, now, day, lag):
            return {'date':day, 'lag':lag, 'current':True, 'raw_market_current':False,
                    'publication_state':'scheduled_wait', 'release_evidence':None}
    raw_current = lag == 0
    return {"date": day, "lag": lag, "current": lag <= contract.get("publication_lag_sessions", 0) or bool(wait),
            'raw_market_current': raw_current, 'publication_state': 'scheduled_wait' if wait and not raw_current else 'current' if raw_current else 'verification_due' if release and release['status'] == 'verification_due' else 'late',
            'release_evidence': wait}


def project_metric(key: str, contract: dict, saved: dict | None, run: dict | None, clock: dict) -> dict:
    """Render current level separately from percentile/change eligibility."""
    item: dict[str, Any] = {
        "key": key, "group": contract["group"], "label": contract["label"],
        "subject": f"{contract['subject_name']}（{contract['subject']}）" if contract.get("subject_name") and contract["subject_name"] != contract["subject"] else contract["subject"],
        "subject_id": contract["subject"], "value": None, "unit": contract["unit"],
        "date": None, "status": "missing", "reason": "必需来源尚无有效发布", "percentiles": {},
        "source": None, "source_version": None, "source_url": contract.get("source_url"),
        "definition_url": contract.get("definition_url"), "terms": contract.get("terms"),
        "coverage": None, "revision": None, "collected_at": None, "source_available_at": None,
        "method": contract.get("method", "来源原始观察"), "change": None, "trend": [],
        "provider_percentiles": {}, "display_percentiles": {}, "percentile_years": contract.get("percentile_years"),
        "collection_status": run,
    }
    if not saved:
        if run and run.get("reason"):
            item["reason"] = run["reason"]
        return item
    if key == 'TIINGO_USDCNY_DAILY' and any(saved.get(field) != expected for field, expected in (
            ('source', 'tiingo-fx'), ('subject', 'USDCNY'), ('calendar', 'TIINGO_FX_DAILY'), ('unit', 'CNY/USD'))):
        item['reason'] = 'Tiingo 外汇来源或货币对不匹配'
        return item
    for field in ("source", "source_version", "source_url", "definition_url", "terms", "revision", "collected_at", "source_available_at", "method"):
        if field in saved:
            item[field] = saved[field]
    calendar_name = contract.get("calendar")
    native_day = calendar_name in {"US_FED", "ICE_DXY_WEEKDAYS", "TIINGO_FX_DAILY"}
    cutoff = clock.get("closed_session", clock.get("expected_session", saved["target"]))
    if native_day and clock.get("read_at"):
        read_at = datetime.fromisoformat(clock["read_at"])
        if calendar_name == "TIINGO_FX_DAILY":
            from .tiingo_fx import target_day
            cutoff = target_day(read_at)
            item["published_at"] = saved.get("published_at")
            try:
                visible = all(datetime.fromisoformat(saved[field]) <= read_at for field in ("collected_at", "published_at"))
            except (TypeError, KeyError, ValueError):
                visible = False
            if not visible:
                item["reason"] = "该时刻尚无已收到并入库的这版 Tiingo 外汇参考价"
                return item
        else:
            assert calendar_name is not None
            cutoff = source_target(read_at, calendar_name)
    if key == 'CFETS_USDCNY_1630' and clock.get('read_at'):
        from .cfets_usdcny import target_session
        cutoff = target_session(datetime.fromisoformat(clock['read_at']))
    if key == 'DFII10' and clock.get('read_at'):
        from .treasury_real_yield import real_yield_target
        read_at = datetime.fromisoformat(clock['read_at'])
        cutoff = real_yield_target(read_at)
        if saved.get('source') == 'us-treasury' or saved.get('treasury_fallback'):
            if any(datetime.fromisoformat(saved[k]) > read_at for k in ('collected_at', 'source_available_at') if saved.get(k)):
                item['reason'] = '该时刻尚未取得本次10年实际利率发布件'
                return item
    rows = (completed_dxy_capture(saved, cutoff) if key == "DX-Y.NYB"
            else completed_rows(saved['observations'], contract.get('calendar', contract['market']), cutoff))
    if key == 'CFETS_USDCNY_1630' and clock.get('read_at'):
        cutoff_at = datetime.fromisoformat(clock['read_at'])
        rows = [r for r in rows if all(datetime.fromisoformat(r[f]) <= cutoff_at
                                        for f in ('collected_at','source_available_at'))]
        if rows:
            item['collected_at'] = rows[-1]['collected_at']
            item['source_available_at'] = rows[-1]['source_available_at']
    item["method"] = saved.get("method") or saved.get("calculation") or item["method"]
    if key == "DX-Y.NYB":
        rows = [r if type(r.get("value")) in (int, float) and isfinite(r["value"]) and r["value"] > 0
                else {**r, "value": None} for r in rows]
        item["changes"] = _dxy_calendar_changes(saved, rows, cutoff)
        item["change"] = item["changes"]["20"]
        item["method"] = "Yahoo ICE美元指数日收盘。近5期和20期按报价日确定两端，以终点收盘减起点收盘。Yahoo 通常不提供美国感恩节（每年11月第四个星期四）的日收盘，这一天不计入这两个窗口。"
    if key == 'DFII10' and saved.get('source') == 'us-treasury':
        check = saved.get('treasury_crosscheck') or {}
        item['method'] = '美国财政部官方10年期实际收益率曲线。' + (
            f"与FRED同日原值核对至 {check['through']}" if check.get('status') == 'matched' else 'FRED本次未核实')
    if key == 'DFII10' and saved.get('treasury_fallback'):
        item['method'] = '美国财政部本次暂不可用，采用同日FRED十年实际利率'
    item["historical_visibility"] = saved.get("historical_visibility", "current-vintage; historical PIT unverified")
    item["operating_details"] = saved.get("operating_details")
    item["vendor_details"] = saved.get("vendor_details")
    item["retained_statistics"] = saved.get("retained_statistics")
    item["provider_updated_at"] = saved.get("provider_updated_at")
    item["raw_unit"] = saved["unit"]
    valid = [row for row in rows if row["value"] is not None]
    if not valid:
        item["reason"] = "来源仅有缺失观察"
        return item
    current = valid[-1]
    item["raw_value"] = current["value"]
    calendar = saved.get("calendar", contract.get("calendar", contract["market"]))
    target = cutoff if native_day or key == "CFETS_USDCNY_1630" else clock.get("expected_session", saved["target"])
    # Sources such as H.10 publish with a documented delay; disclose it rather
    # than giving every instrument the ETF's exchange date.
    freshness = series_freshness(key, contract, saved, rows, target,
                                 now=datetime.fromisoformat(clock['read_at']) if clock.get('read_at') else None)
    lag = freshness["lag"]
    allowance = contract.get("publication_lag_sessions", 0)
    stale = not freshness['current'] or (clock.get("status") == "unavailable" and not native_day)
    item['freshness'] = freshness
    item.update(value=current["value"], date=current["date"], status="stale" if stale else "current",
                reason=f"来源日期 {current['date']}，距应有观察 {lag} 期；保留原值" if stale else None,
                source_available_at=current.get("source_available_at", saved.get("source_available_at")),
                publication_lag_sessions=allowance)
    if key == 'DFII10' and saved.get('source') == 'us-treasury' and not freshness['raw_market_current']:
        item['reason'] = f"截至本轮查验，财政部最新10年实际利率日期为 {current['date']}，尚待 {target} 的正式值。"
        item['source_available_at'] = (saved.get('source_available_at')
                                       if current['date'] == saved['treasury_receipt']['effective_date'] else None)
    if key in {'DX-Y.NYB', 'TIINGO_USDCNY_DAILY'} and freshness['publication_state'] == 'scheduled_wait':
        item['reason'] = freshness['release_evidence']['reason']
    if freshness['publication_state'] == 'verification_due':
        item['reason'] = '来源发布依据待复核；保留原值，尚未确认数据异常'
    observed = {row["date"] for row in valid}
    expected_history = expected_dates(rows[0]["date"], rows[-1]["date"], calendar)
    if key == 'DFII10' and saved.get('source') == 'us-treasury':
        from .treasury_real_yield import quote_grid
        expected_history = quote_grid(rows[0]['date'], rows[-1]['date'], rows)
    item["coverage"] = {"start": rows[0]["date"], "end": rows[-1]["date"], "rows": len(valid), "missing_dates": sorted(set(expected_history) - observed), "calendar": calendar}
    fred = saved.get("source") == "fred" and key in FRED_SERIES
    clipped = {**saved, "observations": rows}
    if fred:
        item["coverage"] = fred_coverage(clipped)
    if contract["group"] in {"valuation", "sentiment"}:
        item["percentiles"] = {str(years): percentile(rows[:rows.index(current) + 1], years, calendar) for years in (5, 10)}
        if fred:
            for result in item["percentiles"].values():
                evidence = fred_coverage(clipped, result["start"], result["end"])
                expected_rows = fred_row_dates(key, result["start"], result["end"])
                short = not expected_rows or rows[0]["date"] > expected_rows[0]
                result.update(status="insufficient_history" if short else evidence["status"],
                              missing_dates=evidence["missing_dates"], expected_samples=evidence["expected_rows"],
                              reason="历史覆盖不足完整窗口，显示现有样本位置" if short else evidence["reason"],
                              calendar_evidence=evidence)
        item["provider_percentiles"], item["display_percentiles"] = select_percentiles(
            key, saved, rows, current, item["percentiles"])
    multiplier = 100 if key == "BAMLH0A0HYM2" or contract["unit"] == "ratio" else 1
    item["value"] *= multiplier
    item["unit"] = "bp" if key == "BAMLH0A0HYM2" else "%" if contract["unit"] in {"percent", "ratio"} else "倍" if contract["unit"] == "times" else "点" if contract["unit"] == "points" else contract["unit"]
    if contract["group"] == "macro":
        if key not in {"DX-Y.NYB", "CFETS_USDCNY_1630"}:
            item["method"] += "；近20期为当前与第20个此前有效来源观察之差，要求21个观察并核验中间缺口。"
        if contract["unit"] == "percent":
            item["method"] += "原始百分数点位之差×100为bp。"
        if key == "BAMLH0A0HYM2":
            item["method"] += "OAS原始百分数点位×100为当前bp。"
        change_multiplier = 100 if contract["unit"] == "percent" else 1
        change_unit = "bp" if contract["unit"] == "percent" else item["unit"]
        changes = item.setdefault("changes", {})
        if key == 'CFETS_USDCNY_1630':
            from .cfets_usdcny import change
            changes.update({str(n): change(rows, target, n) for n in (1, 5, 20)})
        for periods in (() if key == 'CFETS_USDCNY_1630' else (1,) if key == "DX-Y.NYB" else (1, 5, 20)):
            changes[str(periods)] = (fred_observation_change(clipped, periods, change_multiplier, change_unit)
                                     if fred else observation_change(rows, periods, calendar, change_multiplier, change_unit,
                                                                      treasury=key == 'DFII10' and saved.get('source') == 'us-treasury'))
        item["change"] = changes["20"]
        item["trend"] = [{"date": row["date"], "value": row["value"] * multiplier if row["value"] is not None else None} for row in rows[-60:]]
    elif key == "VXNCLS":
        item["change"] = fred_observation_change(clipped, 1, 1, "点") if fred else observation_change(rows, 1, calendar, 1, "点")
    # Retain the independent source qualification for display: a failed check
    # does not establish that the last observation missed its due date.
    item["freshness_status"] = "calendar_unavailable" if clock.get("status") == "unavailable" and not native_day else item["status"]
    if run and run.get("status") in {"failed", "interrupted"}:
        item.update(status="stale", reason="最近采集失败；保留上次有效值和日期。" + str(run.get("reason") or ""))
    return item
