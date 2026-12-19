"""Reader-first V14 static-allocation report."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import escape

from alphanexus.backtest.static_allocation_parameters import GROUPS, fingerprint
from alphanexus.reporting.static_allocation_v10 import LABELS, _capture, _delta, _number, _pct
from alphanexus.reporting.static_allocation_v12 import _robustness_row

if TYPE_CHECKING:
    from pathlib import Path


CURVE_COLORS = ("#64748B", "#0F766E", "#2563EB", "#B45309", "#BE123C", "#7C3AED")


def _month_end_curve(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the first point and each observed month end, including the last point."""
    if not rows:
        raise ValueError("累计收益曲线不能为空")
    selected = [rows[0]]
    for index, row in enumerate(rows[1:], start=1):
        next_month = rows[index + 1]["trade_date"][:7] if index + 1 < len(rows) else None
        if next_month != row["trade_date"][:7]:
            selected.append(row)
    return selected


def _curve_chart_model(result: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, Any]:
    sources = [("正式基准", result["baseline_curve"]), *[(str(item["style"]), item["curve"]) for item in items]]
    series: list[dict[str, Any]] = []
    dates: list[str] | None = None
    for index, (name, rows) in enumerate(sources):
        sampled = _month_end_curve(rows)
        current_dates = [str(row["trade_date"]) for row in sampled]
        if dates is None:
            dates = current_dates
        elif current_dates != dates:
            raise ValueError(f"{name} 与正式基准的累计收益日期不一致")
        start = float(sampled[0]["nav"])
        series.append(
            {
                "name": name,
                "color": CURVE_COLORS[index % len(CURVE_COLORS)],
                "values": [round(float(row["nav"]) / start * 100, 4) for row in sampled],
            }
        )
    return {"dates": dates or [], "series": series}


def _curve_echarts_option(model: dict[str, Any]) -> dict[str, Any]:
    return {
        "animation": False,
        "backgroundColor": "#FFFFFF",
        "color": [item["color"] for item in model["series"]],
        "title": {"text": "累计收益曲线（起点 = 100，已扣成本）", "left": "center"},
        "tooltip": {"trigger": "axis"},
        "legend": {"type": "scroll", "top": 34, "left": "center"},
        "grid": {"left": 58, "right": 24, "top": 82, "bottom": 54},
        "xAxis": {
            "type": "category",
            "boundaryGap": False,
            "data": model["dates"],
            "axisLabel": {"hideOverlap": True},
        },
        "yAxis": {"type": "value", "scale": True, "name": "组合净值", "splitLine": {"lineStyle": {"color": "#E2E8F0"}}},
        "series": [
            {
                "name": item["name"],
                "type": "line",
                "data": item["values"],
                "showSymbol": False,
                "smooth": False,
                "lineStyle": {"width": 2.2},
                "emphasis": {"focus": "series"},
            }
            for item in model["series"]
        ],
    }


