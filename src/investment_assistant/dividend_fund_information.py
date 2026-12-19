"""Fund-share changes and announcement-aware market/NAV premium research inputs.

One fund per call: no level or rolling-window splice across fund identities.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .bounded_dividend_research import tanh


def fund_information(shares: pd.Series, nav: pd.DataFrame, close: pd.Series,
                     calendar: pd.DatetimeIndex) -> pd.DataFrame:
    """Five-session share growth and mean of five latest available NAV premiums.

Shares are assumed usable after two sessions (historical publication time unknown).
NAV is usable after both two sessions from valuation and the announcement day.
No backfill, neutral defaults, or cross-fund warmup. Stale NAV releases cannot
replace a newer valuation. Premium windows need five observations within ten
sessions, with latest valuation at most five sessions old.
"""
    if shares.index.has_duplicates or close.index.has_duplicates or nav.index.has_duplicates:
        raise ValueError("duplicate fund observation")
    if not calendar.is_monotonic_increasing or calendar.has_duplicates:
        raise ValueError("invalid calendar")
    s = shares.reindex(calendar)
    if (s.dropna() <= 0).any() or not np.isfinite(s.dropna()).all():
        raise ValueError("invalid fund shares")
    # All six endpoint/intermediate observations required; missing days stay missing.
    growth = np.log(s / s.shift(5)).where(s.rolling(6, min_periods=6).count() == 6).shift(2)
    n = nav.copy().sort_index()
    if (n.unit_nav.dropna() <= 0).any() or not np.isfinite(n.unit_nav.dropna()).all():
        raise ValueError("invalid unit NAV")
    n['position'] = calendar.get_indexer(n.index)
    n = n.loc[n.position >= 0].copy()
    announced = pd.DatetimeIndex(pd.to_datetime(n.ann_date, format='%Y%m%d'))
    if (announced < n.index).any():
        raise ValueError("announcement before valuation")
    n['usable'] = np.maximum(n.position.to_numpy() + 2, calendar.searchsorted(announced, side='right'))
    n['premium'] = close.reindex(n.index) / n.unit_nav - 1
    n = n.loc[n.premium.notna() & np.isfinite(n.premium)].copy()
    premium = pd.Series(np.nan, index=calendar)
    for i in range(len(calendar)):
        latest = n.loc[(n.usable <= i) & (n.position >= i - 10)].tail(5)
        if len(latest) == 5 and i - latest.position.iloc[-1] <= 5:
            premium.iloc[i] = latest.premium.mean()
    return pd.DataFrame({'fund_share_growth_5d': tanh(growth, 0., .10),
                         'fund_premium_5obs': tanh(premium, 0., .002)}, index=calendar)
