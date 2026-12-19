"""Shared batch and reference replays for an asset/cash score sleeve."""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

from .market_clock import sessions

if TYPE_CHECKING:
    from .frozen_inputs import ResearchInputs

METHODS = ("arithmetic", "geometric", "harmonic")


@dataclass(slots=True)
class Replay:
    daily_nav: np.ndarray
    daily_weight: np.ndarray
    month_nav: np.ndarray
    cagr: float
    max_drawdown: float
    turnover: float
    cost_paid: float
    trade_count: int


def target_weights(scores: np.ndarray) -> np.ndarray:
    scores = np.asarray(scores, dtype=np.float64)
    if not np.isfinite(scores).all() or (scores < -1e-10).any() or (scores > 10 + 1e-10).any():
        raise ValueError("温度计分数必须为0至10")
    return 0.5 + 0.05 * scores


def _period_factors(inputs: ResearchInputs) -> np.ndarray:
    factors = np.empty(len(inputs.execution_indices), dtype=float)
    for month, (start, end) in enumerate(zip(inputs.execution_indices, inputs.month_end_indices, strict=True)):
        factors[month] = float(np.prod(inputs.cash_daily_factor[start + 1 : end + 1]))
    return factors


def batch_monthly_replay(
    inputs: ResearchInputs,
    score_matrix: np.ndarray,
    *,
    friction: float = 0.0,
    daily_drawdown: bool = False,
) -> dict[str, np.ndarray]:
    """Exact month-end NAV, with optional exact daily drawdown.

    A month without transactions needs only its ending adjusted close and
    compounded cash factor.  Daily NAV is still replayed for finalists.
    """
    scores = np.asarray(score_matrix, dtype=np.float64)
    if scores.ndim != 2 or scores.shape[1] != len(inputs.execution_indices):
        raise ValueError("候选分数数量必须等于实验执行月份数")
    if friction < 0:
        raise ValueError("交易摩擦不能为负")
    n = len(scores)
    target = target_weights(scores)
    shares = np.zeros(n)
    cash = np.ones(n)
    budget = np.ones(n)
    costs = np.zeros(n)
    turnover = np.zeros(n)
    nav_month = np.empty((n, len(inputs.execution_indices)), dtype=np.float64)
    running_peak = np.ones(n)
    worst_drawdown = np.zeros(n)
    period_cash = _period_factors(inputs)
    for month, (start, end) in enumerate(zip(inputs.execution_indices, inputs.month_end_indices, strict=True)):
        cash *= inputs.cash_daily_factor[start]
        open_price = inputs.opens[start]
        desired = target[:, month] * budget / open_price
        change = desired - shares
        buy = change > 0
        executable_buy = np.minimum(np.maximum(change, 0), cash / (open_price * (1 + friction)))
        executed = np.where(buy, executable_buy, change)
        notional = np.abs(executed) * open_price
        charge = notional * friction
        cash -= executed * open_price + charge
        shares += executed
        if (cash < -1e-8).any() or (shares < -1e-8).any():
            raise ValueError("回放产生借款或卖空")
        costs += charge
        if month:
            turnover += notional / budget
        if daily_drawdown:
            daily_cash = np.r_[1.0, np.cumprod(inputs.cash_daily_factor[start + 1 : end + 1])]
            daily_nav = cash[:, None] * daily_cash[None, :] + shares[:, None] * inputs.closes[start : end + 1][None, :]
            daily_peaks = np.maximum.accumulate(np.column_stack((running_peak, daily_nav)), axis=1)[:, 1:]
            worst_drawdown = np.minimum(worst_drawdown, np.min(daily_nav / daily_peaks - 1, axis=1))
            running_peak = daily_peaks[:, -1]
        cash *= period_cash[month]
        budget = cash + shares * inputs.closes[end]
        nav_month[:, month] = budget
    years = (pd.Timestamp(str(inputs.dates[-1])) - pd.Timestamp(str(inputs.dates[0]))).days / 365.25
    cagr = np.power(nav_month[:, -1], 1 / years) - 1
    peaks = np.maximum.accumulate(np.column_stack((np.ones(n), nav_month)), axis=1)
    monthly_drawdown = np.min(np.column_stack((np.ones(n), nav_month)) / peaks - 1, axis=1)
    return {
        "cagr": cagr,
        "monthly_drawdown": monthly_drawdown,
        "daily_drawdown": worst_drawdown if daily_drawdown else np.full(n, np.nan),
        "month_nav": nav_month,
        "turnover": turnover / years,
        "cost_paid": costs,
    }


