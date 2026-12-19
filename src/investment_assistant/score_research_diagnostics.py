"""Shared score-quality and execution diagnostics, independent of research rounds."""

import importlib.util
from functools import lru_cache
from math import ceil
from typing import Any

import numpy as np
import pandas as pd

from .frozen_inputs import ResearchInputs
from .market_clock import sessions
from .replay import _window_drawdown, batch_monthly_replay, complete_years, replay_daily
from .score_evaluation import ROOT, metrics

QUALITY_SOURCE = ROOT / "research/score-framework/common/score_quality.py"


@lru_cache(maxsize=1)
def quality_auditor():
    # Reuse the exact v2 implementation; never fork its thresholds into a skill.
    spec = importlib.util.spec_from_file_location("common_research_quality_v2", QUALITY_SOURCE)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.sessions = lru_cache(maxsize=256)(module.sessions)
    return module.audit


def scope(daily: pd.Series, inputs):
    return daily.loc[(daily.index >= str(inputs.decision_dates[0])) & (daily.index <= str(inputs.dates[-1]))]


def trade_stats(inputs, replay, scores):
    shares = replay.daily_weight * replay.daily_nav / inputs.closes
    signed, day_ids = [], []
    for i in inputs.execution_indices[1:]:
        value = (shares[i] - shares[i - 1]) * inputs.opens[i] / replay.daily_nav[i - 1]
        if abs(value) > 1e-12:
            signed.append(float(value))
            day_ids.append(int(i))
    queue: list[tuple[int, float]] = []
    matched = 0.0
    for day, value in zip(day_ids, signed, strict=True):
        queue = [(d, v) for d, v in queue if day - d <= 20 and abs(v) > 1e-12]
        for j, (d, v) in enumerate(queue):
            if v * value < 0:
                amount = min(abs(v), abs(value))
                matched += amount
                queue[j] = (d, v - np.sign(v) * amount)
                value -= np.sign(value) * amount
        if abs(value) > 1e-12:
            queue.append((day, value))
    gross = sum(map(abs, signed))
    years = (pd.Timestamp(str(inputs.dates[-1])) - pd.Timestamp(str(inputs.dates[0]))).days / 365.25
    changes = np.diff(scores)
    nz = changes[np.abs(changes) > 1e-12]
    return {
        "actual_trade_count_ex_entry": len(signed),
        "annual_one_way_turnover": gross / years,
        "opposite_matched_20session_fraction": 2 * matched / gross if gross else 0.0,
        "opposite_matched_20session_annual_turnover": 2 * matched / years,
        "max_executed_trade_fraction": max(map(abs, signed), default=0.0),
        "target_direction_reversals": int((nz[1:] * nz[:-1] < 0).sum()),
        "target_step_max": float(abs(changes).max()) * 0.05 if len(changes) else 0.0,
    }


def scenarios(inputs, scores):
    output = {}
    neutral = np.full(len(scores), 5.0)
    for lag in (0, 1):
        shifted = np.r_[5.0, scores[:-1]] if lag else scores
        for cost in (0, 0.0005, 0.001):
            candidate = replay_daily(inputs, shifted, friction=cost)
            baseline = replay_daily(inputs, neutral, friction=cost)
            bulk = batch_monthly_replay(inputs, np.stack([neutral, shifted]), friction=cost, daily_drawdown=True)
            errors = []
            for index, r in enumerate((baseline, candidate)):
                errors.extend(
                    [
                        float(np.max(abs(bulk["month_nav"][index] - r.month_nav))),
                        abs(float(bulk["cagr"][index]) - r.cagr),
                        abs(float(bulk["daily_drawdown"][index]) - r.max_drawdown),
                    ]
                )
            if max(errors) > 1e-12:
                raise ValueError("batch/reference replay parity failed")
            output[f"lag{lag}_cost{cost:g}"] = {
                "candidate": metrics(inputs, candidate),
                "baseline": metrics(inputs, baseline),
                "total_return": float(candidate.daily_nav[-1] - 1),
                "baseline_total_return": float(baseline.daily_nav[-1] - 1),
                "dual_improvement": candidate.cagr > baseline.cagr and candidate.max_drawdown > baseline.max_drawdown,
                "batch_reference_max_error": max(errors),
            }
    return output


