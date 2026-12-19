import numpy as np
import pandas as pd
import pytest

from investment_assistant.research_history import (
    complete_difference_feature,
    extend_aligned_series,
    rebase_frozen_forecasts,
)


def example():
    calendar = pd.bdate_range('2020-01-01', periods=20)
    raw = pd.Series(np.arange(20.)/10, index=calendar.strftime('%Y-%m-%d'))
    existing = pd.Series([.2, .3], index=calendar[4:6].strftime('%Y-%m-%d'))
    aligned = extend_aligned_series(raw, calendar, existing, lag=2, carry=5)
    return calendar, raw, aligned


def test_extension_fills_early_gaps_keeps_existing_bits_and_source_clock():
    calendar, raw, aligned = example()
    assert aligned.value.iloc[:2].isna().all()
    assert aligned.source_date.iloc[5] == calendar[3].strftime('%Y-%m-%d')
    old = (-aligned.value.diff(3)/100).rename_axis('signal_date')
    old.iloc[:10] = np.nan
    result, dates = complete_difference_feature(old, aligned, calendar, periods=3, sign=-1, unit_scale=100)
    assert result.iloc[:5].isna().all() and result.iloc[5:10].notna().all()
    np.testing.assert_array_equal(old.iloc[10:], result.iloc[10:])
    assert dates.current_source.iloc[5] == calendar[3].strftime('%Y-%m-%d')
    raw.iloc[15:] = 999
    changed = extend_aligned_series(raw, calendar, pd.Series(dtype=float), lag=2, carry=5)
    pd.testing.assert_frame_equal(changed.iloc[:15], aligned.iloc[:15])


def test_overlap_or_feature_revision_is_rejected():
    calendar, raw, aligned = example()
    with pytest.raises(ValueError, match='aligned observations'):
        extend_aligned_series(raw, calendar, pd.Series([9.], index=[str(calendar[5].date())]), lag=2, carry=5)
    old = -aligned.value.diff(3)/100
    old.iloc[10] += .001
    with pytest.raises(ValueError, match='existing feature'):
        complete_difference_feature(old, aligned, calendar, periods=3, sign=-1, unit_scale=100)


def test_common_benchmark_extension_changes_only_baseline_and_uses_mature_labels():
    labels = pd.DataFrame(dict(signal_date=['2008-01-31', '2011-01-31', '2020-01-31'],
        exit_date=['2009-01-30', '2012-01-31', '2021-01-29'], log_excess=[-.3, .1, .9]))
    rows = [dict(candidate_id='OLD', clock='c', horizon_months=12, signal_date='2017-03-31',
        predicted_at='2017-03-31', prediction=.12, baseline_prediction=.1, training_signal_dates=['2011-01-31'])]
    before = [dict(r) for r in rows]
    output, evidence = rebase_frozen_forecasts(rows, {12: labels}, labels.signal_date.tolist())
    assert output[0]['baseline_prediction'] == pytest.approx(-.1)
    assert {k:v for k,v in output[0].items() if k!='baseline_prediction'} == {k:v for k,v in rows[0].items() if k!='baseline_prediction'}
    assert rows == before and evidence['predictions_changed'] == 0
    labels.loc[2, 'log_excess'] = -999
    assert rebase_frozen_forecasts(rows, {12: labels}, labels.signal_date.tolist())[0] == output
