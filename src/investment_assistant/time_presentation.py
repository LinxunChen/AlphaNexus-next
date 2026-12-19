"""Read-only date labels. Observation dates and collection times stay distinct."""

from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from .asset_catalog import DATASETS
from .refresh_presentation import refresh_control, refresh_keys


def date_label(day: str | None, reference: str | None = None) -> str:
    if not day:
        return "暂无日期"
    return day[5:] if reference and day[:4] == reference[:4] else day


def date_html(day: str | None, reference: str | None = None) -> str:
    if not day:
        return "暂无日期"
    return f'<time datetime="{escape(day)}" title="{escape(day)}">{escape(date_label(day, reference))}</time>'


def beijing_time(value: str | None, *, markup: bool = True) -> str:
    if not value:
        return "未知"
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            return (escape(value) if markup else value) + "（时区待核验）"
        label = instant.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
        return f'<time datetime="{escape(value)}">{label}（北京时间）</time>' if markup else label + '（北京时间）'
    except ValueError:
        return escape(value) if markup else value


def update_label(day: str | None, asset: dict) -> str:
    """Closed-but-not-due is waiting; missing the existing due target is late."""
    clock = asset.get("market_timing") or {}
    if clock.get("status") == "unavailable":
        return "更新时点待核验"
    if not day:
        return "暂无数据"
    expected, closed = clock.get("expected_session"), clock.get("closed_session")
    if expected and day < expected:
        return "更新延迟"
    if closed and day < closed:
        return "待更新"
    return ""


MACRO_SOURCE_NAMES = {
    "us-treasury": "美国财政部", "fred": "FRED", "yahoo-chart": "Yahoo",
    "tiingo-fx": "Tiingo", "cfets": "中国外汇交易中心",
}


def group_date(metrics: list[dict], asset: dict, *, name_sources=False) -> str:
    dates = {item.get("date") for item in metrics}
    reference = (asset.get("market_timing") or {}).get("read_at") or (asset.get("quote") or {}).get("date")
    if name_sources or len(dates) != 1 or not all(dates):
        if not metrics or any(item.get("group") != "macro" for item in metrics):
            return ""
        # Summarize only when each adopted feed identifies one unambiguous observation day.
        # An undated reading keeps its own missing-date label on its card.
        by_source: dict[str, str] = {}
        by_day: dict[str, list[str]] = {}
        for item in metrics:
            day = item.get("date")
            if not day:
                continue
            name = MACRO_SOURCE_NAMES.get(item.get("source") or "")
            if not name or by_source.get(name, day) != day:
                return ""
            if name not in by_source:
                by_source[name] = day
                by_day.setdefault(day, []).append(name)
        if not by_day:
            return ""
        parts = [f'<span>{escape("、".join(names))} {date_html(day, reference)}</span>'
                 for day, names in by_day.items()]
        return '<span class="group-date">' + ' · '.join(parts) + '</span>'
    day = next(iter(dates))
    state = shared_metric_state(metrics, asset)
    control = refresh_control(refresh_keys(metrics, asset), "本组数据") if state is not None else ""
    label = f'<span class="metric-update"><span class="metric-flag">{escape(state)}</span></span>' if state else ""
    return f'<span class="group-date">截至 {date_html(day, reference)}{label}{control}</span>'


def current_metric_transport_failure(item: dict) -> bool:
    run = item.get("collection_status") or {}
    day = item.get("date")
    return bool(day and item.get("value") is not None and run.get("status") == "failed"
                and item.get("status") in {"current", "stale"}
                and item.get("freshness_status", item.get("status")) == "current"
                and ((item.get("freshness") or {}).get("raw_market_current") or day == run.get("target"))
                and run.get("failure_classification") in {"transport", "rate_limit", "source_cooldown"})


def metric_update_state(item: dict, asset: dict | None = None) -> str:
    """Describe the saved qualification; never infer expiry from an ETF date."""
    status = str(item.get("status") or "")
    contract = DATASETS.get(str(item.get("key") or ""), {})
    check = str((item.get("collection_status") or {}).get("status") or "")
    check_label = {"failed": "最近检查失败", "interrupted": "最近检查中断"}.get(check, "")
    if (asset and (asset.get("market_timing") or {}).get("status") == "unavailable"
            and contract.get("market", asset.get("market")) == asset.get("market")
            and contract.get("calendar") not in {"US_FED", "ICE_DXY_WEEKDAYS", "TIINGO_FX_DAILY"}
            and status in {"current", "available", "normal", "ok", "complete", "stale"}):
        return "更新待核验"
    if current_metric_transport_failure(item):
        return ""
    # A failed collection projects retained values as stale, even when the last
    # source observation was current. It is not proof of a publication delay.
    if status == "stale" and check_label:
        return {"stale": "更新延迟", "calendar_unavailable": "更新待核验"}.get(
            str(item.get("freshness_status") or ""), check_label)
    if status in {"current", "available", "normal", "ok", "complete"}:
        if not item.get("date"):
            return "更新待核验"
        if (not check_label and item.get("key") == "DX-Y.NYB"
                and (item.get("freshness") or {}).get("publication_state") == "scheduled_wait"):
            return "等待当期日线"
        if (not check_label and item.get("key") == "TIINGO_USDCNY_DAILY"
                and (item.get("freshness") or {}).get("publication_state") == "scheduled_wait"):
            return "等待当期报价"
        return check_label
    if item.get("price_basis") == "forward_adjusted" and asset:
        if status == "unavailable" and asset.get("data_status") == "revision_blocked":
            return "复权行情待核验"
        gaps = (asset.get("coverage") or {}).get("missing_sessions") or []
        if (gaps and status == "incomplete_history") or (len(gaps) == 1 and status == "incomplete_window"):
            return f"缺 {len(gaps)} 个交易日行情"
    return {
        "stale": "更新延迟", "missing": "暂不可用", "unavailable": "暂不可用",
        "not_connected": "尚未接入", "insufficient_history": "历史不足",
        "incomplete_history": "历史存在缺口", "incomplete_window": "计算窗口缺行情", "unknown_window": "窗口待核验",
        "unverified": "待核验", "not_applicable": "不适用",
        "no_completed_cycle": "暂无符合条件的周期", "failed": "采集失败",
        "interrupted": "采集中断",
    }.get(status, "更新待核验")


def shared_metric_state(metrics: list[dict], asset: dict | None = None) -> str | None:
    """None means keep each warning local; an empty string is shared normality."""
    dates = {item.get("date") for item in metrics}
    states = {metric_update_state(item, asset) for item in metrics}
    if len(dates) == 1 and all(dates) and len(states) == 1:
        return next(iter(states))
    return None