def replay_daily(
    inputs: ResearchInputs,
    scores: np.ndarray,
    *,
    friction: float = 0.0,
    zero_cash_interest: bool = False,
    drift_3_30: bool = False,
    buy_and_hold: bool = False,
    entry_month: int = 0,
) -> Replay:
    """Independent day-by-day account, with the monthly known NAV as budget."""
    scores = np.asarray(scores, dtype=float)
    if scores.shape != (len(inputs.execution_indices),):
        raise ValueError("分数数量必须等于实验执行月份数")
    if not 0 <= entry_month < len(inputs.execution_indices):
        raise ValueError("重新建仓月份必须落在研究期间")
    target = target_weights(scores)
    n = len(inputs.dates)
    cash, shares, decision_nav = 1.0, 0.0, 1.0
    daily_nav = np.full(n, np.nan)
    daily_weight = np.full(n, np.nan)
    cost_paid = turnover = 0.0
    trade_count = 0
    pending = {int(index): int(month) for month, index in enumerate(inputs.execution_indices)}
    month_end_set = {int(index): int(month) for month, index in enumerate(inputs.month_end_indices)}
    month_nav = np.full(len(inputs.execution_indices), np.nan)
    first_day = int(inputs.execution_indices[entry_month])
    for day in range(first_day, n):
        if not zero_cash_interest and (day != first_day or entry_month == 0):
            cash *= float(inputs.cash_daily_factor[day])
        month = pending.get(day)
        if month is not None and (month == entry_month or not buy_and_hold):
            open_price = float(inputs.opens[day])
            desired_weight = float(target[month])
            # Threshold decisions use the known signal close. The next open
            # prices the already-decided order, including an overnight gap.
            actual_weight = (
                shares * float(inputs.closes[day - 1]) / float(daily_nav[day - 1])
                if drift_3_30 and month > entry_month else shares * open_price / (cash + shares * open_price)
            )
            gap = abs(actual_weight - desired_weight)
            cash_target = 1 - desired_weight
            cash_actual = 1 - actual_weight
            cash_gap = abs(cash_actual - cash_target)
            if (
                month == entry_month
                or not drift_3_30
                or (
                    gap >= min(0.03, 0.3 * desired_weight)
                    or cash_gap >= (0.03 if cash_target == 0 else min(0.03, 0.3 * cash_target))
                )
            ):
                desired_shares = desired_weight * decision_nav / open_price
                change = desired_shares - shares
                if change > 0:
                    change = min(change, cash / (open_price * (1 + friction)))
                notional = abs(change) * open_price
                charge = notional * friction
                cash -= change * open_price + charge
                shares += change
                if abs(change) > 1e-12:
                    trade_count += 1
                    if month > entry_month:
                        turnover += notional / decision_nav
                cost_paid += charge
        if cash < -1e-8 or shares < -1e-8:
            raise ValueError("回放产生借款或卖空")
        nav = cash + shares * float(inputs.closes[day])
        daily_nav[day] = nav
        daily_weight[day] = shares * float(inputs.closes[day]) / nav
        ending_month = month_end_set.get(day)
        if ending_month is not None:
            month_nav[ending_month] = nav
            decision_nav = nav
    years = (pd.Timestamp(str(inputs.dates[-1])) - pd.Timestamp(str(inputs.dates[first_day]))).days / 365.25
    active_nav = daily_nav[first_day:]
    peaks = np.maximum.accumulate(np.r_[1.0, active_nav])
    dd = np.min(np.r_[1.0, active_nav] / peaks - 1)
    return Replay(
        daily_nav=daily_nav,
        daily_weight=daily_weight,
        month_nav=month_nav,
        cagr=float(daily_nav[-1] ** (1 / years) - 1),
        max_drawdown=float(dd),
        turnover=turnover / years,
        cost_paid=cost_paid,
        trade_count=trade_count,
    )


def worst_rolling_excess(candidate: Replay, benchmark: Replay) -> float | None:
    """Worse of the 24- and 36-month bottom-quarter mean excess returns."""
    values = []
    for months in (24, 36):
        if len(candidate.month_nav) < months:
            return None
        excess = []
        for end in range(months - 1, len(candidate.month_nav)):
            start = end - months
            c0 = 1.0 if start < 0 else candidate.month_nav[start]
            b0 = 1.0 if start < 0 else benchmark.month_nav[start]
            excess.append(
                (candidate.month_nav[end] / c0) ** (12 / months) - (benchmark.month_nav[end] / b0) ** (12 / months)
            )
        values.append(float(np.mean(np.sort(excess)[: ceil(len(excess) / 4)])))
    return min(values)


