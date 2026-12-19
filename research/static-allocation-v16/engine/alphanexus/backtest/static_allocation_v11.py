"""V11 constraints and candidate tiers for core static allocation research."""

from __future__ import annotations

from typing import Any

from alphanexus.backtest.static_allocation_parameters import (
    GROUPS,
    allocation_from_cells,
    has_whole_percentage_parameters,
    usd_asset_weight,
    validate_cells,
)

V11_PROTOCOL: dict[str, Any] = {
    "version": "static-v11.0",
    "search_strategy": "pairwise_cover_then_refine_v2",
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
    "screening_policy_ids": ["quarterly_or_drift_1pct", "drift_3pct"],
    "maximum_pairwise_allocations": 120_000,
    "maximum_refinement_allocations": 25_000,
    "maximum_finalist_allocations": 240,
    "maximum_full_reviews_per_style": 60,
}


def total_gold_weight(
    cells: dict[str, float], *, core_weight: float, fixed_satellite_gold_weight: float = 0.0
) -> float:
    """Return gold as a share of the complete investable portfolio."""

    if not 0 <= core_weight <= 1 or not 0 <= fixed_satellite_gold_weight <= 1:
        raise ValueError("核心权重和卫星黄金暴露必须在 0 至 1 之间")
    return core_weight * float(cells["B54"]) + fixed_satellite_gold_weight


def diversified_equity_sleeves(
    cells: dict[str, float],
    *,
    maximum_subclass_weight: float = 0.70,
    minimum_active_assets: int = 2,
) -> bool:
    """Return whether both equity sleeves meet the default recommendation rule."""

    for _, addresses in GROUPS[3:5]:
        weights = [float(cells[key]) for key in addresses]
        if sum(weight > 1e-12 for weight in weights) < minimum_active_assets:
            return False
        if max(weights) > maximum_subclass_weight + 1e-12:
            return False
    return True


def drawdown_safety(reviewed: dict[str, Any], baseline: dict[str, Any]) -> dict[str, float | bool]:
    """Summarise hard-gate and recommendation-buffer drawdown headroom."""

    deltas = [
        float(reviewed["summary"]["max_drawdown"]) - float(baseline["summary"]["max_drawdown"])
    ]
    for key, candidate in reviewed["windows"].items():
        if key.startswith("stage_") and key in baseline["windows"]:
            deltas.append(
                float(candidate["max_drawdown"])
                - float(baseline["windows"][key]["max_drawdown"])
            )
    rolling = reviewed["review"]["rolling_summary"]
    if rolling["worst_drawdown_delta"] is not None:
        deltas.append(float(rolling["worst_drawdown_delta"]))
    worst = min(deltas)
    return {
        "worst_drawdown_delta": worst,
        "hard_gate_headroom": worst + float(V11_PROTOCOL["drawdown_allowance"]),
        "recommendation_buffer_headroom": (
            worst + float(V11_PROTOCOL["recommendation_drawdown_allowance"])
        ),
        "hard_gate_passed": worst >= -float(V11_PROTOCOL["drawdown_allowance"]) - 1e-12,
        "recommendation_buffer_passed": (
            worst >= -float(V11_PROTOCOL["recommendation_drawdown_allowance"]) - 1e-12
        ),
    }


def candidate_tier(
    reviewed: dict[str, Any],
    baseline: dict[str, Any],
    *,
    core_weight: float,
    fixed_satellite_gold_weight: float = 0.0,
) -> dict[str, Any]:
    """Classify a reviewed candidate without hiding any failed boundary."""

    cells = reviewed["parameters"]
    review = reviewed["review"]
    gold = total_gold_weight(
        cells,
        core_weight=core_weight,
        fixed_satellite_gold_weight=fixed_satellite_gold_weight,
    )
    try:
        validate_cells(cells)
        allocation = allocation_from_cells(cells)
        valid_tree = True
    except (TypeError, ValueError):
        allocation = {}
        valid_tree = False
    configuration = {
        "allocation_tree": valid_tree,
        "integer_percentages": has_whole_percentage_parameters(cells),
        "weights_sum": bool(
            allocation and abs(sum(float(value) for value in allocation.values()) - 1.0) <= 1e-9
        ),
        "no_leverage": bool(all(float(value) >= -1e-12 for value in allocation.values())),
        "cash_floor": float(cells["B52"]) >= float(V11_PROTOCOL["cash_floor"]) - 1e-12,
        "usd_exposure": usd_asset_weight(cells) <= float(V11_PROTOCOL["usd_asset_max_weight"]) + 1e-12,
        "total_gold_cap": gold <= float(V11_PROTOCOL["max_total_gold_weight"]) + 1e-12,
    }
    safety = drawdown_safety(reviewed, baseline)
    hard_robustness = bool(
        review["passed"]
        and safety["hard_gate_passed"]
        and float(review["neighbour_pass_rate"])
        >= float(V11_PROTOCOL["neighbour_minimum_pass_rate"]) - 1e-12
    )
    strong = bool(
        all(configuration.values())
        and hard_robustness
        and safety["recommendation_buffer_passed"]
        and float(review["neighbour_pass_rate"])
        >= float(V11_PROTOCOL["recommendation_neighbour_pass_rate"]) - 1e-12
    )
    diversified = diversified_equity_sleeves(
        cells,
        maximum_subclass_weight=float(V11_PROTOCOL["maximum_subclass_weight"]),
        minimum_active_assets=int(V11_PROTOCOL["minimum_active_assets_per_equity_sleeve"]),
    )
    if not all(configuration.values()) or not hard_robustness:
        tier = "淘汰"
    elif not strong:
        tier = "边界候选"
    elif diversified:
        tier = "默认推荐"
    else:
        tier = "集中观察"
    return {
        "tier": tier,
        "configuration_checks": configuration,
        "hard_robustness_passed": hard_robustness,
        "strong_recommendation_passed": strong,
        "diversified": diversified,
        "total_gold_weight": gold,
        "usd_asset_weight": usd_asset_weight(cells),
        "drawdown_safety": safety,
    }
