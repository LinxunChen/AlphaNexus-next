"""Human-readable V12 report from one frozen research result."""

from __future__ import annotations

import csv
import hashlib
import json
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import escape

from alphanexus.backtest.static_allocation_parameters import GROUPS
from alphanexus.reporting.static_allocation_v10 import (
    LABELS,
    _capture,
    _classes,
    _delta,
    _number,
    _pct,
    _policy_name,
    _subclasses,
)

if TYPE_CHECKING:
    from pathlib import Path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _checks(item: dict[str, Any]) -> str:
    if "classification" not in item:
        return "基准"
    failed = [name for name, value in item["classification"]["configuration_checks"].items() if not value]
    return "通过" if not failed else "未通过：" + "、".join(failed)


def _robust(item: dict[str, Any]) -> str:
    if "classification" not in item:
        return "基准"
    return "通过" if item["classification"]["hard_robustness_passed"] else "未通过"


def _curve_svg(result: dict[str, Any], output: Path, items: list[dict[str, Any]]) -> None:
    curves = [[float(row["nav"]) for row in result["baseline_curve"]], *[[float(row["nav"]) for row in item["curve"]] for item in items]]
    labels = ["正式基准", *[str(item["style"]) for item in items]]
    normal = [[value / curve[0] * 100 for value in curve] for curve in curves]
    values = [value for curve in normal for value in curve]
    lower, upper = min(values), max(values)
    lower, upper = lower - max(2, (upper - lower) * .06), upper + max(2, (upper - lower) * .06)
    width, height, left, top, bottom = 900, 420, 52, 32, 50
    chart_w, chart_h = width - left - 18, height - top - bottom
    def points(curve: list[float]) -> str:
        return " ".join(f"{left + i / max(len(curve)-1, 1) * chart_w:.1f},{top + (upper-v)/(upper-lower)*chart_h:.1f}" for i, v in enumerate(curve))
    colors = ["#64748b", "#0f766e", "#2563eb", "#b45309", "#be123c", "#7c3aed"]
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">', '<rect width="100%" height="100%" fill="white"/>', '<text x="52" y="18" font-size="14" fill="#0f172a">累计收益曲线（起点 = 100，已扣成本）</text>']
    for share in range(5):
        value = lower + (upper - lower) * share / 4
        y = top + (upper - value) / (upper - lower) * chart_h
        svg += [f'<line x1="{left}" x2="{left+chart_w}" y1="{y:.1f}" y2="{y:.1f}" stroke="#e2e8f0"/>', f'<text x="4" y="{y+4:.1f}" font-size="11" fill="#64748b">{value:.0f}</text>']
    for index, (curve, label) in enumerate(zip(normal, labels, strict=True)):
        color = colors[index % len(colors)]
        svg += [f'<polyline points="{points(curve)}" fill="none" stroke="{color}" stroke-width="2.2"/>', f'<rect x="{left + index*140}" y="{height-25}" width="10" height="10" fill="{color}"/>', f'<text x="{left+15+index*140}" y="{height-16}" font-size="11" fill="#334155">{escape(label)}</text>']
    svg.append("</svg>")
    output.write_text("\n".join(svg), encoding="utf-8")


def _main_row(label: str, item: dict[str, Any], baseline: dict[str, Any], *, valuation_days: int) -> str:
    summary, base = item["summary"], baseline["summary"]
    delta = "基准" if item is baseline else _delta(summary["annualized_return"], base["annualized_return"])
    dd = "基准" if item is baseline else _delta(summary["max_drawdown"], base["max_drawdown"])
    sharp = "基准" if item is baseline else f"{float(summary['sharpe_ratio']) - float(base['sharpe_ratio']):+.3f}"
    sample_years = max(float(valuation_days) / 252.0, 1.0 / 252.0)
    annual_rebalances = float(summary["strategy_rebalance_count"]) / sample_years
    burden = f"{annual_rebalances:.1f} 次／年；{_pct(summary.get('annualized_turnover_subsequent'))}"
    return f"| {label} | {_pct(summary['annualized_return'])}（{delta}） | {_pct(summary['max_drawdown'])}（{dd}） | {_pct(item['severe_drawdown_mean'])} | {_capture(item['downside_capture_ratio'])} | {_number(summary['sharpe_ratio'])}（{sharp}） | {burden} | {_checks(item)}；{_robust(item)} |"


