"""Canonical NAV-curve metrics shared by every strategy replay."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pandas as pd

from .execution import EPSILON

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import date


@dataclass(frozen=True, slots=True)
class NavMetrics:
    cumulative_return: float
    annualized_return: float | None
    max_drawdown: float
    peak_date: str
    trough_date: str
    max_drawdown_duration: int
    sharpe_ratio: float | None
    return_drawdown_ratio: float | None


def summarize_nav_curve(
    *,
    equity_curve: Sequence[Mapping[str, object]],
    initial_capital: float,
    annualization: str = "calendar_days",
    risk_free_curve: Mapping[object, object] | None = None,
    sharpe_ddof: int = 1,
) -> NavMetrics:
    """Calculate the canonical return, close-to-close drawdown and Sharpe data.

    ``calendar_days`` preserves the real-portfolio convention; legacy single
    template reports explicitly request ``trading_periods`` to keep their
    public historical values stable while using the same calculation code.
    """

    if not equity_curve:
        raise ValueError("净值曲线不能为空")
    frame = pd.DataFrame(equity_curve)
    if "trade_date" not in frame or "nav" not in frame:
        raise ValueError("净值曲线缺少 trade_date 或 nav")
    frame = frame[["trade_date", "nav"]].copy()
    frame["trade_date"] = pd.to_datetime(frame["trade_date"], errors="coerce").dt.date
    frame["nav"] = pd.to_numeric(frame["nav"], errors="coerce")
    if frame["trade_date"].isna().any() or frame["nav"].isna().any() or (frame["nav"] <= 0).any():
        raise ValueError("净值曲线包含无效日期或非正净值")
    if frame["trade_date"].duplicated().any():
        raise ValueError("净值曲线存在重复交易日")
    frame = frame.sort_values("trade_date").reset_index(drop=True)
    navs = frame["nav"].tolist()
    dates: list[date] = frame["trade_date"].tolist()
    running_peak = navs[0]
    peak_date = dates[0]
    max_drawdown = 0.0
    max_peak_date = peak_date
    trough_date = dates[0]
    current_duration = 0
    max_duration = 0
    for item_date, nav in zip(dates, navs, strict=True):
        if nav >= running_peak - EPSILON:
            running_peak = nav
            peak_date = item_date
            current_duration = 0
        else:
            current_duration += 1
            max_duration = max(max_duration, current_duration)
        drawdown = nav / running_peak - 1.0
        if drawdown < max_drawdown:
            max_drawdown = drawdown
            max_peak_date = peak_date
            trough_date = item_date

    annualized_return = _annualized_return(
        start_nav=navs[0],
        end_nav=navs[-1],
        start=dates[0],
        end=dates[-1],
        periods=len(navs) - 1,
        convention=annualization,
    )
    sharpe_ratio = _annualized_sharpe(
        navs=navs,
        dates=dates,
        risk_free_curve=risk_free_curve,
        ddof=sharpe_ddof,
    )
    return_drawdown_ratio = (
        annualized_return / abs(max_drawdown)
        if annualized_return is not None and max_drawdown < -EPSILON
        else None
    )
    return NavMetrics(
        cumulative_return=navs[-1] / initial_capital - 1.0,
        annualized_return=annualized_return,
        max_drawdown=max_drawdown,
        peak_date=max_peak_date.isoformat(),
        trough_date=trough_date.isoformat(),
        max_drawdown_duration=max_duration,
        sharpe_ratio=sharpe_ratio,
        return_drawdown_ratio=return_drawdown_ratio,
    )


def _annualized_return(
    *, start_nav: float, end_nav: float, start: date, end: date, periods: int, convention: str
) -> float | None:
    if start_nav <= EPSILON or end_nav <= EPSILON:
        return None
    if convention == "calendar_days":
        elapsed = max(1, (end - start).days)
        return float((end_nav / start_nav) ** (365.0 / elapsed) - 1.0)
    if convention == "trading_periods":
        if periods <= 0:
            return None
        return float((end_nav / start_nav) ** (252.0 / periods) - 1.0)
    raise ValueError(f"不支持的年化口径：{convention}")


def _annualized_sharpe(
    *,
    navs: Sequence[float],
    dates: Sequence[date],
    risk_free_curve: Mapping[object, object] | None,
    ddof: int,
) -> float | None:
    returns: list[float] = []
    for index in range(1, len(navs)):
        if navs[index - 1] <= EPSILON:
            continue
        realized = navs[index] / navs[index - 1] - 1.0
        if risk_free_curve is not None:
            annual_rate = risk_free_curve.get(dates[index])
            if annual_rate is None:
                continue
            elapsed_days = max(1, (dates[index] - dates[index - 1]).days)
            realized -= float(annual_rate) / 100.0 * elapsed_days / 365.0
        returns.append(realized)
    if len(returns) <= ddof:
        return None
    series = pd.Series(returns, dtype="float64")
    deviation = float(series.std(ddof=ddof))
    if not math.isfinite(deviation) or deviation <= EPSILON:
        return None
    return float(math.sqrt(252.0) * float(series.mean()) / deviation)