def _window_drawdown(nav: np.ndarray, start: int, end: int) -> float:
    path = np.r_[nav[start - 1] if start else 1.0, nav[start : end + 1]]
    return float(np.min(path / np.maximum.accumulate(path) - 1))


def rolling_and_stage_guard(inputs: ResearchInputs, candidate: Replay, benchmark: Replay, *, maximum_extra: float = 0.02) -> dict:
    """Use inherited daily positions in every month and prespecified era."""
    dates = pd.DatetimeIndex(inputs.dates)
    month_ends = np.asarray(inputs.month_end_indices)
    worst_extra = 0.0
    groups: list[tuple[int, int, str]] = []
    for months in (24, 36):
        for end in range(months - 1, len(month_ends)):
            start = 0 if end == months - 1 else int(month_ends[end - months] + 1)
            groups.append((start, int(month_ends[end]), f"rolling_{months}m"))
    stage_coverage = bool(inputs.stages)
    for start_date, end_date in inputs.stages:
        mask = np.flatnonzero((dates >= start_date) & (dates <= end_date))
        expected = sessions(start_date, end_date, inputs.market)
        if not len(mask) or dates[mask].strftime("%Y-%m-%d").tolist() != expected:
            stage_coverage = False
            continue
        groups.append((int(mask[0]), int(mask[-1]), f"stage_{start_date[:4]}"))
    failures = []
    for start, end, name in groups:
        cd = _window_drawdown(candidate.daily_nav, start, end)
        bd = _window_drawdown(benchmark.daily_nav, start, end)
        extra = max(0.0, bd - cd)
        worst_extra = max(worst_extra, extra)
        if extra > maximum_extra + 1e-12:
            failures.append(
                {
                    "window": name,
                    "start": str(dates[start].date()),
                    "end": str(dates[end].date()),
                    "extra_drawdown": extra,
                }
            )
    return {
        "passes": False if failures else True if len(month_ends) >= 36 and stage_coverage else None,
        "worst_extra_drawdown": worst_extra,
        "failures": failures[:20],
        "failure_count": len(failures),
    }


def complete_years(inputs: ResearchInputs) -> list[int]:
    """Only exchange-complete years with the previous year-end valuation."""
    dates = set(map(str, inputs.dates))
    years = []
    for year in range(int(str(inputs.dates[0])[:4]), int(str(inputs.dates[-1])[:4]) + 1):
        expected = sessions(f"{year}-01-01", f"{year}-12-31", inputs.market)
        previous = sessions(f"{year - 1}-12-01", f"{year - 1}-12-31", inputs.market)
        initialized_at_year_start = expected and str(inputs.dates[0]) == expected[0]
        if expected and previous and (previous[-1] in dates or initialized_at_year_start) and set(expected) <= dates:
            years.append(year)
    return years


def consecutive_year_guard(inputs: ResearchInputs, candidate: Replay, benchmark: Replay, *, shortfall: float = 0.02) -> bool | None:
    dates = pd.DatetimeIndex(inputs.dates)
    weak = []
    for year in complete_years(inputs):
        this = np.flatnonzero(dates.year == year)
        previous = np.flatnonzero(dates.year == year - 1)
        if not len(this):
            continue
        c0 = candidate.daily_nav[previous[-1]] if len(previous) else 1.0
        b0 = benchmark.daily_nav[previous[-1]] if len(previous) else 1.0
        c = candidate.daily_nav[this[-1]] / c0 - 1
        b = benchmark.daily_nav[this[-1]] / b0 - 1
        weak.append((year, c - b < -shortfall - 1e-12))
    pairs = [(a, b) for a, b in zip(weak, weak[1:], strict=False) if b[0] == a[0] + 1]
    return not any(a[1] and b[1] for a, b in pairs) if pairs else None


def execute_target(cash: float, shares: float, price: float, weight: float, budget: float, friction: float):
    """Frozen monthly execution contract, including capped buys and entry costs."""
    if not all(np.isfinite(v) for v in (cash, shares, price, weight, budget, friction)) or price <= 0 or not 0 <= weight <= 1 or min(cash, shares, budget, friction) < -1e-10:
        raise ValueError('invalid execution inputs')
    change = weight * budget / price - shares
    if change > 0:
        change = min(change, cash / (price * (1 + friction)))
    charge = abs(change) * price * friction
    return max(0., cash - change * price - charge), max(0., shares + change), charge, change
