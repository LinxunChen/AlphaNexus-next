import numpy as np
import pandas as pd
import pytest

from investment_assistant.earnings_support_features import earnings_support


def levels():
    return pd.DataFrame(
        {"pe_ttm.mcw": [10.0, 5.0, 8.0, 12.0], "pb.mcw": [1.0, 1.0, 1.2, 1.2], "dyr.mcw": [0.04, 0.06, 0.05, 0.04]},
        index=pd.bdate_range("2020-01-02", periods=4),
    )


def test_ratios_remove_common_price_component_and_keep_economic_distinction():
    first = levels()
    changed = first.copy()
    changed["pe_ttm.mcw"] *= 2
    changed["pb.mcw"] *= 2
    changed["dyr.mcw"] /= 2
    a, b = earnings_support(first, lag=0), earnings_support(changed, lag=0)
    np.testing.assert_allclose(a.expected_burden, b.expected_burden)
    np.testing.assert_allclose(a.earnings_to_book, b.earnings_to_book)
    np.testing.assert_allclose(a.retention, b.retention)
    np.testing.assert_allclose(a.earnings_yield / 2, b.earnings_yield)
    assert not np.allclose(a.earnings, b.earnings)


def test_source_computation_then_delay_and_no_fill():
    x = levels()
    raw = earnings_support(x, lag=0)
    delayed = earnings_support(x, lag=2)
    pd.testing.assert_frame_equal(delayed, raw.shift(2))
    assert delayed.iloc[:2].isna().all().all()
    x.iloc[1, 0] = np.nan
    assert earnings_support(x, lag=0).iloc[1].isna().all()


def test_direction_retention_bounds_and_fixed_reference():
    x = levels()
    value = earnings_support(x, lag=0)
    assert value.earnings.iloc[0] == 5
    assert value.earnings.iloc[1] > value.earnings.iloc[0]
    x.loc[x.index[0], "dyr.mcw"] = 0.2
    assert earnings_support(x, lag=0).retention.iloc[0] == 0


def test_future_change_leaves_past_identical():
    x = levels()
    a = earnings_support(x, lag=0)
    x.iloc[-1, 0] = 20
    b = earnings_support(x, lag=0)
    pd.testing.assert_frame_equal(a.iloc[:-1], b.iloc[:-1])
    assert a.earnings.iloc[-1] != b.earnings.iloc[-1]


def test_unrelated_missing_field_does_not_erase_available_ratios():
    x = levels()
    x.iloc[0, 1] = np.nan
    x.iloc[1, 2] = np.nan
    value = earnings_support(x, lag=0)
    assert pd.isna(value.earnings_to_book.iloc[0])
    assert pd.notna(value.earnings.iloc[0]) and pd.notna(value.retention.iloc[0])
    assert pd.isna(value.retention.iloc[1])
    assert pd.notna(value.earnings.iloc[1]) and pd.notna(value.earnings_to_book.iloc[1])


@pytest.mark.parametrize("bad", [0.0, -1.0, float("inf")])
def test_invalid_denominators_rejected(bad):
    x = levels()
    x.iloc[0, 0] = bad
    with pytest.raises(ValueError):
        earnings_support(x)


def test_invalid_clock_and_duplicate_calendar_rejected():
    with pytest.raises(ValueError):
        earnings_support(levels(), lag=-1)
    x = levels()
    with pytest.raises(ValueError):
        earnings_support(pd.concat([x, x]))
