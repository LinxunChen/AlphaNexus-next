"""Independent observation cards and their source evidence; never model inputs."""

import json
from datetime import date
from html import escape
from math import isfinite
from typing import Any

from .dxy_quote_calendar import DXY_CHANGE_POLICY
from .refresh_presentation import refresh_control, refresh_keys
from .score_usage import score_period
from .time_presentation import (
    MACRO_SOURCE_NAMES,
    beijing_time,
    current_metric_transport_failure,
    date_html,
    date_label,
    group_date,
    metric_update_state,
    shared_metric_state,
)

GROUPS = {
    "valuation": ("估值面", "▧"),
    "sentiment": ("情绪面", "♧"),
    "macro": ("宏观环境", "◴"),
}
AVAILABLE = {"current", "available", "normal", "ok", "complete"}
STATES = {
    "current": "可用", "available": "可用", "normal": "可用", "ok": "可用", "complete": "可用",
    "stale": "上次有效结果", "missing": "暂不可用", "unavailable": "暂不可用",
    "not_connected": "尚未接入", "insufficient_history": "历史不足", "incomplete_history": "历史存在缺口",
    "incomplete_window": "计算窗口缺行情",
    "unknown_window": "窗口待核验", "unverified": "待核验", "calendar_unavailable": "日历不可验证",
    "model_pending": "模型待研究", "not_applicable": "不适用", "no_completed_cycle": "暂无符合条件的周期",
    "degraded": "部分指标受限", "failed": "采集失败", "interrupted": "采集中断",
}


def e(value: Any) -> str:
    return escape(str(value), quote=True)


def asset_label(asset: dict[str, Any]) -> str:
    if asset["market"] == "CN":
        return asset.get("display_name") or f'{asset["name"]}（{asset["symbol"]}）'
    return asset["symbol"]


def status_label(status: str | None) -> str:
    return STATES.get(status or "missing", status or "暂不可用")


def number(value: Any, unit: str = "", *, signed: bool = False, key: str | None = None) -> str:
    if not isinstance(value, (int, float)) or not isfinite(value):
        return "暂不可用"
    digits = 6 if key == "TIINGO_USDCNY_DAILY" else 4 if unit in {"USD/CNY", "CNY/USD", "元/美元"} else 2
    value = 0.0 if round(value, digits) == 0 else value
    text = f"{value:+.{digits}f}" if signed else f"{value:.{digits}f}"
    if unit == "bp" or key == "TIINGO_USDCNY_DAILY":
        text = text.rstrip("0").rstrip(".")
    return text + ("%" if unit == "%" else f" {e(unit)}" if unit else "")


def change_summary(item: dict[str, Any], *, reference=None) -> str:
    change = item.get("change")
    if not change:
        return ""
    periods = change.get("periods", 20)
    label = ("日变化" if item.get("group") == "macro" else "较前期") if periods == 1 else f"近{periods}期"
    if item.get("key") == "DX-Y.NYB" and periods == 1:
        day = item.get("date")
        label = f"纽约 {date_label(day, reference)} · 日变动" if day else "纽约收盘日变动"
    if change.get("value") is None or change.get("status") not in AVAILABLE:
        missing_label = label if label.endswith(("变化", "变动")) else label + "变化"
        return f'<p class="metric-context">{e(missing_label)}：暂不可用</p>'
    return f'<p class="metric-context">{e(label)} <strong>{number(change["value"], change.get("unit", ""), signed=True, key=item.get("key"))}</strong></p>'


def render_metric_value(formatted: str, unit: str) -> str:
    """Keep the formatted reading intact while giving its unit less emphasis."""
    suffix = e(unit)
    if suffix and formatted.endswith(suffix):
        formatted = f'{formatted[:-len(suffix)]}<span class="metric-unit">{suffix}</span>'
    return f'<div class="metric-value">{formatted}</div>'


