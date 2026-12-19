"""L04: account-backed curves and three separate, comparable result summaries."""

import json
from datetime import date, timedelta
from html import escape
from math import ceil, floor, log10
from urllib.parse import urlencode

from .score_promotion_display import approved_score
from .time_presentation import date_html, update_label
from .tracking_statistics import interval_calmar, interval_sharpe

LABELS = {"model": "模型策略", "fixed75": "固定75/25", "hold100": "100%持有"}
COLORS = {"model": "#137c70", "fixed75": "#c96b14", "hold100": "#7851a9"}
LABEL_COLORS = COLORS


def record_label(kind):
    if kind.startswith("controlled"):
        return "受控历史重建" if kind == "controlled_history" else "受控观察"
    return {"account_handoff": "起始余额", "offline_valuation": "离线估值", "historical_rebuild": "事后历史重建", "late_observation": "迟到观察"}.get(kind, "实际观察")


def render_tracking(asset, *, view="QQQM", window="all", friction="0", embedded=False):
    tracking = asset["tracking"]
    if tracking["status"] != "active":
        if embedded:
            return '<section class="tracking"><div class="tracking-heading"><h3>策略跟踪</h3></div><div class="empty"><strong>模拟未启动</strong><p>尚无当前研究参考的已初始化账户及效果曲线。</p></div></section>'
        return '<section class="panel tracking"><h3>效果跟踪</h3><div class="empty"><strong>模拟未启动</strong><p>尚无已初始化账户及效果曲线。</p></div></section>'
    prior = tracking.get("previous_strategy")
    selected = view
    if prior and view in ("prior", "QQQ"):
        tracking = prior
    condition = next((r for r in tracking["research_views"] if r["symbol"] == view), tracking)
    symbol = condition["symbol"]
    window = "year" if window == "year" else "all"
    rebase = window == "year" or bool(condition.get("parent_tracking_id") and condition.get("history_source") != "tiingo")
    nav_label = "区间净值" if rebase else "累计净值"
    try:
        cost = float(friction)
    except ValueError:
        cost = -1

    def url(**changes):
        return "/?" + escape(
            urlencode(
                {"asset": asset["symbol"], "range": window, "friction": f"{cost:g}", "tracking_view": "prior" if selected == "prior" else symbol, **changes}
            ),
            quote=True,
        )

    switch_symbol = "QQQ" if symbol == "QQQM" else "QQQM"
    switch_label = "QQQ 长历史研究" if symbol == "QQQM" else "返回 QQQM 跟踪"
    research_link = f'<a class="research-link" href="{url(tracking_view=switch_symbol)}">{switch_label} <span aria-hidden="true">›</span></a>' if tracking.get("research_views") else ""
    version_link = ""
    if prior:
        action, label = ("current", "当前离线模拟") if selected == "prior" else ("prior", "此前跟踪版本")
        version_link = f'<a class="research-link" href="{url(tracking_view=action)}">{label}</a>'
    heading = '策略跟踪' if embedded else '效果跟踪'
    if prior and selected == "prior":
        heading += " · 此前版本"
    elif tracking.get("settlement_policy"):
        heading += " · 离线模拟"
    show_research_link = not embedded or tracking.get("history_source") == "tiingo"
    header = f'<div class="tracking-heading"><h3>{heading}{" · QQQ" if symbol == "QQQ" else ""}</h3>{version_link}{research_link if show_research_link else ""}</div>'
    if tracking.get('stage') == 'research_observation_unqualified':
        header = header.replace('<h3>', '<h3 title="研究观察，未通过正式准入">').replace('</h3>', ' · 研究观察</h3>')
    ranges = "".join(
        f'<a href="{url(range=key)}" aria-current="{"true" if key == window else "false"}">{label}</a>'
        for key, label in (("all", "全部期间"), ("year", "近1年"))
    )
    fees = "".join(
        f'<option value="{f:g}"{" selected" if f == cost else ""}>单边摩擦 {f * 100:g}%</option>'
        for f in (0.0, 0.0005, 0.001)
    )
    if cost not in (0.0, 0.0005, 0.001):
        fees = '<option selected disabled>未计算费用</option>' + fees
    fee_form = f'<form class="tracking-controls" method="get" data-tracking-fee><input type="hidden" name="asset" value="{escape(asset["symbol"])}"><input type="hidden" name="range" value="{window}"><input type="hidden" name="tracking_view" value="{"prior" if selected == "prior" else symbol}"><label><span class="sr-only">模拟摩擦</span><select name="friction" aria-label="模拟摩擦">{fees}</select></label><button type="submit" class="fee-submit">查看</button></form>'
    form = f'<div class="tracking-toolbar"><nav class="tracking-range" aria-label="效果图显示范围">{ranges}</nav>{"" if embedded else fee_form}</div>'
    scenarios = [r for r in condition["scenarios"] if r["friction"] == cost]
    if len(scenarios) != 3:
        return f'<section class="panel tracking">{header}{form}<p class="tracking-switch-status" role="status" aria-live="polite"></p><p class="notice" data-tracking-unavailable>该费用方案未计算，暂不可用。</p></section>'
    # A catch-up valuation for a session already closed when this version was
    # enabled contributes only to the opening balance of forward tracking.
    anchor = (asset.get('score_evidence_scope') or {}).get('account_anchor')
    if anchor and condition is tracking and anchor > tracking['boundary']:
        scenarios = [{**r, 'points': [{**p, 'phase': 'historical', 'scope_opening_mark': True}
                      if p['phase'] == 'simulated' and p['date'] <= anchor else p
                      for p in r['points']]} for r in scenarios]
    full_points = scenarios[0]["points"]
    cutoff = date.fromisoformat(full_points[-1]["date"]) - timedelta(days=365)
    visible = {
        r["strategy"]: [p for p in r["points"] if window == "all" or date.fromisoformat(p["date"]) >= cutoff]
        for r in scenarios
    }
    # Only the selected window of the displayed series receives a verified mark.
    # Account rows, execution cash flows and historical decision NAV stay immutable.
    supplements = {}
    for row in condition.get('later_valuations', ()):
        if row['friction'] == cost and row.get('statistics_eligible') is True:
            key = (row['strategy'], row['date'])
            supplements[key] = None if key in supplements else row
    supplemented: dict[str, list[str]] = {}
    for strategy, points in visible.items():
        for i, point in enumerate(points):
            if point['nav'] is None:
                mark = supplements.get((strategy, point['date']))
                if mark:
                    points[i] = {**point, 'nav': mark['valuation']}
                    supplemented.setdefault(point['date'], []).append(strategy)
    sharpes = {
        strategy: interval_sharpe(
            points, visible["fixed75"], market=condition.get("market", asset.get("market")),
            initial_capital=None if rebase else condition["initial_capital"],
        )
        for strategy, points in visible.items()
    }
    calmars = {
        strategy: interval_calmar(
            points, market=condition.get("market", asset.get("market")),
            initial_capital=None if rebase else condition["initial_capital"],
        )
        for strategy, points in visible.items()
    }
    if rebase:
        # Rebase only the display, keeping every strategy on the same dates.
        # An invalid first close cannot be replaced with a later starting value.
        for strategy, points in visible.items():
            base = points[0]["nav"]
            visible[strategy] = [
                {**point, "nav": point["nav"] / base * 100
                 if point["nav"] is not None and base is not None and base > 0 else None}
                for point in points
            ]
    dates = [p["date"] for p in visible["model"]]
    values = [p["nav"] for points in visible.values() for p in points if p["nav"] is not None]
    low, high = min(values or [100.0]), max(values or [100.0])
    span = max(high - low, 1.0)
    # Round the axis to readable ticks, retaining the same scale for all curves.
    raw_step = span / 4
    power = 10 ** floor(log10(raw_step))
    step = next(s for s in (1.0, 2.0, 5.0, 10.0) if s * power >= raw_step) * power
    lo = floor((low - span * 0.04) / (step / 2)) * (step / 2)
    hi = ceil((high + span * 0.04) / (step / 2)) * (step / 2)

    def x(i):
        return 48 + 502 * i / max(1, len(dates) - 1)

    plot_extra = 44 if embedded else 0

    def y(v):
        return 148 + plot_extra - (118 + plot_extra) * (v - lo) / (hi - lo)

    ticks = [ceil(lo / step) * step + step * i for i in range(floor(hi / step) - ceil(lo / step) + 1)]
    grid = "".join(
        f'<line x1="48" x2="550" y1="{y(v):.2f}" y2="{y(v):.2f}" class="chart-grid"/><text x="39" y="{y(v) + 4:.2f}" text-anchor="end">{v:g}</text>'
        for v in ticks
    )
    date_ticks = sorted({0, len(dates) - 1, *[round((len(dates) - 1) * i / 4) for i in range(1, 4)]})
    axes = "".join(
        f'<text x="{x(i):.2f}" y="{174 + plot_extra}" text-anchor="{"start" if i == 0 else "end" if i == len(dates) - 1 else "middle"}" class="{"end-date" if i in (0, len(dates) - 1) else "middle-date"}">{dates[i][:7]}</text>'
        for i in date_ticks
    )
    sim_dates = [p["date"] for p in visible["model"] if p["phase"] == "simulated"]
    full_sim_count = sum(p["phase"] == "simulated" for p in full_points)
    boundary = (anchor or tracking["boundary"]) if symbol == tracking["symbol"] else None
    boundary_index = dates.index(boundary) if boundary in dates else None
    stage = "历史回测 · 虚线"
    if boundary:
        stage += f' <span class="tracking-phase-status">{f"模拟累计 {full_sim_count}日 · 实线" if sim_dates else "等待首个模拟日记录"}</span>'
    else:
        stage = "QQQ 冻结历史研究 · 全程虚线"
    if tracking.get("settlement_policy") and symbol == tracking["symbol"] and tracking.get("history_source") != "tiingo":
        stage = f'离线模拟 · {tracking["start"]} 起'
    phase_marker = ""
    if sim_dates:
        start_index = (
            boundary_index if boundary_index is not None else next(i for i, d in enumerate(dates) if d in sim_dates)
        )
        phase_marker += f'<rect x="{x(start_index):.2f}" y="25" width="{550 - x(start_index):.2f}" height="{126 + plot_extra}" class="simulated-region"/>'
    if boundary_index is not None:
        label_anchor = "end" if boundary_index >= len(dates) * 0.65 else "start"
        label_x = min(546, max(52, x(boundary_index)))
        phase_marker += f'<line x1="{x(boundary_index):.2f}" x2="{x(boundary_index):.2f}" y1="25" y2="{151 + plot_extra}" class="boundary-line"/><text x="{label_x:.2f}" y="17" text-anchor="{label_anchor}" class="chart-boundary-label">模拟分界 {boundary}</text>'
    paths = ""
    for strategy, points in visible.items():
        for phase in ("historical", "simulated"):
            segments, segment = [], []
            for i, point in enumerate(points):
                include = point["phase"] == phase or (
                    phase == "simulated"
                    and sim_dates
                    and i + 1 < len(points)
                    and points[i + 1]["phase"] == "simulated"
                    and points[i + 1]["nav"] is not None
                    and point["date"] == boundary
                )
                if include and point["nav"] is not None:
                    segment.append(f"{x(i):.2f},{y(point['nav']):.2f}")
                elif segment:
                    segments.append(segment)
                    segment = []
            if segment:
                segments.append(segment)
            for segment in segments:
                if len(segment) > 1:
                    width = 2.6 if strategy == "model" else 2.0
                    paths += f'<polyline data-curve="{strategy}" data-phase="{phase}" points="{" ".join(segment)}" fill="none" stroke="{COLORS[strategy]}" stroke-width="{width}"{' stroke-dasharray="2,4"' if phase == "historical" else ""} stroke-linecap="round" stroke-linejoin="round"/>'
                elif segment:
                    cx, cy = segment[0].split(",")
                    paths += f'<circle data-curve="{strategy}" data-phase="{phase}" cx="{cx}" cy="{cy}" r="2.5" fill="{COLORS[strategy]}"/>'
    # Separate only the text labels with leader lines; never displace NAV curves.
    ends = sorted(
        [
            (y(points[-1]["nav"]), strategy, points[-1]["nav"])
            for strategy, points in visible.items()
            if points[-1]["nav"] is not None
        ]
    )
    positioned = []
    previous = 12.0
    for actual_y, strategy, nav in ends:
        label_y = max(actual_y, previous + 18)
        positioned.append((actual_y, label_y, strategy, nav))
        previous = label_y
    overflow = max(0.0, previous - (144 + plot_extra))
    endpoints = "".join(
        f'<g data-curve="{strategy}" class="curve-end" fill="{LABEL_COLORS[strategy]}"><circle cx="550" cy="{actual_y:.2f}" r="2.8" fill="white" stroke="{COLORS[strategy]}" stroke-width="1.8"/><path d="M554 {actual_y:.2f} L568 {label_y - overflow:.2f} L577 {label_y - overflow:.2f}" fill="none" stroke="{COLORS[strategy]}" stroke-width="1"/><text x="582" y="{label_y - overflow + 4:.2f}" fill="{COLORS[strategy]}" class="endpoint-label">{nav:.1f}</text></g>'
        for actual_y, label_y, strategy, nav in positioned
    )
    cursor = f'<line id="tracking-cursor" x1="550" x2="550" y1="25" y2="{151 + plot_extra}" class="chart-cursor" hidden/>'
    svg = f'<svg class="tracking-chart" viewBox="0 0 640 {184 + plot_extra}" role="img" aria-label="{symbol}三策略{nav_label}；历史虚线，模拟实线，缺失保留空白" tabindex="0">{phase_marker}{grid}{paths}{endpoints}{cursor}{axes}</svg>'
    legend = "".join(
        f'<button type="button" data-toggle-curve="{s}" aria-pressed="true"><span class="legend-dot legend-{s}" aria-hidden="true"></span>{label}</button>'
        for s, label in LABELS.items()
    )
    rows = [
        {
            "date": day,
            "phase": visible["model"][i]["phase"],
            "record_kind": visible["model"][i]["record_kind"],
            "record_label": "启动时已知估值" if visible["model"][i].get("scope_opening_mark") else record_label(visible["model"][i]["record_kind"]),
            "values": {s: points[i]["nav"] for s, points in visible.items()},
        }
        for i, day in enumerate(dates)
    ]
    for row in rows:
        if row['date'] in supplemented:
            strategies = '、'.join(LABELS[k] for k in supplemented[row['date']])
            row['record_label'] = f'后补估值（{strategies}，原始净值缺失）'
    serialized = json.dumps(
        {"symbol": symbol, "friction": cost, "rows": rows}, ensure_ascii=False, allow_nan=False
    ).replace("<", "\\u003c")
    last = rows[-1]
    range_note = f"{dates[0]} — {dates[-1]} · {len(dates)} 个交易日"
    if len(dates) == len(full_points) and (date.fromisoformat(full_points[-1]["date"]) - date.fromisoformat(full_points[0]["date"])).days < 365:
        range_note += " · 历史不足一年，两个范围日期相同"

    def value_label(value):
        return "缺失" if value is None else f"{value:.4f}"

    tooltip = f"{last['date']} · {'历史回测' if last['phase'] == 'historical' else '定稿后模拟实盘'} · {last['record_label']} · 单边{cost * 100:g}%"
    point_values = "".join(
        f'<span><i class="legend-dot legend-{s}" aria-hidden="true"></i>{LABELS[s]} <b data-point-nav="{s}">{value_label(last["values"][s])}</b></span>'
        for s in LABELS
    )
    summaries = ""
    comparison_values = {}
    for scenario in sorted(scenarios, key=lambda r: list(LABELS).index(r["strategy"])):
        strategy = scenario["strategy"]
        points = visible[strategy]
        nav = points[-1]["nav"]
        # All history includes initialization costs; year always starts at its
        # first displayed close, even when the account is less than a year old.
        base = 100.0 if rebase else condition["initial_capital"]
        total_return = nav / base - 1 if nav is not None and base is not None and base > 0 else None
        gaps = any(p["nav"] is None for p in points)
        if gaps:
            max_dd = None
        else:
            peak = base
            max_dd = 0.0
            for point in points:
                peak = max(peak, point['nav'])
                max_dd = min(max_dd, point['nav']/peak-1)
        return_text = "缺失" if total_return is None else f"{total_return * 100:+.2f}%"
        nav_text = "缺失" if nav is None else f"{nav:.2f}"
        dd_text = "待核验" if max_dd is None else f"{abs(max_dd) * 100:.2f}%"
        sharpe = sharpes[strategy]
        sharpe_value = sharpe["value"]
        sharpe_text = (f'{0.0 if round(sharpe_value, 2) == 0 else sharpe_value:.2f}' if sharpe_value is not None else
                       {"insufficient": "样本不足", "zero_volatility": "不适用"}.get(sharpe["status"], "待核验"))
        sharpe_title = {"available": "年化估计；超现金日收益均值÷样本标准差×√252",
                        "insufficient": "不足20个日收益，不展示年化夏普估计",
                        "zero_volatility": "超现金日收益波动为零，夏普率不适用"}.get(sharpe["status"], "账户、现金流水或交易日数据不完整，夏普率待核验")
        calmar = calmars[strategy]
        calmar_value = calmar["value"]
        calmar_text = (f'{0.0 if round(calmar_value, 2) == 0 else calmar_value:.2f}' if calmar_value is not None else
                       {"insufficient": "样本不足", "zero_drawdown": "不适用"}.get(calmar["status"], "待核验"))
        calmar_title = {"available": "所选区间复合年化收益÷同区间最大回撤绝对值，按实际自然日/365年化",
                        "insufficient": "不足20个日收益，不展示区间卡玛估计",
                        "zero_drawdown": "区间最大回撤为零，卡玛比率不适用"}.get(calmar["status"], "区间账户净值或交易日数据不完整，卡玛比率待核验")
        comparison_values[strategy] = (total_return, None if max_dd is None else abs(max_dd))
        summaries += f'<article class="tracking-result result-{strategy}" data-result-strategy="{strategy}" data-nav="{nav if nav is not None else ""}" data-return="{total_return if total_return is not None else ""}" data-max-drawdown="{max_dd if max_dd is not None else ""}" data-sharpe="{sharpe_value if sharpe_value is not None else ""}" data-sharpe-status="{sharpe["status"]}" data-calmar="{calmar_value if calmar_value is not None else ""}" data-calmar-status="{calmar["status"]}"><h4><i class="legend-dot legend-{strategy}" aria-hidden="true"></i>{LABELS[strategy]}</h4><span class="result-hidden" hidden>图中已隐藏</span><p class="result-caption">区间收益</p><strong class="result-return">{return_text}</strong><dl><dt>{nav_label}</dt><dd>{nav_text}</dd><dt>区间最大回撤</dt><dd>{dd_text}</dd><dt>区间夏普率</dt><dd class="result-sharpe" title="{sharpe_title}">{sharpe_text}</dd><dt>区间卡玛比率</dt><dd class="result-calmar" title="{calmar_title}">{calmar_text}</dd></dl></article>'
    table_rows = "".join(
        f"<tr><td>{r['date']}</td><td>{'历史回测' if r['phase'] == 'historical' else '模拟观察'}<br><small>{r['record_label']}</small></td>"
        + "".join(f"<td>{value_label(r['values'][s])}</td>" for s in LABELS)
        + "</tr>"
        for r in rows
    )
    supplement_rows = [
        row for row in condition.get("later_valuations", ())
        if row["friction"] == cost and dates[0] <= row["date"] <= dates[-1]
    ]
    for day in sorted({r['date'] for r in supplement_rows}):
        estimates = {r['strategy']: r['valuation'] for r in supplement_rows if r['date'] == day}
        cells = ''.join(f'<td>{value_label(estimates.get(strategy))}</td>' for strategy in LABELS)
        applied = '、'.join(LABELS[k] for k in supplemented.get(day, ()))
        use = f'{applied}已计入曲线和区间统计' if applied else '仅供查阅'
        table_rows += (f'<tr data-kind="later-valuation"><td>{day}</td>'
                       f'<td>后补估值（原账户单位）<br><small>{use}</small></td>{cells}</tr>')
    live_note = (
        f"模拟实盘自分界后按实际取得的数据记录，当前累计 {full_sim_count} 个交易日。"
        if sim_dates
        else "尚无分界后的模拟日记录，因此当前只有历史虚线。"
    )
    if anchor and condition is tracking:
        live_note = (f'启动时已知的 {anchor} 收盘余额承接为实盘观察的期初净值。'
                     f'此后有 {full_sim_count} 个模拟估值日。')
    if symbol == "QQQ":
        live_note = "QQQ冻结历史研究，不接QQQM模拟账户。"
    if tracking["record_kind"].startswith("controlled"):
        live_note = "受控账户验证，不能替代真实执行证据。" + live_note
    status = (
        "首次真实月末待验证。"
        if tracking["first_real_month_end"] == "unverified"
        else "已记录真实月末执行，验收证据待复核。"
    )
    if tracking.get("settlement_policy") and symbol == tracking["symbol"]:
        live_note = "月末信号决定次月仓位，取得首个交易日的开盘价后按该日补算。"
        status = ""
    duration = (
        "有效期间不足一年；夏普率和卡玛比率使用年化估计，不代表已实现一年业绩。"
        if (date.fromisoformat(full_points[-1]["date"]) - date.fromisoformat(condition["start"])).days < 365
        else "历史与模拟结果不代表真实账户收益。"
    )
    reference = (asset.get("market_timing") or {}).get("read_at") or (asset.get("quote") or {}).get("date")
    update = update_label(dates[-1], asset) if symbol == tracking["symbol"] else "历史研究"
    cutoff_label = date_html(dates[-1], reference)
    if update:
        cutoff_label += f" · {update}"
    conclusion = ''
    if embedded:
        model, fixed = comparison_values['model'], comparison_values['fixed75']
        if model[0] is None or model[1] is None or fixed[0] is None or fixed[1] is None:
            text = '账户数据有缺口，暂不能完整比较收益与回撤。'
        else:
            gain, risk = model[0]-fixed[0], model[1]-fixed[1]
            verdict = ('收益更高、回撤更小' if gain > 0 and risk < 0 else
                       '收益更低、回撤更大' if gain < 0 and risk > 0 else '收益与回撤有取舍')
            text = f'较固定75/25：收益 {gain*100:+.2f}个百分点，回撤 {risk*100:+.2f}个百分点；{verdict}。'
        conclusion = f'<p class="strategy-conclusion"><strong>{text}</strong></p>'
    basis = f'<p class="tracking-results-basis">统计区间 {dates[0]} — {dates[-1]} · 收益与回撤随区间切换；账户自 {condition["start"]} 连续记录、不重置。{("按各账户的版本期初净值计算本段收益。" if rebase and window == "all" else "全部期间从初始资金计算，含首次建仓费用。" if window == "all" else "近1年以首个显示日收盘净值为100，收益按首末收盘净值计算，回撤从区间内高点计算；历史不足一年也沿用此口径。")}</p>'
    basis += '<p class="tracking-results-basis">区间夏普率（年化估计）＝超现金日收益均值÷样本标准差×√252，至少20个日收益；使用所选费用后的账户净值，现金基准从同一账户固定75/25的现金余额、交易数量、价格和费用还原，保持原币种与实际计息。全部期间含首次建仓，近1年从区间首日收盘起算；缺日或现金流水不完整不跳过，波动为零不适用。值越高表示这段历史每份波动对应的超现金收益越多，仍需结合最大回撤判断。</p>'
    basis += '<p class="tracking-results-basis">区间卡玛比率＝所选区间复合年化收益÷同区间最大回撤绝对值，收益按期末净值/期初基准的365/实际间隔自然日次幂减1计算，不扣现金基准。全部期间沿用初始资金并含首次建仓费用，近1年使用首个显示日收盘净值；至少20个日收益，缺日或净值不完整待核验，零回撤不适用，亏损保留负值。这是所选区间的历史估计，不固定取近三年。</p>'
    if embedded:
        range_note = f'{dates[0]} — {dates[-1]} · {"历史＋模拟" if sim_dates else "历史回测"} · 摩擦 {cost*100:g}%'
        stage = ''
    result_heading = '' if embedded else f'<div class="tracking-result-heading"><span>三策略效果</span><small>截至 {cutoff_label} · 同一费用</small></div>'
    settings = (f'{fee_form}{research_link}<p class="strategy-limitation">模拟结果评价评分与仓位规则的共同效果；5分对应75%仓位，不代表最佳配置。</p>{basis}' if embedded else '')
    if supplemented:
        range_note += f' · 含{len(supplemented)}日后补估值'
    qualified = approved_score(asset, condition.get('model_version'), condition.get('model_definition_id'))
    qualification_note = ("本版量化评分已正式准入。调仓策略的独立效果随模拟账户积累。"
                          if qualified else "历史PIT、独立样本及原生长期评价未验证，模型未正式晋升。")
    return f'<section class="panel tracking"><div class="tracking-top">{header}{form}</div><div class="tracking-body"><div class="tracking-plot"><p class="tracking-range-note">{range_note}</p><p class="tracking-switch-status" role="status" aria-live="polite"></p><div class="tracking-meta"><div class="tracking-legend">{legend}</div><p class="tracking-stage">{stage}</p></div><div class="tracking-chart-wrap">{svg}<div class="tracking-readout" hidden><button type="button" data-close-tracking-point aria-label="关闭曲线查值">×</button><p id="tracking-value" role="status" aria-live="polite">{tooltip}</p><div class="tracking-point-values">{point_values}</div></div></div></div><div class="tracking-comparison">{result_heading}<div class="tracking-results-table"><div class="tracking-results-labels" aria-hidden="true"><span>策略</span><span>区间收益</span><span>{nav_label}</span><span title="区间最大回撤"><span class="tracking-label-full">区间最大回撤</span><span class="tracking-label-short">最大回撤</span></span><span title="按所选区间计算的年化夏普估计"><span class="tracking-label-full">区间夏普率</span><span class="tracking-label-short">夏普率</span></span><span title="所选区间复合年化收益÷同区间最大回撤绝对值"><span class="tracking-label-full">区间卡玛比率</span><span class="tracking-label-short">卡玛比率</span></span></div><div class="tracking-results">{summaries}</div></div>{conclusion}{basis if not embedded else ""}<div class="tracking-details"><details class="tracking-point-detail"><summary>逐日查值{("" if embedded else " <span>点按图表或使用方向键</span>")}</summary><label class="point-slider"><span class="sr-only">逐日查值</span><input id="tracking-point" type="range" min="0" max="{len(rows) - 1}" value="{len(rows) - 1}" aria-label="选择曲线日期，方向键逐日读取"></label></details><script id="tracking-data" type="application/json">{serialized}</script><details class="tracking-numbers"><summary>{"账户口径、费用与完整明细" if embedded else "展开数值表与账户口径"}</summary>{settings}<p>{live_note} {status} {duration}</p><p>初始资金 {condition["initial_capital"]:g} {condition.get("currency", "USD")} · 有效起点 {condition["start"]} · {escape(condition["model_version"])}。模型仓位 <strong>50% + 5% × 评分</strong>；月末决策、下一交易日开盘执行。单边摩擦 {cost * 100:g}%（模拟假设，含首次建仓）；{condition.get("cash_label", "美元现金DFF")}两交易日延迟、ACT/365。</p><p>份额采用冻结复权基准。历史初始化/重建不代表当时实际观察。{qualification_note}有估值缺口时最大回撤待核验，不填零。</p><div class="tracking-table-wrap"><table><thead><tr><th>日期</th><th>阶段/身份</th><th>模型策略</th><th>固定75/25</th><th>100%持有</th></tr></thead><tbody>{table_rows}</tbody></table></div><a href="/api/records?asset={asset["symbol"]}">查看账户、决策、成交与版本记录</a></details></div></div></div></section>'
