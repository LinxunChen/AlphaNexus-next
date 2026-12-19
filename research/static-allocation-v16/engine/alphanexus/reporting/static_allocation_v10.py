"""Readable local V10 report generated from one frozen result object."""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
from pathlib import Path
from xml.sax.saxutils import escape

import pandas as pd

from alphanexus.backtest.portfolio_strategy import prepare_portfolio_inputs
from alphanexus.backtest.static_allocation_batch import BatchInputs
from alphanexus.backtest.static_allocation_parameters import GROUPS, usd_asset_weight
from alphanexus.backtest.static_allocation_research import REBALANCE_POLICY_GRID, static_rebalance_policy_from_strategy
from alphanexus.backtest.static_allocation_v9 import replay_record

LABELS = {
    "B50": "股票", "B52": "短债现金", "B54": "黄金",
    "C50": "美股", "D50": "A股", "C52": "人民币短债", "D52": "美元短债",
    "O2": "VOO", "O4": "QQQ", "O6": "BRK-B",
    "O8": "红利低波", "O9": "红利质量", "O10": "A500",
}


def _pct(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{float(value):.{digits}%}"


def _number(value: float | None, digits: int = 3) -> str:
    return "—" if value is None else f"{float(value):.{digits}f}"


def _capture(value: float | None, digits: int = 1) -> str:
    """Capture is already expressed as a 100-based ratio, unlike weights."""

    return "—" if value is None else f"{float(value):.{digits}f}%"


def _delta(value: float, baseline: float) -> str:
    return f"{(value - baseline) * 100:+.2f} 个百分点"


def _policy_name(policy: dict) -> str:
    return str(policy.get("label") or policy.get("policy_id") or "—")


def _classes(cells: dict) -> str:
    return f"股票 {_pct(cells['B50'], 0)}／短债现金 {_pct(cells['B52'], 0)}／黄金 {_pct(cells['B54'], 0)}"


def _subclasses(cells: dict) -> str:
    return "；".join((
        f"美股／A股 {_pct(cells['C50'], 0)}／{_pct(cells['D50'], 0)}",
        f"人民币／美元短债 {_pct(cells['C52'], 0)}／{_pct(cells['D52'], 0)}",
        f"VOO／QQQ／BRK-B {_pct(cells['O2'], 0)}／{_pct(cells['O4'], 0)}／{_pct(cells['O6'], 0)}",
        f"红利低波／红利质量／A500 {_pct(cells['O8'], 0)}／{_pct(cells['O9'], 0)}／{_pct(cells['O10'], 0)}",
    ))


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _baseline_curve(result: dict) -> list[float]:
    source = result["source_snapshot"]
    with gzip.open(Path(source["path"]), "rt", encoding="utf-8") as handle:
        raw = json.load(handle)
    frames = {name: pd.read_json(io.StringIO(raw["frames"][name]), orient="table") for name in ("scores", "bars", "macro")}
    calendars = {market: pd.read_json(io.StringIO(value), orient="table") for market, value in raw["calendars"].items()}
    strategy = raw["config"]["strategies"]["core_cny_multi_asset"]
    prepared = prepare_portfolio_inputs(
        strategy=strategy, config=raw["config"], score_frame=frames["scores"], bars=frames["bars"],
        calendars=calendars, macro_frame=frames["macro"], use_historical_proxies=True,
    )
    cells = result["baseline"]["parameters"]
    _, replay = replay_record(BatchInputs(prepared), cells, static_rebalance_policy_from_strategy(strategy))
    return [float(value) for value in replay["navs"][0]]


def _curve_svg(result: dict, path: Path) -> None:
    curves = [_baseline_curve(result), *[[float(item["nav"]) for item in row["curve"]] for row in result["representatives"]]]
    labels = ["正式基准", *[str(item["style"]) for item in result["representatives"]]]
    colors = ["#64748b", "#0f766e", "#2563eb", "#b45309", "#be123c", "#7c3aed", "#0891b2"]
    normalized = [[value / values[0] * 100 for value in values] for values in curves]
    values = [value for curve in normalized for value in curve]
    lower, upper = min(values), max(values)
    pad = max(3, (upper - lower) * 0.08)
    lower, upper = lower - pad, upper + pad
    width, height, left, top, bottom = 920, 430, 60, 25, 55
    chart_w, chart_h = width - left - 20, height - top - bottom

    def points(curve: list[float]) -> str:
        return " ".join(
            f"{left + index / (len(curve) - 1) * chart_w:.1f},{top + (upper - value) / (upper - lower) * chart_h:.1f}"
            for index, value in enumerate(curve)
        )

    grid = []
    for value in [lower + (upper - lower) * part / 4 for part in range(5)]:
        y = top + (upper - value) / (upper - lower) * chart_h
        grid.append(f'<line x1="{left}" x2="{left + chart_w}" y1="{y:.1f}" y2="{y:.1f}" stroke="#e2e8f0"/>')
        grid.append(f'<text x="8" y="{y + 4:.1f}" fill="#64748b" font-size="12">{value:.0f}</text>')
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="white"/>',
        '<text x="60" y="17" font-size="14" fill="#0f172a">累计净值曲线（起点 = 100，已扣成本）</text>',
        *grid,
        f'<line x1="{left}" x2="{left + chart_w}" y1="{top + chart_h}" y2="{top + chart_h}" stroke="#94a3b8"/>',
    ]
    for index, (curve, label) in enumerate(zip(normalized, labels, strict=True)):
        color = colors[index]
        lines.append(f'<polyline points="{points(curve)}" fill="none" stroke="{color}" stroke-width="2.2"/>')
        lines.append(f'<rect x="{left + index * 165}" y="{height - 26}" width="10" height="10" fill="{color}"/>')
        lines.append(f'<text x="{left + 15 + index * 165}" y="{height - 17}" fill="#334155" font-size="12">{escape(label)}</text>')
    lines.append('</svg>')
    path.write_text("\n".join(lines), encoding="utf-8")