def percentile_summary(item: dict[str, Any]) -> str:
    years = str(item.get("percentile_years") or 5)
    percentile = (item.get("display_percentiles") or item.get("percentiles") or {}).get(years)
    if not percentile:
        return ""
    value = percentile.get("value")
    status = percentile.get("status")
    if value is None:
        return f'<p class="metric-context">{e(years)}年分位：{e(status_label(percentile.get("status")))}</p>'
    if not isinstance(value, (int, float)) or not isfinite(value) or not 0 <= value <= 100:
        return f'<p class="metric-context">{e(years)}年分位：待核验</p>'
    label = f"近{years}年历史分位"
    if status == "insufficient_history":
        label = "现有历史分位"
    elif status == "incomplete_history":
        label = f"近{years}年参考分位"
    elif status not in AVAILABLE:
        return f'<p class="metric-context">分位 {value:.1f}% · {e(status_label(status))}</p>'
    return f'''<div class="percentile"><p>{e(label)} <strong>{value:.1f}%</strong></p>
<svg class="percentile-bar" viewBox="0 0 104 8" preserveAspectRatio="none" role="img" aria-label="{e(label)} {value:.1f}%">
<rect class="percentile-track" x="2" y="2" width="100" height="4" rx="2"/>
<rect class="percentile-fill" x="2" y="2" width="{value:g}" height="4" rx="2"/><circle cx="{value + 2:g}" cy="4" r="2.4"/></svg>
</div>'''


def metric_heading(item: dict[str, Any], label: str, metadata: str) -> str:
    """Explain the measurement direction, without turning it into a score."""
    hint = {
        "ma60": "正值高于均线", "ma250": "正值高于均线", "drawdown_history": "越负离前高越远",
        "drawdown_previous": "上轮跌幅", "rsi14": "越高上涨动能越强", "VXNCLS": "越高波动越大",
        "DFII10": "走高通常压制估值", "T10YIE": "越高通胀预期越强",
        "BAMLH0A0HYM2": "越高信用担忧越强", "DX-Y.NYB": "越高美元越强",
        "DEXCHUS": "越高人民币越弱", "CFETS_USDCNY_1630": "越高人民币越弱", "TIINGO_USDCNY_DAILY": "越高人民币越弱",
    }.get(item["key"], "")
    if item.get("group") == "valuation":
        hint = "越高股息越厚" if "股息率" in item["label"] else "越低越便宜" if item["label"].startswith(("PE", "PB")) else ""
    reading = f'<span class="metric-reading">{e(hint)}</span>' if hint else ""
    layout = " has-asof" if metadata else ""
    return f'<header class="metric-heading{layout}"><h4>{e(label)} <span class="metric-info" aria-hidden="true">ⓘ</span></h4>{metadata}{reading}</header>'


def metric_disclosure(item: dict[str, Any], content: str, *, readings: str, reference=None,
                      shared_date=False, shared_state=False, asset=None) -> str:
    flag = metric_update_state(item, asset)
    label = item["label"]
    source = MACRO_SOURCE_NAMES.get(item.get("source") or "") if item.get("group") == "macro" else None
    gold_macro = item.get("group") == "macro" and (asset or {}).get("symbol") == "518850"
    if gold_macro and source and source not in label:
        label = f'{label} · {source}'
    control = refresh_control(refresh_keys([item], asset), label) if not shared_state else ""
    badge = f'<span class="metric-update"><span class="metric-flag">{e(flag)}</span></span>' if flag and not shared_state else ""
    day = item.get("date")
    accessible_name = f"{label}，{day or '暂无日期'}{f'，{flag}' if flag else ''}，日期、来源与说明"
    date = "" if shared_date and day else date_html(day, reference)
    if date and day and source and not gold_macro:
        date = f'{e(source)} {date}'
    metadata = f'<span class="metric-asof">{date}{badge}{control}</span>' if date or badge or control else ""
    content = f'<p>观察日期 {e(day or "未知")}</p>' + content
    # The native summary includes the readings so they remain in its accessible
    # name; the icon and the full summary share the same generous click target.
    return f'''<details class="metric-basis metric-note"><summary title="{e(accessible_name)}">
{metric_heading(item, label, metadata)}{readings}<span class="sr-only">查看指标说明</span></summary>
<div class="metric-notes">{content}</div></details>'''


