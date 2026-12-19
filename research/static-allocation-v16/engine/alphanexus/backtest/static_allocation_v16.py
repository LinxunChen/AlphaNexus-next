"""V16 static-allocation study with robust minimax-regret selection."""

from __future__ import annotations

import gzip
import hashlib
import itertools
import json
import math
from collections import Counter
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

from alphanexus.backtest.static_allocation_batch import BatchInputs, batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import (
    allocation_from_cells,
    fingerprint,
    has_whole_percentage_parameters,
    usd_asset_weight,
    validate_cells,
)
from alphanexus.backtest.static_allocation_v9 import replay_record
from alphanexus.backtest.static_allocation_v13 import drawdown_safety, total_gold_weight
from alphanexus.backtest.static_allocation_v13_research import (
    _cells_from_indices,
    _compact_fallback_rankings,
    _load_npz,
    run_static_allocation_v13,
)
from alphanexus.backtest.static_allocation_v14 import monthly_3_30_policy
from alphanexus.backtest.static_allocation_v15 import (
    V15_PROTOCOL,
    concentration_summary,
    style_rankings_v15,
)

ROBUST_KEYS = (
    "full_return_delta",
    "rolling_return_delta",
    "full_drawdown_delta",
    "rolling_drawdown_delta",
    "full_sharpe_delta",
    "rolling_sharpe_delta",
)

V16_PROTOCOL: dict[str, Any] = {
    **V15_PROTOCOL,
    "version": "static-v16",
    "search_strategy": "hierarchical_factorial_stratified_refine_v4",
    "selection_method": "pareto_then_robust_minimax_regret_v1",
    "maximum_usd_cash_share": 0.30,
    "minimum_balanced_return_improvement": 0.005,
    "minimum_balanced_drawdown_improvement": 0.0,
    "minimum_balanced_sharpe_improvement": 0.0,
    "rolling_months": (24, 36),
    "rolling_tail_share": 0.25,
    "regret_scales": {"return": 0.005, "drawdown": 0.01, "sharpe": 0.03},
    "regret_scale_sensitivity": {
        "return": (0.004, 0.005, 0.006),
        "drawdown": (0.008, 0.010, 0.012),
        "sharpe": (0.02, 0.03, 0.04),
    },
    "unique_default_minimum_wins": 22,
    "unique_default_total_scenarios": 27,
    "maximum_co_leaders": 3,
    "balanced_review_target": 12,
    "fx_appreciation_hard": (0.02, 0.04),
    "fx_appreciation_diagnostic": (0.06,),
}

def usd_cash_share(cells: Mapping[str, float]) -> float:
    """Return USD cash as a share of the cash sleeve."""
    return float(cells["D52"])


def _tail_mean(values: np.ndarray, share: float) -> np.ndarray:
    if values.ndim != 2 or values.shape[1] == 0:
        raise ValueError("滚动稳健指标缺少有效窗口")
    count = max(1, int(math.ceil(values.shape[1] * share)))
    return np.partition(values, count - 1, axis=1)[:, :count].mean(axis=1)


