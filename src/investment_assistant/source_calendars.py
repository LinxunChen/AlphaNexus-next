"""Conservative FRED observation grids, distinct from exchange trading days.

The selected FRED daily captures contain weekday rows, including explicit nulls.
ICE OAS additionally has calendar month-end weekend observations, documented at
https://fred.stlouisfed.org/series/BAMLH0A0HYM2 . A source null alone is not proof
of a routine closure. Holiday nulls and documented VXN omissions have separate
evidence. Other nulls and missing rows make the window unavailable.
"""

import hashlib
import math
import re
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from pandas.tseries.holiday import USFederalHolidayCalendar

from .market_clock import calendar, sessions
from .source_inputs import canonical_json

FRED_SERIES = frozenset({"DFII10", "T10YIE", "DEXCHUS", "BAMLH0A0HYM2", "VXNCLS"})
FED_HOLIDAYS_URL = "https://www.federalreserve.gov/aboutthefed/k8.htm"
CBOE_HOLIDAYS_URL = "https://www.cboe.com/about/hours/us-options/"
VXN_TABLE_URL = "https://fred.stlouisfed.org/data/VXNCLS"
# Cboe's US options holiday table lists RTH as "None" on these dates.
# Early closes are trading days. Extend only when Cboe publishes more years.
CBOE_RTH_CLOSED = frozenset("""
    2026-01-01 2026-01-19 2026-02-16 2026-04-03 2026-05-25
    2026-06-19 2026-07-03 2026-09-07 2026-11-26 2026-12-25
    2027-01-01 2027-01-18 2027-02-15 2027-03-26 2027-05-31
    2027-06-18 2027-07-05 2027-09-06 2027-11-25 2027-12-24
""".split())
# Pre-grid captures checked against FRED's official table: it jumps from
# Nov 25 to Nov 27. This observation applies only to these captured responses.
VXN_LEGACY_OMISSIONS = {
    "be813179b25f2e3a6e8b3565f60513eb956f4c5690fe172533406f5b61318c64": {"2026-11-26"},
    "b8dd5e6f48b0a46845ee41ad8771a7e3d5e6328faa3ce1cd5a9a8a3559f44bc0": {"2026-11-26"},
}
CONTRACT_VERSION = "fred-explicit-observation-grid-v1"


def source_day(now: datetime) -> str:
    """Conservative 19:15 New York collection window, not a release timestamp.

    Daily macro/FX observations can exist on stock-market closures. Keeping
    their calendar date avoids dropping Good Friday or month-end weekends.
    """
    local = now.astimezone(ZoneInfo("America/New_York"))
    day = local.date() if local.time() >= time(19, 15) else local.date() - timedelta(days=1)
    return day.isoformat()


def dxy_expected_day(day: date) -> bool:
    # ICE FX Index Methodology §4.1, effective 2021-04-02. Weekday holidays
    # below are unambiguous. A shifted observance needs its own ICE notice.
    return day.weekday() < 5 and not (
        day >= date(2021, 4, 2) and (day.month, day.day) in {(1, 1), (12, 25)})


def dxy_close_at(day: date) -> datetime:
    """ICE FX Indexes Methodology §4.1, in local exchange time including DST."""
    close = time(17) if day.weekday() == 4 else time(19, 15)
    return datetime.combine(day, close, ZoneInfo("America/New_York"))


def dxy_probe_at(day: date) -> datetime:
    return dxy_close_at(day) + timedelta(minutes=15)


def dxy_bar_complete(stamp: int, meta: dict, captured: datetime) -> bool:
    """Before the legacy next-day cutoff, require a dated 1d bar and a feed through close."""
    ny = ZoneInfo("America/New_York")
    label = datetime.fromtimestamp(stamp, ny)
    day = label.date()
    if not dxy_expected_day(day):
        return False
    feed_time = meta.get("regularMarketTime")
    if feed_time is not None and type(feed_time) in (int, float) and (feed_time < dxy_close_at(day).timestamp() - 1
                                            or (feed_time == stamp and label.time() != time(0))):
        return False
    if captured >= datetime.combine(day + timedelta(days=1), time(0, 15), ny):
        return True
    return (captured >= dxy_probe_at(day) and label.time() == time(0)
            and meta.get("symbol") == "DX-Y.NYB" and meta.get("currency") == "USD"
            and meta.get("exchangeTimezoneName") == "America/New_York"
            and meta.get("instrumentType") == "INDEX" and meta.get("dataGranularity") == "1d"
            and feed_time is not None and type(feed_time) in (int, float)
            and dxy_close_at(day).timestamp() - 1 <= feed_time <= captured.timestamp())