def observation_notes(item: dict[str, Any], *, show_macro_readings=True) -> str:
    years = str(item.get("percentile_years") or 5)
    percentile = (item.get("display_percentiles") or item.get("percentiles") or {}).get(years) or {}
    archived_check = current_metric_transport_failure(item)
    value_state = item.get("freshness_status", item.get("status")) if archived_check else item.get("status")
    parts = [f'<p>{e(item.get("subject") or "对象待核验")} · {e(status_label(value_state))}</p>']
    if item.get("group") == "sentiment":
        parts.append(change_summary(item))
    if item.get("group") == "macro":
        changes = item.get("changes") or {"20": item.get("change") or {}}
        if show_macro_readings:
            windows = []
            for periods in (5, 20):
                change = changes.get(str(periods)) or {}
                value = number(change.get("value"), change.get("unit", ""), signed=True, key=item.get("key")) if change.get("status") in AVAILABLE else "暂不可用"
                window_reason = f'<p>{e(change["reason"])}</p>' if change.get("reason") else ""
                if change.get("method") == "calendar_endpoints":
                    inner_missing = [day for day in change["missing_dates"] if day not in change["missing_endpoint_dates"]]
                    if inner_missing:
                        window_reason += f'<p>区间内缺少日收盘：{e("、".join(inner_missing))}。</p>'
                windows.append(f'<div><span>近{periods}期</span><strong>{value}</strong><small>{e(change.get("start_date") or "起日待核验")} — {e(change.get("end_date") or "末日待核验")}</small>{window_reason}</div>')
            parts.append('<div class="macro-windows">' + "".join(windows) + '</div>')
        long_window = changes.get("20") or {}
        if long_window.get("calendar_policy") == DXY_CHANGE_POLICY:
            method = "Yahoo 通常不提供美国感恩节（每年11月第四个星期四）的美元指数日收盘。计算近5期和20期点差时跳过这一天。"
            excluded = long_window.get("excluded_dates") or []
            if excluded:
                affected = "5期和20期窗口均" if (changes.get("5") or {}).get("excluded_dates") else "仅20期窗口"
                method += f'本次{affected}跳过 {e("、".join(excluded))}。'
        elif item["key"] == "DEXCHUS":
            method = "美联储H.10记录纽约午间外汇买入价，按周公布上周的日观察值。本栏尚未接入北京时间16:30在岸收盘价。"
        elif item["key"] == "CFETS_USDCNY_1630":
            method = item["method"] + "近5期和20期采用同口径交易日记录，历史不足或缺日时暂不计算。"
        elif item["key"] == "TIINGO_USDCNY_DAILY":
            method = ("每 1 美元对应的人民币元数，数值越高表示人民币越弱。Tiingo 按 UTC 日期汇总外汇报价，采用当时收到的最新日线读数。"
                      "当日读数可随报价修订。近1期、5期和20期按同一来源的报价日计算，含周日开市后的报价。")
            if item.get("collected_at") and item.get("published_at"):
                method += f'本次收件 {beijing_time(item["collected_at"])}，入库 {beijing_time(item["published_at"])}。'
        elif long_window.get("method") == "calendar_endpoints":
            method = "5期和20期按美元指数来源日历确定起止日期，计算两个日收盘的点差。"
        else:
            method = "按来源有效数据日计算端点变化，非均线；缺失不填0。"
        parts.append(f'<p>{method}</p>')
        if show_macro_readings:
            parts.append(render_trend(item, inline=True))
    origin = "供应商预计算 · " + {"lixinger": "理杏仁", "futu": "富途"}.get(str(percentile.get("source")), "来源待核验") if percentile.get("method") == "provider_precomputed" else "本地复算"
    if percentile:
        parts.append(f'<p>{origin}</p>')
        if percentile.get("status") in {"insufficient_history", "incomplete_history"}:
            parts.append(f'<p>实际覆盖 {e(percentile.get("actual_start") or percentile.get("start") or "未知")} — {e(percentile.get("end") or "未知")}</p>')
        for field in ("reason", "selection_reason"):
            if percentile.get(field):
                parts.append(f'<p>{e(percentile[field])}</p>')
    for reason in (None if archived_check else item.get("reason"), (item.get("change") or {}).get("reason")):
        if reason:
            parts.append(f'<p>{e(reason)}</p>')
    if item.get("group") == "valuation":
        parts.append('<p>同一口径比较：PE/PB低表示相对便宜，股息率高表示相对价格的股息更多；仍需结合盈利、增长及分红持续性。</p>')
    source = source_link(item.get("source_url"), item.get("source") or "来源待核验")
    parts.append(f'<p>来源：{source}；完整覆盖与核对记录见下方「数据口径与来源」。</p>')
    run = item.get("collection_status") or {}
    if not archived_check and run.get("status") in {"failed", "interrupted"}:
        parts.append(f'<p>最近检查：{e(status_label(run["status"]))} · {e(run.get("reason") or "原因未记录")}</p>')
    checked = run.get("finished_at") or run.get("started_at")
    if checked and not archived_check:
        parts.append(f'<p>最后检查 {beijing_time(checked)}</p>')
    return "".join(parts)


