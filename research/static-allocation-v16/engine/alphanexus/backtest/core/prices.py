"""Canonical adjusted-price projection for labels and strategy replays."""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from collections.abc import Sequence


class BacktestPriceError(ValueError):
    """Raised when a price frame cannot safely drive a formal backtest."""


def project_adjusted_ohlc(
    bars: pd.DataFrame,
    *,
    symbols: Sequence[str] | None = None,
    require_open: bool = True,
    require_intraday: bool = False,
) -> pd.DataFrame:
    """Return ``bars`` in the canonical pre-adjusted price space.

    ``adj_close`` is the canonical close.  Open, high and low are projected
    with ``adj_close / close`` so an entry at an adjusted open and a valuation
    at an adjusted close share the same corporate-action semantics.  The
    function intentionally fails closed for malformed formal rows instead of
    silently dropping them.

    Intraday values remain optional for compatibility with historical callers:
    when low/high are absent the output preserves them as missing, and label
    construction falls back to the adjusted open for maximum-adverse-move.
    """

    required = {"symbol", "trade_date", "close", "adj_close"}
    if require_open:
        required.add("open")
    missing = required - set(bars.columns)
    if missing:
        raise BacktestPriceError(f"前复权行情缺少字段：{', '.join(sorted(missing))}")

    working = bars.copy()
    if symbols is not None:
        requested = {str(symbol) for symbol in symbols}
        working = working[working["symbol"].astype(str).isin(requested)].copy()
    if working.empty:
        raise BacktestPriceError("没有可用于回测的前复权行情")

    working["symbol"] = working["symbol"].astype(str)
    working["trade_date"] = pd.to_datetime(working["trade_date"], errors="coerce").dt.date
    for column in ("open", "high", "low", "close", "adj_close"):
        if column in working.columns:
            working[column] = pd.to_numeric(working[column], errors="coerce")

    if working["trade_date"].isna().any():
        raise BacktestPriceError("前复权行情存在无法解析的交易日")
    if working.duplicated(["symbol", "trade_date"]).any():
        raise BacktestPriceError("前复权行情存在重复的标的/交易日")

    required_price_columns = ["close", "adj_close"] + (["open"] if require_open else [])
    invalid = working[required_price_columns].isna().any(axis=1)
    invalid |= ~np.isfinite(working[required_price_columns]).all(axis=1)
    invalid |= (working[required_price_columns] <= 0).any(axis=1)
    if invalid.any():
        bad = working.loc[invalid, ["symbol", "trade_date"]].iloc[0]
        raise BacktestPriceError(
            f"{bad['symbol']} 在 {bad['trade_date']} 缺少或包含非正的正式行情"
        )

    if require_intraday:
        for column in ("high", "low"):
            if column not in working.columns:
                raise BacktestPriceError(f"前复权行情缺少盘中字段：{column}")
            if (
                working[column].isna().any()
                or not np.isfinite(working[column]).all()
                or (working[column] <= 0).any()
            ):
                raise BacktestPriceError(f"前复权行情的 {column} 存在缺失或非正数")

    factor = working["adj_close"] / working["close"]
    for column in ("open", "high", "low"):
        if column in working.columns:
            working[column] = working[column] * factor
    working["close"] = working["adj_close"]
    return working.sort_values(["symbol", "trade_date"]).reset_index(drop=True)
