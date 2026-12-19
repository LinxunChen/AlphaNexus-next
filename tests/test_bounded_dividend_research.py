"""Proxy limit, conversion and trailing-factor regression protection."""

import json

import numpy as np
import pandas as pd
import pytest

from investment_assistant.bounded_dividend_research import (
    PROFILE,
    calendar_statistics,
    candidates,
    expressions,
    make_inputs,
    stitch_prices,
    technical_features,
)
from investment_assistant.market_clock import sessions
from investment_assistant.native_score_research import parity


def test_calendar_ten_year_rank_never_uses_short_history_or_future():
    days = pd.DatetimeIndex(sessions("2013-12-19", "2025-01-31", "CN"))
    values = pd.Series(np.arange(len(days), dtype=float), index=days)
    rank, z = calendar_statistics(values, 10)
    assert rank.loc[:"2023-12-18"].isna().all()
    assert rank.loc["2023-12-19"] == 1
    assert z.loc["2023-12-19"] > 0
    prefix, _ = calendar_statistics(values.loc[:"2024-01-31"], 10)
    pd.testing.assert_series_equal(prefix, rank.loc[prefix.index])
    broken = values.copy()
    broken.loc["2023-01-04"] = np.nan
    bad_rank, _ = calendar_statistics(broken, 10)
    assert bad_rank.loc["2024-01-31":].isna().all()


def test_calendar_average_tie_rank_and_constant_zscore():
    days = pd.DatetimeIndex(sessions("2010-01-04", "2014-01-31", "CN"))
    values = pd.Series(0.05, index=days)
    rank, z = calendar_statistics(values, 3)
    assert 0.5 < rank.iloc[-1] < 0.502
    assert z.iloc[-1] == pytest.approx(0, abs=1e-6)


def frames():
    proxy_days = pd.DatetimeIndex(sessions("2019-12-20", "2026-10-16", "CN"))
    native_days = pd.DatetimeIndex(sessions("2023-12-14", "2026-10-16", "CN"))
    proxy = pd.DataFrame({"adj_open": 2.0, "adj_close": 2.02, "cash_percent": 3.0}, index=proxy_days)
    native = pd.DataFrame({"adj_open": 0.8, "adj_close": 0.81, "cash_percent": 3.0}, index=native_days)
    return native, proxy


def test_proxy_cap_actual_open_conversion_and_only_native_after_switch():
    native, proxy = frames()
    profile = json.loads(PROFILE.read_text())
    combined = stitch_prices(native, proxy, profile)
    assert str(combined.index[0].date()) == "2022-06-14"
    assert combined.loc[:"2023-12-13", "price_subject"].eq("515180").all()
    assert combined.loc["2023-12-14":, "price_subject"].eq("563020").all()
    fee = profile["proxy"]["switch_cost_per_leg"]
    ratio = (1 - fee) / (1 + fee)
    assert combined.loc["2023-12-14", "adj_open"] == pytest.approx(2.0 * ratio)
    assert combined.loc["2023-12-14", "adj_close"] == pytest.approx(0.81 / 0.8 * 2 * ratio)
    assert combined.loc["2023-12-14", "feature_close"] == pytest.approx(0.81 / 0.8 * 2)
    inputs = make_inputs(combined, "2023-07-01", "2026-09-30")
    assert len(inputs.execution_indices) == 39
    assert len(inputs.dates[inputs.dates < "2023-12-14"]) < len(inputs.dates) * 0.2
    assert parity(inputs, np.stack([np.full(39, 5.0), np.linspace(0, 10, 39)]))["status"] == "passed"
    profile["proxy"]["first_allowed_price"] = "2020-01-01"
    with pytest.raises(ValueError, match="cap mismatch"):
        stitch_prices(native, proxy, profile)


def test_technical_features_use_only_bounded_prices_and_past_data():
    native, proxy = frames()
    combined = stitch_prices(native, proxy, json.loads(PROFILE.read_text()))
    technical = technical_features(combined.feature_close)
    assert technical.ma250_deviation.iloc[:249].isna().all()
    assert technical.ma250_deviation_percentile_250d.iloc[:498].isna().all()
    before = technical_features(combined.feature_close.loc[:"2024-12-31"])
    pd.testing.assert_frame_equal(before, technical.loc[before.index])
    dummy = pd.DataFrame({"dy_absolute": 5.0, "dy_percentile_3y": 5.0, "dy_percentile_5y": 5.0,
                          "dy_percentile_10y": 5.0, "dy_zscore_5y": 5.0,
                          "spread_absolute": 5.0, "spread_percentile_5y": 5.0, "spread_percentile_10y": 5.0,
                          "cn10y_level": 5.0, "cn10y_change_60d": 5.0, "term_spread_10y_1y": 5.0}, index=technical.index)
    pool = candidates(list(expressions(pd.concat([dummy, technical], axis=1))))
    assert len({json.dumps(c["coefficients"], sort_keys=True) for c in pool}) == len(pool)
