"""The fixed R006 expression formula; source eligibility belongs to daily_scores."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import numpy as np
import pandas as pd

COEFFICIENTS = {
    "pe_absolute_25_60::high": 0.05,
    "v4_0_percentile_5y::high": 0.15,
    "v4_1_absolute_3_12::high": 0.8,
    "macd_histogram_pct_12_26_9::low": 0.2,
    "pchip_drawdown_v1::high": 0.45,
    "v4_6_high_curve::low": 0.25,
    "us_inflation_expectation_change_20d::high": 0.6,
    "quantile_tanh_rates_DGS1MO_change20::low": 0.6,
    "quantile_linear_rates_5y_2y_change20::high": 0.675,
}
REQUIRED_SERIES = {"adj_close", "pe_ratio", "pb_ratio", "pe_percentile_5y", "DGS1MO", "DGS2", "DGS5", "T10YIE"}
FORMULA_SHA256 = hashlib.sha256(json.dumps(COEFFICIENTS, sort_keys=True).encode()).hexdigest()


# Explicit semantic parameters drive calculation and the stable registry binding.
MAPPING: dict[str, Any] = {
    "semantics": "r006-raw-nine-expression-v1",
    "lag": {"valuation_and_rates": 2, "inflation_level": 1, "carry_sessions": 5},
    "rank": {"window": 1260, "dgs2_window": 252, "method": "average; pct=True; complete window"},
    "pe_bounds": [25, 60],
    "pb_bounds": [3, 12],
    "vendor_pe_percentile": "1 - ratio; five-year vendor mcw.cvpos",
    "macd": {"fast": 12, "slow": 26, "signal": 9, "adjust": False, "unit": "histogram/adjusted close; observed bars"},
    "drawdown": {
        "window": 252,
        "x": [-0.4, -0.2, -0.12, -0.03, 0],
        "y": [0, 3, 6.5, 8.5, 6],
        "method": "PCHIP; observed bars; min_periods=1",
    },
    "change_sessions": 20,
    "quantile": {
        "window": 1260,
        "lower": 0.1,
        "upper": 0.9,
        "width_floor": 0.1,
        "reference": "previous aligned changes; median",
        "tanh": [5, 5],
        "linear": [5, 4],
    },
    "fusion": {"center": 5, "bounds": [0, 10], "state": "none"},
    "orientation": "low: macd,dgs2,dgs1mo; high: pe,pb,vendor_pe,drawdown,inflation,5y_minus_2y",
}


def algorithm_definition():
    """Economic formula identity, excluding data/evaluation/code formatting."""
    return json.loads(json.dumps({"coefficients": COEFFICIENTS, "mapping": MAPPING}))


def fuse_r006_atoms(atoms):
    """Fuse the complete declared expression set; unavailable atoms stay unavailable."""
    if not isinstance(atoms, pd.DataFrame) or set(atoms.columns) != set(COEFFICIENTS):
        raise ValueError("exact nine expression columns required")
    numeric = atoms.astype(float)
    present = numeric.to_numpy()[~np.isnan(numeric.to_numpy())]
    if not np.isfinite(present).all() or (present < 0).any() or (present > 10).any():
        raise ValueError("finite expression values in [0,10] required")
    return (
        MAPPING["fusion"]["center"]
        + sum(coefficient * (numeric[key] - MAPPING["fusion"]["center"]) for key, coefficient in COEFFICIENTS.items())
    ).clip(*MAPPING["fusion"]["bounds"])


def _aligned(series, sessions, lag=None):
    lag = MAPPING["lag"]["valuation_and_rates"] if lag is None else lag
    valid = series.dropna()
    positions = sessions.searchsorted(valid.index, side="right") + lag - 1
    inside = positions < len(sessions)
    effective = pd.Series(valid.to_numpy()[inside], index=sessions[positions[inside]])
    effective = effective[~effective.index.duplicated(keep="last")]
    values = effective.reindex(sessions).ffill()
    last_update = pd.Series(np.arange(len(sessions)), index=sessions).where(sessions.isin(effective.index)).ffill()
    age = pd.Series(np.arange(len(sessions)), index=sessions) - last_update
    return values.where(age <= MAPPING["lag"]["carry_sessions"])


def map_r006_inputs(inputs, sessions):
    """Map raw same-semantic series into nine atoms and a stateless score.

    Input dates are observation dates, not certified historical disclosure.
    Session delays reproduce the frozen expression convention; they cannot
    certify when a historical value was actually known. No backfill is used.
    """
    if set(inputs) != REQUIRED_SERIES:
        raise ValueError("exact required R006 input series are necessary")
    if (
        not isinstance(sessions, pd.DatetimeIndex)
        or sessions.tz is not None
        or not sessions.is_monotonic_increasing
        or sessions.has_duplicates
        or sessions.empty
    ):
        raise ValueError("unique increasing naive sessions required")
    checked = {}
    for key, values in inputs.items():
        if (
            not isinstance(values, pd.Series)
            or not isinstance(values.index, pd.DatetimeIndex)
            or values.index.tz is not None
            or values.index.has_duplicates
            or not values.index.is_monotonic_increasing
        ):
            raise ValueError("unique increasing raw dates required")
        if any(isinstance(value, (bool, np.bool_)) for value in values.dropna()):
            raise ValueError("boolean raw value is invalid")
        numeric = pd.to_numeric(values, errors="raise").astype(float)
        if not np.isfinite(numeric.dropna()).all():
            raise ValueError("finite raw values required")
        if key in {"adj_close", "pe_ratio", "pb_ratio"} and (numeric.dropna() <= 0).any():
            raise ValueError("positive price and valuation required")
        if key == "pe_percentile_5y" and not numeric.dropna().between(0, 1).all():
            raise ValueError("vendor percentile must be a ratio in [0,1]")
        checked[key] = numeric
    aligned = {key: _aligned(values, sessions) for key, values in checked.items() if key != "adj_close"}
    observed_close = checked["adj_close"]
    close = observed_close
    fast = close.ewm(
        span=MAPPING["macd"]["fast"], adjust=MAPPING["macd"]["adjust"], min_periods=MAPPING["macd"]["fast"]
    ).mean()
    slow = close.ewm(
        span=MAPPING["macd"]["slow"], adjust=MAPPING["macd"]["adjust"], min_periods=MAPPING["macd"]["slow"]
    ).mean()
    macd = fast - slow
    histogram = (
        macd
        - macd.ewm(
            span=MAPPING["macd"]["signal"], adjust=MAPPING["macd"]["adjust"], min_periods=MAPPING["macd"]["signal"]
        ).mean()
    ) / close
    histogram = histogram.reindex(sessions)

    def rank(values, n=None):
        n = MAPPING["rank"]["window"] if n is None else n
        return 10 * values.rolling(n, min_periods=n).rank(pct=True)

    inflation = _aligned(
        _aligned(checked["T10YIE"], sessions, lag=MAPPING["lag"]["inflation_level"]).diff(MAPPING["change_sessions"]),
        sessions,
    )
    drawdown = (close / close.rolling(MAPPING["drawdown"]["window"], min_periods=1).max() - 1).reindex(sessions)
    atoms = pd.DataFrame(
        {
            "pe_absolute_25_60::high": (
                (MAPPING["pe_bounds"][1] - aligned["pe_ratio"])
                / (MAPPING["pe_bounds"][1] - MAPPING["pe_bounds"][0])
                * 10
            ).clip(0, 10),
            "v4_0_percentile_5y::high": 10 * (1 - aligned["pe_percentile_5y"]),
            "v4_1_absolute_3_12::high": (
                (MAPPING["pb_bounds"][1] - aligned["pb_ratio"])
                / (MAPPING["pb_bounds"][1] - MAPPING["pb_bounds"][0])
                * 10
            ).clip(0, 10),
            "macd_histogram_pct_12_26_9::low": 10 - rank(histogram),
            "pchip_drawdown_v1::high": pchip(drawdown.clip(MAPPING["drawdown"]["x"][0], MAPPING["drawdown"]["x"][-1])),
            "v4_6_high_curve::low": 10 - rank(aligned["DGS2"], MAPPING["rank"]["dgs2_window"]),
            "us_inflation_expectation_change_20d::high": rank(inflation),
        },
        index=sessions,
    )
    for key, raw, low in (
        ("quantile_tanh_rates_DGS1MO_change20::low", aligned["DGS1MO"].diff(MAPPING["change_sessions"]), True),
        (
            "quantile_linear_rates_5y_2y_change20::high",
            (aligned["DGS5"] - aligned["DGS2"]).diff(MAPPING["change_sessions"]),
            False,
        ),
    ):
        past = raw.shift(1).rolling(MAPPING["quantile"]["window"], min_periods=MAPPING["quantile"]["window"])
        middle = past.median()
        width = pd.Series(
            np.where(
                raw >= middle,
                past.quantile(MAPPING["quantile"]["upper"]) - middle,
                middle - past.quantile(MAPPING["quantile"]["lower"]),
            ),
            index=sessions,
        ).clip(lower=MAPPING["quantile"]["width_floor"])
        z = (raw - middle) / width
        atoms[key] = (
            10 - (MAPPING["quantile"]["tanh"][0] + MAPPING["quantile"]["tanh"][1] * np.tanh(z))
            if low
            else (MAPPING["quantile"]["linear"][0] + MAPPING["quantile"]["linear"][1] * z).clip(0, 10)
        )
    atoms = atoms[list(COEFFICIENTS)]
    atoms["score"] = fuse_r006_atoms(atoms)
    return atoms


def pchip(values):
    """Fixed frozen knots, Fritsch-Butland derivatives and cubic Hermite evaluation."""
    x = np.asarray(MAPPING["drawdown"]["x"], dtype=float)
    y = np.asarray(MAPPING["drawdown"]["y"], dtype=float)
    h, delta = np.diff(x), np.diff(y) / np.diff(x)
    slopes = np.zeros(len(x))
    for k in range(1, len(x) - 1):
        if delta[k - 1] * delta[k] > 0:
            w1, w2 = 2 * h[k] + h[k - 1], h[k] + 2 * h[k - 1]
            slopes[k] = (w1 + w2) / (w1 / delta[k - 1] + w2 / delta[k])
    for k, h1, h2, d1, d2 in [(0, h[0], h[1], delta[0], delta[1]), (-1, h[-1], h[-2], delta[-1], delta[-2])]:
        slope = ((2 * h1 + h2) * d1 - h1 * d2) / (h1 + h2)
        slopes[k] = (
            0
            if np.sign(slope) != np.sign(d1)
            else 3 * d1
            if np.sign(d1) != np.sign(d2) and abs(slope) > 3 * abs(d1)
            else slope
        )
    v = np.asarray(values, dtype=float)
    index = np.clip(np.searchsorted(x, v, side="right") - 1, 0, len(x) - 2)
    t = (v - x[index]) / h[index]
    return (
        (2 * t**3 - 3 * t**2 + 1) * y[index]
        + (t**3 - 2 * t**2 + t) * h[index] * slopes[index]
        + (-2 * t**3 + 3 * t**2) * y[index + 1]
        + (t**3 - t**2) * h[index] * slopes[index + 1]
    )
