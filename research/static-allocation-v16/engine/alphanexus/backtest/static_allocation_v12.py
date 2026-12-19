"""V12 constraints for readable, robust core static-allocation research."""

from __future__ import annotations

from typing import Any

from alphanexus.backtest.static_allocation_parameters import (
    GROUPS,
    allocation_from_cells,
    has_whole_percentage_parameters,
    usd_asset_weight,
    validate_cells,
)

V12_PROTOCOL: dict[str, Any] = {
    "version": "static-v12.0",
    "search_strategy": "pairwise_cover_then_refine_v3",
    "class_step_pp": 1,
    "internal_step_pp": 5,
    "cash_floor": 0.30,
    "usd_asset_max_weight": 0.60,
    "max_total_gold_weight": 0.10,
    "drawdown_allowance": 0.02,
    "recommendation_drawdown_allowance": 0.015,
    "tail_drawdown_quantile": 0.95,
    "neighbour_minimum_pass_rate": 0.70,
    "recommendation_neighbour_pass_rate": 0.80,
    "maximum_subclass_weight": 0.70,
    "minimum_active_assets_per_equity_sleeve": 2,
    "minimum_balanced_return_improvement": 0.005,
    # 4 calendar controls + 9 single drift rules + 9 calendar-or-drift rules.
    # Every initial and refined allocation sees exactly these 22 rules.
    "screening_policy_ids": [
        "buy_and_hold", "daily_calendar_control", "monthly", "quarterly",
        *[f"{frequency}_drift_{pct}pct" for frequency in ("daily", "monthly", "quarterly") for pct in range(1, 4)],
        *[f"{prefix}_{pct}pct" for prefix in ("monthly_or_daily", "quarterly_or_daily", "quarterly_or_monthly") for pct in range(1, 4)],
    ],
    "maximum_pairwise_allocations": 120_000,
    "maximum_refinement_allocations": 25_000,
    "maximum_finalist_allocations": 240,
    "maximum_full_reviews_per_style": 60,
    "bootstrap_draws": 5_000,
}


def total_gold_weight(cells: dict[str, float], *, core_weight: float, fixed_satellite_gold_weight: float = 0.0) -> float:
    return core_weight * float(cells["B54"]) + fixed_satellite_gold_weight


def diversified_equity_sleeves(cells: dict[str, float]) -> bool:
    for _, addresses in GROUPS[3:5]:
        weights = [float(cells[key]) for key in addresses]
        if sum(weight > 1e-12 for weight in weights) < V12_PROTOCOL["minimum_active_assets_per_equity_sleeve"]:
            return False
        if max(weights) > V12_PROTOCOL["maximum_subclass_weight"] + 1e-12:
            return False
    return True


def active_equity_subclasses(cells: dict[str, float]) -> int:
    return sum(sum(float(cells[key]) > 1e-12 for key in addresses) for _, addresses in GROUPS[3:5])


def drawdown_safety(reviewed: dict[str, Any], baseline: dict[str, Any]) -> dict[str, float | bool | str | None]:
    deltas = [float(reviewed["summary"]["max_drawdown"]) - float(baseline["summary"]["max_drawdown"])]
    sources = ["全样本"]
    for key, candidate in reviewed["windows"].items():
        if key.startswith("stage_") and key in baseline["windows"]:
            deltas.append(float(candidate["max_drawdown"]) - float(baseline["windows"][key]["max_drawdown"]))
            sources.append(key)
    rolling = reviewed["review"]["rolling_summary"]
    if rolling["worst_drawdown_delta"] is not None:
        deltas.append(float(rolling["worst_drawdown_delta"]))
        sources.append("滚动窗口")
    worst_index = min(range(len(deltas)), key=deltas.__getitem__)
    worst = deltas[worst_index]
    return {
        "worst_drawdown_delta": worst,
        "worst_drawdown_source": sources[worst_index],
        "hard_gate_passed": worst >= -float(V12_PROTOCOL["drawdown_allowance"]) - 1e-12,
        "recommendation_buffer_passed": worst >= -float(V12_PROTOCOL["recommendation_drawdown_allowance"]) - 1e-12,
    }


def candidate_tier(reviewed: dict[str, Any], baseline: dict[str, Any], *, core_weight: float, fixed_satellite_gold_weight: float = 0.0) -> dict[str, Any]:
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
        "cash_floor": float(cells["B52"]) >= float(V12_PROTOCOL["cash_floor"]) - 1e-12,
        "usd_exposure": usd_asset_weight(cells) <= float(V12_PROTOCOL["usd_asset_max_weight"]) + 1e-12,
        "total_gold_cap": total_gold_weight(cells, core_weight=core_weight, fixed_satellite_gold_weight=fixed_satellite_gold_weight) <= float(V12_PROTOCOL["max_total_gold_weight"]) + 1e-12,
    }
    review = reviewed["review"]
    safety = drawdown_safety(reviewed, baseline)
    neighbour_rate = review.get("neighbour_pass_rate")
    hard_robustness = bool(
        review["passed"] and safety["hard_gate_passed"] and neighbour_rate is not None
        and float(neighbour_rate) >= float(V12_PROTOCOL["neighbour_minimum_pass_rate"]) - 1e-12
    )
    strong = bool(
        all(configuration.values()) and hard_robustness and safety["recommendation_buffer_passed"]
        and float(neighbour_rate) >= float(V12_PROTOCOL["recommendation_neighbour_pass_rate"]) - 1e-12
    )
    diversified = diversified_equity_sleeves(cells)
    return {
        "tier": "默认推荐" if strong and diversified else "集中对照" if strong else "边界候选" if all(configuration.values()) and hard_robustness else "淘汰",
        "configuration_checks": configuration,
        "hard_robustness_passed": hard_robustness,
        "strong_recommendation_passed": strong,
        "diversified": diversified,
        "active_equity_subclasses": active_equity_subclasses(cells),
        "total_gold_weight": total_gold_weight(cells, core_weight=core_weight, fixed_satellite_gold_weight=fixed_satellite_gold_weight),
        "usd_asset_weight": usd_asset_weight(cells),
        "drawdown_safety": safety,
    }
