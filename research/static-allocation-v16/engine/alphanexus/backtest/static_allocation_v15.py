"""V15 static-allocation study with hard-constraint-first generation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from alphanexus.backtest.static_allocation_parameters import (
    GROUPS,
    allocation_from_cells,
    fingerprint,
    has_whole_percentage_parameters,
    usd_asset_weight,
    validate_cells,
)
from alphanexus.backtest.static_allocation_v11_research import _pareto_rows
from alphanexus.backtest.static_allocation_v13 import active_equity_subclasses, drawdown_safety, total_gold_weight
from alphanexus.backtest.static_allocation_v13_research import run_static_allocation_v13
from alphanexus.backtest.static_allocation_v14 import V14_PROTOCOL, monthly_3_30_policy

V15_PROTOCOL: dict[str, Any] = {
    key: value
    for key, value in V14_PROTOCOL.items()
    if key not in {"maximum_subclass_weight", "minimum_active_assets_per_equity_sleeve"}
}
V15_PROTOCOL.update(
    {
        "version": "static-v15",
        "search_strategy": "hierarchical_factorial_stratified_refine_v3",
        "constraint_application": "before_candidate_generation",
        "concentration_handling": "report_only",
    }
)


def concentration_summary(cells: dict[str, float]) -> dict[str, Any]:
    sleeves: dict[str, dict[str, float | int]] = {}
    for label, addresses in (("US", GROUPS[3][1]), ("CN", GROUPS[4][1])):
        weights = [float(cells[key]) for key in addresses]
        sleeves[label] = {
            "active_assets": sum(weight > 1e-12 for weight in weights),
            "maximum_weight": max(weights),
        }
    return {"handling": "report_only", "sleeves": sleeves}


def candidate_tier_v15(
    reviewed: dict[str, Any],
    baseline: dict[str, Any],
    *,
    core_weight: float,
    fixed_satellite_gold_weight: float = 0.0,
    protocol: dict[str, Any] = V15_PROTOCOL,
) -> dict[str, Any]:
    cells = reviewed["parameters"]
    try:
        validate_cells(cells)
        allocation = allocation_from_cells(cells)
        tree_ok = True
    except (TypeError, ValueError):
        allocation, tree_ok = {}, False
    configuration = {
        "allocation_tree": tree_ok,
        "integer_percentages": has_whole_percentage_parameters(cells),
        "weights_sum": bool(allocation and abs(sum(float(value) for value in allocation.values()) - 1.0) <= 1e-9),
        "no_leverage": bool(all(float(value) >= -1e-12 for value in allocation.values())),
        "cash_floor": float(cells["B52"]) >= float(protocol["cash_floor"]) - 1e-12,
        "usd_exposure": usd_asset_weight(cells) <= float(protocol["usd_asset_max_weight"]) + 1e-12,
        "total_gold_cap": total_gold_weight(
            cells,
            core_weight=core_weight,
            fixed_satellite_gold_weight=fixed_satellite_gold_weight,
        )
        <= float(protocol["max_total_gold_weight"]) + 1e-12,
    }
    review = reviewed["review"]
    safety = drawdown_safety(reviewed, baseline, protocol=protocol)
    neighbour_rate = review.get("neighbour_pass_rate")
    hard = bool(
        review["passed"]
        and safety["hard_gate_passed"]
        and neighbour_rate is not None
        and float(neighbour_rate) >= float(protocol["neighbour_minimum_pass_rate"]) - 1e-12
    )
    strong = bool(
        all(configuration.values())
        and hard
        and safety["recommendation_buffer_passed"]
        and float(neighbour_rate) >= float(protocol["recommendation_neighbour_pass_rate"]) - 1e-12
    )
    return {
        "tier": "优质候选" if strong else "边界候选" if all(configuration.values()) and hard else "淘汰",
        "configuration_checks": configuration,
        "hard_robustness_passed": hard,
        "strong_recommendation_passed": strong,
        "active_equity_subclasses": active_equity_subclasses(cells),
        "concentration": concentration_summary(cells),
        "total_gold_weight": total_gold_weight(
            cells,
            core_weight=core_weight,
            fixed_satellite_gold_weight=fixed_satellite_gold_weight,
        ),
        "usd_asset_weight": usd_asset_weight(cells),
        "drawdown_safety": safety,
    }


def _eligible_v15(
    row: dict[str, Any], baseline: dict[str, Any], *, core_weight: float, protocol: dict[str, Any]
) -> bool:
    cells = row["parameters"]
    if not row["risk_review"]["passed"] or not has_whole_percentage_parameters(cells):
        return False
    if cells["B52"] < protocol["cash_floor"] - 1e-12:
        return False
    if usd_asset_weight(cells) > protocol["usd_asset_max_weight"] + 1e-12:
        return False
    if total_gold_weight(cells, core_weight=core_weight) > protocol["max_total_gold_weight"] + 1e-12:
        return False
    summary, base = row["summary"], baseline["summary"]
    return bool(
        summary["annualized_return"] > base["annualized_return"] + 1e-10
        or (summary["sharpe_ratio"] or -999) > (base["sharpe_ratio"] or -999) + 1e-10
    )


def style_rankings_v15(
    rows: list[dict[str, Any]],
    baseline: dict[str, Any],
    *,
    core_weight: float,
    protocol: dict[str, Any] = V15_PROTOCOL,
) -> dict[str, list[dict[str, Any]]]:
    eligible = [item for item in rows if _eligible_v15(item, baseline, core_weight=core_weight, protocol=protocol)]
    base = baseline["summary"]
    defensive = [
        item
        for item in eligible
        if item["severe_drawdown_mean"] <= baseline["severe_drawdown_mean"] + 1e-12
        and item["downside_capture_ratio"] <= 100 + 1e-12
    ]
    balanced = [
        item
        for item in eligible
        if item["summary"]["annualized_return"]
        >= base["annualized_return"] + protocol["minimum_balanced_return_improvement"] - 1e-12
        and (item["summary"]["sharpe_ratio"] or -999) >= (base["sharpe_ratio"] or -999) - 1e-12
    ]
    growth = [
        item
        for item in eligible
        if item["summary"]["annualized_return"]
        >= base["annualized_return"] + protocol["minimum_balanced_return_improvement"] - 1e-12
    ]
    compact = sorted(
        eligible,
        key=lambda item: (
            active_equity_subclasses(item["parameters"]),
            -item["summary"]["annualized_return"],
            -(item["summary"]["sharpe_ratio"] or -999),
            item["summary"]["turnover_subsequent"],
            item["candidate_id"],
        ),
    )
    pools = {
        "少改动型": _pareto_rows(
            eligible, ("distance_min", "return_max", "drawdown_max", "sharpe_max", "turnover_min")
        ),
        "稳健防守型": _pareto_rows(
            defensive, ("severe_min", "capture_min", "return_max", "drawdown_max", "turnover_min")
        ),
        "全局均衡型": _pareto_rows(
            balanced,
            ("return_max", "drawdown_max", "sharpe_max", "severe_min", "capture_min", "turnover_min"),
        ),
        "收益增强型": _pareto_rows(growth, ("return_max", "drawdown_max", "sharpe_max", "turnover_min")),
        "结构精简型": compact,
    }
    orders = {
        "少改动型": lambda row: (
            row["distance_from_baseline"],
            row["summary"]["turnover_subsequent"],
            -row["summary"]["annualized_return"],
            row["candidate_id"],
        ),
        "稳健防守型": lambda row: (
            row["severe_drawdown_mean"],
            row["downside_capture_ratio"],
            -row["summary"]["annualized_return"],
            row["summary"]["turnover_subsequent"],
            row["candidate_id"],
        ),
        "全局均衡型": lambda row: (
            -row["summary"]["max_drawdown"],
            -(row["summary"]["sharpe_ratio"] or -999),
            -row["summary"]["annualized_return"],
            row["summary"]["turnover_subsequent"],
            row["candidate_id"],
        ),
        "收益增强型": lambda row: (
            -row["summary"]["annualized_return"],
            -(row["summary"]["sharpe_ratio"] or -999),
            row["summary"]["turnover_subsequent"],
            row["candidate_id"],
        ),
        "结构精简型": lambda row: (
            active_equity_subclasses(row["parameters"]),
            -row["summary"]["annualized_return"],
            -(row["summary"]["sharpe_ratio"] or -999),
            row["summary"]["turnover_subsequent"],
            row["candidate_id"],
        ),
    }
    return {style: sorted(pool, key=orders[style]) for style, pool in pools.items()}


def run_static_allocation_v15(*args: Any, **kwargs: Any) -> dict[str, Any]:
    config = kwargs["config"]
    core_weight = float(config["portfolio_layer"]["core_weight"])
    result = run_static_allocation_v13(
        *args,
        **kwargs,
        fixed_policy_override=monthly_3_30_policy(core_weight),
        include_rebalancing_sensitivity=False,
        run_contract_protocol=V15_PROTOCOL,
        extra_implementation_paths=(
            Path(__file__),
            Path(__file__).parents[1] / "reporting" / "static_allocation_v15.py",
        ),
        research_version="V15",
        rankings_factory=style_rankings_v15,
        classifier=candidate_tier_v15,
        required_tier="优质候选",
        prefilter_hard_constraints=True,
        historical_candidates_compete=True,
    )
    result["research_version"] = "V15"
    result["protocol"] = V15_PROTOCOL
    result["protocol_hash"] = fingerprint(V15_PROTOCOL)
    result["rebalancing_selection"] = {
        "policy": monthly_3_30_policy(core_weight).as_dict(),
        "status": "fixed_after_targeted_review",
        "reason": "月度3/30沿用已完成的独立规则复核；V15只研究配置，不重新挑选再平衡规则。",
    }
    result["search"]["constraint_application"] = "before_candidate_generation"
    result["search"]["invalid_candidates_sent_to_replay"] = 0
    result["search"]["concentration_handling"] = "report_only"

    primary = next(
        (item for item in result.get("representatives", []) if "全局均衡型" in str(item.get("style", ""))),
        None,
    )
    dominated_by: list[str] = []
    if primary is not None:
        current = primary["summary"]
        for item in result.get("historical_compatibility", {}).get("anchors", []):
            if not item.get("classification", {}).get("hard_robustness_passed"):
                continue
            summary = item["summary"]
            comparisons = (
                float(summary["annualized_return"]) >= float(current["annualized_return"]) - 1e-12,
                float(summary["max_drawdown"]) >= float(current["max_drawdown"]) - 1e-12,
                float(summary["sharpe_ratio"] or -999.0) >= float(current["sharpe_ratio"] or -999.0) - 1e-12,
                float(summary["annualized_turnover_subsequent"])
                <= float(current["annualized_turnover_subsequent"]) + 1e-12,
            )
            strict = (
                float(summary["annualized_return"]) > float(current["annualized_return"]) + 1e-12
                or float(summary["max_drawdown"]) > float(current["max_drawdown"]) + 1e-12
                or float(summary["sharpe_ratio"] or -999.0) > float(current["sharpe_ratio"] or -999.0) + 1e-12
                or float(summary["annualized_turnover_subsequent"])
                < float(current["annualized_turnover_subsequent"]) - 1e-12
            )
            if all(comparisons) and strict:
                dominated_by.append(str(item["label"]))
    result["search"]["historical_regression"] = {"passed": not dominated_by, "dominated_by": dominated_by}
    if dominated_by:
        result["search"]["review_complete"] = False
        result["historical_compatibility"]["complete"] = False
        result["historical_compatibility"]["reason"] = (
            "历史候选在同口径下严格支配本轮全局均衡型：" + "、".join(dominated_by)
        )
    return result


__all__ = [
    "V15_PROTOCOL",
    "candidate_tier_v15",
    "concentration_summary",
    "run_static_allocation_v15",
    "style_rankings_v15",
]