def has_dollar_pair(item, asset):
    return item["key"] == "DX-Y.NYB" and (asset or {}).get("symbol") == "518850" and asset.get("ecb_dollar") is not None


def render_observation(item: dict[str, Any], *, reference=None, shared_date=False, shared_state=False, asset=None) -> str:
    if has_dollar_pair(item, asset):
        from .gold_dollar_presentation import render_dollar_card
        return render_dollar_card(item, asset["ecb_dollar"], reference=reference, asset=asset)
    value = number(item.get("value"), item.get("unit", ""), key=item.get("key"))
    display = item
    if item.get("group") == "macro":
        display = {**item, "change": (item.get("changes") or {}).get("1") or {"periods": 1, "value": None, "status": "missing"}}
    change = change_summary(display, reference=reference) if item.get("group") != "sentiment" else ""
    readings = f'<div class="metric-readings">{render_metric_value(value, item.get("unit", ""))}{percentile_summary(item)}{change}</div>'
    return f'''<article class="metric" data-dashboard-metric="{e(item["key"])}">
{metric_disclosure(item, observation_notes(item), readings=readings, reference=reference, shared_date=shared_date, shared_state=shared_state, asset=asset)}</article>'''


def render_dashboard_groups(asset: dict[str, Any]) -> str:
    groups = {}
    for key, (label, icon) in GROUPS.items():
        metrics = [item for item in asset.get("dashboard", []) if item.get("group") == key]
        if not metrics:
            continue
        hint = ""
        if asset["symbol"] == "QQQM":
            hint = {"valuation": "纳指100指数"}.get(key, "")
        group_metrics = [m for m in metrics if not has_dollar_pair(m, asset)]
        name_sources = len(group_metrics) != len(metrics)
        shared = group_date(group_metrics, asset, name_sources=name_sources)
        reference = (asset.get("market_timing") or {}).get("read_at") or (asset.get("quote") or {}).get("date")
        shared_state = not name_sources and shared_metric_state(metrics, asset) is not None
        cards = "".join(render_observation(item, reference=reference, shared_date=bool(shared),
                                         shared_state=shared_state, asset=asset) for item in metrics)
        columns = " two" if len(metrics) == 2 else " one" if len(metrics) == 1 else ""
        groups[key] = f'<section class="group {key}"><h3 class="group-heading"><span class="group-title"><span class="icon">{icon}</span> {label}{f" <small>{hint}</small>" if hint else ""}</span>{shared}</h3><div class="metrics{columns}">{cards}</div></section>'
    secondary = groups.get("valuation", "") + groups.get("sentiment", "")
    if "valuation" in groups and "sentiment" in groups:
        secondary = f'<div class="secondary-groups">{secondary}</div>'
    return secondary + groups.get("macro", "")


def description(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value) if value is not None else "待核验"


def source_link(url: str | None, label: str) -> str:
    if url and url.startswith(("https://", "http://")):
        return f'<a href="{e(url)}" target="_blank" rel="noreferrer">{e(label)} ↗</a>'
    return e(label)


def gap_description(missing: list[str]) -> str:
    if not missing:
        return "未记录缺失日期"
    dates = "、".join(missing[:20])
    suffix = "；其余日期见公开原始记录" if len(missing) > 20 else ""
    return f"缺失 {len(missing)} 个日期：{dates}{suffix}"