def month_end_sensitivity(daily: pd.Series, inputs):
    records: list[dict[str, Any]] = []
    for day in inputs.decision_dates:
        prefix = daily.loc[daily.index <= str(day)].tail(5)
        if len(prefix) < 5 or prefix.isna().any():
            records.append({"signal_date": str(day), "target_range": None})
        else:
            records.append({"signal_date": str(day), "target_range": float(prefix.max() - prefix.min()) * 0.05})
    return {
        "last_five_sessions": records,
        "maximum_target_range": max(
            (r["target_range"] for r in records if r["target_range"] is not None), default=None
        ),
    }


def quantitative_constraints(inputs: ResearchInputs, candidate, baseline) -> dict:
    """Expose actual constraint values; calculations mirror the common guards."""
    windows = {}
    for horizon in (24, 36):
        records: list[dict] = []
        for end in range(horizon - 1, len(inputs.month_end_indices)):
            prior = end - horizon
            start = 0 if prior < 0 else int(inputs.month_end_indices[prior]) + 1
            finish = int(inputs.month_end_indices[end])
            cdd, bdd = (
                _window_drawdown(candidate.daily_nav, start, finish),
                _window_drawdown(baseline.daily_nav, start, finish),
            )
            c0 = 1.0 if prior < 0 else candidate.month_nav[prior]
            b0 = 1.0 if prior < 0 else baseline.month_nav[prior]
            excess = float(
                (candidate.month_nav[end] / c0) ** (12 / horizon) - (baseline.month_nav[end] / b0) ** (12 / horizon)
            )
            records.append(
                {
                    "start": str(inputs.dates[start]),
                    "end": str(inputs.dates[finish]),
                    "candidate_drawdown": cdd,
                    "baseline_drawdown": bdd,
                    "extra_drawdown": max(0.0, bdd - cdd),
                    "annualized_excess": excess,
                }
            )
        windows[str(horizon)] = {
            "count": len(records),
            "worst_extra_drawdown": max((r["extra_drawdown"] for r in records), default=None),
            "bottom_quarter_mean_excess": float(
                np.mean(np.sort([r["annualized_excess"] for r in records])[: ceil(len(records) / 4)])
            )
            if records
            else None,
            "windows": records,
        }
    stages: list[dict] = []
    for a, b in inputs.stages:
        indices = np.flatnonzero((inputs.dates >= a) & (inputs.dates <= b))
        if not len(indices) or list(map(str, inputs.dates[indices])) != sessions(a, b, inputs.market):
            stages.append(
                {
                    "start": a,
                    "end": b,
                    "candidate_drawdown": None,
                    "baseline_drawdown": None,
                    "extra_drawdown": None,
                    "coverage": "unverified",
                }
            )
            continue
        cdd, bdd = (
            _window_drawdown(candidate.daily_nav, int(indices[0]), int(indices[-1])),
            _window_drawdown(baseline.daily_nav, int(indices[0]), int(indices[-1])),
        )
        stages.append(
            {
                "start": a,
                "end": b,
                "candidate_drawdown": cdd,
                "baseline_drawdown": bdd,
                "extra_drawdown": max(0.0, bdd - cdd),
            }
        )
    annual = []
    dates = pd.DatetimeIndex(inputs.dates)
    for year in complete_years(inputs):
        indices, previous = np.flatnonzero(dates.year == year), np.flatnonzero(dates.year == year - 1)
        c0, b0 = (candidate.daily_nav[previous[-1]], baseline.daily_nav[previous[-1]]) if len(previous) else (1.0, 1.0)
        cr, br = float(candidate.daily_nav[indices[-1]] / c0 - 1), float(baseline.daily_nav[indices[-1]] / b0 - 1)
        annual.append({"year": year, "candidate_return": cr, "baseline_return": br, "excess": cr - br})
    return {"rolling": windows, "stages": stages, "annual": annual}
