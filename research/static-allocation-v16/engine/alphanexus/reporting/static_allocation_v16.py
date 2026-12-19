"""Reader-oriented V16 static-allocation report and technical appendix."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from alphanexus.backtest.static_allocation_parameters import fingerprint
from alphanexus.reporting.static_allocation_v10 import _pct
from alphanexus.reporting.static_allocation_v12 import _robustness_row
from alphanexus.reporting.static_allocation_v14 import (
    _historical_table,
    _main_row,
    _write_curve_artifacts,
)
from alphanexus.reporting.static_allocation_v15 import _concentration_table, _search_ledger

REPORT_SCHEMA_VERSION = "static-allocation-reader-v4"
REPORT_SECTIONS = (
    "研究哲学：核心仓要解决什么",
    "研究设计：怎样从问题走到候选",
    "结论：优质候选及相对基准的变化",
    "每套候选的完整配置参数",
    "累计收益曲线",
    "大类配置分析",
    "小类配置分析",
    "人工校正：数据回答不了的问题",
    "怎样执行，以及什么会改变结论",
    "可靠性证据与研究边界",
)
TECHNICAL_APPENDIX_SECTIONS = (
    "六维木桶法的完整结果",
    "人工校正诊断",
    "每套候选的完整稳健性结果",
    "历史候选复核",
    "搜索覆盖与集中度诊断",
    "选择偏差与不确定性",
    "认证与可追溯信息",
)
REQUIRED_TABLE_HEADERS = (
    "| 方案 | 年化收益 | 最大回撤 | 严重回撤均值 | 下跌捕获率 | 夏普率 | 交易负担 | 研究门槛 |",
    "| 候选 | 这套组合的特点 | 需要接受什么 | 更适合什么需求 |",
    "| 配置类型 | 股票 | 短债现金 | 黄金 | 美股 | A股 | 人民币短债 | 美元短债 |",
    "| 配置类型 | VOO | QQQ | BRK-B |",
    "| 配置类型 | 红利低波 | 红利质量 | A500 |",
    "| 大类 | 正式基准 | 均衡候选 | 怎么理解 |",
    "| 小类 | 正式基准 | 均衡候选 | 怎么理解 |",
    "| 候选用途 | 首先保护什么 | 怎样比较 |",
    "| 复核关口 | 主要检查 | 没通过意味着什么 |",
    "| A500占A股仓位 | 全样本收益差 | 滚动收益差 | 全样本回撤差 | 滚动回撤差 | 全样本夏普差 | 滚动夏普差 | 最大遗憾 | 27组第一名 | 完整复核 |",
    "| 对照方案 | 年化收益 | 最大回撤 | 严重回撤均值 | 下跌捕获率 | 夏普率 | 交易负担 |",
    "| 证据 | 本轮结果 | 怎么读 |",
)
TECHNICAL_REQUIRED_TABLE_HEADERS = (
    "| 全局均衡候选 | 全样本收益差 | 滚动稳健收益差 | 全样本回撤差 | 滚动稳健回撤差 | 全样本夏普差 | 滚动稳健夏普差 | 最大遗憾 |",
    "| 历史候选 | 关键参数 | 年化收益 | 最大回撤 | 严重回撤均值 | 下跌捕获率 | 夏普率 | 交易负担 | 完整复核 |",
    "| 搜索阶段 | 理论或预算量 | 生成前底线过滤 | 实际生成 | 去重剔除 | 进入回测 |",
    "| 美股有效小类 | A股有效小类 | 进入细搜索 |",
    "| 候选 | 美股有效小类 | 美股最大单项 | A股有效小类 | A股最大单项 | 年化收益 | 最大回撤 |",
    "| A500占A股仓位 | 分片内审阅数 | 最优候选 | 完整复核 | 未通过子项 |",
    "| 来源均衡候选 | A股内部比例 | 年化收益 | 最大回撤 | 夏普 | 完整复核 | 未通过子项 |",
    "| 汇率方向与幅度 | 美元现金利率变化 | 候选 | 年化收益差 | 夏普差 | 是否反转 |",
)
STYLE_ORDER = ("少改动型", "稳健防守型", "全局均衡型", "收益增强型")
_OBVIOUS_AI_PHRASES = (
    "当然！",
    "您说得完全正确",
    "希望这对您有帮助",
    "深入探讨",
    "至关重要",
    "这不仅仅是",
    "不断演变的格局",
)


def _style_position(style: str) -> tuple[int, str]:
    return next(
        ((index, style) for index, name in enumerate(STYLE_ORDER) if name in style),
        (len(STYLE_ORDER), style),
    )


def _display_style(style: str) -> str:
    if "收益增强型" in style and "结构精简型" in style:
        return "收益增强型"
    if style == "全局均衡型":
        return "全局均衡型（当前首选）"
    if "并列领跑2" in style:
        return "尺度敏感性备选A"
    if "并列领跑3" in style:
        return "尺度敏感性备选B"
    return style


def _display_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**item, "style": _display_style(str(item["style"]))} for item in candidates]


def _balanced(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in candidates if "全局均衡型" in str(item["style"])]


def _signed_percentage_points(value: float) -> str:
    return f"{value * 100:+.2f}个百分点"


def _signed_number(value: float) -> str:
    return f"{value:+.3f}"


def _weight_range(items: list[dict[str, Any]], key: str) -> str:
    values = [float(item["parameters"][key]) for item in items]
    low, high = min(values), max(values)
    return f"{low:.0%}" if abs(high - low) < 1e-12 else f"{low:.0%}～{high:.0%}"


def _candidate_summary(candidates: list[dict[str, Any]], selection: dict[str, Any]) -> str:
    if not _balanced(candidates):
        return "本轮没有通过完整复核的全局均衡型候选。"
    primary = _balanced(candidates)[0]
    maximum = float(primary["robust_selection"]["maximum_regret"])
    if selection.get("unique_default_allocation_identity"):
        return f"六维木桶法选出的当前首选最大遗憾为{maximum:.2f}，并通过唯一稳定认证。"
    return (
        f"六维木桶法选出的当前首选最大遗憾为{maximum:.2f}。它在中央尺度下明确排第一，"
        "但没有达到27组中至少赢22组且每组都进前三的唯一稳定认证。"
        "另外两套只作为尺度敏感性备选，不与当前首选等权推荐。"
    )


def _candidate_reading_table(candidates: list[dict[str, Any]], baseline: dict[str, Any]) -> list[str]:
    lines = [
        "| 候选 | 这套组合的特点 | 需要接受什么 | 更适合什么需求 |",
        "|---|---|---|---|",
    ]
    baseline_summary = baseline["summary"]
    for item in candidates:
        style = str(item["style"])
        summary = item["summary"]
        return_delta = float(summary["annualized_return"]) - float(baseline_summary["annualized_return"])
        drawdown_delta = float(summary["max_drawdown"]) - float(baseline_summary["max_drawdown"])
        sharpe_delta = float(summary["sharpe_ratio"]) - float(baseline_summary["sharpe_ratio"])
        if "少改动型" in style:
            feature = f"尽量贴近现状；年化收益变化{_signed_percentage_points(return_delta)}"
            tradeoff = (
                f"最大回撤变化{_signed_percentage_points(drawdown_delta)}，"
                f"下跌捕获率{float(item['downside_capture_ratio']):.1f}%"
            )
            fit = "不想大改，只希望温和优化"
        elif "稳健防守型" in style:
            feature = (
                f"最大回撤改善{_signed_percentage_points(drawdown_delta)}，"
                f"下跌捕获率{float(item['downside_capture_ratio']):.1f}%"
            )
            tradeoff = (
                f"年化收益变化{_signed_percentage_points(return_delta)}；"
                f"全期主动调仓{int(summary['strategy_rebalance_count'])}次"
            )
            fit = "更在意下跌时少受伤"
        elif "全局均衡型" in style:
            robust = item["robust_selection"]
            feature = (
                f"全期收益{_signed_percentage_points(return_delta)}、回撤{_signed_percentage_points(drawdown_delta)}、"
                f"夏普{_signed_number(sharpe_delta)}"
            )
            tradeoff = (
                f"不利滚动窗口收益{_signed_percentage_points(float(robust['rolling_return_delta']))}、"
                f"回撤{_signed_percentage_points(float(robust['rolling_drawdown_delta']))}、"
                f"夏普{_signed_number(float(robust['rolling_sharpe_delta']))}"
            )
            fit = "把长期增长和坏时点体验放在一起权衡"
        else:
            feature = (
                f"年化收益变化{_signed_percentage_points(return_delta)}，"
                f"夏普变化{_signed_number(sharpe_delta)}"
            )
            tradeoff = (
                f"最大回撤变化{_signed_percentage_points(drawdown_delta)}；"
                "更重视收益，不代表其他维度可以不设底线"
            )
            fit = "已满足风险门槛，并愿意承受更鲜明的风格暴露"
        lines.append(f"| {_display_style(style)} | {feature} | {tradeoff} | {fit} |")
    return lines


def _robust_metric_table(candidates: list[dict[str, Any]]) -> list[str]:
    lines = [
        "| 全局均衡候选 | 全样本收益差 | 滚动稳健收益差 | 全样本回撤差 | 滚动稳健回撤差 | 全样本夏普差 | 滚动稳健夏普差 | 最大遗憾 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in _balanced(candidates):
        metric = item["robust_selection"]
        lines.append(
            f"| {_display_style(str(item['style']))} | {_pct(metric['full_return_delta'])} | {_pct(metric['rolling_return_delta'])} | "
            f"{_pct(metric['full_drawdown_delta'])} | {_pct(metric['rolling_drawdown_delta'])} | "
            f"{float(metric['full_sharpe_delta']):.3f} | {float(metric['rolling_sharpe_delta']):.3f} | "
            f"{float(metric['maximum_regret']):.2f} |"
        )
    return lines


def _parameter_tables(baseline: dict[str, Any], candidates: list[dict[str, Any]]) -> list[str]:
    rows = [("正式基准", baseline["parameters"]), *[(str(item["style"]), item["parameters"]) for item in candidates]]
    groups = (
        (
            "### 4.1 大类、地区与现金币种",
            "| 配置类型 | 股票 | 短债现金 | 黄金 | 美股 | A股 | 人民币短债 | 美元短债 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
            ("B50", "B52", "B54", "C50", "D50", "C52", "D52"),
        ),
        (
            "### 4.2 美股小类",
            "| 配置类型 | VOO | QQQ | BRK-B |",
            "|---|---:|---:|---:|",
            ("O2", "O4", "O6"),
        ),
        (
            "### 4.3 A股小类",
            "| 配置类型 | 红利低波 | 红利质量 | A500 |",
            "|---|---:|---:|---:|",
            ("O8", "O9", "O10"),
        ),
    )
    lines: list[str] = []
    for heading, header, separator, keys in groups:
        lines.extend([heading, "", header, separator])
        for label, parameters in rows:
            values = " | ".join(f"{float(parameters[key]):.0%}" for key in keys)
            lines.append(f"| {label} | {values} |")
        lines.append("")
    return lines[:-1]


def _primary_a500_variants(audit: dict[str, Any]) -> list[dict[str, Any]]:
    return list(audit["a_share_core_representation"]["primary_controlled_variants"])


def _a500_wooden_bucket_table(audit: dict[str, Any]) -> list[str]:
    lines = [
        "| A500占A股仓位 | 全样本收益差 | 滚动收益差 | 全样本回撤差 | 滚动回撤差 | 全样本夏普差 | 滚动夏普差 | 最大遗憾 | 27组第一名 | 完整复核 |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for item in _primary_a500_variants(audit):
        selection = item["wooden_bucket_selection"]
        metric = selection["six_metric_deltas"]
        lines.append(
            f"| {float(item['a500_share']):.0%} | {_pct(metric['full_return_delta'])} | "
            f"{_pct(metric['rolling_return_delta'])} | {_pct(metric['full_drawdown_delta'])} | "
            f"{_pct(metric['rolling_drawdown_delta'])} | {float(metric['full_sharpe_delta']):.3f} | "
            f"{float(metric['rolling_sharpe_delta']):.3f} | {float(selection['maximum_regret']):.2f} | "
            f"{int(selection['sensitivity_wins'])} | {item['tier']} |"
        )
    return lines


def _a500_effect_table(audit: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    variants = {round(float(item["a500_share"]), 2): item for item in _primary_a500_variants(audit)}
    rows = [("正式基准", baseline), ("算法首选：A500 0%", variants[0.0]), ("人工建议：A500 10%", variants[0.1])]
    lines = [
        "| 对照方案 | 年化收益 | 最大回撤 | 严重回撤均值 | 下跌捕获率 | 夏普率 | 交易负担 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for label, item in rows:
        summary = item["summary"]
        lines.append(
            f"| {label} | {_pct(float(summary['annualized_return']))} | "
            f"{_pct(float(summary['max_drawdown']))} | {_pct(float(item['severe_drawdown_mean']))} | "
            f"{float(item['downside_capture_ratio']):.1f}% | {float(summary['sharpe_ratio']):.3f} | "
            f"{float(summary['strategy_rebalance_count']):.0f}次；{_pct(float(summary['annualized_turnover_subsequent']))} |"
        )
    return lines


def _a500_recommendation_text(audit: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    variants = {round(float(item["a500_share"]), 2): item for item in _primary_a500_variants(audit)}
    zero, corrected = variants[0.0], variants[0.1]
    zero_selection = zero["wooden_bucket_selection"]
    corrected_selection = corrected["wooden_bucket_selection"]
    delta = corrected_selection["delta_vs_zero_a500"]
    metrics_zero = zero_selection["six_metric_deltas"]
    metrics_corrected = corrected_selection["six_metric_deltas"]
    rolling_drawdown_change = metrics_corrected["rolling_drawdown_delta"] - metrics_zero["rolling_drawdown_delta"]
    rolling_sharpe_change = metrics_corrected["rolling_sharpe_delta"] - metrics_zero["rolling_sharpe_delta"]
    corrected_summary = corrected["summary"]
    baseline_summary = baseline["summary"]
    return [
        f"在五档A500受控比较中，0%在27种比较尺度中赢得{int(zero_selection['sensitivity_wins'])}次；"
        f"10%赢得{int(corrected_selection['sensitivity_wins'])}次。次数只描述这五档的排序，不是未来胜率，也不是完整搜索池的唯一稳定认证。",
        "",
        f"0%在{int(zero_selection['sensitivity_top3'])}/27组中进入前三；"
        f"10%在{int(corrected_selection['sensitivity_top3'])}/27组中进入前三。"
        f"完整复核分级分别为{zero['tier']}和{corrected['tier']}。",
        "",
        f"相对正式基准，10%方案的年化收益高"
        f"{_signed_percentage_points(float(corrected_summary['annualized_return']) - float(baseline_summary['annualized_return']))}，"
        f"最大回撤改善{_signed_percentage_points(float(corrected_summary['max_drawdown']) - float(baseline_summary['max_drawdown']))}，"
        f"夏普高{_signed_number(float(corrected_summary['sharpe_ratio']) - float(baseline_summary['sharpe_ratio']))}；"
        f"严重回撤均值变化{(float(corrected['severe_drawdown_mean']) - float(baseline['severe_drawdown_mean'])) * 100:+.2f}个百分点，"
        f"下跌捕获率变化{float(corrected['downside_capture_ratio']) - float(baseline['downside_capture_ratio']):+.1f}个百分点，"
        f"年化换手变化{(float(corrected_summary['annualized_turnover_subsequent']) - float(baseline_summary['annualized_turnover_subsequent'])) * 100:+.2f}个百分点。",
        "",
        f"相对算法首选0%，把A500提高到10%后，年化收益变化{_signed_percentage_points(float(delta['annualized_return']))}，"
        f"最大回撤变化{_signed_percentage_points(float(delta['max_drawdown']))}，"
        f"夏普变化{_signed_number(float(delta['sharpe_ratio']))}；不利滚动回撤改善"
        f"{_signed_percentage_points(rolling_drawdown_change)}，滚动夏普改善{_signed_number(rolling_sharpe_change)}。"
        f"最大遗憾从{float(zero_selection['maximum_regret']):.2f}变为"
        f"{float(corrected_selection['maximum_regret']):.2f}，平均遗憾从{float(zero_selection['mean_regret']):.2f}"
        f"变为{float(corrected_selection['mean_regret']):.2f}。",
        "",
        f"本轮人工校正诊断为{float(corrected['parameters']['O8']):.0%}红利低波、"
        f"{float(corrected['parameters']['O9']):.0%}红利质量、10%A500，其余参数与量化首选相同。"
        "是否采用须同时看完整复核和历史代价；保留宽基代表性是人工判断。"
        "更高A500比例的历史代价见表，不能由此推出所有投资者都不应采用20%以上。",
    ]


def _fx_rows(item: dict[str, Any]) -> list[str]:
    cases = item.get("robust_selection", {}).get("fx_stress", [])
    if not cases:
        return ["| 人民币升值压力 | 未完成，候选不能视为通过 |"]
    text = "；".join(
        f"每年升值{case['annual_rmb_appreciation']:.0%}：候选年化{_pct(case['candidate']['annualized_return'])}、"
        f"夏普{float(case['candidate']['sharpe_ratio']):.3f}，同场景基准年化{_pct(case['baseline']['annualized_return'])}、"
        f"夏普{float(case['baseline']['sharpe_ratio']):.3f}，{'通过' if case['passed'] else '未通过'}"
        for case in cases
    )
    return [f"| 人民币升值压力 | {text} |"]


def _humanized_robustness_rows(
    item: dict[str, Any], baseline: dict[str, Any], sample: dict[str, Any], real_common_start: str
) -> list[str]:
    rows = _robustness_row(item, baseline, sample, real_common_start)
    return [re.sub(r"stage_(\d{4})_(\d{4})", r"\1至\2阶段", row) for row in rows]


def _gate_threshold_table(result: dict[str, Any]) -> list[str]:
    protocol = result["protocol"]
    drawdown = float(protocol["drawdown_allowance"])
    recommendation_drawdown = float(protocol["recommendation_drawdown_allowance"])
    neighbour = float(protocol["neighbour_minimum_pass_rate"])
    recommendation_neighbour = float(protocol["recommendation_neighbour_pass_rate"])
    hard_fx = "／".join(f"{float(rate):.0%}" for rate in protocol["fx_appreciation_hard"])
    diagnostic_fx = "／".join(f"{float(rate):.0%}" for rate in protocol["fx_appreciation_diagnostic"])
    return [
        "| 稳健性项目 | 硬通过标准 | 优质候选附加要求 |",
        "|---|---|---|",
        f"| 全样本、固定阶段和滚动回撤 | 任一来源的最大回撤最多比同段基准深{drawdown:.0%} | "
        f"最差差值进一步收紧到不低于-{recommendation_drawdown:.1%} |",
        "| 完整年度 | 某年收益比基准低2个百分点算明显落后；不得连续两年明显落后 | 无额外加线 |",
        "| 真实ETF共同期 | 收益较低和回撤更深不能同时出现 | 无额外加线 |",
        "| 成本与利率压力 | 两档额外成本、人民币利率下降、美元利率下降、两者同时下降，共5种情景均须通过原风险规则，且不能收益与回撤同时变差 | 无额外加线 |",
        f"| 人民币升值压力 | 每年升值{hard_fx}时，年化收益和夏普均不得低于同场景基准 | {diagnostic_fx}只诊断，不参与淘汰 |",
        f"| 邻近比例 | 参数上下移动1或2个百分点后，有效邻居至少{neighbour:.0%}通过 | "
        f"通过率至少{recommendation_neighbour:.0%} |",
    ]


def _historical_table_v16(
    history: list[dict[str, Any]], checks: list[dict[str, Any]], baseline: dict[str, Any], days: int
) -> list[str]:
    """Add the V16 FX gate to the inherited historical-candidate table."""
    lines = _historical_table(history, checks, baseline, days)
    checks_by_label = {str(item["label"]): item for item in checks}
    for index, item in enumerate(history, start=2):
        detail = checks_by_label.get(str(item["label"]))
        if not detail or detail.get("fx_stress_passed") is not False:
            continue
        failed_rates = [
            float(case["annual_rmb_appreciation"])
            for case in detail.get("robust_selection", {}).get("fx_stress", [])
            if case.get("hard_gate") and not case.get("passed")
        ]
        rate_text = "／".join(f"{rate:.0%}" for rate in failed_rates) or "2%／4%"
        failure = f"人民币每年升值{rate_text}压力未通过"
        row = lines[index]
        body = row[:-2] if row.endswith(" |") else row.rstrip("|")
        prefix, old_status = body.rsplit(" | ", 1)
        status = failure if old_status == "全部通过" else f"{old_status}；{failure}"
        lines[index] = f"{prefix} | {status} |"
    return lines


def _balanced_class_analysis(baseline: dict[str, Any], candidates: list[dict[str, Any]]) -> list[str]:
    balanced = _balanced(candidates)
    base = baseline["parameters"]
    rows = [
        ("股票", f"{base['B50']:.0%}", _weight_range(balanced, "B50"), "均衡候选都没有增加股票总量，收益改善并非靠简单加大权益风险。"),
        ("短债现金", f"{base['B52']:.0%}", _weight_range(balanced, "B52"), "总量接近基准，主要变化是减少美元现金，而不是押注美元利差。"),
        ("黄金", f"{base['B54']:.0%}", _weight_range(balanced, "B54"), "核心仓12%折合全部可投资产9.6%，仍在10%上限内。"),
    ]
    lines = ["| 大类 | 正式基准 | 均衡候选 | 怎么理解 |", "|---|---:|---:|---|"]
    lines.extend(f"| {' | '.join(row)} |" for row in rows)
    return lines


def _balanced_subclass_analysis(baseline: dict[str, Any], candidates: list[dict[str, Any]]) -> list[str]:
    balanced = _balanced(candidates)
    base = baseline["parameters"]
    rows = [
        (
            "美股／A股",
            f"{base['C50']:.0%}／{base['D50']:.0%}",
            f"美股{_weight_range(balanced, 'C50')}；A股{_weight_range(balanced, 'D50')}",
            "股票内部偏向美股，但美股和美元短债仍一起接受美元资产上限。",
        ),
        (
            "VOO／QQQ／BRK-B",
            f"{base['O2']:.0%}／{base['O4']:.0%}／{base['O6']:.0%}",
            f"{_weight_range(balanced, 'O2')}／{_weight_range(balanced, 'O4')}／{_weight_range(balanced, 'O6')}",
            "均衡候选都偏向QQQ，说明历史结果有明确风格倾向。集中度不负责淘汰，但必须作为持有风险理解。",
        ),
        (
            "红利低波／红利质量／A500",
            f"{base['O8']:.0%}／{base['O9']:.0%}／{base['O10']:.0%}",
            f"{_weight_range(balanced, 'O8')}／{_weight_range(balanced, 'O9')}／{_weight_range(balanced, 'O10')}",
            "A股集中在红利方向。早期共用代理不能精确区分两只红利ETF，真实共同期仍较短。",
        ),
        (
            "人民币／美元短债",
            f"{base['C52']:.0%}／{base['D52']:.0%}",
            f"人民币{_weight_range(balanced, 'C52')}；美元{_weight_range(balanced, 'D52')}",
            "美元现金占全部短债现金15%～30%，2%和4%人民币升值压力已纳入硬门槛。",
        ),
    ]
    lines = ["| 小类 | 正式基准 | 均衡候选 | 怎么理解 |", "|---|---|---|---|"]
    lines.extend(f"| {' | '.join(row)} |" for row in rows)
    return lines


def _sensitivity_table(candidates: list[dict[str, Any]], selection: dict[str, Any]) -> list[str]:
    top3_counts: Counter[str] = Counter()
    for scenario in selection.get("sensitivity", []):
        top3_counts.update(str(identity) for identity in scenario.get("top3", []))
    winner_counts = {str(key): int(value) for key, value in selection.get("winner_counts", {}).items()}
    lines = [
        "| 最终均衡候选 | 分配身份 | 27组中第一名次数 | 进入前三次数 | 结论 |",
        "|---|---|---:|---:|---|",
    ]
    for index, item in enumerate(_balanced(candidates)):
        identity = str(item["robust_selection"].get("allocation_identity") or item["candidate_id"])
        conclusion = "当前首选，未获唯一稳定认证" if index == 0 else "尺度敏感性备选"
        lines.append(
            f"| {_display_style(str(item['style']))} | `{identity}` | {winner_counts.get(identity, 0)} | "
            f"{top3_counts.get(identity, 0)} | {conclusion} |"
        )
    return lines


def _a500_main_table(audit: dict[str, Any]) -> list[str]:
    lines = [
        "| A500占A股仓位 | 搜索分片内最优优质候选 | 结论 |",
        "|---:|---|---|",
    ]
    for item in audit["a_share_core_representation"]["best_strong_candidate_by_bucket"]:
        winner = item.get("best_strong_candidate")
        if winner is None:
            candidate = "未找到"
            conclusion = "本档进入完整复核的领跑方案没有达到优质候选标准。"
        else:
            summary = winner["summary"]
            candidate = (
                f"年化{_pct(float(summary['annualized_return']))}，"
                f"回撤{_pct(float(summary['max_drawdown']))}，"
                f"夏普{float(summary['sharpe_ratio']):.3f}"
            )
            conclusion = "存在通过完整复核的方案；它说明这一比例可行，不等于必须采用。"
        lines.append(f"| {float(item['a500_share']):.0%} | {candidate} | {conclusion} |")
    return lines


def _a500_audit_conclusion(audit: dict[str, Any]) -> str:
    section = audit["a_share_core_representation"]
    buckets = section["best_strong_candidate_by_bucket"]
    successful = sum(item.get("best_strong_candidate") is not None for item in buckets)
    targeted = section.get("targeted_40_40_20_variants", [])
    targeted_passed = sum(bool(item.get("strong_recommendation_passed")) for item in targeted)
    return (
        f"五档中有{successful}/5档能从冻结搜索分片找到优质候选；"
        f"三套均衡领跑者对应的40%红利低波／40%红利质量／20%A500定向方案有"
        f"{targeted_passed}/{len(targeted)}套通过优质候选门槛。"
        "这说明保留A500并不会天然破坏稳健性，但仍不足以证明20%就是唯一正确比例。"
    )


def _a500_technical_table(audit: dict[str, Any]) -> list[str]:
    lines = [
        "| A500占A股仓位 | 分片内审阅数 | 最优候选 | 完整复核 | 未通过子项 |",
        "|---:|---:|---|---|---|",
    ]
    for item in audit["a_share_core_representation"]["best_strong_candidate_by_bucket"]:
        winner = item.get("best_strong_candidate")
        if winner is None:
            candidate_id = "无"
            passed = "未通过"
            failures = "进入复核的分片领跑者均未达到优质候选标准"
        else:
            candidate_id = f"`{winner['candidate_id']}`"
            passed = "优质候选"
            rejected = [
                attempt
                for attempt in item.get("reviewed_attempts", [])
                if not attempt.get("strong_recommendation_passed")
            ]
            failures = "；".join(
                f"第{int(attempt['screening_rank'])}位："
                f"{'、'.join(attempt.get('failure_items', [])) or attempt.get('tier', '未通过')}"
                for attempt in rejected
            ) or "无"
        lines.append(
            f"| {float(item['a500_share']):.0%} | {int(item['full_reviews_run'])} | "
            f"{candidate_id} | {passed} | {failures} |"
        )
    return lines


def _a500_targeted_table(audit: dict[str, Any]) -> list[str]:
    lines = [
        "| 来源均衡候选 | A股内部比例 | 年化收益 | 最大回撤 | 夏普 | 完整复核 | 未通过子项 |",
        "|---|---|---:|---:|---:|---|---|",
    ]
    for item in audit["a_share_core_representation"]["targeted_40_40_20_variants"]:
        summary = item["summary"]
        lines.append(
            f"| {item['source_style']} | 40%红利低波／40%红利质量／20%A500 | "
            f"{_pct(float(summary['annualized_return']))} | {_pct(float(summary['max_drawdown']))} | "
            f"{float(summary['sharpe_ratio']):.3f} | {item['tier']} | "
            f"{'、'.join(item.get('failure_items', [])) or '无'} |"
        )
    return lines


def _fx_direction_table(audit: dict[str, Any]) -> list[str]:
    lines = [
        "| 汇率方向与幅度 | 美元现金利率变化 | 候选 | 年化收益差 | 夏普差 | 是否反转 |",
        "|---|---:|---|---:|---:|---|",
    ]
    groups = audit["fx_direction_dependency"]
    for case in [*groups["depreciation"], *groups["appreciation_with_usd_cash_rate_cut"]]:
        rate = float(case["annual_rmb_appreciation"])
        direction = "人民币升值" if rate > 0 else "人民币贬值"
        label = f"{direction}{abs(rate):.0%}/年"
        rate_cut_value = float(case["usd_cash_rate_cut_percentage_points"])
        rate_cut = "不变" if abs(rate_cut_value) < 1e-12 else f"{-rate_cut_value:+.1f}个百分点"
        for item in case["candidates"]:
            lines.append(
                f"| {label} | {rate_cut} | {_display_style(str(item['style']))} | "
                f"{_signed_percentage_points(float(item['annualized_return_delta']))} | "
                f"{_signed_number(float(item['sharpe_delta']))} | "
                f"{'是' if item['advantage_reversed'] else '否'} |"
            )
    return lines


def _certification_is_current(certification: dict[str, Any], result_path: Path) -> bool:
    if certification.get("certification_status") != "certified":
        return False
    if certification.get("result_sha256") != hashlib.sha256(result_path.read_bytes()).hexdigest():
        return False
    root = Path(__file__).parents[3]
    hashes = certification.get("certification_implementation_hashes", {})
    if not hashes:
        return False
    implementation_current = all(
        (root / relative).exists()
        and hashlib.sha256((root / relative).read_bytes()).hexdigest() == expected
        for relative, expected in hashes.items()
    )
    audit = certification.get("human_correction_audit", {})
    audit_path = Path(str(audit.get("path", "")))
    return bool(
        implementation_current
        and audit_path.exists()
        and hashlib.sha256(audit_path.read_bytes()).hexdigest() == audit.get("sha256")
    )


def _write_technical_appendix(
    *,
    output: Path,
    result: dict[str, Any],
    candidates: list[dict[str, Any]],
    certification: dict[str, Any],
    certified: bool,
    human_correction: dict[str, Any],
) -> Path:
    search = result["search"]
    history = result["historical_compatibility"]
    baseline = result["baseline"]
    sample = result["sample"]
    days = int(sample["valuation_days"])
    selection = search.get("balanced_selection", {})
    historical_checks = [{**item, "diversified": True} for item in certification.get("historical_candidate_checks", [])]
    robust: list[str] = []
    for item in candidates:
        robust += [f"### {item['style']}", "", f"候选ID：`{item['candidate_id']}`", ""]
        robust += ["| 检查项目 | 结果 |", "|---|---|"]
        robust += _humanized_robustness_rows(
            item,
            baseline,
            sample,
            result["proxy_identifiability"]["all_real_common_start"],
        )
        robust += _fx_rows(item)
        robust.append("")
    pbo = certification.get("selection_bias_diagnostic", {})
    implementation_hashes = certification.get("certification_implementation_hashes", {})
    certification_rows = [
        "| 项目 | 值 |",
        "|---|---|",
        f"| 认证状态 | {'通过' if certified else '待重新认证'} |",
        f"| 研究结果SHA-256 | `{certification.get('result_sha256') or '未生成'}` |",
        f"| 冻结输入SHA-256 | `{result['source_snapshot']['input_content_hash']}` |",
        f"| 协议SHA-256 | `{result['protocol_hash']}` |",
        f"| 人工校正诊断SHA-256 | `{certification.get('human_correction_audit', {}).get('sha256') or '未生成'}` |",
        f"| 行情revision | `{result['source_snapshot']['market_data_revision_id']}` |",
    ]
    certification_rows.extend(
        f"| 实现 `{relative}` | `{sha256}` |" for relative, sha256 in sorted(implementation_hashes.items())
    )
    appendix = [
        "# V16 静态资产配置研究技术附件",
        "",
        "本附件保存复核细节和机器台账。主报告负责解释结论；两份文件来自同一个 `result.json`。",
        "",
        "## 1. 六维木桶法的完整结果",
        "",
        "六项差值都按“候选减基准”计算，数值越大越好。回撤是负数，所以回撤差为正表示跌得更浅。",
        "滚动指标分别计算24个月和36个月窗口，取各期限最差25%窗口的平均值，再采用两个期限中更差的一项。",
        "",
        *_robust_metric_table(candidates),
        "",
        *_sensitivity_table(candidates, selection),
        "",
        f"入口合格候选{int(selection.get('eligible_count', 0)):,}套，全面落后淘汰（技术上称 Pareto 过滤）后保留"
        f"{int(selection.get('pareto_count', 0)):,}套。唯一稳定认证要求同一候选至少赢得"
        f"{int(selection.get('minimum_wins_for_unique_default', 22))}/27组且始终位于前三，本轮未满足；"
        "中央尺度第一名仍是当前首选。",
        "",
        f"筛选层领跑但未通过完整复核的分配身份：`"
        f"{'、'.join(selection.get('excluded_screening_leader_allocation_identities', [])) or '无'}`。",
        "",
        "## 2. 人工校正诊断",
        "",
        "A500专项不改变V16搜索结果。主比较固定全局均衡型当前首选的大类、美股、现金和黄金，"
        "只调整A500至0%、10%、20%、30%、40%，余下部分维持原有两只红利资产的相对比例。",
        "",
        *_a500_wooden_bucket_table(human_correction),
        "",
        "以下分片结果只用来确认每个A500比例附近仍存在合格搜索空间，不参与人工校正结论：",
        "",
        *_a500_technical_table(human_correction),
        "",
        "历史诊断还保留三套40%红利低波／40%红利质量／20%A500的复核：",
        "",
        *_a500_targeted_table(human_correction),
        "",
        "这些结果用于判断保留宽基是否是值得接受的结构保险，不能暗中改写搜索硬约束。",
        "",
        "汇率诊断把人民币升值和贬值分开，并把人民币升值与美元现金利率下降1个百分点放在同一条净值链中计算。"
        "下表始终比较候选与同场景正式基准；任一收益差或夏普差转负即标为反转。新场景不改变V16候选等级。",
        "",
        *_fx_direction_table(human_correction),
        "",
        "## 3. 每套候选的完整稳健性结果",
        "",
        *_gate_threshold_table(result),
        "",
        *robust,
        "## 4. 历史候选复核",
        "",
        *_historical_table_v16(history["anchors"], historical_checks, baseline, days),
        "",
        "历史候选只用于选后防漏审计，不参与本轮搜索，也没有额外加分。",
        "",
        "## 5. 搜索覆盖与集中度诊断",
        "",
        *_search_ledger(search),
        "",
        *_concentration_table(candidates),
        "",
        f"进入回测的非法候选：{int(search['invalid_candidates_sent_to_replay'])}。集中度只报告，不参与门槛、排序或分类。",
        "",
        "## 6. 选择偏差与不确定性",
        "",
        "| 诊断 | 本轮结果 | 用途 |",
        "|---|---|---|",
        f"| PBO | {_pct(float(pbo['pbo'])) if 'pbo' in pbo else '未生成'} | "
        f"基于{int(pbo.get('candidate_count', 0)):,}套固定候选和{int(pbo.get('time_blocks', 0))}个时间块，"
        "只提示历史选优偏差，不是未来失败概率。 |",
        f"| 区块划分 | {int(pbo.get('split_count', 0)):,}种 | 保留同期波动关系，但不能补足历史中没有出现的市场环境。 |",
        "",
        "## 7. 认证与可追溯信息",
        "",
        *certification_rows,
    ]
    path = output / "technical-appendix.md"
    path.write_text("\n".join(appendix) + "\n", encoding="utf-8")
    return path


def _validate_humanized_style(content: str) -> None:
    found = [phrase for phrase in _OBVIOUS_AI_PHRASES if phrase in content]
    if found:
        raise ValueError("V16 报告含有明显的AI式套话：" + "、".join(found))
    if content.count("**") > 2:
        raise ValueError("V16 主报告粗体强调过多")
    if content.count("——") > 2:
        raise ValueError("V16 主报告破折号过多")


def validate_v16_report_schema(
    report_path: Path,
    technical_appendix_path: Path,
    result: dict[str, Any],
    candidates: list[dict[str, Any]],
    human_correction: dict[str, Any],
) -> None:
    content = report_path.read_text(encoding="utf-8")
    appendix = technical_appendix_path.read_text(encoding="utf-8")
    headings = [
        line.removeprefix("## ").split(". ", 1)[-1]
        for line in content.splitlines()
        if line.startswith("## ")
    ]
    if headings != list(REPORT_SECTIONS):
        raise ValueError("V16 主报告的10个模块或顺序发生变化")
    appendix_headings = [
        line.removeprefix("## ").split(". ", 1)[-1]
        for line in appendix.splitlines()
        if line.startswith("## ")
    ]
    if appendix_headings != list(TECHNICAL_APPENDIX_SECTIONS):
        raise ValueError("V16 技术附件的模块或顺序发生变化")
    missing = [header for header in REQUIRED_TABLE_HEADERS if header not in content]
    missing_appendix = [header for header in TECHNICAL_REQUIRED_TABLE_HEADERS if header not in appendix]
    if missing or missing_appendix:
        raise ValueError("V16 报告缺少固定表格字段：" + "、".join([*missing, *missing_appendix]))
    if "[完整技术附件](technical-appendix.md)" not in content:
        raise ValueError("V16 主报告缺少技术附件入口")
    if "![累计收益曲线](equity-curves.svg)" not in content:
        raise ValueError("V16 主报告缺少统一累计收益曲线")
    if "附件：技术台账" in content or "| 历史候选 | 关键参数 |" in content:
        raise ValueError("V16 主报告仍混入完整技术台账")
    if "结构精简型" in content:
        raise ValueError("V16 reader-v4 主报告仍把结构精简型作为独立候选")
    if "三套并列领跑者" in content or "并列推荐" in content:
        raise ValueError("V16 reader-v4 混淆了当前首选与尺度敏感性备选")
    if "逐字节复用V15" in content or "不借用后来行情" in content:
        raise ValueError("V16 reader-v4 含有破坏独立阅读的跨版本输入叙事")
    if human_correction.get("schema_version") != "static-allocation-human-correction-v2":
        raise ValueError("V16 人工校正诊断协议版本不正确")
    if human_correction.get("changes_candidate_classification") is not False:
        raise ValueError("V16 人工校正诊断不得改写候选分类")
    if human_correction.get("research_id") != result.get("research_id"):
        raise ValueError("V16 人工校正诊断与研究ID不一致")
    recorded_content_hash = human_correction.get("content_sha256")
    hash_payload = {key: value for key, value in human_correction.items() if key != "content_sha256"}
    if recorded_content_hash != fingerprint(hash_payload):
        raise ValueError("V16 人工校正诊断内容哈希不一致")
    if human_correction.get("source_result_sha256") != hashlib.sha256(
        report_path.with_name("result.json").read_bytes()
    ).hexdigest():
        raise ValueError("V16 人工校正诊断与result.json哈希不一致")
    input_snapshot = Path(str(human_correction.get("input_snapshot", "")))
    if not input_snapshot.exists() or hashlib.sha256(input_snapshot.read_bytes()).hexdigest() != human_correction.get(
        "input_snapshot_sha256"
    ):
        raise ValueError("V16 人工校正诊断的冻结输入缺失或哈希不一致")
    days = int(result["sample"]["valuation_days"])
    baseline = result["baseline"]
    display_candidates = _display_candidates(candidates)
    expected_main_rows = [
        _main_row("正式基准＋月度3/30", baseline, baseline, days),
        *[_main_row(str(item["style"]), item, baseline, days) for item in display_candidates],
    ]
    if any(row not in content for row in expected_main_rows):
        raise ValueError("V16 主报告的候选核心指标与 result.json 不一致")
    if any(row not in content for row in _parameter_tables(baseline, display_candidates)):
        raise ValueError("V16 主报告的配置参数与 result.json 不一致")
    correction = human_correction.get("a_share_core_representation", {})
    if correction.get("quantitative_preferred_a500_share") != 0.0:
        raise ValueError("V16 人工校正诊断的量化首选不正确")
    if correction.get("human_corrected_a500_share") != 0.10:
        raise ValueError("V16 人工校正诊断的人工建议不正确")
    variants = list(correction.get("primary_controlled_variants", []))
    if [round(float(item["a500_share"]), 2) for item in variants] != [0.0, 0.1, 0.2, 0.3, 0.4]:
        raise ValueError("V16 人工校正诊断缺少A500五档受控比较")
    if float(correction.get("source_reproduction_max_absolute_error", 1.0)) > 1e-6:
        raise ValueError("V16 人工校正诊断未复现全局均衡型当前首选")
    for item in candidates:
        if str(item["candidate_id"]) not in appendix:
            raise ValueError(f"V16 技术附件缺少候选ID：{item['style']}")
    _validate_humanized_style(content)


def render_v16_legacy_report(result_path: Path) -> dict[str, str]:
    result = json.loads(result_path.read_text(encoding="utf-8"))
    search, history = result["search"], result["historical_compatibility"]
    if not search.get("search_complete") or not search.get("review_complete") or not history.get("complete"):
        raise ValueError("V16搜索、复核或历史审计未完成，拒绝渲染")
    if search.get("invalid_candidates_sent_to_replay") != 0:
        raise ValueError("V16有违反配置底线的候选进入回测")
    candidates = sorted(
        [item for item in result["representatives"] if item["classification"]["tier"] == "优质候选"],
        key=lambda item: _style_position(str(item["style"])),
    )
    balanced = _balanced(candidates)
    if not candidates or not balanced:
        raise ValueError("V16缺少通过完整复核的全局均衡型候选")
    output = result_path.parent
    human_correction_path = output / "human-correction-audit.json"
    if not human_correction_path.exists():
        raise ValueError("V16缺少human-correction-audit.json，拒绝生成reader-v4报告")
    human_correction = json.loads(human_correction_path.read_text(encoding="utf-8"))
    display_candidates = _display_candidates(candidates)
    chart_path, echarts_path = _write_curve_artifacts(result, output, display_candidates)
    certification_path = output / "certification.json"
    certification = json.loads(certification_path.read_text(encoding="utf-8")) if certification_path.exists() else {}
    certified = _certification_is_current(certification, result_path)
    appendix_path = _write_technical_appendix(
        output=output,
        result=result,
        candidates=candidates,
        certification=certification,
        certified=certified,
        human_correction=human_correction,
    )
    baseline = result["baseline"]
    sample = result["sample"]
    days = int(sample["valuation_days"])
    selection = search.get("balanced_selection", {})
    main = [
        "| 方案 | 年化收益 | 最大回撤 | 严重回撤均值 | 下跌捕获率 | 夏普率 | 交易负担 | 研究门槛 |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
        _main_row("正式基准＋月度3/30", baseline, baseline, days),
        *[_main_row(str(item["style"]), item, baseline, days) for item in display_candidates],
    ]
    report = [
        "# 核心仓位静态资产配置 V16：寻找没有明显短板的组合｜2026-09-12",
        "",
        (
            "> **研究认证通过**：计算、搜索覆盖、人工校正诊断、稳健性和报告产物均已复核。"
            if certified
            else "> **研究认证待更新**：报告结构或实现已经变化，重新认证前不能替代正式配置。"
        ),
        "",
        "## 1. 研究哲学：核心仓要解决什么",
        "",
        "资产配置最诱人的幻觉，是把历史曲线调得足够漂亮，仿佛未来也被一并安排好了。"
        "卫星仓可以承接更集中、更有时效性的判断；核心仓占可投资产的80%，要陪家庭走过十年甚至更久。"
        "它首先要做的不是猜中下一轮行情，而是在看错、买早和市场换风格时，仍能守住长期财富的基本盘。",
        "",
        "因此，这项研究不寻找一段历史里的冠军。过拟合的方案往往只在一个起点、一段行情或一个精确比例下成立。"
        "把买入时间前后挪动，让成本、利率和汇率换个方向，再检查不同历史阶段，它的裂缝才会显出来。"
        "我们关心的不是一切顺利时能跑多快，而是环境不配合时还能不能站住。",
        "",
        "筛选也遵循这个顺序。最大回撤是安全线；越过安全线后，长期收益、坏时点收益、全期回撤、滚动回撤、"
        "全期夏普和滚动夏普一起决定均衡排序，避免一项特别亮眼遮住另一项短板。严重回撤均值和下跌捕获率不决定全局冠军，"
        "它们回答更接近人的问题：深水区通常有多难熬，市场下跌时组合会跟跌多少。",
        "",
        "回测不能许诺未来，但能减少被漂亮历史误导的概率。算法负责用同一把尺子处理证据，人负责判断证据没有覆盖的现实。"
        "真实历史太短、代理数据分不清产品，或数学最优让核心仓失去市场代表性时，报告必须把盲点和代价摊开，给人工校正留下位置。",
        "",
        "## 2. 研究设计：怎样从问题走到候选",
        "",
        "### 2.1 研究背景与候选资产",
        "",
        "| 候选资产 | 在核心仓中的角色 |",
        "|---|---|",
        "| VOO（标普500 ETF）、QQQ（纳斯达克100 ETF）、BRK-B（伯克希尔） | 分别提供美国宽基、成长科技和差异化价值暴露。 |",
        "| 563020（红利低波 ETF）、159209（红利质量 ETF）、159361（中证A500 ETF） | 分别代表防守价值、盈利质量和A股宽基；真实历史不足处按冻结代理规则处理。 |",
        "| 518880（黄金 ETF） | 提供与股债不同的风险来源，但受全部可投资产10%上限约束。 |",
        "| 人民币短债现金、美元短债现金 | 提供防守和再平衡资金；美元现金另受生活币种错配约束。 |",
        "",
        "| 项目 | 本轮实际做法 |",
        "|---|---|",
        "| 正式基准 | 读取 `config/portfolio_strategies.json`，不让Excel或旧报告改写基准。 |",
        f"| 数据 | {sample['start']}至{sample['end']}，共{days:,}个估值日；权益使用统一的前复权口径。 |",
        "| 成交与成本 | 收盘后决定，下一当地开盘成交；候选和基准使用相同汇率、现金利率与成本。 |",
        "| 再平衡 | 固定月度3/30：每月检查，全资产绝对偏离3个百分点或相对目标偏离30%时恢复目标。 |",
        f"| 搜索 | 粗搜索检查{int(search['coarse_generated_valid_rows']):,}个有效父组合，再覆盖九种股票结构并完成两轮精炼。 |",
        "",
        "### 2.2 研究方法",
        "",
        "`找全可能方案 → 按不同目标建立四条队列 → 完整复核后定级`",
        "",
        "| 候选用途 | 首先保护什么 | 怎样比较 |",
        "|---|---|---|",
        "| 少改动型 | 尽量少动现有配置 | 全面落后淘汰后，依次比较与现状的配置距离、换手和收益。 |",
        "| 稳健防守型 | 下跌时的持有体验 | 先要求严重回撤均值不高于基准、下跌捕获率不高于100%，再依次比较这两项、收益和换手。 |",
        "| 全局均衡型 | 没有明显攻守短板的默认参考 | 收益、回撤和夏普达到入口后，使用六维木桶法比较长期与不利时点的攻守短板。 |",
        "| 收益增强型 | 合格方案中的更高收益 | 收益达到门槛并完成全面落后淘汰后，依次比较收益、夏普和换手。 |",
        "",
        "全局均衡型先要求年化收益至少高于基准0.5个百分点，最大回撤和夏普不差于基准。"
        "进入比较后，六维木桶法会淘汰被另一套配置全面压住的方案，再寻找最大短板最小的组合。"
        "只有全局均衡型采用这套方法；其他队列按自己的目标排序。"
        "全局均衡型承担默认配置参考，另外三类用来展示改变侧重点后能换来什么、又要放弃什么。",
        "",
        "### 2.3 配置约束",
        "",
        "候选生成前先过滤配置底线：核心仓短债现金不低于30%；美元现金不超过全部短债现金的30%；"
        "美股与美元短债合计不超过核心仓60%；黄金不超过全部可投资产10%；全部权重非负、为整数百分点且层级合计正确。"
        "不满足这些条件的组合不会进入回测。标的数量和单项集中度只报告，不参与过滤或排序。",
        "",
        "### 2.4 完整复核标准",
        "",
        "配置约束回答“能不能进入搜索”，完整复核回答“算出来后能不能信”。候选必须依次通过以下四组检查：",
        "",
        "| 复核关口 | 主要检查 | 没通过意味着什么 |",
        "|---|---|---|",
        "| 时间变化 | 全样本、结构阶段、完整年度和24/36个月滚动窗口 | 换一个买入时点或市场阶段，结论可能站不住。 |",
        "| 环境变化后能否站住 | 两档额外成本、人民币利率下降1个百分点、美元利率下降1个百分点、双利率下降，以及人民币升值压力 | 优势可能只是当前成本、利差或汇率环境的产物。 |",
        "| 真实产品能否支持 | 真实ETF共同期内的收益和回撤 | 长期代理给出的优势没有得到可交易产品历史支持。 |",
        "| 是否只在精确比例上成立 | 主要参数上下1或2个百分点的邻近配置 | 有效邻居低于70%直接淘汰，达到80%才算优质候选。 |",
        "",
        "时间复核中的回撤规则单独从严：全样本、固定阶段和滚动窗口的最坏最大回撤，均不得比同段基准深2个百分点；"
        "优质候选把缓冲收紧到1.5个百分点。完整年度若比基准少赚2个百分点算明显落后，不得连续两年发生。"
        "真实ETF共同期不能同时出现收益更低和回撤更深。人民币每年升值2%和4%时，候选年化收益与夏普都不得低于同场景基准；6%只作极端诊断。",
        "",
        "滚动计算在每个月末向前取24个月和36个月，窗口内使用每日净值。收益统一年化，最大回撤取窗口内最深的日度回撤，"
        "夏普使用每日超额收益。均衡排序对每项取最差25%窗口的平均，再取24个月和36个月中更差的一项；"
        "最大回撤硬门槛另看单个最坏窗口，两者不能混为一谈。",
        "",
        "工程上先对所有候选做低成本检查，只把潜在领跑者送入昂贵的完整复核。"
        "没有通过四道关的组合，不能进入最终候选。27组尺度用于判断能否获得唯一稳定认证；严重回撤、下跌捕获率用于持有体验和防守型排序；PBO只诊断历史选优偏差。",
        "",
        "各队列的字段方向、六项差值、最大短板算法和逐项失败原因见[完整技术附件](technical-appendix.md)。",
        "",
        "## 3. 结论：优质候选及相对基准的变化",
        "",
        *main,
        "",
        _candidate_summary(candidates, selection),
        "",
        *_candidate_reading_table(candidates, baseline),
        "",
        "当前首选和两套尺度备选都改善了全期收益、最大回撤和夏普。"
        "最大遗憾2.21的方案是中央尺度下的第一名；备选只用来说明尺度变化可能怎样改变排序。",
        "",
        *_robust_metric_table(candidates),
        "",
        "## 4. 每套候选的完整配置参数",
        "",
        "参数按用途拆成三张表，每行是一套配置。它们是研究结果的参数快照，不是交易指令。",
        "",
        *_parameter_tables(baseline, display_candidates),
        "",
        "## 5. 累计收益曲线",
        "",
        "![累计收益曲线](equity-curves.svg)",
        "",
        "所有曲线来自同一份月末净值，起点统一为100。图适合观察长期路径和阶段分化，不能替代回撤与滚动窗口复核。",
        "",
        "## 6. 大类配置分析",
        "",
        *_balanced_class_analysis(baseline, candidates),
        "",
        "当前首选和尺度备选的大类骨架接近。分歧主要不在股票、现金和黄金的总量，而在股票内部风格与美元现金比例。",
        "",
        "## 7. 小类配置分析",
        "",
        *_balanced_subclass_analysis(baseline, candidates),
        "",
        "V16允许单一小类占地区股票配置的100%，集中程度只用于解释维护难度和风格风险。"
        "美股结果偏向QQQ与BRK-B，A股结果偏向两个红利因子；这都是需要长期承受的风格暴露。",
        "",
        "## 8. 人工校正：数据回答不了的问题",
        "",
        "算法首选把A股全部放在红利低波和红利质量。这个结果在现有历史中成立，但A500与两个红利指数承担的任务不同："
        "A500覆盖500只行业代表性证券，两个红利指数各自集中于50只带有明确因子倾向的股票。"
        "核心仓若完全没有A股宽基，会把未来长期结果更多地押在红利因子持续有效上。",
        "",
        "为隔离A500本身的影响，下面固定当前首选的所有其他参数，只调整A股内部比例。六项差值仍是候选减正式基准，数值越大越好。",
        "",
        *_a500_wooden_bucket_table(human_correction),
        "",
        *_a500_effect_table(human_correction, baseline),
        "",
        *_a500_recommendation_text(human_correction, baseline),
        "",
        "编制规则依据：[中证A500](https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/000510_Index_Methodology_cn.pdf)、"
        "[红利低波](https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/H30269_Index_Methodology_cn.pdf)、"
        "[红利质量](https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/indices/detail/files/zh_CN/20231208180546-931468_Index_Methodology_cn.pdf)。"
        "这项建议不改写算法候选、正式配置或交易指令。",
        "",
        "## 9. 怎样执行，以及什么会改变结论",
        "",
        "当前正式配置保持不动。若以后采用其中一套方案，仍按月检查，只有全资产绝对偏离达到3个百分点，"
        "或相对目标偏离达到30%，才恢复目标；每月检查不等于每月交易。",
        "",
        "以下变化需要重新研究，而不是直接沿用本报告：生活币种和美元风险承受发生变化；交易成本、税务或现金流约束改变；"
        "真实ETF积累了足以改变代理判断的新历史；冻结数据修订后影响候选指标或门槛结论；投资目标从均衡转向明确的防守或增长。",
        "",
        "## 10. 可靠性证据与研究边界",
        "",
        "| 证据 | 本轮结果 | 怎么读 |",
        "|---|---|---|",
        f"| 研究样本 | {sample['start']}至{sample['end']}，{days:,}个估值日 | 所有候选使用同一数据、成本和成交口径。 |",
        f"| 搜索覆盖 | {int(search.get('total_unique_allocations', 0)):,}套唯一配置；九种股票结构均覆盖；非法回测0套 | 搜索没有因集中程度偏向某一种结构。 |",
        f"| 均衡选点 | {int(selection.get('eligible_count', 0)):,}套进入六维比较，"
        f"全面落后淘汰后保留{int(selection.get('pareto_count', 0)):,}套 | 全局均衡不是从少量旧候选中挑选。 |",
        f"| 完整复核 | {len(candidates)}套优质候选全部通过；当前首选未获唯一稳定认证 | 中央尺度已有第一名，另外两套只作尺度备选。 |",
        f"| 研究认证 | {'通过' if certified else '待更新'} | 认证同时检查计算、输入、搜索、稳健性、报告和图表。 |",
        "",
        "历史回测只能说明这些组合在已见历史中的表现。它不能保证未来最大损失，也不能证明人民币一定升值或不会升值。"
        "2%、4%和6%只是统一的机械压力路径，其中升值2%和4%参与硬门槛，升值6%只观察极端变化；"
        "贬值2%/4%/6%及升值叠加美元现金降息1个百分点属于方向依赖诊断，不改写V16候选等级。",
        "",
        "完整复核、历史候选、搜索台账、集中度和认证哈希见[完整技术附件](technical-appendix.md)。",
        "",
        "### 附注：六维木桶法怎么算",
        "",
        "全局均衡型先通过收益、最大回撤和夏普入口，再比较六项相对基准的变化：全样本与不利滚动窗口的收益、回撤和夏普。"
        "六项都统一为越大越好。若另一套配置六项都不差、且至少一项更好，被全面压住的方案直接退出；技术上这叫Pareto过滤。",
        "",
        "留下的方案分别计算增长、防守和效率短板。每项短板等于该项最佳成绩减去当前成绩，再除以统一尺度："
        "收益0.5个百分点、回撤1个百分点、夏普0.03。全样本与滚动结果取较差者，三类短板再取最大值。"
        "这个最大值就是最大遗憾，越小越好；平均遗憾、换手和美元现金比例只在前项相同时继续排序。",
        "",
        "最后把三种尺度各上下调整一次，形成27组组合。同一候选至少赢22组且每组都进前三，才获得唯一稳定认证。"
        "认证回答的是排序对尺度是否足够稳定，不会抹掉中央尺度已经产生的第一名。",
    ]
    path = output / "report.md"
    path.write_text("\n".join(report) + "\n", encoding="utf-8")
    validate_v16_report_schema(path, appendix_path, result, candidates, human_correction)
    return {
        "report": str(path),
        "technical_appendix": str(appendix_path),
        "chart": str(chart_path),
        "echarts": str(echarts_path),
        "human_correction_audit": str(human_correction_path),
    }


def render_v16_local_report(result_path: Path) -> dict[str, str]:
    """Render current evidence directly; v4 remains an explicit historical reader."""
    from alphanexus.reporting.static_allocation_reader import render_reader

    return render_reader(result_path)


def write_v16_dashboard_manifest(*, result_path: Path, report_path: Path, output_path: Path) -> Path:
    result = json.loads(result_path.read_text(encoding="utf-8"))
    candidates = [item for item in result["representatives"] if "全局均衡型" in str(item["style"])]
    if not candidates or any(not item["classification"]["strong_recommendation_passed"] for item in candidates):
        raise ValueError("V16 Dashboard缺少通过完整复核的全局均衡候选")
    baseline = result["baseline"]

    def observation(rank: int, item: dict[str, Any]) -> dict[str, Any]:
        candidate_summary, baseline_summary = item["summary"], baseline["summary"]
        return {
            "rank": rank,
            "representation": item["style"],
            "parameters": item["parameters"],
            "allocation": item["allocation"],
            "policy": item["policy"],
            "summary": candidate_summary,
            "concentration": item["classification"]["concentration"],
            "robust_selection": item["robust_selection"],
            "delta_vs_baseline": {
                key: float(candidate_summary[key]) - float(baseline_summary[key])
                for key in ("annualized_return", "max_drawdown", "sharpe_ratio")
            },
            "review_state": "通过",
        }

    summary = {
        "status": "ready",
        "research_version": "V16",
        "report_schema_version": (
            "static-allocation-reader-v5"
            if "static-allocation-reader-v5" in report_path.read_text(encoding="utf-8")
            else REPORT_SCHEMA_VERSION
        ),
        "protocol_version": result["protocol"]["version"],
        "config_hash": result["config_hash"],
        "report_id": result["research_id"],
        "conclusion": _candidate_summary(candidates, result["search"]["balanced_selection"]),
        "sample": {**result["sample"], "market_data_revision_id": result["source_snapshot"]["market_data_revision_id"]},
        "formal_baseline": baseline,
        "constraints": {
            "minimum_total_cash_weight": 0.30,
            "maximum_usd_cash_share": 0.30,
            "maximum_usd_asset_weight": 0.60,
            "maximum_total_gold_weight": 0.10,
            "concentration_handling": "report_only",
        },
        "balanced_selection": result["search"]["balanced_selection"],
        "observation_candidates": [observation(index, item) for index, item in enumerate(candidates, start=1)],
        "reading_note": "V16是待确认研究结果，不自动修改正式权重或生成交易指令。",
    }
    payload = {
        "schema_version": 4,
        "report_id": result["research_id"],
        "generated_at": result["generated_at"],
        "generator": "alphanexus.reporting.static_allocation_v16",
        "dashboard_summary": summary,
        "summary_sha256": fingerprint(summary),
        "provenance": {
            "data_as_of": result["sample"]["end"],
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


__all__ = [
    "REPORT_SCHEMA_VERSION",
    "REPORT_SECTIONS",
    "TECHNICAL_APPENDIX_SECTIONS",
    "render_v16_local_report",
    "validate_v16_report_schema",
    "write_v16_dashboard_manifest",
]