def _write_curve_artifacts(result: dict[str, Any], output: Path, items: list[dict[str, Any]]) -> tuple[Path, Path]:
    model = _curve_chart_model(result, items)
    values = [value for item in model["series"] for value in item["values"]]
    lower, upper = min(values), max(values)
    margin = max(2.0, (upper - lower) * 0.06)
    lower, upper = lower - margin, upper + margin
    width, height, left, top, right, bottom = 980, 540, 68, 112, 24, 58
    chart_w, chart_h = width - left - right, height - top - bottom

    def points(curve: list[float]) -> str:
        return " ".join(
            f"{left + i / max(len(curve) - 1, 1) * chart_w:.1f},{top + (upper - value) / (upper - lower) * chart_h:.1f}"
            for i, value in enumerate(curve)
        )

    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="#FFFFFF"/>',
        f'<text x="{width / 2:.0f}" y="25" text-anchor="middle" font-size="16" font-weight="600" fill="#0F172A">累计收益曲线（起点 = 100，已扣成本）</text>',
    ]
    legend_columns, legend_width = 3, 270
    for index, item in enumerate(model["series"]):
        row, column = divmod(index, legend_columns)
        row_size = min(legend_columns, len(model["series"]) - row * legend_columns)
        x = (width - row_size * legend_width) / 2 + column * legend_width
        y = 54 + row * 25
        svg += [
            f'<line x1="{x:.1f}" x2="{x + 22:.1f}" y1="{y}" y2="{y}" stroke="{item["color"]}" stroke-width="3"/>',
            f'<text x="{x + 28:.1f}" y="{y + 4}" font-size="11" fill="#334155">{escape(item["name"])}</text>',
        ]
    for share in range(6):
        value = lower + (upper - lower) * share / 5
        y = top + (upper - value) / (upper - lower) * chart_h
        svg += [
            f'<line x1="{left}" x2="{left + chart_w}" y1="{y:.1f}" y2="{y:.1f}" stroke="#E2E8F0"/>',
            f'<text x="{left - 10}" y="{y + 4:.1f}" text-anchor="end" font-size="11" fill="#64748B">{value:.0f}</text>',
        ]
    tick_count = min(7, len(model["dates"]))
    tick_indexes = sorted({round(i * (len(model["dates"]) - 1) / max(tick_count - 1, 1)) for i in range(tick_count)})
    for index in tick_indexes:
        x = left + index / max(len(model["dates"]) - 1, 1) * chart_w
        svg += [
            f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{top + chart_h}" y2="{top + chart_h + 5}" stroke="#94A3B8"/>',
            f'<text x="{x:.1f}" y="{top + chart_h + 22}" text-anchor="middle" font-size="11" fill="#64748B">{model["dates"][index][:7]}</text>',
        ]
    for item in model["series"]:
        svg.append(
            f'<polyline points="{points(item["values"])}" fill="none" stroke="{item["color"]}" stroke-width="2.2"/>'
        )
    svg.append("</svg>")
    svg_path = output / "equity-curves.svg"
    svg_path.write_text("\n".join(svg), encoding="utf-8")
    echarts_path = output / "equity-curves.echarts.json"
    echarts_path.write_text(
        json.dumps(_curve_echarts_option(model), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return svg_path, echarts_path


def _classes(cells: dict[str, float]) -> str:
    return f"股票 {cells['B50']:.0%}／短债现金 {cells['B52']:.0%}／黄金 {cells['B54']:.0%}"


def _subclasses(cells: dict[str, float]) -> str:
    return (
        f"美股 {cells['C50']:.0%}（标普／纳指／伯克希尔 {cells['O2']:.0%}／{cells['O4']:.0%}／{cells['O6']:.0%}）；"
        f"A股 {cells['D50']:.0%}（低波／质量／A500 {cells['O8']:.0%}／{cells['O9']:.0%}／{cells['O10']:.0%}）；"
        f"短债 人民币／美元 {cells['C52']:.0%}／{cells['D52']:.0%}"
    )


def _main_row(label: str, item: dict[str, Any], baseline: dict[str, Any], days: int) -> str:
    summary, base = item["summary"], baseline["summary"]
    is_base = item is baseline
    years = max(days / 252.0, 1 / 252.0)
    burden = f"{float(summary['strategy_rebalance_count']) / years:.1f} 次／年；{_pct(summary['annualized_turnover_subsequent'])}"
    sharpe_delta = "基准" if is_base else f"{float(summary['sharpe_ratio']) - float(base['sharpe_ratio']):+.3f}"
    classification = item.get("classification")
    status = (
        "基准"
        if classification is None
        else ("通过" if classification["strong_recommendation_passed"] else "未通过／未完成")
    )
    return (
        f"| {label} | {_pct(summary['annualized_return'])}（{'基准' if is_base else _delta(summary['annualized_return'], base['annualized_return'])}） | "
        f"{_pct(summary['max_drawdown'])}（{'基准' if is_base else _delta(summary['max_drawdown'], base['max_drawdown'])}） | "
        f"{_pct(item['severe_drawdown_mean'])} | {_capture(item['downside_capture_ratio'])} | "
        f"{_number(summary['sharpe_ratio'])}（{sharpe_delta}） | {burden} | {status} |"
    )


def _parameter_table(baseline: dict[str, Any], candidates: list[dict[str, Any]]) -> list[str]:
    labels = [str(item["style"]) for item in candidates]
    lines = [
        "| 参数组 | Excel 参数 | 正式基准 | " + " | ".join(labels) + " |",
        "|---|---|---:" + "|---:" * len(labels) + "|",
    ]
    for group, addresses in GROUPS:
        for address in addresses:
            lines.append(
                f"| {group} | {LABELS[address]} | {_pct(baseline['parameters'][address], 0)} | "
                + " | ".join(_pct(item["parameters"][address], 0) for item in candidates)
                + " |"
            )
    return lines


def _candidate_cards(candidates: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in candidates:
        raw_cost = item.get("annualized_cost_drag")
        cost = "<0.01%" if raw_cost is not None and 0 < float(raw_cost) < 0.0001 else _pct(raw_cost)
        lines += [
            f"### {item['style']}",
            "",
            f"大类：{_classes(item['parameters'])}。",
            "",
            f"小类：{_subclasses(item['parameters'])}。",
            "",
            f"执行：每月检查，绝对全资产偏离 3 个百分点或相对目标偏离 30% 触发；年化成本拖累 {cost}。",
            "",
        ]
    return lines


def _stress_name(item: dict[str, Any]) -> str:
    if item["pressure"] == 1:
        return "成本压力一档"
    if item["pressure"] == 2:
        return "成本压力二档"
    names = {"CNY": "人民币", "USD": "美元"}
    currencies = "＋".join(names.get(value, value) for value in item["rate_cut"])
    return f"{currencies} 短端利率各下降1个百分点"


def _drawdown_source_name(value: str) -> str:
    if value == "全样本" or value == "滚动窗口":
        return value
    if value.startswith("stage_"):
        years = value.removeprefix("stage_").split("_")
        return f"固定阶段 {'—'.join(years)}"
    return value


def _failed_check_text(check: dict[str, Any]) -> str:
    failures: list[str] = []
    configuration_names = {
        "allocation_tree": "权重树不合法",
        "integer_percentages": "参数不是整数百分点",
        "weights_sum": "权重未加总为100%",
        "no_leverage": "出现负权重或杠杆",
        "cash_floor": "核心内短债现金低于30%",
        "usd_exposure": "全资产美元敞口超过60%",
        "total_gold_cap": "全资产黄金超过10%",
    }
    failures.extend(
        label for key, label in configuration_names.items() if not check["configuration_checks"].get(key, False)
    )
    risk = check["risk_checks"]
    if not risk.get("full_drawdown", False):
        failures.append("全样本最大回撤比基准多2个百分点以上")
    if not risk.get("stage_drawdowns", False):
        failures.append("至少一个固定阶段的最大回撤比基准多2个百分点以上")
    if not risk.get("no_consecutive_bad_years", False):
        failures.append("连续两个自然年的累计收益各落后基准2个百分点以上")
    if not check["real_common_passed"]:
        failures.append("真实ETF共同期同时收益更低、回撤更深")
    failed_stress = [_stress_name(item) for item in check["stress_checks"] if not item["passed"]]
    if failed_stress:
        failures.append("压力复核未过：" + "、".join(failed_stress))
    safety = check["drawdown_safety"]
    if not safety["hard_gate_passed"] and safety["worst_drawdown_source"] == "滚动窗口":
        failures.append("2年／3年滚动窗口最差回撤比基准多2个百分点以上")
    if safety["hard_gate_passed"] and not safety["recommendation_buffer_passed"]:
        failures.append("通过2个百分点硬底线，但未通过主推荐的1.5个百分点缓冲线")
    rate = check["neighbour_pass_rate"]
    if rate is None:
        failures.append("没有符合配置底线的有效邻近组合")
    elif rate < 0.70 - 1e-12:
        failures.append(f"邻近组合通过率仅{rate:.0%}，低于70%硬底线")
    elif rate < 0.80 - 1e-12:
        failures.append(f"邻近组合通过率{rate:.0%}，通过70%硬底线但低于80%主推荐线")
    if not check["diversified"]:
        if check["strong_recommendation_passed"]:
            failures.append("强稳健门槛已过，但不满足默认分散偏好，因此只列为集中对照")
        else:
            failures.append("不满足默认分散偏好：组内单个小类超过70%，或美股／A股少于2个有效标的（不是强稳健硬门槛）")
    return "；".join(failures) if failures else "全部通过"


def _historical_table(
    history: list[dict[str, Any]], checks: list[dict[str, Any]], baseline: dict[str, Any], days: int
) -> list[str]:
    checks_by_label = {str(item["label"]): item for item in checks}
    lines = [
        "| 历史候选 | 关键参数 | 年化收益 | 最大回撤 | 严重回撤均值 | 下跌捕获率 | 夏普率 | 交易负担 | 完整复核 |",
        "|---|---|---:|---:|---:|---:|---:|---|---|",
    ]
    for item in history:
        params = item["parameters"]
        summary = item["summary"]
        years = max(days / 252.0, 1 / 252.0)
        burden = f"{float(summary['strategy_rebalance_count']) / years:.1f} 次／年；{_pct(summary['annualized_turnover_subsequent'])}"
        detail = checks_by_label.get(str(item["label"]))
        check = _failed_check_text(detail) if detail else "缺少逐项认证结果"
        lines.append(
            f"| {item['label']} | {_classes(params)}；{_subclasses(params)} | {_pct(summary['annualized_return'])} | "
            f"{_pct(summary['max_drawdown'])} | {_pct(item.get('severe_drawdown_mean'))} | "
            f"{_capture(item.get('downside_capture_ratio'))} | {_number(summary['sharpe_ratio'])} | {burden} | {check} |"
        )
    return lines


def _concentration_table(cases: list[dict[str, Any]]) -> list[str]:
    lines = [
        "| 美股组设置 | 年化收益 | 最大回撤 | 夏普率 | 最差相对回撤 | 邻近通过率 | 结果 |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for item in cases:
        safety = item["drawdown_safety"]
        rate = item["neighbour_pass_rate"]
        result = "默认推荐" if item["tier"] == "默认推荐" else _failed_check_text(item)
        lines.append(
            f"| {item['label']} | {_pct(item['summary']['annualized_return'])} | "
            f"{_pct(item['summary']['max_drawdown'])} | {_number(item['summary']['sharpe_ratio'])} | "
            f"{_pct(safety['worst_drawdown_delta'])}（{_drawdown_source_name(safety['worst_drawdown_source'])}） | "
            f"{'无有效邻居' if rate is None else f'{rate:.0%}'} | {result} |"
        )
    return lines


def _primary(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    return next((item for item in candidates if "全局均衡型" in str(item["style"])), candidates[0])


def _class_insight_lines(baseline: dict[str, Any], candidates: list[dict[str, Any]]) -> list[str]:
    if not candidates:
        return ["本轮没有完成主推荐，因此不输出方向性配置指引。"]
    primary = _primary(candidates)
    base, cells = baseline["parameters"], primary["parameters"]

    def direction(address: str) -> str:
        return "增加" if cells[address] > base[address] else "减少" if cells[address] < base[address] else "维持"

    rows = [
        (
            "股票",
            "增长来源，也最容易放大组合回撤",
            direction("B50"),
            "均衡型仅少 1 个百分点；收益改善主要来自小类重排，不是把组合整体推向更高股票仓位。",
        ),
        (
            "短债现金",
            "降低波动并提供人民币、美元利率敞口",
            direction("B52"),
            "由 47% 调到 46%，仍明显高于核心内 30% 下限；不支持大幅压低短债。",
        ),
        (
            "黄金",
            "与权益不同步时可分散风险，但也可能在强趋势中拖累",
            direction("B54"),
            "核心内 12% 折算为全资产 9.6%，仍在 10% 上限内；不要因这段历史继续突破上限。",
        ),
    ]
    lines = ["| 维度 | 在组合中的作用 | 本轮方向 | 后续判断方法 |", "|---|---|---|---|"]
    lines.extend(f"| {' | '.join(row)} |" for row in rows)
    return lines


def _subclass_insight_lines(baseline: dict[str, Any], candidates: list[dict[str, Any]]) -> list[str]:
    """Explain the selected balance without pretending that every tilt is causal."""
    if not candidates:
        return ["本轮没有完成主推荐，因此不输出方向性配置指引。"]
    base, cells = baseline["parameters"], _primary(candidates)["parameters"]
    rows = [
        (
            "美股／A股",
            f"美股 {base['C50']:.0%} → {cells['C50']:.0%}；A股 {base['D50']:.0%} → {cells['D50']:.0%}",
            "均衡型略偏美股，但美元资产合计仅 36.5%，远低于 60% 上限；这不是单边押注美元。",
        ),
        (
            "VOO／QQQ／BRK-B",
            f"{base['O2']:.0%}／{base['O4']:.0%}／{base['O6']:.0%} → {cells['O2']:.0%}／{cells['O4']:.0%}／{cells['O6']:.0%}",
            "QQQ 升至组内上限 70%，但 VOO、BRK-B 都保留 15%，避免把历史增长集中成单一股票或单一指数。",
        ),
        (
            "红利低波／红利质量／A500",
            f"{base['O8']:.0%}／{base['O9']:.0%}／{base['O10']:.0%} → {cells['O8']:.0%}／{cells['O9']:.0%}／{cells['O10']:.0%}",
            "质量红利提高、A500 降低；但早期共用代理无法精确区分两只红利 ETF，精确配比只在真实 ETF 共同期获得较短证据。",
        ),
        (
            "人民币／美元短债",
            f"{base['C52']:.0%}／{base['D52']:.0%} → {cells['C52']:.0%}／{cells['D52']:.0%}",
            "维持 80%／20%；本轮没有足够证据说明主动改变币种短债比例能稳定增效。",
        ),
    ]
    lines = ["| 小类 | 均衡型相对基准 | 怎么理解 |", "|---|---|---|"]
    lines.extend(f"| {' | '.join(row)} |" for row in rows)
    return lines


def render_v14_local_report(result_path: Path) -> dict[str, str]:
    result = json.loads(result_path.read_text(encoding="utf-8"))
    search, history, baseline = result["search"], result["historical_compatibility"], result["baseline"]
    if not search.get("search_complete") or not search.get("review_complete") or not history.get("complete"):
        raise ValueError("V14 搜索、复核或历史审计未完成，拒绝渲染优质候选报告")
    if not search.get("historical_regression", {}).get("passed", False):
        raise ValueError("历史候选严格支配本轮结果，必须扩展通用搜索后才能发布")
    output = result_path.parent
    candidates = [item for item in result["representatives"] if item["classification"]["tier"] == "默认推荐"]
    if not candidates:
        raise ValueError("V14 没有通过完整门槛的默认推荐")
    chart_path, echarts_path = _write_curve_artifacts(result, output, candidates)
    certification_path = output / "certification.json"
    certification = json.loads(certification_path.read_text(encoding="utf-8")) if certification_path.exists() else {}
    historical_checks = list(certification.get("historical_candidate_checks", []))
    concentration_cases = list(certification.get("concentration_sensitivity", {}).get("cases", []))
    certified = certification.get("certification_status") == "certified"
    certification_lines = (
        [
            "> **研究认证通过**：计算正确、搜索覆盖与稳健性检查完整，可作为当前静态核心配置的研究基准。"
            f"数据截至 {result['sample']['end']}；结论来自高覆盖历史研究，不代表数学上的全局最优或未来收益保证。",
            "",
        ]
        if certified
        else [
            "> **研究认证待完成**：当前报告尚未取得计算、输入、搜索、稳健性和发布产物的完整机器认证。",
            "",
        ]
    )
    if certified and certification.get("data_status") == "impact_equivalent":
        impact = certification["impact_equivalence_review"]
        maximum = impact["maximum_absolute_deltas"]
        certification_lines += [
            "> **输入变化影响可忽略**：冻结后补充的数据没有改变任何代表候选、历史候选或集中度对照的通过项、失败项和分级。"
            f"六套主方案的年化收益最大变化 {float(maximum['annualized_return']) * 100:.4f} 个百分点，"
            f"最大回撤最大变化 {float(maximum['max_drawdown']) * 100:.4f} 个百分点，"
            f"夏普率最大变化 {float(maximum['sharpe_ratio']):.4f}；调仓次数不变。",
            "",
        ]
    days, sample = int(result["sample"]["valuation_days"]), result["sample"]
    main = [
        "| 方案 | 年化收益 | 最大回撤 | 严重回撤均值 | 下跌捕获率 | 夏普率 | 交易负担 | 研究门槛 |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    main.append(_main_row("正式基准＋月度3/30", baseline, baseline, days))
    main.extend(_main_row(str(item["style"]), item, baseline, days) for item in candidates)
    robust: list[str] = []
    for item in candidates:
        robust += (
            [f"### {item['style']}", "", "| 检查项目 | 结果 |", "|---|---|"]
            + _robustness_row(item, baseline, sample, result["proxy_identifiability"]["all_real_common_start"])
            + [""]
        )
    report = [
        "# 核心仓位静态资产配置 V14：固定月度 3/30 后的完整研究报告",
        "",
        *certification_lines,
        "## 1. 研究怎么做，什么样才算过关",
        "",
        "这一节把实验设置、候选筛选和稳健性标准放在一起。顺序很重要：先统一回测口径，再排除结构上不合适的组合，最后检查结果是不是只在某一段历史或某一个精确比例上好看。",
        "",
        "### 1.1 回测和搜索口径",
        "",
        "| 项目 | 本轮实际做法 |",
        "|---|---|",
        "| 正式基准 | `config/portfolio_strategies.json`；核心固定占全部可投资资产 80%，未读取 Excel 改权重。 |",
        f"| 数据 | {sample['start']} 至 {sample['end']}，{days:,} 个估值日；开始后冻结 canonical 前复权行情、汇率、短端利率与 revision。 |",
        "| 成交 | 收盘后形成决策，下一当地开盘成交；跨市场按当时可见价格、汇率与资金预算执行。 |",
        "| 再平衡 | 每月检查七个风险标的与人民币／美元短债；全资产绝对偏离≥3个百分点，或相对目标偏离≥30%，任一满足即恢复目标。 |",
        "| 成本 | 使用正式配置中的双边佣金与汇兑成本；基准情景未另加滑点、印花税和整手约束，压力复核对基准和候选同时加严。 |",
        "| 搜索 | 先把股票、短债现金、黄金按1个百分点逐一试一遍；小类先用25个百分点的大步子找方向，再在有希望的区域改用5个百分点细查；最后把会相互影响的比例放在一起复核。也就是先广撒网，再局部放大，不是只试几个主观方案。完整方法见[《资产配置回测研究方法论》](../../operations/strategy-research-methodology.md)。 |",
        "",
        "| 读表指标 | 怎么算，意味着什么 |",
        "|---|---|",
        "| 年化收益 | 含成本复利增长折算为每年，回答长期增长效率。 |",
        "| 最大回撤 | 从历史高点到后续低点的最深跌幅，是风险底线。 |",
        "| 严重回撤均值 | 最深 5% 水下日的平均跌幅，反映深跌期间通常有多难受。 |",
        "| 下跌捕获率 | 基准下跌月份中承受的复合跌幅比例；低于100%通常更抗跌。 |",
        "| 夏普率 | 相比人民币短端利率，每单位净值波动换来的额外收益。 |",
        "| 交易负担 | 主动调仓次数和年化双边换手；每月检查不等于每月交易。 |",
        "### 1.2 进入稳健性复核前，先过配置底线",
        "",
        "下面只有前五项是代码里的硬配置条件。最后一项是默认推荐偏好：不满足它的组合仍会被研究，但只会放进“集中对照”，不会冒充默认推荐。",
        "",
        "| 条件 | 代码里的真实要求 | 意味着什么 |",
        "|---|---|---|",
        "| 现金缓冲 | 核心仓位内部的短债现金不低于30% | 这里的30%不是家庭全部资产的现金比例。它确保核心组合始终保留缓冲，不靠满仓权益换收益。 |",
        "| 美元资产 | 占全部可投资资产不超过60% | 美股、美元短债等合并计算，避免股票看似分散、实际却集中在同一种货币上。 |",
        "| 黄金 | 占全部可投资资产不超过10% | 黄金用于分散风险，不把它变成主导收益的押注。 |",
        "| 权重结构 | 参数使用整数百分点；叶子权重完整加总为100%；不允许负权重或杠杆 | 结果可以落回现有配置表，也不会靠借钱或做空美化收益。 |",
        "| 默认分散偏好 | 美股和A股各至少保留2个有效标的，且组内单个小类不超过70% | 这两项不参与强稳健门槛。违反后仍可成为“集中对照”，只是不能成为默认推荐。 |",
        "",
        "### 1.3 稳健性复核的真实通过标准",
        "",
        "| 复核项目 | 代码实际如何判定 | 它在防什么 |",
        "|---|---|---|",
        "| 全样本与固定阶段回撤 | 全样本以及每个预设阶段的最大回撤，都不能比正式基准多2个百分点以上 | 防止更高收益掩盖某一段明显更深的亏损。 |",
        "| 连续年度落后 | 如果连续两个自然年的累计收益都比基准低2个百分点以上，则不通过；单个落后年份会列出，但不会单独否决 | 防止组合长时间失效，同时避免把正常的单年风格轮动误判为失败。 |",
        "| 真实ETF共同期 | 在所有真实ETF都有数据的共同区间里，不能同时出现累计收益低于基准、最大回撤又深于基准 | 防止长期代理数据的方向换成真实产品后完全站不住。 |",
        "| 五个压力情景 | 成本压力一档额外增加5bp滑点和10bp汇兑成本；二档分别增加10bp和20bp；另测人民币、美元、人民币＋美元短端利率各下降1个百分点。每个情景都要通过上述风险检查，并且不能同时收益更低、回撤更深 | 防止结果依赖理想成本或某一种利率环境。 |",
        "| 2年／3年滚动窗口 | 滚动胜率只展示，不设合格线；真正的硬条件是所有滚动窗口中最差的相对回撤也不能比基准多2个百分点以上 | 避免把“多数时候赢”误写成硬门槛，也防止少数窗口出现不可接受的风险。 |",
        "| 邻近比例 | 将关键参数上下移动1或2个百分点。符合配置底线的邻近组合中，至少70%通过风险检查才算过硬门槛；默认推荐提高到80% | 防止最终比例只是一个稍微挪动就失效的尖点。 |",
        "| 主推荐额外缓冲 | 在全部硬门槛之上，最差相对回撤还要收紧到不超过基准1.5个百分点，并且邻近通过率达到80% | 给长期持有留余量，不把刚刚擦线的结果当主推荐。 |",
        "| 历史候选 | 旧版本候选按同一数据、成本和3/30规则重放 | 防止新报告只因口径变化看起来更好。 |",
        "",
        "因此，代码里的“强稳健通过”由配置硬条件、2个百分点回撤硬底线、全部基础风险复核、至少70%的邻近通过率，再加主推荐的1.5个百分点回撤缓冲和80%邻近通过率共同决定。组内70%上限和每组至少2个标的只决定它是“默认推荐”还是“集中对照”。",
        "",
        "| 候选类别 | 评价标准与选择顺序 | 适用场景 |",
        "|---|---|---|",
        "| 少改动型 | 先要求年化收益或夏普至少一项超过基准并满足默认分散；经 Pareto 筛选后，依次优先改动距离小、换手低、年化收益高。 | 想在原配置上小幅优化。 |",
        "| 稳健防守型 | 除上述条件外，严重回撤均值不能差于基准、下跌捕获率不高于100%；之后依次比较严重回撤、下跌捕获率、收益和换手。 | 优先改善深跌体验。 |",
        "| 全局均衡型 | 年化收益至少高于基准0.5个百分点、夏普不低于基准；经 Pareto 筛选后依次优先最大回撤较浅、夏普较高、收益较高、换手较低。 | 作为长期核心的综合选择。 |",
        "| 收益增强型 | 年化收益至少高于基准0.5个百分点；经 Pareto 筛选后依次优先收益、夏普和低换手。代码没有再用最大回撤给它排序，但最终仍须通过全部稳健门槛。 | 更看重增长效率。 |",
        "| 结构精简型 | 在年化收益或夏普至少一项超过基准且满足默认分散的候选中，先选有效股票小类更少的，再比较收益、夏普和换手。 | 降低维护复杂度，但最低仍是美股2个＋A股2个小类。 |",
        "| 集中对照 | 使用与默认推荐相同的收益／夏普准入和强稳健门槛，但专门保留不满足组内70%或每组至少2个标的的组合；经 Pareto 筛选后先看收益，再看夏普。 | 观察集中是否真的值得，不作为默认推荐。 |",
        "",
        "## 2. 结论：优质候选及相对基准的变化",
        "",
        *main,
        "",
        "表中候选均通过配置条件和完整稳健性复核；历史候选已在同一数据、成本和月度3/30规则下重放，未发现严格支配本轮全局均衡型的旧候选。",
        "",
        "## 3. 每套候选的完整 Excel 大类和小类参数",
        "",
        *_parameter_table(baseline, candidates),
        "",
        *_candidate_cards(candidates),
        "## 4. 累计收益曲线",
        "",
        "![累计收益曲线](equity-curves.svg)",
        "",
        "思源笔记使用同源的 `equity-curves.echarts.json` 生成交互图；静态图和交互图的月末数据、系列顺序与颜色完全一致。",
        "",
        "## 5. 大类配置分析",
        "",
        "先看结论：全局均衡型没有靠明显增加股票仓位换收益；它主要重排股票内部，短债只少1个百分点，黄金仍在全资产上限内。",
        "",
        *_class_insight_lines(baseline, candidates),
        "",
        "### 如果进一步集中大类，会得到什么",
        "",
        "| 做法 | 可能的好处 | 主要风险 | 本轮判断 |",
        "|---|---|---|---|",
        "| 提高股票、压低短债 | 上涨期更容易提高收益 | 回撤更深，也削弱低位补仓和家庭现金流缓冲 | 没有必要。均衡型股票反而从43%降到42%，说明改善不来自整体加风险。 |",
        "| 提高黄金 | 极端风险期可能更抗跌 | 黄金长期也会停滞，且可能拖累权益强势期 | 只从核心内10%升到12%，折合全资产9.6%，不应越过10%上限。 |",
        "| 提高短债现金 | 净值更稳、调仓资金更充足 | 长期增长可能下降，通胀后的购买力压力更大 | 防守型可以这样做，但不适合作为追求增长效率的唯一方案。 |",
        "",
        "## 6. 小类配置分析",
        "",
        "先看结论：小类比例也参加了完整搜索。红利低波和红利质量在早期共用代理，精确配比只能把真实ETF共同期当作较短的补充证据，不能假装长期数据能分清二者。",
        "",
        *_subclass_insight_lines(baseline, candidates),
        "",
        "### 为什么没有采用最精简的股票组合",
        "",
        "把美股精简为 VOO／QQQ 各50%，A股精简为红利低波／红利质量各50%，确实更容易维护，也减少了对 BRK-B 和 A500 的跟踪。但结构精简型年化收益只有8.12%，比正式基准低0.49个百分点；2年／3年滚动胜率仅21%／13%，2024年也明显落后。它的最大回撤改善到-8.12%，每年约调仓0.4次、年化换手7.96%，所以它更像一套“愿意少赚一点来换简单和少跌”的备选，而不是本轮长期核心的第一选择。",
        "",
        "集中配置确实更容易理解、标的更少，也更少出现小额调仓；代价是单一风格失效时没有缓冲。关键问题不是抽象地说“集中不好”，而是 QQQ 超过70%后是否仍能通过同一套复核。下面固定全局均衡型的其他参数，只改美股组内部比例。这个补充实验不参与候选选择。",
        "",
        *_concentration_table(concentration_cases),
        "",
        "结果很明确：QQQ 从70%提高到85%或100%，年化收益继续上升，但都不是合格候选。85%方案最差相对回撤扩大到约-2.70个百分点，邻近通过率为0%；100% QQQ 的最差相对回撤约-2.21个百分点，邻近通过率约9%，两者还都未通过固定阶段和五个压力情景。也就是说，70%上限确实阻止了搜索直接把 QQQ 推得更高，但即使拿掉这项分散偏好，85%和100%也过不了代码里独立存在的风险硬门槛。不能据此得出“QQQ就应该100%”。",
        "",
        "70%和每组至少2个标的仍有必要，但应把它们准确称为默认推荐的分散偏好，而不是研究硬底线。它们的作用是避免在多个强稳健候选中默认选择过度集中的那一个；真正否决85%和100% QQQ的，是阶段回撤、压力情景、2个百分点相对回撤和邻近稳定性。",
        "",
        "## 7. 再平衡建议",
        "",
        "固定采用月度3/30。它来自上一轮对月度3/25、月度3/30、月度4/30和季度强制调仓组合的完整复核：月度3/30保留了较低交易次数，同时比4/30更早纠正小类偏离；季度强制调仓主要增加无必要交易。今后除非成本、税务、现金流或执行方式改变，不再把再平衡作为常规优化变量。",
        "",
        "## 8. 每套候选的稳健性结果",
        "",
        "下面不把所有检查混成一句“通过”，而是逐项说明候选在不同时间、真实ETF、压力情景和邻近比例下的表现。",
        "",
        *robust,
        "## 9. 为什么这些结果比较可靠",
        "",
        "候选不是按某一段历史分别选冠军，而是让同一配置依次通过全样本、固定阶段、滚动窗口、年度、真实ETF共同期、压力和邻近参数检查。配对区块重抽样已经执行；PBO只用于提醒选择偏差，不代表未来失败概率。",
        "",
        "## 10. 计算口径与研究边界",
        "",
        "全资产偏离口径等于固定核心80%乘以核心内叶子权重偏离；Excel实盘仍以随卫星变化的真实全资产gap为准。真实ETF共同期较短，不能替代长期证据；历史回测也不能保证未来回撤上限。",
        "",
        "## 11. 附件：技术台账与历史候选比较",
        "",
        *_historical_table(history["anchors"], historical_checks, baseline, days),
        "",
        f"行情 revision：`{result['source_snapshot']['market_data_revision_id']}`；冻结输入哈希：`{result['source_snapshot']['input_content_hash']}`；协议哈希：`{result['protocol_hash']}`。完整台账、分片和重抽样留在本地研究目录。",
        "",
        "### 研究认证台账",
        "",
        (
            f"认证状态：`{certification.get('certification_status')}`；输入状态：`{certification.get('data_status')}`；"
            f"搜索状态：`{certification.get('search_status')}`；稳健性状态：`{certification.get('robustness_status')}`。"
            if certification
            else "尚未生成 `certification.json`，本报告不能视为已认证。"
        ),
        "",
        (
            f"PBO诊断：{float(certification['selection_bias_diagnostic']['pbo']):.1%}。"
            "它表示试跑候选中的历史赢家在互补时间片中落到后半区的比例，不是未来失败概率。"
            if certification.get("selection_bias_diagnostic", {}).get("pbo") is not None
            else "PBO诊断未能识别；原因已记录在认证文件中。"
        ),
    ]
    path = output / "report.md"
    path.write_text("\n".join(report), encoding="utf-8")
    return {"report": str(path), "chart": str(chart_path), "echarts": str(echarts_path)}


def write_v14_dashboard_manifest(*, result_path: Path, report_path: Path, output_path: Path) -> Path:
    """Create the compact V14 dashboard input from the already-reviewed result.

    The dashboard deliberately receives only the formal baseline and three
    reader-facing representatives.  The complete ledger stays local and the
    full human report stays in the versioned research-note directory.
    """
    result = json.loads(result_path.read_text(encoding="utf-8"))
    baseline = dict(result["baseline"])
    preferred = ("少改动型", "稳健防守型", "全局均衡型／收益增强型")
    by_style = {str(item["style"]): item for item in result["representatives"]}
    candidates = [by_style[name] for name in preferred if name in by_style]
    if len(candidates) != 3 or any(not item["classification"]["strong_recommendation_passed"] for item in candidates):
        raise ValueError("V14 Dashboard 缺少三套已通过完整复核的代表候选")

    def candidate(rank: int, item: dict[str, Any]) -> dict[str, Any]:
        summary, base_summary = item["summary"], baseline["summary"]
        return {
            "rank": rank,
            "representation": item["style"],
            "parameters": item["parameters"],
            "allocation": item["allocation"],
            "policy": item["policy"],
            "summary": summary,
            "delta_vs_baseline": {
                key: float(summary[key]) - float(base_summary[key])
                for key in ("annualized_return", "max_drawdown", "sharpe_ratio")
            },
            "allocation_changes_vs_baseline": {
                key: float(item["allocation"][key]) - float(baseline["allocation"][key])
                for key in baseline["allocation"]
            },
            "review_state": "通过",
            "evidence": {
                "segment": "分段与滚动窗口回撤底线通过",
                "robustness": "真实 ETF 共同期、压力情景与邻近参数复核均通过",
            },
        }

    sample = result["sample"]
    summary = {
        "status": "ready",
        "research_version": "V14",
        "protocol_version": str(result["protocol"]["version"]),
        "config_hash": result["config_hash"],
        "report_id": result["research_id"],
        "conclusion": "固定月度3/30后，三套代表方案均通过完整复核；全局均衡型提高收益效率，防守型优先降低深跌体验。",
        "sample": {
            **sample,
            "market_data_revision_id": result["source_snapshot"]["market_data_revision_id"],
        },
        "formal_baseline": baseline,
        "cost": {
            "description": "基准情景计入正式配置中的双边佣金与汇兑成本；所有候选和基准按同一成本口径比较。",
            "omissions": ["滑点", "印花税", "整手约束"],
            "pressure_scenario": "另以两档更高交易成本和三种双币短端利率下行情景复核。",
        },
        "constraints": {
            "minimum_total_cash_weight": 0.30,
            "maximum_usd_asset_weight": 0.60,
            "maximum_total_gold_weight": 0.10,
        },
        "question_cards": [
            {
                "title": "短债是不是太多？",
                "conclusion": "不支持大幅减少：均衡型仅由47%调至46%，仍远高于30%下限。",
                "boundary": "防守型可以提高短债，但收益会下降。",
            },
            {
                "title": "红利是不是太少？",
                "conclusion": "均衡型提高红利质量、降低A500；低波仍保留40%。",
                "boundary": "早期共用代理限制了两只红利ETF精确比例的长期识别。",
            },
            {
                "title": "标的和小类比例怎么调？",
                "conclusion": "均衡型保留三只美股，实现为VOO／QQQ／BRK-B 15%／70%／15%。",
                "boundary": "QQQ已到预设70%集中度边界，不能据此再外推加仓。",
            },
            {
                "title": "再平衡怎么改？",
                "conclusion": "固定为每月检查、全资产3%或相对30%触发。",
                "boundary": "日常不再为了微小历史差异反复调参；成本或现金流改变后再复核。",
            },
        ],
        "observation_candidates": [candidate(index, item) for index, item in enumerate(candidates, start=1)],
        "reading_note": "候选是长期核心配置的研究代表，不会自动改写正式权重或生成交易指令。",
    }
    payload = {
        "schema_version": 4,
        "report_id": result["research_id"],
        "generated_at": result["generated_at"],
        "generator": "alphanexus.reporting.static_allocation_v14",
        "dashboard_summary": summary,
        "summary_sha256": fingerprint(summary),
        "provenance": {
            "data_as_of": sample["end"],
            "config_hash": result["config_hash"],
            "market_data_revision_id": result["source_snapshot"]["market_data_revision_id"],
            "result_sha256": hashlib.sha256(result_path.read_bytes()).hexdigest(),
            "report": str(report_path),
        },
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_suffix(output_path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(output_path)
    return output_path