def dxy_verified_close(raw: dict, target: str, captured: datetime) -> float | None:
    """Match one regular NY-midnight daily row, with evidence that its feed reached the close."""
    try:
        chart = raw["chart"]
        result, = chart["result"]
        meta = result["meta"]
        day = date.fromisoformat(target)
        ny = ZoneInfo("America/New_York")
        tick = meta.get("regularMarketTime")
        if (chart.get("error") or meta.get("symbol") != "DX-Y.NYB" or meta.get("currency") != "USD"
                or meta.get("exchangeTimezoneName") != ny.key or meta.get("instrumentType") != "INDEX"
                or meta.get("dataGranularity") != "1d" or type(tick) not in (int, float)
                or not dxy_close_at(day).timestamp() - 1 <= tick <= captured.timestamp()
                or captured < dxy_probe_at(day) or not dxy_expected_day(day)):
            return None
        values = []
        for stamp, value in zip(reversed(result["timestamp"]), reversed(result["indicators"]["quote"][0]["close"]), strict=True):
            moment = datetime.fromtimestamp(stamp, ny)
            if moment.date() < day:
                break
            if moment.date() == day:
                if moment.time() != time(0) or type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
                    return None
                values.append(value)
        return values[0] if len(values) == 1 else None
    except (KeyError, ValueError, TypeError, IndexError, OSError, OverflowError):
        return None


def source_target(now: datetime, source_calendar: str) -> str:
    """Last completed source day; a Sunday live quote is not a weekday close."""
    day = date.fromisoformat(source_day(now))
    if source_calendar == 'ICE_DXY_WEEKDAYS':
        local = now.astimezone(ZoneInfo('America/New_York'))
        day = local.date()
        if now < dxy_probe_at(day):
            day -= timedelta(days=1)
        while not dxy_expected_day(day):
            day -= timedelta(days=1)
    return day.isoformat()


def completed_rows(rows: list[dict], source_calendar: str, cutoff: str) -> list[dict]:
    """Preserve raw publications, excluding live/non-observation rows from use."""
    return [r for r in rows if r['date'] <= cutoff and (
        source_calendar != 'ICE_DXY_WEEKDAYS' or r.get('value') is None or dxy_expected_day(date.fromisoformat(r['date'])))]


def completed_dxy_capture(saved: dict, cutoff: str) -> list[dict]:
    """A previously captured early bar cannot become final merely by rereading it later."""
    captured = datetime.fromisoformat(saved["collected_at"])
    cutoff = min(cutoff, source_target(captured, "ICE_DXY_WEEKDAYS"))
    rows = completed_rows(saved["observations"], "ICE_DXY_WEEKDAYS", cutoff)
    ny = ZoneInfo("America/New_York")
    next_day = date.fromisoformat(cutoff) + timedelta(days=1)
    if captured >= datetime.combine(next_day, time(0, 15), ny):
        return rows
    probe = saved.get("dxy_close_probe") or {}
    raw = probe.get("raw_response") if probe.get("target") == cutoff else saved.get("raw_response")
    verified = dxy_verified_close(raw or {}, cutoff, captured)
    return [r for r in rows if r["date"] != cutoff or r["value"] is None or r["value"] == verified]


def fred_row_dates(series_id: str, start: str, end: str) -> list[str]:
    """Expected source row labels; a label does not promise a non-null value."""
    if series_id not in FRED_SERIES:
        return []
    current, stop = date.fromisoformat(start), date.fromisoformat(end)
    days = []
    while current <= stop:
        following = current + timedelta(days=1)
        if current.weekday() < 5 or (series_id == "BAMLH0A0HYM2" and following.month != current.month):
            days.append(current.isoformat())
        current = following
    return days


def vxn_capture_grid(capture: dict) -> dict:
    """Seal the weekday labels missing from a fresh, complete FRED projection."""
    dates = {row["date"] for row in capture["observations"]}
    start, end = min(dates), max(dates)
    grid = {"version": 1, "series_id": "VXNCLS", "start": start, "end": end,
            "raw_sha256": capture["raw_sha256"], "receipt_sha256": capture["source_receipt"]["receipt_sha256"],
            "omitted_dates": sorted(set(fred_row_dates("VXNCLS", start, end)) - dates)}
    return {**grid, "sha256": hashlib.sha256(canonical_json(grid)).hexdigest()}