def _parameter_table(baseline: dict[str, Any], candidates: list[dict[str, Any]]) -> list[str]:
    labels = [item["style"] for item in candidates]
    lines = ["| 参数组 | Excel 参数 | 正式基准 | " + " | ".join(labels) + " |", "|---|---|---:" + "|---:" * len(labels) + "|"]
    for group, addresses in GROUPS:
        for address in addresses:
            lines.append(f"| {group} | {LABELS[address]} | {_pct(baseline['parameters'][address], 0)} | " + " | ".join(_pct(item['parameters'][address], 0) for item in candidates) + " |")
    return lines


def _robustness_row(
    item: dict[str, Any], baseline: dict[str, Any], sample: dict[str, Any], real_common_start: str
) -> list[str]:
    review, safety = item["review"], item["classification"]["drawdown_safety"]
    wins = review.get("rolling", [])
    def win_rate(months: int) -> str:
        subset = [row for row in wins if row.get("months") == months]
        return "无法检查" if not subset else _pct(sum(row["return_delta"] > 0 for row in subset) / len(subset), 0)
    real, real_base = item["windows"].get("real_etf_common", {}), baseline["windows"].get("real_etf_common", {})
    stress = review["stress"]
    stress_pass = sum(bool(row["passed"]) for row in stress)
    worst_stress = min((float(row["candidate"]["annualized_return"]) - float(row["baseline"]["annualized_return"]) for row in stress), default=float("nan"))
    neighbour = review.get("neighbour_pass_rate")
    bad_years = review["risk"].get("bad_years", [])
    consecutive = not review["risk"].get("checks", {}).get("no_consecutive_bad_years", False)
    year_text = "无" if not bad_years else "、".join(str(year) for year in bad_years)
    worst = float(safety["worst_drawdown_delta"])
    drawdown_text = (
        f"最差仍比基准少跌 {abs(worst) * 100:.2f} 个百分点"
        if worst >= 0
        else f"最差比基准多跌 {abs(worst) * 100:.2f} 个百分点"
    )
    return [
        f"| 不同时间是否稳定 | {drawdown_text}（{safety['worst_drawdown_source']}）；2年／3年滚动胜率 {win_rate(24)}／{win_rate(36)}；连续两年明显落后：{'是' if consecutive else '否'}；单年明显落后：{year_text} |",
        f"| 真实ETF是否支持 | 共同期 {real_common_start} 至 {sample['end']}；累计收益差 {_delta(real.get('cumulative_return', 0), real_base.get('cumulative_return', 0))}，回撤差 {_delta(real.get('max_drawdown', 0), real_base.get('max_drawdown', 0))}；{'通过' if review['real_common_passed'] else '未通过'} |",
        f"| 假设变差是否撑得住 | {stress_pass}/{len(stress)} 个压力情景通过；最差年化收益差 {_delta(worst_stress, 0)} |",
        f"| 比例微调是否稳定 | 有效邻居 {review.get('valid_neighbour_count', 0)} 个；底线通过率 {'无法检查' if neighbour is None else _pct(neighbour, 0)}；{'通过' if item['classification']['strong_recommendation_passed'] else '未达到主推荐标准'} |",
    ]


