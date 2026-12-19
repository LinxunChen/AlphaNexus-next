"""Stable primitives shared by every AlphaNexus backtest path.

This package deliberately owns market-price semantics, execution timing and
portfolio metrics.  Higher-level modules may choose different research or
allocation rules, but must not reimplement these foundations.
"""

from .execution import (
    EPSILON,
    Position,
    SingleMarketPosition,
    ensure_local_cash,
    execute_single_currency_targets,
    execute_target,
    instrument_for_date,
    map_logical_target_weights,
    next_local_open,
    portfolio_nav,
    portfolio_weights,
    rebalance_cash_currencies,
    single_currency_nav,
    single_currency_weights,
    target_weights_with_held_exits,
)
from .metrics import NavMetrics, summarize_nav_curve
from .prices import BacktestPriceError, project_adjusted_ohlc

__all__ = [
    "EPSILON",
    "BacktestPriceError",
    "NavMetrics",
    "Position",
    "SingleMarketPosition",
    "ensure_local_cash",
    "execute_single_currency_targets",
    "execute_target",
    "instrument_for_date",
    "map_logical_target_weights",
    "next_local_open",
    "portfolio_nav",
    "portfolio_weights",
    "project_adjusted_ohlc",
    "rebalance_cash_currencies",
    "single_currency_nav",
    "single_currency_weights",
    "summarize_nav_curve",
    "target_weights_with_held_exits",
]
