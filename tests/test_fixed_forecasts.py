from copy import deepcopy

import numpy as np
import pandas as pd
import pytest

from investment_assistant.fixed_forecasts import fit_fixed, generate_fixed


@pytest.mark.parametrize('mode', ['level', 'within_year'])
def test_fixed_coefficient_matches_independent_moments_and_never_reverses(mode):
    x = np.array([1., 2., 4., 8., 11., 13.])
    y = np.array([.02, .03, .07, .11, .17, .21])
    years = np.array([2000]*3 + [2001]*3)
    model = fit_fixed(x, y, years, mode=mode)
    groups = [list(range(6))] if mode == 'level' else [[0, 1, 2], [3, 4, 5]]
    numerator = denominator = 0.
    for group in groups:
        mean_x = sum(x[i] for i in group) / len(group)
        mean_y = sum(y[i] for i in group) / len(group)
        numerator += sum((x[i]-mean_x)*(y[i]-mean_y) for i in group)
        denominator += sum((x[i]-mean_x)**2 for i in group)
    assert model['beta'] == pytest.approx(max(0, numerator/denominator)/2)
    assert model['ordering'] == 'strictly_increasing'
    forecast = model['mean'] + model['beta']*(np.array([-100., 2., 200.])-model['center'])
    assert (np.diff(forecast) > 0).all()
    constant = fit_fixed(x, -y, years, mode=mode)
    assert constant['beta'] == 0 and constant['ordering'].startswith('constant_')


def fixture():
    dates = pd.date_range('2000-01-31', periods=100, freq='ME').strftime('%Y-%m-%d').tolist()
    labels = pd.DataFrame(dict(signal_date=dates, entry_date=dates,
                              exit_date=dates[12:]+[None]*12,
                              log_excess=list(np.linspace(-.2, .3, 88))+[None]*12))
    features = pd.DataFrame({'x': np.arange(100, dtype=float)}, index=dates)
    candidates = [dict(id='X', feature='x', mode='within_year', ridge=1.)]
    return dates, labels, features, candidates


def test_future_changes_leave_calibration_and_prediction_prefix_unchanged():
    dates, labels, features, candidates = fixture()
    args = dict(clock='nominal', horizon=12, minimum_training=20, max_fits=1)
    rows, audits, models = generate_fixed(features, labels, dates, dates, candidates, **args)
    modified = deepcopy(labels)
    at = models['X']['calibration_date']
    modified.loc[modified.exit_date.isna() | (modified.exit_date > at), 'log_excess'] = 99.
    other, _, copied = generate_fixed(features, modified, dates, dates, candidates, **args)
    assert copied == models
    assert [r['prediction'] for r in rows] == [r['prediction'] for r in other]
    assert len({tuple(r['training_signal_dates']) for r in rows if r['prediction'] is not None}) == 1
    assert all(a['training_last_exit'] <= a['calibration_date'] for a in audits if a['calibration_date'])
    short_rows, _, short_model = generate_fixed(features.iloc[:55], labels.iloc[:55], dates[:55], dates[:55], candidates, **args)
    assert short_rows == rows[:55] and short_model == models


def test_missing_feature_does_not_refit_and_budget_rejects_before_fitting():
    dates, labels, features, candidates = fixture()
    args = dict(clock='nominal', horizon=12, minimum_training=20, max_fits=1)
    _, _, initial = generate_fixed(features, labels, dates, dates, candidates, **args)
    features.at[dates[60], 'x'] = np.nan
    rows, audits, models = generate_fixed(features, labels, dates, dates, candidates, **args)
    assert models == initial
    assert rows[60]['prediction'] == rows[60]['baseline_prediction']
    assert audits[60]['reason'] == 'missing_feature_baseline_fallback'
    with pytest.raises(ValueError, match='budget'):
        generate_fixed(features, labels, dates, dates, candidates, **dict(args, max_fits=0))