def render_percentile_details(item: dict[str, Any]) -> str:
    blocks = []
    for years, percentile in (item.get("percentiles") or {}).items():
        method = percentile.get("method")
        method_text = {
            "local_empirical": "本地经验分位：包含当前点，统计小于等于当前值的有效样本比例",
            "provider_precomputed": "供应商预计算分位；沿用供应商算法",
        }.get(method, method or "分位计算方法待核验")
        status = percentile.get("status")
        value = percentile.get("value")
        result = number(value, "%") if status in AVAILABLE and value is not None else status_label(status)
        partial = f'<p>现有样本位置 {number(value, "%")}；非完整{e(years)}年分位</p>' if value is not None and status in {"insufficient_history", "incomplete_history"} else ""
        actual = f'<p>实际覆盖 {e(percentile["actual_start"])} — {e(percentile.get("end") or "未知")}</p>' if percentile.get("actual_start") else ""
        blocks.append(f'''<div class="percentile-evidence"><h5>{e(years)}年分位：{e(result)}</h5>
<p>本地复算 · 含当前点，独立保留用于核对</p>
<p>{e(method_text)}</p><p>{e(percentile.get("start") or "起日未知")} — {e(percentile.get("end") or "末日未知")} · {e(percentile.get("samples", 0))} 个有效样本</p>
{actual}{partial}<p>{e(gap_description(percentile.get("missing_dates") or []))}</p>{f'<p class="metric-warning">{e(percentile["reason"])}</p>' if percentile.get("reason") else ''}</div>''')
    return '<div class="percentile-evidence-grid">' + "".join(blocks) + "</div>" if blocks else ""


def render_provider_percentiles(item: dict[str, Any]) -> str:
    blocks = []
    for years, percentile in (item.get("provider_percentiles") or {}).items():
        window = percentile.get("window")
        verification = percentile.get("verification") or {}
        verified = percentile.get("status") in {"available", "incomplete_history"} and verification.get("matched") is True
        comparison = f'<p>本地复算 {number((item.get("percentiles") or {}).get(years, {}).get("value"), "%")}；核对参考 {number(verification.get("reference_value"), "%")}；本地核对样本 {e(verification.get("reference_samples"))} 个。</p>' if verification else ""
        difference = f'<p>与本地含当日经验分位之差：{verification["local_difference_pp"]:+.4f} 个百分点。</p>' if verification.get("local_difference_pp") is not None else ""
        chosen = "主卡采用供应商预计算，本地经验分位另列核对。" if verified else "不替代本地经验分位。"
        blocks.append(f'''<div class="percentile-evidence"><h5>供应商预计算分位 · 标称{e(years)}年</h5>
<p>原始统计值 {number(percentile.get("value"), "%")} · {e(status_label(percentile.get("status")))}</p>
<p>来源：{e(description(percentile.get("source") or item.get("source")))}</p>
<p>观察日：{e(percentile.get("date") or "未知")}；指标：{e(percentile.get("metric") or "未知")}；来源原始{e("百分数" if percentile.get("raw_unit") == "percent" else "比例")}：{e(percentile.get("raw_value"))}。</p>
<p>供应商窗口：{e(description(window)) if window is not None else "未提供"}</p>
<p>{e(percentile.get("reason") or "本次同源、同日期、同口径窗口核对通过")}</p>
{comparison}{difference}<p>{e(percentile.get("sample_count_note") or "供应商未返回实际样本数；不从字段名称推断覆盖。")}</p>
<p>{e(verification.get("method") or "")}</p><p>{chosen}</p></div>''')
    return '<div class="percentile-evidence-grid">' + "".join(blocks) + "</div>" if blocks else ""


def render_trend(item: dict[str, Any], *, inline: bool = False) -> str:
    rows = item.get("trend") or []
    if not rows:
        return ""
    table = "".join(f'<tr><td>{e(row["date"])}</td><td>{number(row.get("value"), item.get("unit", ""), key=item.get("key"))}</td></tr>' for row in rows)
    chart = ""
    try:
        days = [date.fromisoformat(row["date"]).toordinal() for row in rows]
        values = [row["value"] for row in rows if isinstance(row.get("value"), (int, float)) and isfinite(row["value"])]
        if values and days:
            low, high = min(values), max(values)
            span = high - low or 1.0
            elapsed = days[-1] - days[0] or 1
            missing = [date.fromisoformat(day).toordinal() for day in (item.get("coverage") or {}).get("missing_dates", [])]
            segments: list[list[str]] = [[]]
            for index, (row, day) in enumerate(zip(rows, days, strict=True)):
                value = row.get("value")
                if index and any(days[index - 1] < gap < day for gap in missing):
                    segments.append([])
                if not isinstance(value, (int, float)) or not isfinite(value):
                    segments.append([])
                    continue
                x = 8 + 304 * (day - days[0]) / elapsed
                y = 48 - 40 * (value - low) / span
                segments[-1].append(f"{x:.2f},{y:.2f}")
            lines = "".join(f'<polyline points="{" ".join(segment)}"/>' for segment in segments if len(segment) > 1)
            chart = f'<svg class="observation-trend" viewBox="0 0 320 56" role="img" aria-label="{e(item["label"])}近期观察趋势；按实际日期间隔，缺口不连线">{lines}</svg>'
    except (ValueError, TypeError):
        # The readable source table remains available if dates cannot be plotted.
        pass
    caption = f'<p>横轴为实际观察日期；单位 {e(item.get("unit", ""))}。来源缺口不补值。</p>'
    numbers = f'<div class="observation-table"><table><thead><tr><th>观察日期</th><th>数值</th></tr></thead><tbody>{table}</tbody></table></div>'
    if inline:
        return f'{chart}{caption}<details class="observation-history"><summary>近期数值（{len(rows)}期）</summary>{numbers}</details>'
    return f'<details class="observation-history"><summary>近期观察趋势与数值（{len(rows)}期）</summary>{chart}{caption}{numbers}</details>'


