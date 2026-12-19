"""Deterministic V10 allocation search and compact risk diagnostics.

The module owns reusable research mechanics only.  It does not read or write
the runtime database, portfolio configuration, workbooks, or published
reports.  Search rows remain Excel-shaped so every selected candidate can be
explained with the same parent/child percentages that the investor edits.
"""

from __future__ import annotations

from itertools import combinations, product
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

from alphanexus.backtest.static_allocation_parameters import (
    GROUPS,
    allocation_from_cells,
    fingerprint,
    integer_core_class_parameters,
    normalize_inactive,
    usd_asset_weight,
)
from alphanexus.backtest.static_allocation_v9_protocol import simplex_grid

V10_PROTOCOL: dict[str, Any] = {
    "version": "static-v10.0",
    "search_strategy": "pairwise_cover_then_refine_v1",
    "class_step_pp": 1,
    "internal_step_pp": 5,
    "cash_floor": 0.30,
    "usd_asset_max_weight": 0.60,
    "drawdown_allowance": 0.02,
    "tail_drawdown_quantile": 0.95,
    "neighbour_minimum_pass_rate": 0.70,
    "screening_policy_ids": ["quarterly_or_drift_1pct", "drift_3pct"],
    "maximum_pairwise_allocations": 200_000,
    "maximum_refinement_allocations": 25_000,
    "maximum_finalist_allocations": 192,
}


def parameter_block_levels(
    baseline: dict[str, float],
    *,
    cash_min: int = 30,
    cash_max: int = 55,
    gold_min: int = 0,
    gold_max: int = 30,
    internal_step_pp: int = 5,
) -> list[list[dict[str, float]]]:
    """Return the five frozen discrete blocks used by a covering array."""

    core = [
        {key: row[key] for key in GROUPS[0][1]}
        for row in integer_core_class_parameters(
            baseline,
            cash_min=cash_min,
            cash_max=cash_max,
            gold_min=gold_min,
            gold_max=gold_max,
        )
    ]
    pair = [
        {addresses[0]: first / 100, addresses[1]: 1 - first / 100}
        for first in range(0, 101, internal_step_pp)
        for addresses in [GROUPS[1][1]]
    ]
    cash = [
        {addresses[0]: first / 100, addresses[1]: 1 - first / 100}
        for first in range(0, 101, internal_step_pp)
        for addresses in [GROUPS[2][1]]
    ]
    us = [dict(zip(GROUPS[3][1], values, strict=True)) for values in simplex_grid(3, step=internal_step_pp)]
    cn = [dict(zip(GROUPS[4][1], values, strict=True)) for values in simplex_grid(3, step=internal_step_pp)]
    baseline_cn = {key: baseline[key] for key in GROUPS[4][1]}
    if baseline_cn not in cn:
        cn.append(baseline_cn)
    return [core, pair, cash, us, cn]


def _cells_from_indices(
    baseline: dict[str, float], levels: Sequence[Sequence[dict[str, float]]], indices: Sequence[int]
) -> dict[str, float]:
    cells = dict(baseline)
    for choices, index in zip(levels, indices, strict=True):
        cells.update(choices[index])
    return normalize_inactive(cells, baseline)


def _safe_triplet_lookup(
    baseline: dict[str, float],
    levels: Sequence[Sequence[dict[str, float]]],
    *,
    usd_asset_max_weight: float = 0.60,
) -> dict[tuple[tuple[int, int], ...], tuple[int, int, int]]:
    """Map fixed macro-block levels to a nearby feasible macro triplet."""

    baseline_values = [
        {key: baseline[key] for key in addresses}
        for _, addresses in GROUPS[:3]
    ]

    def distance(indices: tuple[int, int, int]) -> tuple[float, tuple[int, int, int]]:
        total = 0.0
        for block, index in enumerate(indices):
            total += sum(abs(levels[block][index][key] - baseline_values[block][key]) for key in baseline_values[block])
        return total, indices

    feasible: list[tuple[int, int, int]] = []
    for indices in product(*(range(len(levels[index])) for index in range(3))):
        cells = _cells_from_indices(baseline, levels, (*indices, 0, 0))
        if usd_asset_weight(cells) <= usd_asset_max_weight + 1e-12:
            feasible.append(indices)
    feasible.sort(key=distance)
    lookup: dict[tuple[tuple[int, int], ...], tuple[int, int, int]] = {}
    for indices in feasible:
        lookup.setdefault((), indices)
        for size in (1, 2):
            for blocks in combinations(range(3), size):
                key = tuple((block, indices[block]) for block in blocks)
                lookup.setdefault(key, indices)
    return lookup


