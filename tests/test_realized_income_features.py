import numpy as np
import pandas as pd
import pytest

from investment_assistant.realized_income_features import relative_total_return_gain


def pair():
    dates = pd.bdate_range("2019-01-02", "2021-03-31")
    price = pd.Series(np.linspace(100.0, 150.0, len(dates)), index=dates)
    reinvestment = np.exp(np.arange(len(dates)) * 0.0002)
    return price * reinvestment, price


def test_ratio_removes_price_move_and_preserves_independent_level_scaling():
    total, price = pair()
    result = relative_total_return_gain(total, price, lag=0)
    scaled = relative_total_return_gain(total * 7.0, price * 0.3, lag=0)
    np.testing.assert_allclose(result.relative_gain, scaled.relative_gain, equal_nan=True, atol=1e-14)
    day = pd.Timestamp("2020-02-03")
    base = price.index.searchsorted(day - pd.DateOffset(years=1), side="right") - 1
    span = price.index.get_loc(day) - base
    assert result.loc[day, "relative_gain"] == pytest.approx(np.expm1(span * 0.0002))
    assert result.loc[day, "anchor_date"] == price.index[base]


def test_complete_year_and_native_lag_do_not_backfill():
    total, price = pair()
    raw = relative_total_return_gain(total, price, lag=0)
    delayed = relative_total_return_gain(total, price, lag=2)
    pd.testing.assert_frame_equal(delayed, raw.shift(2))
    assert raw.relative_gain.first_valid_index() == pd.Timestamp("2020-01-02")
    assert raw.loc[:"2020-01-01", "relative_gain"].isna().all()


def test_interior_missing_invalidates_whole_window():
    total, price = pair()
    total.loc["2019-06-03"] = np.nan
    result = relative_total_return_gain(total, price, lag=0)
    assert pd.isna(result.loc["2020-03-02", "relative_gain"])
    assert pd.notna(result.loc["2020-06-04", "relative_gain"])


def test_future_change_does_not_modify_past():
    total, price = pair()
    original = relative_total_return_gain(total, price)
    total.loc["2020-10-01":] *= 2
    changed = relative_total_return_gain(total, price)
    pd.testing.assert_frame_equal(original.loc[:"2020-09-30"], changed.loc[:"2020-09-30"])
    assert changed.relative_gain.iloc[-1] > original.relative_gain.iloc[-1]


def test_identical_indices_have_zero_relative_gain():
    _, price = pair()
    assert (relative_total_return_gain(price, price).relative_gain.dropna() == 0).all()


@pytest.mark.parametrize("value", [0.0, -1.0, float("inf")])
def test_bad_levels_rejected(value):
    total, price = pair()
    total.iloc[10] = value
    with pytest.raises(ValueError):
        relative_total_return_gain(total, price)


def test_calendar_and_rule_mismatch_rejected():
    total, price = pair()
    with pytest.raises(ValueError):
        relative_total_return_gain(total.iloc[:-1], price)
    with pytest.raises(ValueError):
        relative_total_return_gain(total, price, years=0)
    with pytest.raises(ValueError):
        relative_total_return_gain(total, price, lag=-1)
