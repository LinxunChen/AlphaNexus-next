"""Past-only percentile features with explicit time-span and missingness support."""

import math

import numpy as np
import pandas as pd


def cheap_percentile(values, *, window=1260, minimum_fraction=0.8):
    """Fraction above current value, midpoint ties, preceding full window only.

    The first finite observation starts the warmup clock. A sparse early history
    cannot masquerade as a complete window, and missing current inputs stay missing.
    """
    if type(window) is not int or window < 2 or not 0 < minimum_fraction <= 1:
        raise ValueError("positive full window and coverage fraction required")
    if not values.index.is_unique or not values.index.is_monotonic_increasing:
        raise ValueError("unique ordered observations required")
    x = values.to_numpy(dtype=float)
    result = np.full(len(x), np.nan)
    finite = np.flatnonzero(np.isfinite(x))
    if not len(finite):
        return pd.Series(result, index=values.index)
    first = int(finite[0])
    minimum = math.ceil(window * minimum_fraction)
    for i in range(first + window, len(x)):
        if not np.isfinite(x[i]):
            continue
        history = x[i - window : i]
        history = history[np.isfinite(history)]
        if len(history) < minimum:
            continue
        result[i] = 1 - (np.sum(history < x[i]) + 0.5 * np.sum(history == x[i])) / len(history)
    return pd.Series(result, index=values.index)