def _same_parameters(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return left.keys() == right.keys() and all(abs(float(left[key]) - float(right[key])) <= 1e-10 for key in left)


def render_v12_local_report(result_path: Path) -> dict[str, str]:
    result = json.loads(result_path.read_text(encoding="utf-8"))
    output, baseline = result_path.parent, result["baseline"]
    defaults = [item for item in result["representatives"] if item["classification"]["tier"] == "默认推荐"]
    all_default_parameters_unchanged = bool(defaults) and all(
        _same_parameters(item["parameters"], baseline["parameters"]) for item in defaults
    )
    reviewed = list(result.get("review_cache", {}).values())
    changed_reviewed = [item for item in reviewed if not _same_parameters(item["parameters"], baseline["parameters"])]
    historical_compatibility_complete = bool(result.get("historical_compatibility", {}).get("complete"))
    chart = output / "equity-curves.svg"
    _curve_svg(result, chart, defaults)
    main = ["| 方案 | 年化收益 | 最大回撤 | 严重回撤均值 | 下跌捕获率 | 夏普率 | 交易负担 | 配置条件与稳健性复核 |", "|---|---:|---:|---:|---:|---:|---:|---|"]
    valuation_days = int(result["sample"]["valuation_days"])
    main.append(_main_row("正式基准", baseline, baseline, valuation_days=valuation_days))
    main.extend(_main_row(item["style"], item, baseline, valuation_days=valuation_days) for item in defaults)
    candidate_cards = []
    for item in defaults:
        candidate_cards += [f"### {item['style']}", "", f"大类：{_classes(item['parameters'])}。", "", f"小类：{_subclasses(item['parameters'])}。", "", f"再平衡：{_policy_name(item['policy'])}；年化成本拖累 {_pct(item.get('annualized_cost_drag'))}。", ""]
    robust = []
    real_common_start = result["proxy_identifiability"]["all_real_common_start"]
    for item in defaults:
        robust += [f"### {item['style']}", "", "| 检查项目 | 结果 |", "|---|---|"] + _robustness_row(
            item, baseline, result["sample"], real_common_start
        ) + [""]
    search = result["search"]
    report = [
        "# 核心仓位静态资产配置 V12：统一口径后的完整研究报告", "",
        "## 1. 实验配置", "",
        f"基准是 `config/portfolio_strategies.json` 的正式核心策略；核心仓位固定占全资产 80%，本轮不读取 Excel 来决定这一比例。数据截止 {result['sample']['end']}，共 {result['sample']['valuation_days']:,} 个估值日，全部使用冻结的 canonical 前复权行情、汇率和短端利率。决策在收盘后、下一当地开盘成交，并已计入配置中的交易成本。", "",
        "| 读表指标 | 用人话说 |", "|---|---|", "| 年化收益 | 整段投资扣成本后的复利增长，折算为每年。 |", "| 最大回撤 | 历史上从一个高点到后来低点，最深跌了多少。 |", "| 严重回撤均值 | 最深的 5% 日子平均离高点有多远，反映深跌时通常有多难受。 |", "| 下跌捕获率 | 基准下跌的月份里，候选承受了基准多少跌幅；低于 100% 通常更抗跌。 |", "| 夏普率 | 相比人民币短端利率，每承担一份波动拿到多少额外收益。 |", "| 交易负担 | 平均每年主动调仓次数与双边换手率；日检不等于每天交易。 |", "",
        "配置硬条件为：核心短债现金至少 30%、核心内美股加美元短债不高于 60%、全资产黄金不高于 10%、无杠杆、权重守恒，新的建议均为整数百分点。主推荐仍要求中美股票各至少两只、单只不超过组内 70%，更集中方案只作对照。", "",
        "| 候选类别 | 评价标准与选择顺序 | 适用场景 |", "|---|---|---|",
        "| 少改动型 | 先通过全部门槛；优先与正式配置差异最小，其次选择交易负担更低的方案。 | 认可现有配置，只想做小幅、容易执行的改进。 |",
        "| 稳健防守型 | 严重回撤均值不高于基准、下跌捕获率不高于 100%；先比较下跌体验，再看收益。 | 更在意少跌、拿得住，愿意接受少赚一些。 |",
        "| 全局均衡型 | 年化收益至少比基准高 0.5 个百分点且夏普不下降；再比较回撤和交易负担。 | 想选一套长期核心基准，兼顾增长与持有体验。 |",
        "| 收益增强型 | 在全部门槛内优先年化收益，其次比较夏普、回撤和交易负担。 | 能接受更明显的配置变化，希望提高长期收益。 |",
        "| 结构精简型 | 在收益或夏普改善的前提下，优先减少股票小类数量，再比较收益、回撤和交易负担。 | 希望减少持仓和维护成本，接受适度集中。 |", "",
        "五类候选使用同一套硬条件和稳健性复核，只是通过之后的选择顺序不同；某一类没有合格方案时留空，不为凑齐五类而降低标准。", "",
        "## 2. 结论：优质候选及相对基准的变化", "", *main, "",
        (
            "历史兼容复核已完成：仍有决策价值的旧候选已经在本轮同一冻结输入和等效再平衡语义下重新检查。"
            if historical_compatibility_complete
            else "重要校正：本轮没有完成历史优质候选的同输入强制复核，因此这份结果只能说明本轮搜索队列找到了什么，不能据此否定上一版候选，也不能作为替代上一版结论的完整报告。"
        ), "",
        (
            "结论先行：本轮搜索队列没有找到一套更改大类或小类参数后仍能通过全部主推荐门槛的方案；由于历史兼容复核缺失，这不是对旧配置候选的否定。"
            if all_default_parameters_unchanged and not historical_compatibility_complete
            else "结论先行：本轮没有找到一套更改大类或小类参数后，仍能通过全部主推荐门槛的方案；两套优质候选都保留正式配置，改善来自更合适的再平衡规则。"
            if all_default_parameters_unchanged
            else "结论先行：优质候选的完整参数已列在下表；它们均同时满足配置硬条件和完整稳健性复核。"
        ), "",
        "主表只保留直接帮助决策的七类信息。所有“通过”都同时满足配置硬条件和完整稳健性复核；未完成的检查不能写成通过。", "",
        "## 3. 每套候选的完整 Excel 大类和小类参数", "", *_parameter_table(baseline, defaults), "", *candidate_cards,
        "## 4. 累计收益曲线", "", "![累计收益曲线](equity-curves.svg)", "",
        "## 5. 大类配置分析", "",
        (
            f"结论先行：进入完整复核的 {len(reviewed)} 个优先候选中，有 {len(changed_reviewed)} 个改变了大类或小类参数，但没有一个达到主推荐标准。由于历史候选没有被强制纳入同输入复核，这只能说明搜索覆盖不完整，不能推出大类参数不该调整。"
            if all_default_parameters_unchanged and not historical_compatibility_complete
            else f"结论先行：进入完整复核的 {len(reviewed)} 个优先候选中，有 {len(changed_reviewed)} 个改变了大类或小类参数，但没有一个改变配置后仍达到主推荐标准。因此这轮不建议改股票／短债现金／黄金的大类参数。"
            if all_default_parameters_unchanged
            else "结论先行：大类变化只在现金、美元暴露和黄金上限内寻找收益与回撤更平衡的位置；完整变化已列在前面的 Excel 参数表中。"
        ), "",
        "## 6. 小类配置分析", "",
        (
            "结论先行：本轮确实搜索了小类，但历史优质候选没有被强制回放，所以当前队列不足以支持“小类暂不调整”的结论。红利低波和红利质量在早期共用代理，长历史只能可靠识别红利合计与 A500 的方向；两只红利产品的精确内部配比仍以真实 ETF 共同期为准。"
            if all_default_parameters_unchanged and not historical_compatibility_complete
            else "结论先行：小类不是没有搜索，而是改变小类的高收益候选在完整复核中没有达到主推荐标准，所以正式小类比例暂不改。红利低波和红利质量在早期共用代理，长历史只能可靠识别红利合计与 A500 的方向；两只红利产品的精确内部配比仍以真实 ETF 共同期为准。"
            if all_default_parameters_unchanged
            else "结论先行：小类同时纳入搜索，而不是默认沿用原比例。红利低波和红利质量在早期共用代理，长历史只能可靠识别红利合计与 A500 的方向；两只红利产品的精确内部配比以真实 ETF 共同期为准。"
        ), "",
        "## 7. 再平衡建议", "", "正式规则已与 Excel 对齐：每日检查每一个股票小类和现金币种的全资产 gap，任一达到阈值即触发；固定核心占比为 80%，所以全资产 1%／2%／3% 分别对应核心内 1.25%／2.50%／3.75%。实盘 Excel 会随卫星仓位变化，仍以实际全资产 gap 为准。初筛与精炼均比较 22 条日检、月检、季检和“或”规则；4%／5%不参加本轮寻优。", "",
        "## 8. 为什么这些结果比较可靠", "", f"本轮初始成对覆盖 {search['allocation_count']:,} 套配置，局部精炼 {search['refinement_allocation_count']:,} 套；初筛和精炼均跑 22 条主规则，实际筛选回放 {search['screening_replays']:,} 次。候选先经过阶段、年度、24／36 个月滚动、真实 ETF 共同期、成本／利率压力和邻近参数复核，再从公开 Pareto 前沿按风格规则选择。PBO 和配对区块重抽样只用来提醒选择偏差和不确定性，放在附件，不被伪装成独立样本外证明。", "", *robust,
        "## 9. 计算口径与研究边界", "", "同一日期的比较均使用相同数据、成本和成交语义。年化双边换手率按每笔成交额除以当时决策净值后年化，首次建仓不计入；成本拖累则用同配置、同规则的无成本回放与含成本回放比较。真实共同期短，不等于已经取得长期证据；回测也不能消除未来市场结构变化。", "",
        "## 10. 附件：技术台账与历史兼容结果", "", f"行情 revision：`{result['source_snapshot']['market_data_revision_id']}`；输入哈希：`{result['source_snapshot']['input_content_hash']}`；协议哈希：`{result['protocol_hash']}`；历史兼容复核：{'完成' if historical_compatibility_complete else '未完成'}。完整搜索台账、分片、重抽样和规则敏感性保存在本地研究目录；本报告只读，不改数据库、Excel、Dashboard、思源或交易。", "",
    ]
    report_path = output / "report.md"
    report_path.write_text("\n".join(report), encoding="utf-8")
    compact = output / "compact-review.csv"
    with compact.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["style", "annualized_return", "max_drawdown", "severe_drawdown_mean", "downside_capture_ratio", "sharpe_ratio", "annualized_turnover", "rebalance_count", "constraints_passed", "robustness_passed", "worst_drawdown_delta", "neighbour_pass_rate"])
        writer.writeheader()
        for item in [baseline, *defaults]:
            summary = item["summary"]
            classification = item.get("classification", {})
            writer.writerow({"style": item.get("style", "正式基准"), "annualized_return": summary["annualized_return"], "max_drawdown": summary["max_drawdown"], "severe_drawdown_mean": item["severe_drawdown_mean"], "downside_capture_ratio": item["downside_capture_ratio"], "sharpe_ratio": summary["sharpe_ratio"], "annualized_turnover": summary.get("annualized_turnover_subsequent"), "rebalance_count": summary["strategy_rebalance_count"], "constraints_passed": all(classification.get("configuration_checks", {}).values()) if classification else True, "robustness_passed": classification.get("hard_robustness_passed", True), "worst_drawdown_delta": classification.get("drawdown_safety", {}).get("worst_drawdown_delta"), "neighbour_pass_rate": item.get("review", {}).get("neighbour_pass_rate")})
    manifest = output / "local-manifest.json"
    manifest.write_text(json.dumps({"research_id": result["research_id"], "research_version": "V12", "config_hash": result["config_hash"], "market_data_revision_id": result["source_snapshot"]["market_data_revision_id"], "data_end": result["sample"]["end"], "protocol_hash": result["protocol_hash"], "result_sha256": _sha(result_path.with_name("result.json")), "report_sha256": _sha(report_path), "chart_sha256": _sha(chart), "compact_review_sha256": _sha(compact), "published": False}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"report": str(report_path), "chart": str(chart), "compact_review": str(compact), "manifest": str(manifest)}
