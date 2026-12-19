"""Two independently dated dollar readings on the gold dashboard."""

from datetime import date
from math import isfinite

from .dashboard_presentation import AVAILABLE, e, number, observation_notes, source_link
from .gold_dollar_basket_ecb import ECB_HIST
from .refresh_presentation import refresh_control, refresh_keys
from .source_calendars import dxy_expected_day
from .time_presentation import beijing_time, date_html, metric_update_state


def _observations(rows):
    values = {}
    for row in rows or ():
        try:
            day = date.fromisoformat(row["date"])
        except (KeyError, TypeError, ValueError):
            continue
        v = row.get("value")
        values[day] = v if isinstance(v, (int, float)) and isfinite(v) else None
    return values


def _trend(ice, basket):
    ice_points = _observations(ice.get("trend"))
    ecb_points = _observations(basket.get("trend"))
    if ice_points:
        first, last = min(ice_points), max(ice_points)
        for day in _observations({"date": d} for d in (ice.get("coverage") or {}).get("missing_dates", ())):
            if first <= day <= last:
                ice_points.setdefault(day, None)
    # Yahoo includes empty weekend bars. Only a missing expected close breaks the line.
    ice_points = {day: v for day, v in ice_points.items() if v is not None or dxy_expected_day(day)}
    dates = sorted(ice_points.keys() | ecb_points.keys())
    values = [v for series in (ice_points, ecb_points) for v in series.values() if v is not None]
    if not dates:
        return '<p>暂无可核对的历史点位。</p>'
    chart = ""
    if values:
        low, high = min(values), max(values)
        if low == high:
            low, high = low - 0.5, high + 0.5
        elapsed = (dates[-1] - dates[0]).days
        traces = []
        for key, points in (("ice", ice_points), ("ecb", ecb_points)):
            segments: list[list] = [[]]
            for day, v in sorted(points.items()):
                if v is None:
                    segments.append([])
                    continue
                x = 42 + 269 * (day - dates[0]).days / elapsed if elapsed else 176
                y = 92 - 78 * (v - low) / (high - low)
                segments[-1].append((x, y))
            trace = []
            for seg in segments:
                if len(seg) == 1:
                    trace.append(f'<circle cx="{seg[0][0]:.2f}" cy="{seg[0][1]:.2f}" r="2"/>')
                elif seg:
                    coords = " ".join(f'{x:.2f},{y:.2f}' for x, y in seg)
                    trace.append(f'<polyline points="{coords}"/>')
            traces.append(f'<g class="dollar-series {key}">{"".join(trace)}</g>')
        chart = f'''<svg class="dollar-chart" viewBox="0 0 320 116" role="img" aria-label="ICE 纽约收盘和 ECB 六币种合成的美元指数点位，按实际日期绘制，缺口断开">
<path class="dollar-grid" d="M42 14h269 M42 92h269"/>
<text x="36" y="17" text-anchor="end">{high:.2f}</text><text x="36" y="95" text-anchor="end">{low:.2f}</text>
<text x="42" y="111">{dates[0]}</text><text x="311" y="111" text-anchor="end">{dates[-1]}</text>
{"".join(traces)}</svg>'''
    def cell(points, day):
        if day not in points:
            return "—"
        v = points[day]
        return "缺数" if v is None else number(v)
    rows = "".join(f'<tr><td>{day}</td><td>{cell(ice_points, day)}</td><td>{cell(ecb_points, day)}</td></tr>'
                   for day in reversed(dates))
    return f'''<div class="dollar-legend" aria-label="点位走势图例"><span class="ice">ICE 纽约收盘</span><span class="ecb">ECB 六币种合成</span></div>
{chart}<details class="observation-history"><summary>查看逐日点位</summary><div class="observation-table">
<table><thead><tr><th>观察日期</th><th>ICE（点）</th><th>ECB（点）</th></tr></thead><tbody>{rows}</tbody></table>
</div><p>缺数表示该来源缺少当日读数。横线表示该日期没有列入该来源的观察序列。</p></details>'''


def _window_cell(change):
    v = number(change.get("value"), "点", signed=True) if change.get("status") in AVAILABLE else "暂不可用"
    start, end = change.get("start_date"), change.get("end_date")
    dates = f'<small><time datetime="{e(start)}">{e(start)}</time> 至 <time datetime="{e(end)}">{e(end)}</time></small>' if start and end else ""
    reason = f'<small>{e(change["reason"])}</small>' if change.get("reason") else ""
    missing = [d for d in change.get("missing_dates", ()) if d not in (change.get("missing_endpoint_dates") or [])]
    if missing:
        reason += f'<small>区间内缺数 {e("、".join(missing))}</small>'
    return f'<td>{v}{dates}{reason}</td>'


def _quote(key, label, value, day, reference, *, control="", flag=""):
    badge = f'<span class="metric-flag">{e(flag)}</span>' if flag else ""
    reading = number(value, "点").replace(" 点", ' <small>点</small>')
    return f'''<div class="dollar-quote {key}">
<div class="dollar-market">{label}{control}</div>
<div class="dollar-readout"><strong>{reading}</strong> <span>{date_html(day, reference)}</span>{badge}</div></div>'''


def render_dollar_card(ice, basket, *, reference, asset):
    ice_quote = _quote("ice", "ICE 纽约收盘", ice.get("value"), ice.get("date"), reference,
                       control=refresh_control(refresh_keys([ice], asset), "ICE 纽约收盘（Yahoo）"),
                       flag=metric_update_state(ice, asset))
    ecb_quote = _quote("ecb", "ECB 六币种合成", basket.get("level"), basket.get("date"), reference)
    windows = []
    for key, label in (("1", "日变动"), ("5", "近5期"), ("20", "近20期")):
        cells = [_window_cell((item.get("changes") or {}).get(key) or {}) for item in (ice, basket)]
        windows.append(f'<tr><th>{label}</th>{"".join(cells)}</tr>')
    total = number(basket.get("change_percent"), "%", signed=True)
    start, end = basket.get("start_date"), basket.get("date")
    period = f'（{e(start)} 至 {e(end)}）' if start and end else ""
    ecb_source = source_link(ECB_HIST, "欧洲央行参考汇率")
    received = f'<p>收件 {beijing_time(basket["received_at"])}</p>' if basket.get("received_at") else ""
    return f'''<article class="metric" data-dashboard-metric="{e(ice["key"])}">
<details class="metric-basis metric-note"><summary title="美元指数，查看两种口径的走势、日期和来源">
<header class="metric-heading"><h4>美元指数 <span class="metric-info" aria-hidden="true">ⓘ</span></h4></header>
<div class="dollar-quotes">{ice_quote}{ecb_quote}</div></summary>
<div class="metric-notes">{_trend(ice, basket)}
<table class="dollar-windows"><thead><tr><th>点位变化</th><th>ICE 纽约收盘</th><th>ECB 六币种合成</th></tr></thead>
<tbody>{"".join(windows)}</tbody></table>
<p>ECB 近60个中国交易日累计涨跌 <strong>{total}</strong>{period}。黄金评分使用这段区间的对数变化。</p>
<details class="observation-history"><summary>数据来源与计算口径</summary>
<h5>ICE 纽约收盘 · Yahoo</h5>{observation_notes(ice, show_macro_readings=False)}
<h5>ECB 六币种合成 · 欧洲央行参考汇率</h5><p>按本次收到的{ecb_source}，用六种货币的汇率复算美元篮子点位。两条线对应各自市场的观察时点。</p>{received}
</details></div></details></article>'''