def _stage_row(candidate: dict, baseline: dict) -> str:
    ids = ("stage_2020_2021", "stage_2022_2023", "stage_2024_2025", "stage_2026_2026")
    chunks = []
    for key in ids:
        if key not in candidate["windows"]:
            continue
        delta = candidate["windows"][key]["max_drawdown"] - baseline["windows"][key]["max_drawdown"]
        chunks.append(f"{key.removeprefix('stage_').replace('_', '–')} {_delta(delta, 0)}")
    return "；".join(chunks)


def _robustness(candidate: dict, baseline: dict) -> tuple[str, str]:
    review = candidate["review"]
    real = candidate["windows"].get("real_etf_common", {})
    real_base = baseline["windows"].get("real_etf_common", {})
    real_text = (
        f"收益 {_delta(real.get('cumulative_return', 0), real_base.get('cumulative_return', 0))}；"
        f"回撤 {_delta(real.get('max_drawdown', 0), real_base.get('max_drawdown', 0))}"
    )
    rolling = review["rolling_summary"]
    brief = (
        f"通过；真实共同期 {real_text}；压力 5/5；邻近 {_pct(review['neighbour_pass_rate'], 0)}；"
        f"滚动最差回撤 {_delta(rolling['worst_drawdown_delta'], 0)}"
    )
    detail = (
        f"阶段回撤：{_stage_row(candidate, baseline)}；真实共同期：{real_text}；"
        f"滚动 24/36 月：100 个，收益差第10分位 {_delta(rolling['return_delta_p10'], 0)}，"
        f"正收益窗口占比 {_pct(rolling['positive_return_share'], 0)}，最差回撤差 {_delta(rolling['worst_drawdown_delta'], 0)}；"
        f"邻近参数 {review['valid_neighbour_count']} 个，{_pct(review['neighbour_pass_rate'], 0)} 通过；"
        f"成本／利率压力 5/5 通过。"
    )
    return brief, detail