def render_dashboard_sources(asset: dict[str, Any]) -> str:
    blocks = []
    for item in asset.get("dashboard", []):
        coverage = item.get("coverage") or {}
        coverage_note = f'{coverage.get("start") or "未知"} — {coverage.get("end") or "未知"} · {coverage.get("rows", 0)} 条；{gap_description(coverage.get("missing_dates") or [])}'
        source = source_link(item.get("source_url"), item.get("source") or "来源待核验")
        definition = source_link(item.get("definition_url"), "指标定义")
        run = item.get("collection_status") or {}
        archived_check = current_metric_transport_failure(item)
        value_state = item.get("freshness_status", item.get("status")) if archived_check else item.get("status")
        check_reason = f'；{e(run["reason"])}' if archived_check and run.get("reason") else ""
        check_note = f'<dt>最后检查</dt><dd>{beijing_time(run.get("finished_at") or run.get("started_at"))} · {e(status_label(run.get("status")))}；目标 {e(run.get("target") or "未知")}；尝试 {e(run.get("attempts", 0))} 次{check_reason}</dd>' if run else '<dt>最后检查</dt><dd>尚无检查记录</dd>'
        change = item.get("change")
        change_note = ""
        if change:
            basis = change.get("reason") or ("按美元指数报价日两端的收盘值计算。" if change.get("calendar_policy") == DXY_CHANGE_POLICY
                                             else "按美元指数来源日历两端的收盘值计算。" if change.get("method") == "calendar_endpoints"
                                             else "按来源有效观察计算，非自然日或ETF交易日。")
            change_note = f'<dt>变化口径</dt><dd>{e(change.get("periods", 20))}期 · {e(change.get("start_date") or "起日待核验")} — {e(change.get("end_date") or "末日待核验")} · {number(change.get("value"), change.get("unit", ""), signed=True, key=item.get("key"))}；{e(status_label(change.get("status")))}。{e(basis)}</dd>'
        content = f'''<dl class="provenance"><dt>对象与观察</dt><dd>{e(item.get("subject", "对象待核验"))} · {e(item.get("date") or "尚无数据日期")} · {number(item.get("value"), item.get("unit", ""), key=item.get("key"))}</dd>
<dt>显示资格</dt><dd>{e(status_label(value_state))}{f'；{e(item["reason"])}' if item.get("reason") and not archived_check else ''}</dd>
<dt>来源及定义</dt><dd>{source} · {e(item.get("source_version") or "版本待核验")} · {definition}</dd>
<dt>计算口径</dt><dd>{e(description(item.get("method")))}</dd><dt>历史覆盖</dt><dd>{e(coverage_note)}</dd>
<dt>来源原始点位</dt><dd>{number(item.get("raw_value"), item.get("raw_unit", ""), key=item.get("key"))}</dd>
<dt>历史可见性</dt><dd>当前来源修订版本；历史PIT未验证</dd>
{change_note}<dt>来源可用时间</dt><dd>{e(item.get("source_available_at") or "未知；不以采集时间替代")}</dd>
<dt>采集时间</dt><dd>{beijing_time(item.get("collected_at"))}</dd>{check_note}<dt>数据修订</dt><dd>{e(item.get("revision") or "尚无修订记录")}</dd>
<dt>来源使用条件</dt><dd>{e(description(item.get("terms")))}</dd></dl>'''
        vendor = item.get("vendor_details")
        retained = item.get("retained_statistics")
        if retained:
            times = "；".join(f'{e(y)}年统计取得于 {beijing_time(v["collected_at"])}' for y, v in retained.get("evidence", {}).items())
            content += f'<p>供应商分位沿用同观察日已核验结果；{times}。{e(retained.get("reason"))}</p>'
        if isinstance(vendor, dict):
            content += "".join(f"<p>{e(k)}：{e(v)}</p>" for k, v in vendor.items())
        operating = item.get("operating_details")
        if operating:
            content += '<details><summary>经营与每股净资产依据</summary><pre class="operating-evidence">' + e(json.dumps(operating, ensure_ascii=False, indent=2)) + '</pre></details>'
        blocks.append(f'<details class="source-item" id="source-{e(asset["symbol"])}-{e(item["key"])}"><summary>{e(item["label"])} <span>{e(status_label(value_state))} · {date_html(item.get("date"), (asset.get("market_timing") or {}).get("read_at"))}</span></summary>{content}{render_percentile_details(item)}{render_provider_percentiles(item)}{render_trend(item)}</details>')
    return '<div class="dashboard-sources">' + "".join(blocks) + "</div>" if blocks else ""


