"""Shared retrospective diagnostics. These functions never train or promote a strategy."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from itertools import combinations
from typing import TYPE_CHECKING, Any

import numpy as np

from alphanexus.backtest.core.metrics import summarize_nav_curve

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence


@dataclass(frozen=True)
class ReplayRequest:
    definition: Mapping[str, Any]
    start: date
    end: date
    pressure_multiplier: float = 0.0
    rate_cut: tuple[str, ...] = ()


def evaluate_strategy(adapter: Callable[[ReplayRequest], dict], request: ReplayRequest) -> dict:
    """Static and causal dynamic adapters use the same curve contract."""
    result = adapter(request)
    curve = result["equity_curve"]
    validate_curve(curve)
    if result.get("execution_semantics") != "decision_nav_budget_next_local_open_v1":
        raise ValueError("回放未声明已验证的决策时预算执行口径")
    return result


def validate_curve(curve: Sequence[Mapping]) -> None:
    dates = [str(row["trade_date"]) for row in curve]
    nav = np.asarray([row["nav"] for row in curve], dtype=float)
    if len(dates) < 2 or dates != sorted(set(dates)) or not np.isfinite(nav).all() or (nav <= 0).any():
        raise ValueError("净值曲线日期或数值无效")


def carry_window_metrics(curve: Sequence[Mapping], start: date, end: date, risk_free_curve=None) -> dict:
    """Include the previous mark so first-session gains belong to the new window."""
    validate_curve(curve)
    selected = [i for i, row in enumerate(curve) if start.isoformat() <= str(row["trade_date"]) <= end.isoformat()]
    if not selected:
        raise ValueError("窗口没有净值")
    opening = max(0, selected[0] - 1)
    segment = list(curve[opening : selected[-1] + 1])
    metrics = summarize_nav_curve(
        equity_curve=segment,
        initial_capital=float(segment[0]["nav"]),
        annualization="calendar_days",
        risk_free_curve=risk_free_curve,
        sharpe_ddof=1,
    )
    return {
        "start": str(curve[selected[0]]["trade_date"]),
        "end": str(segment[-1]["trade_date"]),
        "opening_date": str(segment[0]["trade_date"]),
        "observations": len(selected),
        "cumulative_return": float(segment[-1]["nav"]) / float(segment[0]["nav"]) - 1,
        "annualized_return": metrics.annualized_return,
        "max_drawdown": metrics.max_drawdown,
        "sharpe_ratio": metrics.sharpe_ratio,
        "inherited_holdings": True,
    }


def no_consecutive_bad_years(candidate: Mapping[str, dict], baseline: Mapping[str, dict], allowance=0.02) -> dict:
    bad = sorted(
        int(year)
        for year, row in candidate.items()
        if row["cumulative_return"] < baseline[year]["cumulative_return"] - allowance - 1e-10
    )
    return {"passed": not any(b == a + 1 for a, b in zip(bad, bad[1:], strict=False)), "bad_years": bad}


def paired_block_bootstrap(curve, baseline_curve, *, block_length=60, draws=5000, seed=20260901) -> dict:
    """Circular moving-block percentile interval; conditional, not selection adjusted."""
    validate_curve(curve)
    validate_curve(baseline_curve)
    if [row["trade_date"] for row in curve] != [row["trade_date"] for row in baseline_curve]:
        raise ValueError("重抽样必须使用同日期的基准与候选")
    logs = np.diff(np.log(np.asarray([[r["nav"] for r in curve], [r["nav"] for r in baseline_curve]], float)), axis=1)
    n = logs.shape[1]
    if block_length < 1 or draws < 1 or n < block_length * 2:
        return {"status": "insufficient", "block_length": block_length, "reason": "不足两个完整块"}
    elapsed = (date.fromisoformat(str(curve[-1]["trade_date"])) - date.fromisoformat(str(curve[0]["trade_date"]))).days
    factor = 365.0 / elapsed
    rng = np.random.default_rng(seed)
    samples = np.empty(draws)
    blocks = (n + block_length - 1) // block_length
    offsets = np.arange(block_length)
    for i in range(draws):
        indices = ((rng.integers(0, n, size=blocks)[:, None] + offsets) % n).ravel()[:n]
        annual = np.expm1(logs[:, indices].sum(axis=1) * factor)
        samples[i] = annual[0] - annual[1]
    return {
        "status": "conditional",
        "method": "paired_circular_moving_block_percentile",
        "block_length": block_length,
        "draws": draws,
        "seed": seed,
        "annual_return_delta_interval_95": np.quantile(samples, [0.025, 0.975]).tolist(),
        "selection_adjusted": False,
        "future_probability": False,
    }


def log_return_blocks(curve, blocks=12) -> tuple[np.ndarray, np.ndarray]:
    validate_curve(curve)
    logs = np.diff(np.log([row["nav"] for row in curve]))
    if len(logs) < blocks:
        raise ValueError("数据不足以分块")
    parts = np.array_split(logs, blocks)
    return np.array([p.sum() for p in parts]), np.array([len(p) for p in parts])


def selection_decay(block_sums: np.ndarray, block_counts: np.ndarray, *, complete: bool, prefiltered=False) -> dict:
    """CSCV rank diagnostic of unfiltered mean log-return selection, not deployment OOS."""
    matrix = np.asarray(block_sums, dtype=float)
    counts = np.asarray(block_counts, dtype=float)
    if not complete or prefiltered:
        raise ValueError("选择偏差诊断要求完整且未按成绩预筛的候选集合")
    if matrix.ndim != 2 or matrix.shape[1] != len(counts) or len(counts) % 2 or len(counts) < 2:
        raise ValueError("分块矩阵形状无效")
    if not np.isfinite(matrix).all() or not np.isfinite(counts).all() or (counts <= 0).any():
        raise ValueError("无效分块值")
    if len(matrix) < 2 or np.allclose(matrix, matrix[0], rtol=0, atol=1e-12):
        return {"status": "unidentifiable", "reason": "候选不足或所有候选并列", "candidate_count": len(matrix)}
    all_columns = set(range(len(counts)))
    below, evaluated, ties = 0, 0, 0
    ranks = []
    for train in combinations(range(len(counts)), len(counts) // 2):
        test = sorted(all_columns - set(train))
        scores = matrix[:, train].sum(axis=1) / counts[list(train)].sum()
        winners = np.flatnonzero(np.isclose(scores, scores.max(), rtol=0, atol=1e-12))
        if len(winners) != 1:
            ties += 1
            continue
        other = matrix[:, test].sum(axis=1) / counts[test].sum()
        value = other[winners[0]]
        less = np.count_nonzero(other < value - 1e-12)
        equal = np.count_nonzero(np.isclose(other, value, rtol=0, atol=1e-12))
        rank = (less + (equal + 1) / 2) / (len(matrix) + 1)
        ranks.append(float(rank))
        below += rank <= 0.5
        evaluated += 1
    return {
        "status": "retrospective_diagnostic" if evaluated else "unidentifiable",
        "pbo": below / evaluated if evaluated else None,
        "candidate_count": len(matrix),
        "blocks": len(counts),
        "evaluated_splits": evaluated,
        "tied_training_splits": ties,
        "test_rank_percentiles": ranks,
        "metric": "mean_daily_log_return",
        "independent_oos": False,
        "risk_constrained_selection_estimate": False,
    }
