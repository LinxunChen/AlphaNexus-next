"""One evaluation, ranking and diagnostic implementation for all score assets."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .frozen_inputs import ResearchInputs
from .market_clock import sessions
from .replay import (
    batch_monthly_replay,
    complete_years,
    consecutive_year_guard,
    replay_daily,
    rolling_and_stage_guard,
    worst_rolling_excess,
)

ROOT = Path(__file__).resolve().parents[2]
STANDARD = ROOT / "research/contracts/score-evaluation-v1.json"


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def score_path(coefficients, atoms):
    # Keep the historical summation order and full precision.
    return np.clip(5 + sum(weight * (atoms[key] - 5) for key, weight in coefficients.items()), 0, 10)


def neighbors(coefficients, universe, aliases, *, transfer=0.05):
    aliases = {**{key: key for key in [*universe, *coefficients]}, **aliases}
    delta = transfer * sum(coefficients.values())
    unique = {}
    for donor, weight in coefficients.items():
        if weight < delta - 1e-12:
            continue
        for receiver in sorted(set(universe) | coefficients.keys()):
            if receiver == donor:
                continue
            changed = dict(coefficients)
            changed[donor] = round(changed[donor] - delta, 12)
            changed[receiver] = round(changed.get(receiver, 0) + delta, 12)
            changed = {key: value for key, value in changed.items() if value > 1e-10}
            stem, _, direction = receiver.rpartition("::")
            inverse = aliases.get(stem + "::" + ("low" if direction == "high" else "high"))
            if inverse in changed and inverse != receiver:
                continue
            unique[tuple(sorted(changed.items()))] = changed
    return list(unique.values())


def metrics(inputs, replay):
    returns = replay.daily_nav[1:] / replay.daily_nav[:-1] - 1
    excess = returns - (inputs.cash_daily_factor[1:] - 1)
    excess_std = np.std(excess, ddof=1)
    return {
        "cagr": replay.cagr,
        "max_drawdown": replay.max_drawdown,
        "turnover": replay.turnover,
        "average_weight": float(np.mean(replay.daily_weight)),
        "volatility": float(np.std(returns, ddof=1) * np.sqrt(252)),
        "sharpe": float(np.mean(excess) / excess_std * np.sqrt(252)) if excess_std > 0 else None,
    }


def validate_inputs(inputs: ResearchInputs) -> None:
    """Refuse gaps, partial monthly blocks and invalid executable prices."""
    dates = list(map(str, inputs.dates))
    if not dates or dates != sorted(set(dates)) or dates != sessions(dates[0], dates[-1], inputs.market):
        raise ValueError("research sessions missing, duplicated or unsorted")
    n = len(dates)
    for values in (inputs.opens, inputs.closes, inputs.cash_daily_factor):
        if np.shape(values) != (n,) or not np.isfinite(values).all() or np.any(values <= 0):
            raise ValueError("invalid or missing prices/cash; no default substitution")
    starts, ends = inputs.execution_indices, inputs.month_end_indices
    if not len(starts) or len(starts) != len(ends) or len(inputs.decision_dates) < len(starts):
        raise ValueError("missing monthly execution contract")
    if list(starts) != sorted(set(starts)) or int(starts[0]) != 0 or int(ends[-1]) != n - 1:
        raise ValueError("monthly execution blocks do not cover the experiment")
    for i, (start, end) in enumerate(zip(starts, ends, strict=True)):
        if not isinstance(start, (int, np.integer)) or not isinstance(end, (int, np.integer)) or not 0 <= start <= end < n:
            raise ValueError("invalid monthly boundaries")
        signal = str(inputs.decision_dates[i])
        month = pd.Timestamp(dates[start]).to_period("M")
        expected = sessions(str(month.start_time.date()), str(month.end_time.date()), inputs.market)
        previous = month - 1
        signal_month = sessions(str(previous.start_time.date()), str(previous.end_time.date()), inputs.market)
        if dates[start:end + 1] != expected or signal != signal_month[-1]:
            raise ValueError("incomplete month or signal not at prior month-end")
        if i and int(start) != int(ends[i - 1]) + 1:
            raise ValueError("monthly execution blocks overlap or have gaps")


def smoothness(daily: pd.Series, *, market: str, continuous_mapping: bool | None) -> dict:
    """Missing pairs remain in the denominator, including year boundaries."""
    full = daily.reindex(sessions(str(daily.index[0]), str(daily.index[-1]), market))
    valid = full.dropna()
    if not np.isfinite(valid).all() or ((valid < 0) | (valid > 10)).any():
        raise ValueError("daily scores outside the common scale")
    delta = full.diff().abs()
    transition = delta.iloc[1:]
    standard = json.loads(STANDARD.read_text())["smoothness"]

    def counts(values):
        n = len(values)
        good = int((values <= standard["maximum_step"]).sum())
        return {"good": good, "expected": n, "unknown": int(values.isna().sum()),
                "fraction_lower_bound": good / n if n else None}

    years = {}
    all_dates = set(full.index)
    for year in range(int(full.index[0][:4]), int(full.index[-1][:4]) + 1):
        expected = sessions(f"{year}-01-01", f"{year}-12-31", market)
        if expected and set(expected) <= all_dates:
            years[str(year)] = counts(transition[[str(day).startswith(str(year)) for day in transition.index]])
    whole = counts(transition)
    lower = all(row["fraction_lower_bound"] is not None and row["fraction_lower_bound"] >= standard["minimum_fraction"]
                for row in [whole, *years.values()])
    complete = whole["unknown"] == 0 and continuous_mapping is True and bool(years)
    return {"full": whole, "annual": years, "numeric_lower_bound_pass": lower,
            "status": "passed" if complete and lower else "failed" if not lower or continuous_mapping is False else "unverified",
            "continuous_mapping": continuous_mapping, "over1": int((transition > 1).sum()),
            "over2": int((transition > 2).sum()), "largest_move": float(transition.max()) if transition.notna().any() else None}


def score_meaning(inputs: ResearchInputs, scores: np.ndarray) -> dict:
    """Monthly signal bins, using forward asset total return and cash comparison."""
    groups = []
    standard = json.loads(STANDARD.read_text())
    edges = standard["score_bins"]
    for horizon in standard["forward_months"]:
        for lower, upper in zip(edges, edges[1:], strict=False):
            returns, excess, drawdowns, years = [], [], [], []
            for m, score in enumerate(scores):
                if not lower <= score <= upper or (score == upper and upper != 10) or m + horizon > len(scores):
                    continue
                start = int(inputs.execution_indices[m])
                end = int(inputs.month_end_indices[m + horizon - 1])
                path = inputs.closes[start:end + 1] / inputs.opens[start]
                peaks = np.maximum.accumulate(np.r_[1.0, path])
                returns.append(float(path[-1] ** (12 / horizon) - 1))
                cash = float(np.prod(inputs.cash_daily_factor[start + 1:end + 1]))
                excess.append(returns[-1] - (cash ** (12 / horizon) - 1))
                drawdowns.append(float(np.min(np.r_[1.0, path] / peaks - 1)))
                years.append(str(inputs.decision_dates[m])[:4])
            groups.append({"horizon_months": horizon, "bin": [lower, upper], "count": len(returns),
                           "mean_annualized_return": float(np.mean(returns)) if returns else None,
                           "mean_excess_to_cash": float(np.mean(excess)) if excess else None,
                           "loss_fraction": float(np.mean(np.array(returns) < 0)) if returns else None,
                           "mean_holding_drawdown": float(np.mean(drawdowns)) if returns else None,
                           "signal_year_counts": {y: years.count(y) for y in sorted(set(years))}})
    return {"status": "diagnostic_only", "overlapping_windows_are_independent": False,
            "attractiveness_proven": False, "groups": groups}


def evaluate_candidate(inputs: ResearchInputs, coefficients: dict, atoms: dict, *, universe: list,
                       aliases: dict, identity: dict, daily_scores: pd.Series | None = None,
                       continuous_mapping: bool | None = None, diagnostics: bool = True,
                       path_function=None, mapping_neighbor_scores=()) -> dict:
    validate_inputs(inputs)
    standard = json.loads(STANDARD.read_text())
    if not coefficients or sum(coefficients.values()) <= 0 or any(not np.isfinite(v) or v < 0 for v in coefficients.values()):
        raise ValueError("candidate must have finite nonnegative coefficients")
    path_function = score_path if path_function is None else path_function
    scores = np.asarray(path_function(coefficients, atoms), dtype=float)
    candidate = replay_daily(inputs, scores)
    baseline_scores = np.full(len(inputs.execution_indices), 5.0)
    benchmark = replay_daily(inputs, baseline_scores)
    guard = rolling_and_stage_guard(inputs, candidate, benchmark, maximum_extra=standard["max_extra_drawdown"])
    configurations = neighbors(coefficients, universe, aliases, transfer=standard["neighbor_transfer"])
    valid, unknown = [], 0
    for config in configurations:
        try:
            values = np.asarray(path_function(config, atoms), dtype=float)
            if values.shape != scores.shape or not np.isfinite(values).all():
                raise ValueError("neighbor missing input")
            valid.append(values)
        except (KeyError, ValueError):
            unknown += 1
    for values in mapping_neighbor_scores:
        if values is None or np.shape(values) != scores.shape or not np.isfinite(values).all():
            unknown += 1
        else:
            valid.append(np.asarray(values, dtype=float))
    passed = 0
    if valid:
        bulk = batch_monthly_replay(inputs, np.stack(valid), daily_drawdown=True)
        passed = int(((bulk["cagr"] > benchmark.cagr) & (bulk["daily_drawdown"] > benchmark.max_drawdown)).sum())
    costs = []
    for friction in standard["costs"]:
        c = replay_daily(inputs, scores, friction=friction)
        b = replay_daily(inputs, baseline_scores, friction=friction)
        costs.append({"friction": friction, "candidate": metrics(inputs, c), "baseline": metrics(inputs, b),
                      "passes": c.cagr > b.cagr and c.max_drawdown > b.max_drawdown})
    count = len(configurations) + len(mapping_neighbor_scores)
    neighbor_check = None
    if count:
        if passed / count >= standard["neighbor_fraction"]:
            neighbor_check = True
        elif (passed + unknown) / count < standard["neighbor_fraction"]:
            neighbor_check = False
    checks = {"return": candidate.cagr > benchmark.cagr, "full_drawdown": candidate.max_drawdown > benchmark.max_drawdown,
              "rolling_stage": guard["passes"], "consecutive_years": consecutive_year_guard(inputs, candidate, benchmark, shortfall=standard["annual_shortfall"]),
              "friction_0005": costs[1]["passes"],
              "neighbors": neighbor_check}
    values = metrics(inputs, candidate)
    values["worst_rolling_excess"] = worst_rolling_excess(candidate, benchmark)
    result = {**identity, "standard_id": standard["standard_id"], "standard_sha256": hashlib.sha256(STANDARD.read_bytes()).hexdigest(),
              "coefficients": coefficients, "active_expression_count": sum(v > 0 for v in coefficients.values()),
              "checks": checks, "metrics": values, "baseline": metrics(inputs, benchmark), "window_guard": guard,
              "complete_years": complete_years(inputs), "cost_pressure": costs,
              "neighbors": {"passed": passed, "count": count, "unknown": unknown, "fraction": passed / count if count else None,
                            "fraction_upper_bound": (passed + unknown) / count if count else None},
              "classification": "historical_constraint_failure" if any(v is False for v in checks.values()) else
                                "incomplete" if any(v is None for v in checks.values()) else "historical_constraints_passed",
              "smoothness": smoothness(daily_scores, market=inputs.market, continuous_mapping=continuous_mapping)
                            if daily_scores is not None else {"status": "unverified"},
              "score_meaning": score_meaning(inputs, scores), "independent_evidence": "unverified", "formal_promotion": False}
    if diagnostics:
        result["diagnostics"] = candidate_diagnostics(inputs, coefficients, atoms, candidate, path_function=path_function)
    return result


def candidate_diagnostics(inputs, coefficients, atoms, candidate, *, path_function=None) -> dict:
    path_function = score_path if path_function is None else path_function
    scores = np.asarray(path_function(coefficients, atoms), dtype=float)
    neutral = np.full(len(scores), 5.0)
    result: dict[str, Any] = {}
    scenarios: list[tuple[str, dict[str, Any]]] = [
        ("monthly_3_30", {"drift_3_30": True}), ("zero_cash_interest", {"zero_cash_interest": True}),
        ("friction_0.001", {"friction": 0.001})]
    for key, kwargs in scenarios:
        result[key] = {"candidate": metrics(inputs, replay_daily(inputs, scores, **kwargs)),
                       "baseline": metrics(inputs, replay_daily(inputs, neutral, **kwargs))}
    delayed = np.r_[5.0, scores[:-1]]
    result["extra_month_lag"] = {"candidate": metrics(inputs, replay_daily(inputs, delayed)),
                                 "baseline": metrics(inputs, replay_daily(inputs, neutral))}
    avg = float(np.mean(candidate.daily_weight))
    result["same_average_weight"] = {"weight": avg, "posthoc_diagnostic": True,
                                     "metrics": metrics(inputs, replay_daily(inputs, np.full(len(scores), (avg - 0.5) / 0.05)))}
    result["neutralize_each_leaf"] = {}
    for key in coefficients:
        changed = {**atoms, key: np.full(len(scores), 5.0)}
        c = replay_daily(inputs, path_function(coefficients, changed))
        result["neutralize_each_leaf"][key] = {"cagr": c.cagr, "max_drawdown": c.max_drawdown,
                                              "delta_cagr": c.cagr - candidate.cagr}
    entries = []
    for m, start in enumerate(inputs.execution_indices):
        c = replay_daily(inputs, scores, entry_month=m)
        b = replay_daily(inputs, neutral, entry_month=m)
        days = (pd.Timestamp(str(inputs.dates[-1])) - pd.Timestamp(str(inputs.dates[start]))).days
        annual = days >= 365
        entries.append({"month": m, "annualized": annual,
                        "excess_return": c.cagr - b.cagr if annual else float(c.daily_nav[-1] - b.daily_nav[-1]),
                        "extra_drawdown": b.max_drawdown - c.max_drawdown})
    result["all_reentries"] = entries
    return result


def rank_candidates(rows: list[dict]) -> list[dict]:
    """Frozen anchor bands, never a chain of pairwise near ties."""
    bindings = {(r["standard_id"], r["standard_sha256"], r["experiment_id"]) for r in rows}
    if len(bindings) > 1:
        raise ValueError("mixed standard or experiment cannot share a ranking")
    standard = json.loads(STANDARD.read_text())
    expected = (standard["standard_id"], hashlib.sha256(STANDARD.read_bytes()).hexdigest())
    if bindings and next(iter(bindings))[:2] != expected:
        raise ValueError("ranking does not bind the current common standard")
    eligible = [r for r in rows if set(r["checks"]) == set(standard["hard_checks"])
                and all(v is True for v in r["checks"].values()) and r["metrics"]["worst_rolling_excess"] is not None]
    pending = sorted(eligible, key=lambda r: (-r["metrics"]["cagr"], r["candidate_id"]))
    ranked = []
    while pending:
        anchor = pending[0]["metrics"]["cagr"]
        band = [r for r in pending if anchor - r["metrics"]["cagr"] <= standard["ranking"]["cagr_band"]]
        pending = [r for r in pending if anchor - r["metrics"]["cagr"] > standard["ranking"]["cagr_band"]]
        ranked.extend(sorted(band, key=lambda r: (-r["metrics"]["worst_rolling_excess"], -r["metrics"]["max_drawdown"],
                                                r["metrics"]["turnover"], r["active_expression_count"], r["candidate_id"])))
    return ranked