def _rolling_slices(dates: Sequence[date], months: int) -> list[tuple[int, int]]:
    month_ends: dict[tuple[int, int], int] = {}
    for index, day in enumerate(dates):
        month_ends[day.year, day.month] = index
    slices: list[tuple[int, int]] = []
    for end_index in month_ends.values():
        end = dates[end_index]
        first_ordinal = end.year * 12 + end.month - 1 - months + 1
        first = date(first_ordinal // 12, first_ordinal % 12 + 1, 1)
        selected = [index for index, day in enumerate(dates) if first <= day <= end]
        if not selected or first < dates[0]:
            continue
        slices.append((max(0, selected[0] - 1), selected[-1]))
    return slices


def _window_metrics(inputs: BatchInputs, navs: np.ndarray, opening: int, last: int) -> tuple[np.ndarray, ...]:
    segment = navs[:, opening : last + 1]
    elapsed_days = max(1, (inputs.dates[last] - inputs.dates[opening]).days)
    annual = (segment[:, -1] / segment[:, 0]) ** (365.0 / elapsed_days) - 1.0
    drawdown = np.min(segment / np.maximum.accumulate(segment, axis=1) - 1.0, axis=1)
    returns = segment[:, 1:] / segment[:, :-1] - 1.0
    rate_slice = inputs.rates[opening + 1 : last + 1, 0]
    elapsed_slice = inputs.elapsed[opening + 1 : last + 1]
    excess = returns - rate_slice[None, :] / 100.0 * elapsed_slice[None, :] / 365.0
    deviation = excess.std(axis=1, ddof=1)
    sharpe = np.divide(
        excess.mean(axis=1) * np.sqrt(252.0),
        deviation,
        out=np.full(len(segment), np.nan),
        where=deviation > 1e-12,
    )
    return annual, drawdown, sharpe


def rolling_robust_deltas(
    inputs: BatchInputs,
    navs: np.ndarray,
    baseline_nav: np.ndarray,
    *,
    months: Sequence[int] = (24, 36),
    tail_share: float = 0.25,
) -> tuple[dict[str, np.ndarray], dict[str, dict[str, np.ndarray]]]:
    """Compute paired, annualized bottom-quartile deltas by horizon."""
    horizon_values: dict[str, dict[str, np.ndarray]] = {}
    base = baseline_nav.reshape(1, -1)
    for horizon in months:
        deltas: dict[str, list[np.ndarray]] = {"return": [], "drawdown": [], "sharpe": []}
        for opening, last in _rolling_slices(inputs.dates, int(horizon)):
            candidate = _window_metrics(inputs, navs, opening, last)
            baseline = _window_metrics(inputs, base, opening, last)
            for key, left, right in zip(("return", "drawdown", "sharpe"), candidate, baseline, strict=True):
                deltas[key].append(left - float(right[0]))
        if not all(deltas.values()):
            raise ValueError(f"{horizon}个月滚动窗口不足")
        horizon_values[str(horizon)] = {
            key: _tail_mean(np.column_stack(value), tail_share) for key, value in deltas.items()
        }
    robust = {
        key: np.minimum.reduce([horizon_values[str(horizon)][key] for horizon in months])
        for key in ("return", "drawdown", "sharpe")
    }
    return robust, horizon_values


def robust_metrics_from_review(
    reviewed: Mapping[str, Any], baseline: Mapping[str, Any], *, protocol: Mapping[str, Any] = V16_PROTOCOL
) -> dict[str, Any]:
    grouped: dict[int, dict[str, list[float]]] = {}
    for row in reviewed["review"]["rolling"]:
        horizon = int(row["months"])
        values = grouped.setdefault(horizon, {"return": [], "drawdown": [], "sharpe": []})
        values["return"].append(
            float(row["candidate"]["annualized_return"]) - float(row["baseline"]["annualized_return"])
        )
        values["drawdown"].append(
            float(row["candidate"]["max_drawdown"]) - float(row["baseline"]["max_drawdown"])
        )
        values["sharpe"].append(
            float(row["candidate"]["sharpe_ratio"]) - float(row["baseline"]["sharpe_ratio"])
        )
    horizon_summary: dict[str, dict[str, float]] = {}
    for horizon in protocol["rolling_months"]:
        if int(horizon) not in grouped:
            raise ValueError(f"完整复核缺少{horizon}个月滚动窗口")
        horizon_summary[str(horizon)] = {
            key: float(_tail_mean(np.asarray([values], dtype=float), protocol["rolling_tail_share"])[0])
            for key, values in grouped[int(horizon)].items()
        }
    summary, base = reviewed["summary"], baseline["summary"]
    return {
        "full_return_delta": float(summary["annualized_return"]) - float(base["annualized_return"]),
        "rolling_return_delta": min(row["return"] for row in horizon_summary.values()),
        "full_drawdown_delta": float(summary["max_drawdown"]) - float(base["max_drawdown"]),
        "rolling_drawdown_delta": min(row["drawdown"] for row in horizon_summary.values()),
        "full_sharpe_delta": float(summary["sharpe_ratio"]) - float(base["sharpe_ratio"]),
        "rolling_sharpe_delta": min(row["sharpe"] for row in horizon_summary.values()),
        "horizons": horizon_summary,
    }


def _fx_stressed_inputs(inputs: BatchInputs, annual_appreciation: float) -> BatchInputs:
    # Cache belongs to its live input object: recycled Python ids must never
    # reuse another window's prices, rates or exchange-rate path.
    cache = getattr(inputs, "_v16_fx_batches", None)
    if cache is None:
        cache = inputs._v16_fx_batches = {}
    key = float(annual_appreciation)
    cached = cache.get(key)
    if cached is not None:
        return cached
    start = inputs.dates[0]
    prepared = {
        **inputs.prepared,
        "fx_curve": {
            day: float(spot) * (1.0 - annual_appreciation) ** ((day - start).days / 365.0)
            for day, spot in inputs.prepared["fx_curve"].items()
        },
    }
    stressed = BatchInputs(prepared)
    cache[key] = stressed
    return stressed


def _fx_stress_summaries(
    *,
    inputs: BatchInputs,
    allocations: Sequence[dict[str, float]],
    baseline_allocation: dict[str, float],
    policy: Any,
    annual_appreciation: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    stressed = _fx_stressed_inputs(inputs, annual_appreciation)
    summaries = batch_summaries(stressed, replay_batch(stressed, list(allocations), policy))
    cache = getattr(stressed, "_v16_baseline_summaries", None)
    if cache is None:
        cache = stressed._v16_baseline_summaries = {}
    baseline_key = fingerprint({"allocation": baseline_allocation, "policy": policy.as_dict()})
    if baseline_key not in cache:
        cache[baseline_key] = batch_summaries(
            stressed,
            replay_batch(stressed, [baseline_allocation], policy),
        )[0]
    return summaries, cache[baseline_key]


def enrich_screening_v16(
    *,
    records: list[dict[str, Any]],
    replay: dict[str, Any],
    inputs: BatchInputs,
    baseline: dict[str, Any],
    baseline_nav: np.ndarray,
    policy: Any,
    protocol: Mapping[str, Any],
) -> list[dict[str, Any]]:
    stress_outcomes: dict[float, tuple[list[dict[str, Any]], dict[str, Any]]] = {}
    allocations = [row["allocation"] for row in records]
    for rate in protocol["fx_appreciation_hard"]:
        stress_outcomes[float(rate)] = _fx_stress_summaries(
            inputs=inputs,
            allocations=allocations,
            baseline_allocation=baseline["allocation"],
            policy=policy,
            annual_appreciation=float(rate),
        )
    base = baseline["summary"]
    full = np.asarray(
        [
            (
                float(row["summary"]["annualized_return"]) - float(base["annualized_return"]),
                float(row["summary"]["max_drawdown"]) - float(base["max_drawdown"]),
                float(row["summary"]["sharpe_ratio"] or -999.0) - float(base["sharpe_ratio"] or -999.0),
            )
            for row in records
        ],
        dtype=float,
    )
    fx_passed = np.ones(len(records), dtype=bool)
    for summaries, stressed_base in stress_outcomes.values():
        fx_passed &= np.asarray(
            [
                float(summary["annualized_return"]) >= float(stressed_base["annualized_return"]) - 1e-12
                and float(summary["sharpe_ratio"] or -999.0)
                >= float(stressed_base["sharpe_ratio"] or -999.0) - 1e-12
                for summary in summaries
            ],
            dtype=bool,
        )
    eligible = (
        np.asarray([bool(row["risk_review"]["passed"]) for row in records], dtype=bool)
        & fx_passed
        & (full[:, 0] >= float(protocol["minimum_balanced_return_improvement"]) - 1e-12)
        & (full[:, 1] >= float(protocol["minimum_balanced_drawdown_improvement"]) - 1e-12)
        & (full[:, 2] >= float(protocol["minimum_balanced_sharpe_improvement"]) - 1e-12)
    )
    robust = {key: np.full(len(records), -999.0, dtype=float) for key in ("return", "drawdown", "sharpe")}
    horizons: dict[str, dict[str, np.ndarray]] = {
        str(horizon): {key: np.full(len(records), -999.0, dtype=float) for key in robust}
        for horizon in protocol["rolling_months"]
    }
    if eligible.any():
        selected_robust, selected_horizons = rolling_robust_deltas(
            inputs,
            replay["navs"][eligible],
            baseline_nav,
            months=protocol["rolling_months"],
            tail_share=float(protocol["rolling_tail_share"]),
        )
        for key, values in selected_robust.items():
            robust[key][eligible] = values
        for horizon, values in selected_horizons.items():
            for key, selected in values.items():
                horizons[horizon][key][eligible] = selected
    for index, row in enumerate(records):
        fx_cases = []
        for rate, (summaries, stressed_base) in stress_outcomes.items():
            candidate = summaries[index]
            passed = bool(
                float(candidate["annualized_return"]) >= float(stressed_base["annualized_return"]) - 1e-12
                and float(candidate["sharpe_ratio"] or -999.0) >= float(stressed_base["sharpe_ratio"] or -999.0) - 1e-12
            )
            fx_cases.append(
                {
                    "annual_rmb_appreciation": rate,
                    "candidate": candidate,
                    "baseline": stressed_base,
                    "passed": passed,
                    "hard_gate": True,
                }
            )
        row["robust_selection"] = {
            "full_return_delta": float(full[index, 0]),
            "rolling_return_delta": float(robust["return"][index]),
            "full_drawdown_delta": float(full[index, 1]),
            "rolling_drawdown_delta": float(robust["drawdown"][index]),
            "full_sharpe_delta": float(full[index, 2]),
            "rolling_sharpe_delta": float(robust["sharpe"][index]),
            "horizons": {
                horizon: {key: float(values[key][index]) for key in values}
                for horizon, values in horizons.items()
            },
            "fx_stress": fx_cases,
            "fx_stress_passed": bool(fx_passed[index]),
        }
    return records


def enrich_review_v16(
    *,
    reviewed: dict[str, Any],
    inputs: BatchInputs,
    baseline: dict[str, Any],
    baseline_cells: dict[str, float],
    policy: Any,
    protocol: Mapping[str, Any],
) -> dict[str, Any]:
    _, baseline_replay = replay_record(inputs, baseline_cells, policy)
    candidate_nav = np.asarray([[float(row["nav"]) for row in reviewed["curve"]]], dtype=float)
    robust, horizons = rolling_robust_deltas(
        inputs,
        candidate_nav,
        baseline_replay["navs"][0],
        months=protocol["rolling_months"],
        tail_share=float(protocol["rolling_tail_share"]),
    )
    summary, base_summary = reviewed["summary"], baseline["summary"]
    metrics = {
        "full_return_delta": float(summary["annualized_return"]) - float(base_summary["annualized_return"]),
        "rolling_return_delta": float(robust["return"][0]),
        "full_drawdown_delta": float(summary["max_drawdown"]) - float(base_summary["max_drawdown"]),
        "rolling_drawdown_delta": float(robust["drawdown"][0]),
        "full_sharpe_delta": float(summary["sharpe_ratio"]) - float(base_summary["sharpe_ratio"]),
        "rolling_sharpe_delta": float(robust["sharpe"][0]),
        "horizons": {
            horizon: {key: float(values[key][0]) for key in values}
            for horizon, values in horizons.items()
        },
    }
    cases = []
    for rate in (*protocol["fx_appreciation_hard"], *protocol["fx_appreciation_diagnostic"]):
        summaries, stressed_base = _fx_stress_summaries(
            inputs=inputs,
            allocations=[reviewed["allocation"]],
            baseline_allocation=allocation_from_cells(baseline_cells),
            policy=policy,
            annual_appreciation=float(rate),
        )
        candidate = summaries[0]
        passed = bool(
            float(candidate["annualized_return"]) >= float(stressed_base["annualized_return"]) - 1e-12
            and float(candidate["sharpe_ratio"] or -999.0) >= float(stressed_base["sharpe_ratio"] or -999.0) - 1e-12
        )
        cases.append(
            {
                "annual_rmb_appreciation": float(rate),
                "candidate": candidate,
                "baseline": stressed_base,
                "passed": passed,
                "hard_gate": float(rate) in {float(value) for value in protocol["fx_appreciation_hard"]},
            }
        )
    reviewed["robust_selection"] = {
        **dict(reviewed.get("robust_selection", {})),
        **metrics,
        "fx_stress": cases,
        "fx_stress_passed": all(case["passed"] for case in cases if case["hard_gate"]),
    }
    reviewed["review"] = {**reviewed["review"], "fx_stress": cases}
    return reviewed


def _balanced_eligible(row: Mapping[str, Any], *, protocol: Mapping[str, Any]) -> bool:
    metrics = row.get("robust_selection", {})
    return bool(
        row.get("risk_review", {}).get("passed")
        and has_whole_percentage_parameters(dict(row["parameters"]))
        and metrics.get("fx_stress_passed")
        and float(metrics.get("full_return_delta", -math.inf))
        >= float(protocol["minimum_balanced_return_improvement"]) - 1e-12
        and float(metrics.get("full_drawdown_delta", -math.inf))
        >= float(protocol["minimum_balanced_drawdown_improvement"]) - 1e-12
        and float(metrics.get("full_sharpe_delta", -math.inf))
        >= float(protocol["minimum_balanced_sharpe_improvement"]) - 1e-12
    )


def pareto_filter_v16(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    values = list(rows)
    return [
        row
        for index, row in enumerate(values)
        if not any(
            all(float(other["robust_selection"][key]) >= float(row["robust_selection"][key]) - 1e-12 for key in ROBUST_KEYS)
            and any(
                float(other["robust_selection"][key]) > float(row["robust_selection"][key]) + 1e-12
                for key in ROBUST_KEYS
            )
            for other_index, other in enumerate(values)
            if other_index != index
        )
    ]


def _pareto_indices(metrics: np.ndarray, *, block_size: int = 256) -> np.ndarray:
    """Return exact non-dominated row indices without an N x N x 6 allocation."""
    keep = np.ones(len(metrics), dtype=bool)
    for start in range(0, len(metrics), block_size):
        stop = min(len(metrics), start + block_size)
        current = metrics[start:stop]
        dominated = np.zeros(stop - start, dtype=bool)
        for other_start in range(0, len(metrics), block_size):
            other = metrics[other_start : other_start + block_size]
            no_worse = np.all(other[:, None, :] >= current[None, :, :] - 1e-12, axis=2)
            better = np.any(other[:, None, :] > current[None, :, :] + 1e-12, axis=2)
            dominated |= np.any(no_worse & better, axis=0)
            if dominated.all():
                break
        keep[start:stop] = ~dominated
    return np.flatnonzero(keep)


def _regret_values(metrics: np.ndarray, scales: Mapping[str, float]) -> tuple[np.ndarray, ...]:
    ideal = np.max(metrics, axis=0)
    units = np.asarray(
        [scales["return"], scales["return"], scales["drawdown"], scales["drawdown"], scales["sharpe"], scales["sharpe"]],
        dtype=float,
    )
    regrets = (ideal[None, :] - metrics) / units[None, :]
    growth = np.max(regrets[:, 0:2], axis=1)
    defense = np.max(regrets[:, 2:4], axis=1)
    efficiency = np.max(regrets[:, 4:6], axis=1)
    return ideal, regrets, growth, defense, efficiency, np.max(np.column_stack((growth, defense, efficiency)), axis=1)


def prepare_refinement_v16(
    rows: list[dict[str, Any]], *, baseline: dict[str, Any], protocol: Mapping[str, Any]
) -> list[dict[str, Any]]:
    eligible = [row for row in rows if _balanced_eligible(row, protocol=protocol)]
    if not eligible:
        return rows
    frontier = pareto_filter_v16(eligible)
    metrics = np.asarray([[float(row["robust_selection"][key]) for key in ROBUST_KEYS] for row in frontier])
    _, regrets, growth, defense, efficiency, maximum = _regret_values(metrics, protocol["regret_scales"])
    mean = regrets.mean(axis=1)
    for index, row in enumerate(frontier):
        row["robust_selection"].update(
            {
                "growth_regret": float(growth[index]),
                "defense_regret": float(defense[index]),
                "efficiency_regret": float(efficiency[index]),
                "maximum_regret": float(maximum[index]),
                "mean_regret": float(mean[index]),
            }
        )
    return frontier


def style_rankings_v16(
    rows: list[dict[str, Any]],
    baseline: dict[str, Any],
    *,
    core_weight: float,
    protocol: Mapping[str, Any] = V16_PROTOCOL,
    enabled_styles: Sequence[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    stress_eligible = [row for row in rows if row.get("robust_selection", {}).get("fx_stress_passed")]
    rankings = style_rankings_v15(stress_eligible, baseline, core_weight=core_weight, protocol=dict(protocol))
    balanced = prepare_refinement_v16(stress_eligible, baseline=baseline, protocol=protocol)
    rankings["全局均衡型"] = sorted(
        balanced,
        key=lambda row: (
            float(row["robust_selection"]["maximum_regret"]),
            float(row["robust_selection"]["mean_regret"]),
            float(row["summary"]["turnover_subsequent"]),
            usd_cash_share(row["parameters"]),
            str(row["candidate_id"]),
        ),
    )
    if enabled_styles is not None:
        allowed = set(enabled_styles)
        rankings = {style: queue for style, queue in rankings.items() if style in allowed}
    return rankings


def _materializer(
    *,
    shards: list[tuple[Path, list[list[dict[str, float]]], int]],
    boundaries: np.ndarray,
    baseline_cells: dict[str, float],
    policy: Any,
) -> Any:
    cache: dict[int, dict[str, np.ndarray]] = {}

    def materialize(index: int) -> dict[str, Any]:
        shard_index = int(np.searchsorted(boundaries, index, side="right") - 1)
        path, levels, offset = shards[shard_index]
        if shard_index not in cache:
            cache[shard_index] = _load_npz(path)
        payload = cache[shard_index]
        local = index - offset
        cells = _cells_from_indices(
            baseline_cells,
            levels,
            tuple(int(value) for value in payload["indices"][local]),
        )
        allocation = allocation_from_cells(cells)
        return {
            "candidate_id": fingerprint({"allocation": allocation, "policy": policy.as_dict()}),
            "parameters": cells,
            "allocation": allocation,
            "policy": policy.as_dict(),
            "summary": {
                "annualized_return": float(payload["annualized_return"][local]),
                "max_drawdown": float(payload["max_drawdown"][local]),
                "sharpe_ratio": float(payload["sharpe_ratio"][local]),
                "turnover_subsequent": float(payload["turnover"][local]),
            },
            "risk_review": {"passed": bool(payload["risk_passed"][local])},
            "severe_drawdown_mean": float(payload["severe_drawdown_mean"][local]),
            "downside_capture_ratio": float(payload["downside_capture_ratio"][local]),
            "distance_from_baseline": float(payload["distance"][local]),
            "robust_selection": {
                "allocation_identity": payload["identity"][local].decode("ascii"),
                **{key: float(payload[f"robust_{key}"][local]) for key in ROBUST_KEYS},
                "fx_stress_passed": bool(payload["fx_stress_passed"][local]),
            },
        }

    return materialize


def compact_rankings_v16(
    *,
    directory: Path,
    stages: Sequence[tuple[str, list[list[dict[str, float]]]]],
    baseline_cells: dict[str, float],
    baseline: dict[str, Any],
    policy: Any,
    protocol: Mapping[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    shards: list[tuple[Path, list[list[dict[str, float]]], int]] = []
    arrays: dict[str, list[np.ndarray]] = {key: [] for key in (*ROBUST_KEYS, "turnover", "identity", "eligible", "usd")}
    total = 0
    for stage, levels in stages:
        cash_usd_by_level = np.asarray([float(choice["D52"]) for choice in levels[2]], dtype=float)
        for path in sorted((directory / f"screening-{stage}").glob("[0-9]*.npz")):
            payload = _load_npz(path)
            if not all(f"robust_{key}" in payload for key in ROBUST_KEYS) or "fx_stress_passed" not in payload:
                raise ValueError(f"V16 分片缺少稳健择优指标：{path}")
            count = len(payload["identity"])
            if not count:
                continue
            shards.append((path, levels, total))
            total += count
            for key in ROBUST_KEYS:
                arrays[key].append(payload[f"robust_{key}"].astype(float))
            arrays["turnover"].append(payload["turnover"].astype(float))
            arrays["identity"].append(payload["identity"])
            arrays["eligible"].append(payload["risk_passed"] & payload["fx_stress_passed"])
            arrays["usd"].append(cash_usd_by_level[payload["indices"][:, 2].astype(int)])
    if not total:
        return {"全局均衡型": []}
    metrics = np.column_stack([np.concatenate(arrays[key]) for key in ROBUST_KEYS])
    turnover = np.concatenate(arrays["turnover"])
    identities = np.concatenate(arrays["identity"])
    usd = np.concatenate(arrays["usd"])
    eligible = np.concatenate(arrays["eligible"]).astype(bool)
    eligible &= metrics[:, 0] >= float(protocol["minimum_balanced_return_improvement"]) - 1e-12
    eligible &= metrics[:, 2] >= float(protocol["minimum_balanced_drawdown_improvement"]) - 1e-12
    eligible &= metrics[:, 4] >= float(protocol["minimum_balanced_sharpe_improvement"]) - 1e-12
    eligible_indices = np.flatnonzero(eligible)
    if not len(eligible_indices):
        return {"全局均衡型": []}
    eligible_count = len(eligible_indices)
    eligible_indices = eligible_indices[_pareto_indices(metrics[eligible_indices])]
    selected_metrics = metrics[eligible_indices]
    scale_sets = list(
        itertools.product(
            protocol["regret_scale_sensitivity"]["return"],
            protocol["regret_scale_sensitivity"]["drawdown"],
            protocol["regret_scale_sensitivity"]["sharpe"],
        )
    )
    scenario_rows = []
    rank_union: set[int] = set()
    wins: Counter[bytes] = Counter()
    top3_membership: dict[bytes, int] = Counter()
    central_order: np.ndarray | None = None
    central_details: tuple[np.ndarray, ...] | None = None
    for return_scale, drawdown_scale, sharpe_scale in scale_sets:
        scales = {"return": return_scale, "drawdown": drawdown_scale, "sharpe": sharpe_scale}
        ideal, regrets, growth, defense, efficiency, maximum = _regret_values(selected_metrics, scales)
        mean = regrets.mean(axis=1)
        order = np.lexsort(
            (
                identities[eligible_indices],
                usd[eligible_indices],
                turnover[eligible_indices],
                mean,
                maximum,
            )
        )
        top = eligible_indices[order[:3]]
        winner = identities[top[0]]
        wins[winner] += 1
        for identity in identities[top]:
            top3_membership[identity] += 1
        rank_union.update(int(value) for value in top)
        scenario_rows.append(
            {
                "scales": scales,
                "winner": winner.decode("ascii"),
                "top3": [value.decode("ascii") for value in identities[top]],
            }
        )
        if scales == dict(protocol["regret_scales"]):
            central_order = eligible_indices[order]
            central_details = ideal, regrets, growth, defense, efficiency, maximum, mean
    if central_order is None or central_details is None:
        raise ValueError("V16 中央遗憾尺度未包含在敏感性网格中")
    ideal, regrets, growth, defense, efficiency, maximum, mean = central_details
    stable = [
        identity
        for identity, count in wins.items()
        if count >= int(protocol["unique_default_minimum_wins"])
        and top3_membership[identity] == int(protocol["unique_default_total_scenarios"])
    ]
    central_rank = {identities[index]: rank for rank, index in enumerate(central_order)}
    stable.sort(key=lambda identity: central_rank.get(identity, math.inf))
    unique_default = stable[0] if len(stable) == 1 else None
    if unique_default is not None:
        leader_ids = [unique_default]
    else:
        leader_ids = [
            identity
            for identity, _ in sorted(
                wins.items(),
                key=lambda item: (-item[1], central_rank.get(item[0], math.inf), item[0]),
            )[: int(protocol["maximum_co_leaders"])]
        ]
    # All Pareto rows remain reachable if early candidates fail full review.
    rank_union.update(int(value) for value in central_order)
    rank_union.update(int(np.where(identities == identity)[0][0]) for identity in leader_ids)
    materialize = _materializer(
        shards=shards,
        boundaries=np.asarray([item[2] for item in shards] + [total]),
        baseline_cells=baseline_cells,
        policy=policy,
    )
    position_by_global = {int(global_index): int(local) for local, global_index in enumerate(eligible_indices)}
    queue = []
    selection_summary = {
        "method": protocol["selection_method"],
        "eligible_count": int(eligible_count),
        "pareto_count": int(len(eligible_indices)),
        "ideal_point": {key: float(value) for key, value in zip(ROBUST_KEYS, ideal, strict=True)},
        "sensitivity": scenario_rows,
        "winner_counts": {key.decode("ascii"): int(value) for key, value in wins.items()},
        "unique_default_allocation_identity": unique_default.decode("ascii") if unique_default is not None else None,
        "co_leader_allocation_identities": [identity.decode("ascii") for identity in leader_ids],
        "minimum_wins_for_unique_default": int(protocol["unique_default_minimum_wins"]),
        "all_scenarios_top3_required": True,
        "pareto_filter": "exact_six_metric_dominance",
    }
    for global_index in sorted(rank_union, key=lambda value: central_rank.get(identities[value], math.inf)):
        local = position_by_global.get(global_index)
        if local is None:
            continue
        row = materialize(global_index)
        row["robust_selection"].update(
            {
                "growth_regret": float(growth[local]),
                "defense_regret": float(defense[local]),
                "efficiency_regret": float(efficiency[local]),
                "maximum_regret": float(maximum[local]),
                "mean_regret": float(mean[local]),
                "screening_selection_summary": selection_summary,
            }
        )
        queue.append(row)
    return {"全局均衡型": queue}


def candidate_tier_v16(
    reviewed: dict[str, Any],
    baseline: dict[str, Any],
    *,
    core_weight: float,
    fixed_satellite_gold_weight: float = 0.0,
    protocol: Mapping[str, Any] = V16_PROTOCOL,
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
        "weights_sum": bool(allocation and abs(sum(allocation.values()) - 1.0) <= 1e-9),
        "no_leverage": bool(all(float(value) >= -1e-12 for value in allocation.values())),
        "cash_floor": float(cells["B52"]) >= float(protocol["cash_floor"]) - 1e-12,
        "usd_cash_share": usd_cash_share(cells) <= float(protocol["maximum_usd_cash_share"]) + 1e-12,
        "usd_exposure": usd_asset_weight(cells) <= float(protocol["usd_asset_max_weight"]) + 1e-12,
        "total_gold_cap": total_gold_weight(
            cells,
            core_weight=core_weight,
            fixed_satellite_gold_weight=fixed_satellite_gold_weight,
        )
        <= float(protocol["max_total_gold_weight"]) + 1e-12,
    }
    review = reviewed["review"]
    safety = drawdown_safety(reviewed, baseline, protocol=dict(protocol))
    neighbour_rate = review.get("neighbour_pass_rate")
    fx_passed = bool(reviewed.get("robust_selection", {}).get("fx_stress_passed"))
    hard = bool(
        review["passed"]
        and fx_passed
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
        "concentration": concentration_summary(cells),
        "total_gold_weight": total_gold_weight(
            cells,
            core_weight=core_weight,
            fixed_satellite_gold_weight=fixed_satellite_gold_weight,
        ),
        "usd_asset_weight": usd_asset_weight(cells),
        "usd_cash_share": usd_cash_share(cells),
        "drawdown_safety": safety,
        "fx_stress_passed": fx_passed,
    }


def finalize_representatives_v16(
    representatives: list[dict[str, Any]], *, baseline: dict[str, Any], protocol: Mapping[str, Any]
) -> list[dict[str, Any]]:
    del baseline
    balanced = [
        row
        for row in representatives
        if str(row["style"]) == "全局均衡型"
        and row.get("classification", {}).get("strong_recommendation_passed") is True
    ]
    others = [row for row in representatives if str(row["style"]) != "全局均衡型"]
    if not balanced:
        return others
    summary = balanced[0]["robust_selection"].get("screening_selection_summary", {})
    screened_unique = summary.get("unique_default_allocation_identity")
    screened_co_leaders = list(summary.get("co_leader_allocation_identities", []))
    chosen = sorted(
            balanced,
            key=lambda row: (
                float(row["robust_selection"]["maximum_regret"]),
                float(row["robust_selection"]["mean_regret"]),
                float(row["summary"]["turnover_subsequent"]),
                usd_cash_share(row["parameters"]),
                str(row["candidate_id"]),
            ),
        )[: int(protocol["maximum_co_leaders"])]
    selection_status = "co_leaders"
    if screened_unique == str(chosen[0]["robust_selection"].get("allocation_identity")):
        chosen = chosen[:1]
        selection_status = "unique_default"
    final_ids = [str(row["robust_selection"].get("allocation_identity")) for row in chosen]
    summary.update(
        {
            "screening_unique_default_allocation_identity": screened_unique,
            "screening_co_leader_allocation_identities": screened_co_leaders,
            "unique_default_allocation_identity": final_ids[0] if selection_status == "unique_default" else None,
            "co_leader_allocation_identities": final_ids if selection_status == "co_leaders" else [],
            "excluded_screening_leader_allocation_identities": [
                candidate_id
                for candidate_id in ([screened_unique] if screened_unique else screened_co_leaders)
                if candidate_id not in final_ids
            ],
            "finalist_requirement": "full_robustness_and_fx_stress_passed",
        }
    )
    for row in chosen:
        row["robust_selection"]["screening_selection_summary"] = summary
    for index, row in enumerate(chosen, start=1):
        row["style"] = "全局均衡型" if index == 1 else f"全局均衡型（并列领跑{index}）"
        row["robust_selection"]["final_selection_status"] = selection_status
    return [*others, *chosen]


def run_static_allocation_v16(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = args[0] if args else kwargs["spec"]
    preflight_source = Path(str(spec["preflight_input"]["path"]))
    expected_preflight_sha = str(spec["preflight_input"]["sha256"])
    if not preflight_source.exists() or hashlib.sha256(preflight_source.read_bytes()).hexdigest() != expected_preflight_sha:
        raise ValueError("V16 预演所引用的 V15 结果缺失或 SHA-256 不一致")
    preflight_result = json.loads(preflight_source.read_text(encoding="utf-8"))
    if preflight_result.get("research_id") != spec["preflight_input"].get("source_research_id"):
        raise ValueError("V16 预演来源的研究 ID 与合同不一致")
    run_v15_preflight(
        v15_directory=preflight_source.parent,
        output_path=Path(kwargs["artifact_root"]) / str(spec["research_id"]) / "v15-preflight.json",
    )
    config = kwargs["config"]
    core_weight = float(config["portfolio_layer"]["core_weight"])
    enabled_styles = tuple(spec["selection"]["representative_styles"])

    def complete_rankings(**ranking_kwargs: Any) -> dict[str, Any]:
        queues = _compact_fallback_rankings(
            **ranking_kwargs,
            styles=set(enabled_styles) - {"全局均衡型"},
            require_diversification=False,
        )
        queues.update(compact_rankings_v16(**ranking_kwargs))
        return queues

    def configured_rankings(
        rows: list[dict[str, Any]],
        baseline: dict[str, Any],
        *,
        core_weight: float,
        protocol: Mapping[str, Any],
    ) -> dict[str, list[dict[str, Any]]]:
        return style_rankings_v16(
            rows,
            baseline,
            core_weight=core_weight,
            protocol=protocol,
            enabled_styles=enabled_styles,
        )

    result = run_static_allocation_v13(
        *args,
        **kwargs,
        fixed_policy_override=monthly_3_30_policy(core_weight),
        include_rebalancing_sensitivity=False,
        run_contract_protocol=V16_PROTOCOL,
        extra_implementation_paths=(
            Path(__file__),
            Path(__file__).parents[1] / "reporting" / "static_allocation_v16.py",
        ),
        research_version="V16",
        rankings_factory=configured_rankings,
        classifier=candidate_tier_v16,
        required_tier="优质候选",
        prefilter_hard_constraints=True,
        historical_candidates_compete=False,
        screening_enricher=enrich_screening_v16,
        refinement_preparer=prepare_refinement_v16,
        compact_rankings_factory=complete_rankings,
        review_enricher=enrich_review_v16,
        style_target_counts={"全局均衡型": int(V16_PROTOCOL["balanced_review_target"])},
        representative_finalizer=finalize_representatives_v16,
    )
    result["research_version"] = "V16"
    result["protocol"] = V16_PROTOCOL
    result["protocol_hash"] = fingerprint(V16_PROTOCOL)
    result["search"]["constraint_application"] = "before_candidate_generation"
    result["search"]["invalid_candidates_sent_to_replay"] = 0
    result["search"]["concentration_handling"] = "report_only"
    result["search"]["selection_method"] = V16_PROTOCOL["selection_method"]
    result["search"]["frozen_input_reuse"] = dict(spec.get("frozen_input_reuse", {}))
    result["search"]["v15_preflight"] = {
        "status": "diagnostic_only",
        "path": str(Path(kwargs["artifact_root"]) / str(spec["research_id"]) / "v15-preflight.json"),
        "source_research_id": preflight_result["research_id"],
    }
    balanced = [item for item in result.get("representatives", []) if "全局均衡型" in str(item["style"])]
    result["search"]["balanced_selection"] = (
        balanced[0]["robust_selection"].get("screening_selection_summary", {}) if balanced else {}
    )
    result["rebalancing_selection"] = {
        "policy": monthly_3_30_policy(core_weight).as_dict(),
        "status": "fixed_after_targeted_review",
        "reason": "月度3/30沿用独立规则复核；V16只重新研究配置和全局均衡型选点。",
    }
    return result


def run_v15_preflight(
    *, v15_directory: Path, output_path: Path, protocol: Mapping[str, Any] = V16_PROTOCOL
) -> dict[str, Any]:
    result = json.loads((v15_directory / "result.json").read_text(encoding="utf-8"))
    baseline = result["baseline"]
    rows: list[dict[str, Any]] = []
    for path in sorted((v15_directory / "candidate-review-cache").glob("*.json.gz")):
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            reviewed = json.load(handle).get("reviewed")
        if not isinstance(reviewed, dict) or usd_cash_share(reviewed["parameters"]) > protocol["maximum_usd_cash_share"] + 1e-12:
            continue
        reviewed["robust_selection"] = {
            **robust_metrics_from_review(reviewed, baseline, protocol=protocol),
            "fx_stress_passed": True,
        }
        reviewed.setdefault("risk_review", {"passed": bool(reviewed["review"].get("passed"))})
        if _balanced_eligible(reviewed, protocol=protocol):
            rows.append(reviewed)
    frontier = prepare_refinement_v16(rows, baseline=baseline, protocol=protocol)
    ranked = sorted(
        frontier,
        key=lambda row: (
            float(row["robust_selection"]["maximum_regret"]),
            float(row["robust_selection"]["mean_regret"]),
            str(row["candidate_id"]),
        ),
    )
    payload = {
        "status": "diagnostic_only",
        "source_research_id": result["research_id"],
        "scope": "V15完整复核缓存候选；不是131万套全搜索空间，也未执行V16汇率压力门槛",
        "reviewed_cache_count": len(list((v15_directory / "candidate-review-cache").glob("*.json.gz"))),
        "eligible_after_v16_base_filters": len(rows),
        "pareto_count": len(frontier),
        "leaders": [
            {
                "candidate_id": row["candidate_id"],
                "parameters": row["parameters"],
                "robust_selection": row["robust_selection"],
            }
            for row in ranked[:5]
        ],
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_suffix(output_path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(output_path)
    return payload


__all__ = [
    "ROBUST_KEYS",
    "V16_PROTOCOL",
    "candidate_tier_v16",
    "compact_rankings_v16",
    "enrich_review_v16",
    "enrich_screening_v16",
    "pareto_filter_v16",
    "prepare_refinement_v16",
    "rolling_robust_deltas",
    "run_static_allocation_v16",
    "run_v15_preflight",
    "style_rankings_v16",
    "usd_cash_share",
]
