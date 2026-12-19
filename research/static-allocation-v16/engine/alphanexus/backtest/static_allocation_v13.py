"""V13 constraints for the exhaustive-but-efficient static allocation study."""

from __future__ import annotations

from typing import Any

from alphanexus.backtest.static_allocation_parameters import (
    GROUPS,
    allocation_from_cells,
    has_whole_percentage_parameters,
    usd_asset_weight,
    validate_cells,
)

V13_PROTOCOL: dict[str, Any] = {
    "version": "static-v13.1",
    "search_strategy": "hierarchical_factorial_stratified_refine_v2",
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
    # Allocation discovery is deliberately independent of rule optimisation.
    "fixed_search_policy": "monthly_4pp_or_25pct",
    # These are deliberately separate.  The coarse layer enumerates a
    # 25-point grid; the following layers must use a distinct 5-point grid.
    # Keeping one ``internal_step_pp`` here caused the former V13 run to
    # silently sample and refine the coarse grid again.
    "coarse_internal_step_pp": 25,
    "fine_internal_step_pp": 5,
    "coarse_factorial_raw_budget": 2_028_000,
    "global_stratified_accepted_budget": 250_000,
    "refinement_round_accepted_budget": 250_000,
    "maximum_refinement_rounds": 2,
    "maximum_search_expansions": 1,
    "pilot_accepted_budget": 16_384,
    "maximum_projected_minutes": 120,
    "bootstrap_draws": 5_000,
}


def total_gold_weight(
    cells: dict[str, float], *, core_weight: float, fixed_satellite_gold_weight: float = 0.0
) -> float:
    return core_weight * float(cells["B54"]) + fixed_satellite_gold_weight


def diversified_equity_sleeves(cells: dict[str, float], *, protocol: dict[str, Any] = V13_PROTOCOL) -> bool:
    for _, addresses in GROUPS[3:5]:
        weights = [float(cells[key]) for key in addresses]
        if sum(weight > 1e-12 for weight in weights) < protocol["minimum_active_assets_per_equity_sleeve"]:
            return False
        if max(weights) > protocol["maximum_subclass_weight"] + 1e-12:
            return False
    return True


def active_equity_subclasses(cells: dict[str, float]) -> int:
    return sum(sum(float(cells[key]) > 1e-12 for key in addresses) for _, addresses in GROUPS[3:5])


def drawdown_safety(
    reviewed: dict[str, Any], baseline: dict[str, Any], *, protocol: dict[str, Any] = V13_PROTOCOL,
) -> dict[str, float | bool | str | None]:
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
    index = min(range(len(deltas)), key=deltas.__getitem__)
    worst = deltas[index]
    return {
        "worst_drawdown_delta": worst,
        "worst_drawdown_source": sources[index],
        "hard_gate_passed": worst >= -float(protocol["drawdown_allowance"]) - 1e-12,
        "recommendation_buffer_passed": worst >= -float(protocol["recommendation_drawdown_allowance"]) - 1e-12,
    }


def candidate_tier(
    reviewed: dict[str, Any], baseline: dict[str, Any], *, core_weight: float,
    fixed_satellite_gold_weight: float = 0.0, protocol: dict[str, Any] = V13_PROTOCOL,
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
            cells, core_weight=core_weight, fixed_satellite_gold_weight=fixed_satellite_gold_weight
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
    diversified = diversified_equity_sleeves(cells, protocol=protocol)
    return {
        "tier": "默认推荐"
        if strong and diversified
        else "集中对照"
        if strong
        else "边界候选"
        if all(configuration.values()) and hard
        else "淘汰",
        "configuration_checks": configuration,
        "hard_robustness_passed": hard,
        "strong_recommendation_passed": strong,
        "diversified": diversified,
        "active_equity_subclasses": active_equity_subclasses(cells),
        "total_gold_weight": total_gold_weight(
            cells, core_weight=core_weight, fixed_satellite_gold_weight=fixed_satellite_gold_weight
        ),
        "usd_asset_weight": usd_asset_weight(cells),
        "drawdown_safety": safety,
    }