def _vxn_omitted_rows(saved: dict, lost: set[str], declared_nulls: set[str], end: str) -> set[str]:
    receipt = saved["source_receipt"]
    if saved.get("source") != "fred" or not re.fullmatch(r"[0-9a-f]{64}", str(receipt.get("receipt_sha256", ""))):
        return set()
    if "vxn_source_grid" in saved:
        grid = saved["vxn_source_grid"]
        if not isinstance(grid, dict):
            return set()
        fields = {k: v for k, v in grid.items() if k != "sha256"}
        dates = fields.get("omitted_dates")
        if (fields.get("version") != 1 or fields.get("series_id") != "VXNCLS"
                or fields.get("raw_sha256") != saved["raw_sha256"] or fields.get("receipt_sha256") != receipt["receipt_sha256"]
                or not isinstance(fields.get("start"), str) or not isinstance(fields.get("end"), str)
                or not isinstance(dates, list) or not all(isinstance(d, str) for d in dates)
                or grid.get("sha256") != hashlib.sha256(canonical_json(fields)).hexdigest()):
            return set()
        candidates = {d for d in dates if fields["start"] < d < fields["end"]}
    else:
        candidates = VXN_LEGACY_OMISSIONS.get(saved["raw_sha256"], set())
    from .market_publications import option_days
    candidates = (candidates & (CBOE_RTH_CLOSED | option_days()) & lost) - declared_nulls
    if not candidates:
        return set()
    observed = {row["date"] for row in saved["observations"] if row["value"] is not None and row["date"] <= end}
    confirmed = set()
    for day in candidates:
        closed = date.fromisoformat(day)
        previous = closed - timedelta(days=3 if closed.weekday() == 0 else 1)
        following = closed + timedelta(days=3 if closed.weekday() == 4 else 1)
        if previous.isoformat() in observed and following.isoformat() in observed:
            confirmed.add(day)
    return confirmed


@lru_cache(maxsize=64)
def _federal_holiday_years(first_year: str, last_year: str) -> frozenset[str]:
    # Calendar rules are immutable within this process; source values/receipts
    # are never cached here. Rebuilding these rules per card is expensive.
    return frozenset(USFederalHolidayCalendar().holidays(first_year+'-01-01', last_year+'-12-31').strftime("%Y-%m-%d"))


@lru_cache(maxsize=256)
def _federal_holidays(start: str, end: str) -> frozenset[str]:
    return frozenset(day for day in _federal_holiday_years(start[:4], end[:4]) if start <= day <= end)


def _holiday_nulls(series_id: str, explicit_nulls: set[str], start: str, end: str) -> set[str]:
    if not explicit_nulls:
        return set()
    if series_id == "VXNCLS":
        # Historical explicit nulls retain their pre-2026 US session contract.
        # For newer years use Cboe's own table; unpublished dates stay unknown.
        historical = {d for d in explicit_nulls if d < "2026-01-01"}
        if historical:
            supported = calendar("US")
            first, last = supported.first_session.date().isoformat(), supported.last_session.date().isoformat()
            historical = {d for d in historical if first <= d <= last}
            if historical:
                historical -= set(sessions(min(historical), max(historical), "US"))
        from .market_publications import option_days
        return historical | (explicit_nulls & (CBOE_RTH_CLOSED | option_days()))
    if series_id in {"DFII10", "T10YIE", "DEXCHUS"}:
        holidays = _federal_holidays(start, end)
        # The Federal Reserve holiday list corroborates explicit source nulls;
        # it never deletes supplied values or implies a missing row is benign.
        # Good Friday is deliberately not a blanket H.15/H.10 holiday.
        return explicit_nulls & holidays
    # ICE does not share the US federal or exchange holiday calendar. Its null
    # observations remain unresolved unless a source-specific closure is known.
    return set()


