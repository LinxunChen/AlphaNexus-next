"""Trailing total-return/price relative gains, without cash-yield claims."""

import numpy as np
import pandas as pd


def relative_total_return_gain(total, price, *, years=1, lag=2):
    """Use complete native windows; callers bind matching economic identities.

    Anchor at the last session no later than t minus the declared calendar
    years. Any missing interior observation invalidates that window. Compute
    on the observation date, then delay by native sessions. No fills or clips.
    """
    if type(years) is not int or years < 1 or type(lag) is not int or lag < 0:
        raise ValueError("positive calendar years and nonnegative native lag required")
    index = total.index
    if (
        not isinstance(index, pd.DatetimeIndex)
        or not index.equals(price.index)
        or index.has_duplicates
        or not index.is_monotonic_increasing
        or index.hasnans
        or index.tz is not None
    ):
        raise ValueError("matching ordered unique timezone-naive native calendars required")
    values = np.column_stack([total.to_numpy(dtype=float), price.to_numpy(dtype=float)])
    if np.isinf(values).any() or ((values <= 0) & ~np.isnan(values)).any():
        raise ValueError("positive finite observed levels required; missing stays unknown")
    invalid = np.r_[0, np.cumsum(~np.isfinite(values).all(axis=1))]
    anchors = index.searchsorted(index - pd.DateOffset(years=years), side="right") - 1
    gain = np.full(len(index), np.nan)
    anchor_dates = pd.Series(pd.NaT, index=index, dtype="datetime64[ns]")
    for i, start in enumerate(anchors):
        if start < 0 or invalid[i + 1] != invalid[start]:
            continue
        gain[i] = np.expm1(np.log(values[i, 0] / values[start, 0]) - np.log(values[i, 1] / values[start, 1]))
        anchor_dates.iloc[i] = index[start]
    result = pd.DataFrame(
        dict(relative_gain=gain, source_date=pd.Series(index, index=index), anchor_date=anchor_dates), index=index
    )
    return result.shift(lag)
