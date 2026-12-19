import numpy as np
import pandas as pd
import pytest

from investment_assistant.causal_percentiles import cheap_percentile


def test_full_span_excludes_current_and_preserves_missing_inputs():
    x = pd.Series([np.nan, np.nan, 10.0, 20.0, 30.0, 40.0, 25.0, np.nan, 5.0, 50.0])
    q = cheap_percentile(x, window=4, minimum_fraction=0.75)
    assert q.iloc[:6].isna().all()
    assert q.iloc[6] == 0.5 and np.isnan(q.iloc[7])
    assert q.iloc[8] == 1 and q.iloc[9] == 0
    assert cheap_percentile(pd.Series([5.0] * 8), window=4).iloc[4:].eq(0.5).all()


def test_percentile_prefix_cannot_see_future_and_sparse_history_is_rejected():
    x = pd.Series(np.arange(30, dtype=float))
    other = x.copy()
    other.iloc[20:] = -999.0
    a = cheap_percentile(x, window=5)
    b = cheap_percentile(other, window=5)
    pd.testing.assert_series_equal(a.iloc[:20], b.iloc[:20])
    pd.testing.assert_series_equal(a.iloc[:20], cheap_percentile(x.iloc[:20], window=5))
    sparse = pd.Series([1.0, np.nan, np.nan, 2.0, 3.0, 4.0, 5.0])
    assert np.isnan(cheap_percentile(sparse, window=4).iloc[4])
    with pytest.raises(ValueError):
        cheap_percentile(x, window=0)