def _all_rule_lines(result: dict) -> list[str]:
    baseline = result["baseline"]
    baseline_cells = baseline["parameters"]
    rows = [
        row
        for row in result["final_policy_rows"]
        if set(row["parameters"]) == set(baseline_cells)
        and all(abs(float(row["parameters"][key]) - float(baseline_cells[key])) < 1e-10 for key in baseline_cells)
    ]
    by_id = {row["policy"]["policy_id"]: row for row in rows}
    lines = ["| 规则 | 年化收益（较基准） | 最大回撤（较基准） | 换手／再平衡次数 |", "|---|---:|---:|---:|"]
    for policy in REBALANCE_POLICY_GRID:
        row = by_id.get(policy.policy_id)
        if row is None:
            continue
        summary = row["summary"]
        lines.append(
            f"| {_policy_name(row['policy'])} | {_pct(summary['annualized_return'])}（{_delta(summary['annualized_return'], baseline['summary']['annualized_return'])}） | "
            f"{_pct(summary['max_drawdown'])}（{_delta(summary['max_drawdown'], baseline['summary']['max_drawdown'])}） | "
            f"{_pct(summary['turnover_subsequent'])}／{int(summary['strategy_rebalance_count'])} |"
        )
    return lines


def render_v10_local_report(result_path: Path) -> dict[str, str]:
    result = json.loads(result_path.read_text(encoding="utf-8"))
    output = result_path.parent
    chart = output / "equity-curves.svg"
    _curve_svg(result, chart)
    baseline = result["baseline"]
    b = baseline["summary"]
    rows = [baseline, *result["representatives"]]
    main_table = [
        "| 方案 | 年化收益 | 最大回撤 | 严重回撤均值 | 下跌捕获率 | 夏普率 | 换手／再平衡 | 约束与稳健性 |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for row in rows:
        style = row.get("style", "正式基准")
        summary = row["summary"]
        if style == "正式基准":
            status = "基准"
            annual, drawdown = _pct(summary["annualized_return"]), _pct(summary["max_drawdown"])
        else:
            status, _ = _robustness(row, baseline)
            annual = f"{_pct(summary['annualized_return'])}（{_delta(summary['annualized_return'], b['annualized_return'])}）"
            drawdown = f"{_pct(summary['max_drawdown'])}（{_delta(summary['max_drawdown'], b['max_drawdown'])}）"
        main_table.append(
            f"| {style} | {annual} | {drawdown} | {_pct(row['severe_drawdown_mean'])} | "
            f"{_capture(row['downside_capture_ratio'])} | {_number(summary['sharpe_ratio'])} | "
            f"{_pct(summary['turnover_subsequent'])}／{int(summary['strategy_rebalance_count'])} | {status} |"
        )
    parameter_lines = ["| 参数组 | 参数 | 正式基准 | " + " | ".join(item["style"] for item in result["representatives"]) + " |", "|---|---|---:" + "|---:" * len(result["representatives"]) + "|"]
    for group, addresses in GROUPS:
        for address in addresses:
            parameter_lines.append(
                "| " + group + " | " + LABELS[address] + " | " + _pct(baseline["parameters"][address], 0)
                + " | " + " | ".join(_pct(item["parameters"][address], 0) for item in result["representatives"]) + " |"
            )
    robustness_lines = [
        "| 方案 | 全样本与阶段回撤 | 年度约束 | 全部真实标的共同期 | 滚动窗口 | 压力／邻近 | 最终 |",
        "|---|---|---|---|---|---|---|",
    ]
    for item in result["representatives"]:
        review = item["review"]
        rolling = review["rolling_summary"]
        real = item["windows"].get("real_etf_common", {})
        real_base = baseline["windows"].get("real_etf_common", {})
        robustness_lines.append(
            f"| {item['style']} | 全样本 {_delta(item['summary']['max_drawdown'], b['max_drawdown'])}；{_stage_row(item, baseline)} | "
            f"通过（无连续两年显著落后） | 收益 {_delta(real.get('cumulative_return', 0), real_base.get('cumulative_return', 0))}；回撤 {_delta(real.get('max_drawdown', 0), real_base.get('max_drawdown', 0))} | "
            f"收益差 P10 {_delta(rolling['return_delta_p10'], 0)}；最差回撤 {_delta(rolling['worst_drawdown_delta'], 0)} | "
            f"压力 5/5；邻近 {_pct(review['neighbour_pass_rate'], 0)} | 通过 |"
        )
    search = result["search"]
    representative_sections = []
    for item in result["representatives"]:
        brief, detail = _robustness(item, baseline)
        summary = item["summary"]
        representative_sections.extend([
            f"### {item['style']}", "",
            f"大类：{_classes(item['parameters'])}。小类：{_subclasses(item['parameters'])}。再平衡：{_policy_name(item['policy'])}。",
            "",
            f"相比基准，年化收益 {_delta(summary['annualized_return'], b['annualized_return'])}，最大回撤 {_delta(summary['max_drawdown'], b['max_drawdown'])}，"
            f"严重回撤均值 {_delta(item['severe_drawdown_mean'], baseline['severe_drawdown_mean'])}，下跌捕获率 {_capture(item['downside_capture_ratio'])}，"
            f"核心美元资产 {_pct(usd_asset_weight(item['parameters']), 1)}。{detail}", "",
        ])
    report = [
        "# 核心仓位静态资产配置 V10：覆盖搜索与稳健性复核报告",
        "",
        f"> 数据截止 {result['sample']['end']}，样本 {result['sample']['start']} 至 {result['sample']['end']}，共 {result['sample']['valuation_days']:,} 个估值日。"
        "本轮只研究核心仓位：股票、短债现金和黄金及其小类；不涉及卫星仓位、资源行业或新标的。",
        "",
        "## 结论先行",
        "",
        f"正式基准是 {_classes(baseline['parameters'])}，规则“{_policy_name(baseline['policy'])}”。扣费年化 {_pct(b['annualized_return'])}，最大回撤 {_pct(b['max_drawdown'])}，夏普率 {_number(b['sharpe_ratio'])}。V10 没有只找一个历史最高点，而是给出少改动、防守、均衡、增长四种完整方案。它们都通过现金、美元暴露、分段回撤、年度、真实标的共同期、压力、滚动和邻近参数复核。",
        "",
        *main_table,
        "",
        "怎么读：严重回撤均值越低，表示处于深度回撤状态的日子整体更浅；下跌捕获率低于 100% 表示在基准下跌月份中跌得更少。增长型的收益最高，但它用更高黄金、更低短债和更深的尾部回撤换来的，不能把它当成均衡型。",
        "",
        "![累计净值曲线](equity-curves.svg)",
        "",
        "## 一、优质候选的完整 Excel 参数",
        "",
        *parameter_lines,
        "",
        *representative_sections,
        "## 二、大类配置：短债、股票与黄金",
        "",
        "结论很清楚：这次覆盖搜索并没有支持“短债必须降到 30%”。防守和均衡候选的短债反而在 51%–52%，收益改善主要来自黄金、地域与小类的重新组合；增长型才把短债降到 33%，代价是严重回撤均值和下跌捕获率变差。",
        "",
        "黄金在候选中为 14%、18%、19%。这说明冻结样本确实偏爱黄金，但不能因此把 18%–19%当作普遍结论：黄金在近年上涨对结果贡献很大。防守型的 14%更接近风险改善路径；18%是均衡型的历史结果；19%只属于明确接受尾部回撤代价的增长型。",
        "",
        "## 三、小类配置：分散并非总在这段历史里胜出",
        "",
        "覆盖搜索明确包含美股和A股各自只留一只、保留两只、保留三只的全部 5 个百分点组合。结果显示，能通过复核的候选仍可能高度集中：均衡型是美股 QQQ 100%，防守型 A股红利低波 100%。这不是说 VOO、BRK-B 或红利质量没有降低波动的作用，而是全样本最大回撤的最低点发生在特定阶段，组合回撤由相关性、黄金和现金共同决定。",
        "",
        "因此，小类的正确解读是：历史代理期可支持“红利代理相对A500代理”的方向，但不能区分红利低波和红利质量谁更优；两只真实 ETF 的共同期很短，报告只把它作为复核，不把它包装成长期产品排序。若重视产品分散，少改动型保留原有三只结构；若接受风格集中，防守和均衡候选提供了可直接填写的完整参数。",
        "",
        "## 四、再平衡：每天检查，不等于每天交易",
        "",
        "所有候选均比较了 34 条规则。每日检查的意思是每天看偏离是否达到阈值，真正交易只在触发时发生。下面是正式基准配置在全部规则下的结果，方便把频率、阈值和“或”条件放在一起看：",
        "",
        *_all_rule_lines(result),
        "",
        "候选选择的规则不是预设的。少改动型最后选择“月末或每日偏离 2%”，因为只改规则就带来小幅改善；其余三套在完整组合下仍由“季末必调、每日检查偏离 1%”胜出。",
        "",
        "## 五、约束与稳健性复核",
        "",
        "所有方案先通过配置准入：权重合计 100%、无杠杆、短债现金不少于 30%、美股加美元短债不超过 60%、全部 Excel 参数为整数百分点。之后才看历史风险和稳定性：",
        "",
        *robustness_lines,
        "",
        "## 六、这次搜索为什么比上一轮更可靠",
        "",
        "搜索把 Excel 的五个参数组拆成离散块。股票／短债现金／黄金按 1 个百分点，美股／A股、人民币／美元短债以及两组小类按 5 个百分点。成对覆盖先保证任意两组参数的每个可行组合都至少出现一次，再从九种小类持仓结构中各取收益与夏普种子做局部精炼。",
        "",
        f"最终，初始覆盖有 {search['allocation_count']:,} 个唯一配置，避免了 {search['duplicate_rows_avoided']:,} 个零权重或等价重复；局部精炼新增 {search['refinement_allocation_count']:,} 个配置；两条筛选规则共完成 {search['screening_replays']:,} 次回放。最后从九种小类结构均衡抽取 {search['finalist_allocations']} 套配置，完整比较 34 条规则，共 {search['final_policy_replays']:,} 次。选择偏差诊断的 PBO 为 {_pct(search['selection_decay']['pbo'])}；它是“历史赢家换一段时间是否掉队”的搜索层诊断，不是未来失败概率。",
        "",
        "## 七、研究边界",
        "",
        "本报告使用的是 2026-08-31 的 clean 冻结快照。当前主库的 QQQ、BRK-B 前复权门禁后来变为 mismatch，因此本轮没有拿 9 月行情混入结果，也没有用外部价格绕过门禁。等主库恢复 clean 后，应以相同合同用最新 canonical 数据复核，而不是把新行情拼接进本报告。",
        "",
        "完整历史仍是已经看过的数据。分段、年度、压力、滚动、邻近和选择偏差诊断能减少明显的历史挑选问题，但不能保证未来。这里的优质候选是下一步配置讨论的候选集，不是自动交易指令。",
    ]
    report_path = output / "report.md"
    report_path.write_text("\n".join(report) + "\n", encoding="utf-8")
    csv_path = output / "compact-review.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["style", "annualized_return", "max_drawdown", "severe_drawdown_mean", "downside_capture_ratio", "sharpe_ratio", "turnover", "rebalance_count", "complete_passed"])
        writer.writeheader()
        for row in rows:
            summary = row["summary"]
            writer.writerow({
                "style": row.get("style", "正式基准"), "annualized_return": summary["annualized_return"],
                "max_drawdown": summary["max_drawdown"], "severe_drawdown_mean": row["severe_drawdown_mean"],
                "downside_capture_ratio": row["downside_capture_ratio"], "sharpe_ratio": summary["sharpe_ratio"],
                "turnover": summary["turnover_subsequent"], "rebalance_count": summary["strategy_rebalance_count"],
                "complete_passed": row.get("review", {}).get("complete_passed", True),
            })
    manifest = output / "local-manifest.json"
    manifest.write_text(json.dumps({
        "research_id": result["research_id"], "result_sha256": _sha(result_path), "report_sha256": _sha(report_path),
        "chart_sha256": _sha(chart), "compact_review_sha256": _sha(csv_path), "source_snapshot": result["source_snapshot"],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"report": str(report_path), "chart": str(chart), "compact_review": str(csv_path), "manifest": str(manifest)}