def build_pairwise_search_manifest(
    baseline: dict[str, float],
    *,
    maximum_allocations: int | None = None,
    cash_min: int = 30,
    cash_max: int = 55,
    gold_min: int = 0,
    gold_max: int = 30,
    internal_step_pp: int = 5,
    usd_asset_max_weight: float = 0.60,
    protocol: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build deterministic pairwise block coverage and deduplicate replays.

    The initial construction crosses the two largest blocks and maps the
    remaining blocks cyclically.  A repair pass then adds the minimum missing
    feasible pairs.  Coverage is checked before mathematically equivalent
    inactive-group rows are collapsed to their final leaf allocation.
    """

    effective_protocol = dict(protocol or V10_PROTOCOL)
    limit = maximum_allocations or int(effective_protocol["maximum_pairwise_allocations"])
    levels = parameter_block_levels(
        baseline,
        cash_min=cash_min,
        cash_max=cash_max,
        gold_min=gold_min,
        gold_max=gold_max,
        internal_step_pp=internal_step_pp,
    )
    safe = _safe_triplet_lookup(
        baseline,
        levels,
        usd_asset_max_weight=usd_asset_max_weight,
    )
    rows: dict[str, dict[str, Any]] = {}
    covered: dict[tuple[int, int], set[tuple[int, int]]] = {
        pair: set() for pair in combinations(range(len(levels)), 2)
    }
    raw_count = 0

    def add(indices: tuple[int, int, int, int, int], family: str) -> None:
        nonlocal raw_count
        cells = _cells_from_indices(baseline, levels, indices)
        if usd_asset_weight(cells) > usd_asset_max_weight + 1e-12:
            return
        raw_count += 1
        for left, right in covered:
            covered[left, right].add((indices[left], indices[right]))
        allocation = allocation_from_cells(cells)
        identity = fingerprint({key: round(value, 12) for key, value in allocation.items()})
        if identity not in rows:
            rows[identity] = {
                "allocation_id": identity,
                "parameters": cells,
                "allocation": allocation,
                "families": [],
            }
        if family not in rows[identity]["families"]:
            rows[identity]["families"].append(family)

    # Cross the two largest independent blocks.  For each core level, choose
    # only region/cash pairs that already satisfy the USD cap.  This avoids
    # spending tens of thousands of repair rows on combinations that were
    # invalid before a replay began.
    safe_pairs_by_core: dict[int, list[tuple[int, int]]] = {}
    for core_index in range(len(levels[0])):
        feasible = []
        for region_index, cash_index in product(range(len(levels[1])), range(len(levels[2]))):
            cells = _cells_from_indices(baseline, levels, (core_index, region_index, cash_index, 0, 0))
            if usd_asset_weight(cells) <= usd_asset_max_weight + 1e-12:
                feasible.append((region_index, cash_index))
        if not feasible:
            raise ValueError(f"核心大类层级 {core_index} 没有满足美元约束的地域和现金组合")
        # Put one representative for every feasible region and cash level at
        # the front, then use the remaining pairs as deterministic fill.
        ordered: list[tuple[int, int]] = []
        for region_index in range(len(levels[1])):
            matches = [item for item in feasible if item[0] == region_index]
            if matches:
                ordered.append(matches[0])
        for cash_index in range(len(levels[2])):
            matches = [item for item in feasible if item[1] == cash_index]
            if matches:
                ordered.append(matches[0])
        ordered.extend(feasible)
        safe_pairs_by_core[core_index] = list(dict.fromkeys(ordered))
    for core_index in range(len(levels[0])):
        safe_pairs = safe_pairs_by_core[core_index]
        for us_index in range(len(levels[3])):
            region_index, cash_index = safe_pairs[us_index % len(safe_pairs)]
            add(
                (
                    core_index,
                    region_index,
                    cash_index,
                    us_index,
                    (core_index + us_index) % len(levels[4]),
                ),
                "pairwise_base",
            )

    expected: dict[tuple[int, int], int] = {}
    for left, right in covered:
        feasible_pairs = 0
        for left_level, right_level in product(range(len(levels[left])), range(len(levels[right]))):
            fixed = tuple(
                sorted(
                    (block, level)
                    for block, level in ((left, left_level), (right, right_level))
                    if block < 3
                )
            )
            triplet = safe.get(fixed)
            if triplet is None:
                continue
            feasible_pairs += 1
            if (left_level, right_level) in covered[left, right]:
                continue
            indices = [*triplet, 0, 0]
            indices[left] = left_level
            indices[right] = right_level
            add(tuple(indices), "pairwise_repair")
        expected[left, right] = feasible_pairs

    missing = {
        f"{left}-{right}": expected[left, right] - len(covered[left, right])
        for left, right in covered
        if expected[left, right] != len(covered[left, right])
    }
    if missing:
        raise ValueError(f"成对覆盖修复不完整：{missing}")

    baseline_cells = normalize_inactive(baseline, baseline)
    add(
        tuple(
            next(
                index
                for index, choice in enumerate(choices)
                if all(abs(choice[key] - baseline_cells[key]) < 1e-12 for key in choice)
            )
            for choices in levels
        ),
        "baseline",
    )
    entries = list(rows.values())
    if len(entries) > limit:
        raise ValueError(f"成对覆盖产生 {len(entries)} 个唯一配置，超过预算 {limit}")
    coverage = {
        f"{left}-{right}": {
            "covered": len(covered[left, right]),
            "feasible": expected[left, right],
            "passed": len(covered[left, right]) == expected[left, right],
        }
        for left, right in covered
    }
    return {
        "protocol": effective_protocol,
        "protocol_hash": fingerprint(effective_protocol),
        "parameter_level_counts": [len(item) for item in levels],
        "raw_parameter_rows": raw_count,
        "allocation_count": len(entries),
        "duplicate_rows_avoided": raw_count - len(entries),
        "pairwise_coverage": coverage,
        "allocations": entries,
        "search_hash": fingerprint(entries),
    }


def severe_drawdown_mean(navs: np.ndarray, *, quantile: float = 0.95) -> np.ndarray:
    """Mean depth of the worst ``1-quantile`` daily underwater observations."""

    values = np.asarray(navs, dtype=float)
    if values.ndim == 1:
        values = values[None, :]
    if values.ndim != 2 or values.shape[1] < 2 or not np.isfinite(values).all() or (values <= 0).any():
        raise ValueError("严重回撤均值需要至少两个有效净值点")
    if not 0 < quantile < 1:
        raise ValueError("quantile 必须在 0 和 1 之间")
    drawdowns = values / np.maximum.accumulate(values, axis=1) - 1
    count = max(1, int(np.ceil(drawdowns.shape[1] * (1 - quantile) - 1e-12)))
    worst = np.partition(drawdowns, count - 1, axis=1)[:, :count]
    return -worst.mean(axis=1)


def downside_capture_ratio(
    navs: np.ndarray, baseline_nav: np.ndarray, dates: Sequence[Any]
) -> np.ndarray:
    """Morningstar-style geometric downside capture on baseline-down months."""

    values = np.asarray(navs, dtype=float)
    if values.ndim == 1:
        values = values[None, :]
    baseline = np.asarray(baseline_nav, dtype=float)
    if values.ndim != 2 or baseline.ndim != 1 or values.shape[1] != len(baseline) or len(dates) != len(baseline):
        raise ValueError("下跌捕获率的候选、基准和日期长度不一致")
    if len(dates) < 2 or not np.isfinite(values).all() or not np.isfinite(baseline).all():
        raise ValueError("下跌捕获率需要有效净值")
    month_ends: list[int] = []
    current = None
    for index, item in enumerate(dates):
        key = (item.year, item.month)
        if current is not None and key != current:
            month_ends.append(index - 1)
        current = key
    month_ends.append(len(dates) - 1)
    endpoints = np.asarray([0, *[index for index in month_ends if index > 0]], dtype=int)
    if len(endpoints) < 2:
        return np.full(values.shape[0], np.nan)
    candidate_returns = values[:, endpoints[1:]] / values[:, endpoints[:-1]] - 1
    baseline_returns = baseline[endpoints[1:]] / baseline[endpoints[:-1]] - 1
    negative = baseline_returns < 0
    if not negative.any():
        return np.full(values.shape[0], np.nan)
    periods = int(negative.sum())
    candidate_annual = np.prod(1 + candidate_returns[:, negative], axis=1) ** (12 / periods) - 1
    baseline_annual = np.prod(1 + baseline_returns[negative]) ** (12 / periods) - 1
    if abs(baseline_annual) < 1e-12:
        return np.full(values.shape[0], np.nan)
    return candidate_annual / baseline_annual * 100


def rolling_stability_summary(
    rolling: Iterable[dict[str, Any]], *, drawdown_allowance: float = 0.02
) -> dict[str, Any]:
    rows = list(rolling)
    deltas = [float(row["return_delta"]) for row in rows]
    drawdown_deltas = [
        float(row["candidate"]["max_drawdown"]) - float(row["baseline"]["max_drawdown"])
        for row in rows
    ]
    return {
        "window_count": len(rows),
        "return_delta_p10": float(np.quantile(deltas, 0.10)) if deltas else None,
        "return_delta_median": float(np.median(deltas)) if deltas else None,
        "positive_return_share": float(np.mean(np.asarray(deltas) > 0)) if deltas else None,
        "worst_drawdown_delta": min(drawdown_deltas) if drawdown_deltas else None,
        "severe_instability": bool(drawdown_deltas and min(drawdown_deltas) < -drawdown_allowance - 1e-10),
    }


def support_pattern(cells: dict[str, float]) -> tuple[int, int]:
    return (
        sum(cells[key] > 1e-12 for key in GROUPS[3][1]),
        sum(cells[key] > 1e-12 for key in GROUPS[4][1]),
    )