def fred_coverage(saved: dict, start: str | None = None, end: str | None = None) -> dict[str, Any]:
    """Distinguish unavailable rows from documented source non-observations."""
    series_id = saved.get("subject")
    rows = saved.get("observations", [])
    start = start or (rows[0]["date"] if rows else None)
    end = end or (rows[-1]["date"] if rows else None)
    result: dict[str, Any] = {
        "status": "unknown_calendar", "complete": False, "calendar": f"FRED:{series_id}",
        "contract_version": "fred-vxn-verified-omissions-v2" if series_id == "VXNCLS" else CONTRACT_VERSION,
        "start": start, "end": end, "expected_start": start,
        "rows": 0, "expected_rows": None, "missing_rows": [], "missing_dates": [],
        "source_missing_dates": [], "scheduled_non_observation_dates": [], "unknown_missing_dates": [],
        "evidence_url": "https://fred.stlouisfed.org/series/" + str(series_id),
        "holiday_evidence_url": CBOE_HOLIDAYS_URL if series_id == "VXNCLS" else FED_HOLIDAYS_URL
        if series_id in {"DFII10", "T10YIE", "DEXCHUS"} else None,
        "reason": "缺少完整来源日期和缺失值证据，无法确认观察期数",
    }
    if series_id == "VXNCLS":
        result.update(scheduled_omitted_row_dates=[], omission_evidence_url=VXN_TABLE_URL)
    if series_id not in FRED_SERIES or not start or not end or start > end:
        return result
    receipt = saved.get("source_receipt", {})
    missing = saved.get("source_missing_dates")
    raw_sha = saved.get("raw_sha256")
    if (not isinstance(receipt, dict) or not isinstance(missing, list) or any(not isinstance(day, str) for day in missing)
            or receipt.get("series_id") != series_id or receipt.get("raw_sha256") != raw_sha
            or not isinstance(raw_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", raw_sha)):
        return result
    interval = [row for row in rows if start <= row["date"] <= end]
    present = {row["date"] for row in interval}
    explicit_nulls = {row["date"] for row in interval if row["value"] is None}
    declared_nulls = {day for day in missing if start <= day <= end}
    expected = set(fred_row_dates(series_id, start, end))
    result.update(rows=len(interval), expected_rows=len(expected), source_missing_dates=sorted(declared_nulls))
    lost = expected - present
    unexpected = present - expected
    confirmed = _holiday_nulls(series_id, explicit_nulls & declared_nulls, start, end)
    if series_id == "VXNCLS" and lost:
        omitted = _vxn_omitted_rows(saved, lost, declared_nulls, end)
        result.update(scheduled_omitted_row_dates=sorted(omitted), expected_rows=len(expected) - len(omitted))
        lost -= omitted
        confirmed |= omitted
    unknown = explicit_nulls - confirmed
    result.update(missing_rows=sorted(lost), unexpected_dates=sorted(unexpected),
                  scheduled_non_observation_dates=sorted(confirmed), unknown_missing_dates=sorted(unknown),
                  missing_dates=sorted(lost | unknown))
    if lost:
        result.update(status="incomplete_history", reason="来源日期网格缺少整行观察，不能压缩为连续期数")
    elif explicit_nulls != declared_nulls or unexpected:
        result.update(reason="保存的观察与来源缺失值清单或日期频率不一致")
    elif unknown:
        result.update(reason="来源明确缺值，但缺失原因未核验为例行休市，暂停跨缺口计算")
    else:
        result.update(status="available", complete=True, reason=None)
    return result


def fred_observation_change(saved: dict, periods: int, multiplier: float, unit: str) -> dict[str, Any]:
    """Count actual valid source observations while refusing hidden gaps."""
    rows = saved.get("observations", [])
    valid = [row for row in rows if row["value"] is not None]
    result: dict[str, Any] = {
        "value": None, "unit": unit, "periods": periods, "observations": min(len(valid), periods + 1),
        "start_date": None, "end_date": valid[-1]["date"] if valid else None,
        "status": "insufficient_history", "reason": f"需要{periods + 1}个有效来源观察", "missing_dates": [],
        "method": ("按来源实际有效观察计数；核对来源空值或已确认的休市省略行，异常缺口不压缩"
                   if saved.get("subject") == "VXNCLS" else "按来源实际有效观察计数；例行休市须有来源空值与节假日证据，异常缺口不压缩"),
    }
    if len(valid) < periods + 1:
        return result
    window = valid[-periods - 1:]
    start, end = window[0]["date"], window[-1]["date"]
    evidence = fred_coverage(saved, start, end)
    result.update(start_date=start, end_date=end, calendar_evidence=evidence,
                  missing_dates=evidence["missing_dates"], status=evidence["status"], reason=evidence["reason"])
    if evidence["complete"]:
        result["value"] = (window[-1]["value"] - window[0]["value"]) * multiplier
    return result
