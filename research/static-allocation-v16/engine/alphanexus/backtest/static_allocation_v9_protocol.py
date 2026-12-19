"""Frozen, Excel-shaped search specification. No prices or result-dependent generation."""

from __future__ import annotations

import random
from itertools import product

from alphanexus.backtest.static_allocation_parameters import (
    GROUPS,
    allocation_from_cells,
    fingerprint,
    has_whole_percentage_parameters,
    integer_core_class_parameters,
    normalize_inactive,
    usd_asset_weight,
)
from alphanexus.backtest.static_allocation_research import REBALANCE_POLICY_GRID

PROTOCOL = {
    "version": "static-v9.3",
    "methodology_version": "strategy-research-1.0",
    "seed": 20260901,
    "joint_unique_count": 12000,
    "cash_min": 30,
    "cash_max": 55,
    "gold_min": 0,
    "gold_max": 30,
    "class_step_pp": 1,
    "internal_step_pp": 5,
    "recommendation_parameter_precision_pp": 1,
    "recommendation_requires_whole_percentage_parameters": True,
    "cash_floor": 0.30,
    "usd_asset_max_weight": 0.60,
    "drawdown_allowance": 0.02,
    "minimum_return_improvement": 0.005,
    "bad_year_underperformance": 0.02,
    "forbid_consecutive_bad_years": True,
    "return_tie_band": None,
    "bootstrap_blocks": [20, 60, 120],
    "bootstrap_draws": 5000,
    "pbo_blocks": 12,
    "pbo_metric": "mean_daily_log_return_unfiltered_candidates",
    "execution": "decision_nav_budget_next_local_open_v1",
    "initial_capital": 1000000.0,
    "structural_windows": [[2020, 2021], [2022, 2023], [2024, 2025], [2026, 2026]],
    "rolling_months": [24, 36],
    "pressure_multipliers": [0, 1, 2],
    "rate_cut_percentage_points": 1.0,
    "data_use": "retrospective_all_history_previously_seen",
    "prior_trials_complete": False,
    "independent_test_available": False,
    "policies": [policy.as_dict() for policy in REBALANCE_POLICY_GRID],
}

PARAMETER_NAMES = {
    "B50": "核心股票占比",
    "B52": "核心短债现金占比",
    "B54": "核心黄金占比",
    "C50": "股票中的美股",
    "D50": "股票中的A股",
    "C52": "短债中的人民币",
    "D52": "短债中的美元",
    "O2": "美股中的标普",
    "O4": "美股中的纳指",
    "O6": "美股中的伯克希尔",
    "O8": "A股中的红利低波",
    "O9": "A股中的红利质量",
    "O10": "A股中的A500",
}


def simplex_grid(size: int, step: int = 5) -> list[tuple[float, ...]]:
    if size < 2 or step <= 0 or 100 % step:
        raise ValueError("invalid simplex grid")
    return [
        tuple(v / 100 for v in (*parts, 100 - sum(parts)))
        for parts in product(range(0, 101, step), repeat=size - 1)
        if sum(parts) <= 100
    ]


def allocation_identity(cells: dict) -> str:
    # Canonicalize equivalent inactive group parameters and floating-point residues.
    return fingerprint({k: round(v, 12) for k, v in allocation_from_cells(cells).items()})


def build_search_manifest(baseline: dict, *, joint_count: int | None = None) -> dict:
    count = PROTOCOL["joint_unique_count"] if joint_count is None else joint_count
    if count < 0:
        raise ValueError("negative search count")
    if usd_asset_weight(baseline) > PROTOCOL["usd_asset_max_weight"] + 1e-10:
        raise ValueError("Excel 研究基准超过美元资产上限")
    rows: dict[str, dict] = {}

    def add(cells, family):
        cells = normalize_inactive(cells, baseline)
        if usd_asset_weight(cells) > PROTOCOL["usd_asset_max_weight"] + 1e-10:
            return None
        key = allocation_identity(cells)
        if key not in rows:
            rows[key] = {"allocation_id": key, "parameters": cells, "families": []}
        if family not in rows[key]["families"]:
            rows[key]["families"].append(family)
        return key

    add(baseline, "baseline")
    core = integer_core_class_parameters(baseline)
    for cells in core:
        add(cells, "core_exhaustive")
    grids = [simplex_grid(len(addresses)) for _, addresses in GROUPS[1:]]
    for (name, addresses), grid in zip(GROUPS[1:], grids, strict=True):
        for parts in grid:
            add({**baseline, **dict(zip(addresses, parts, strict=True))}, name)
    rng = random.Random(PROTOCOL["seed"])
    joint_ids = set()
    attempts = 0
    while len(joint_ids) < count:
        cells = dict(rng.choice(core))
        for (_, addresses), grid in zip(GROUPS[1:], grids, strict=True):
            cells.update(zip(addresses, rng.choice(grid), strict=True))
        key = add(cells, "joint_sample")
        if key is not None:
            joint_ids.add(key)
        attempts += 1
        if attempts > max(10000, count * 100):
            raise ValueError("unable to generate requested unique joint allocations")
    entries = list(rows.values())
    if not all(has_whole_percentage_parameters(row["parameters"]) for row in entries):
        raise ValueError("V9 推荐搜索空间出现非整数百分点参数")
    if any(usd_asset_weight(row["parameters"]) > PROTOCOL["usd_asset_max_weight"] + 1e-10 for row in entries):
        raise ValueError("V9 推荐搜索空间出现超过美元资产上限的参数")
    protocol = {**PROTOCOL, "joint_unique_count": count, "smoke_only": count != PROTOCOL["joint_unique_count"]}
    return {
        "protocol": protocol,
        "protocol_hash": fingerprint(protocol),
        "parameters_hash": fingerprint(baseline),
        "allocations": entries,
        "search_hash": fingerprint(entries),
        "allocation_count": len(entries),
        "expected_replays": len(entries) * len(REBALANCE_POLICY_GRID),
        "core_grid_count": len(core),
        "joint_unique_count": len(joint_ids),
    }