def model_eligibility(asset: dict[str, Any]) -> str:
    qualification = asset.get("model_input_qualification") or {}
    score = asset.get("score") or {}
    status = qualification.get("status") if isinstance(qualification, dict) else qualification
    if not status:
        status = "model_pending" if score.get("qualification") is None and score.get("value") is None else score.get("status")
    if status == "model_pending":
        return "模型待研究；尚无模型输入合同，不影响仪表盘使用。"
    day = qualification.get("date") if isinstance(qualification, dict) else score.get("date")
    reason = qualification.get("reason") if isinstance(qualification, dict) else score.get("reason")
    if status == "current":
        label = score_period(asset) if score.get("value") is not None else "当期输入可用"
    elif status == "stale":
        label = score_period(asset) if score.get("value") is not None else "当期输入未通过；保留上次量化评分"
    else:
        label = "当期模型输入未通过"
    return f'{label}{f" · 量化评分日期 {date_label(day, (asset.get("market_timing") or {}).get("read_at"))}" if day else ""}{f"；{reason}" if reason else ""}。研究资格另行判断。'


def render_metric_overview(asset: dict[str, Any]) -> str:
    blocks = []
    for item in asset.get("technical", []) + asset.get("dashboard", []):
        technical = item in asset.get("technical", [])
        coverage = asset.get("coverage") if technical else item.get("coverage")
        coverage = coverage or {}
        span = f'{coverage.get("start") or "未知"} — {coverage.get("end") or "未知"}'
        missing = coverage.get("missing_dates", coverage.get("missing_sessions", [])) or []
        source = asset.get("source") if technical else item.get("source")
        subject = item.get("subject") or asset_label(asset)
        if subject == asset["symbol"]:
            subject = asset_label(asset)
        context = []
        for years, percentile in (item.get("display_percentiles") or item.get("percentiles") or {}).items():
            origin = "供应商预计算" if percentile.get("method") == "provider_precomputed" else "本地复算"
            context.append(f'{years}年分位：{status_label(percentile.get("status"))} · {origin}')
        if item.get("change"):
            change = item["change"]
            context.append(f'{change.get("periods", 20)}期变化：{status_label(change.get("status"))}')
        context_note = f'<p>{e("；".join(context))}</p>' if context else ""
        blocks.append(f'''<article class="overview-indicator"><div><h4>{e(item["label"])}</h4><p>{e(subject)}</p></div>
<div><span class="overview-label">显示资格</span><p>{e(status_label(item.get("status")))}</p>{context_note}</div>
<div><span class="overview-label">观察日期</span><p>{date_html(item.get("date"), (asset.get("market_timing") or {}).get("read_at"))}</p></div>
<div><span class="overview-label">来源与覆盖</span><p>{e(source or "来源待接入")}</p><p>{e(span)} · {e(coverage.get("rows", 0))} 条 · 缺失 {len(missing)} 个日期</p></div></article>''')
    return '<div class="overview-indicators">' + "".join(blocks) + "</div>" if blocks else ""
