import numpy as np
import pandas as pd
import pytest

from investment_assistant.rolling_forecasts import fit_scalar, generate, predict_scalar


def fixture():
    dates = pd.date_range('2000-01-31', periods=100, freq='ME').strftime('%Y-%m-%d').tolist()
    labels = pd.DataFrame(dict(signal_date=dates, exit_date=dates[12:] + [None]*12,
                               log_excess=list(np.linspace(-.2, .3, 88)) + [None]*12))
    features = pd.DataFrame({'x': np.sin(np.arange(100)/7)}, index=dates)
    return dates, labels, features


def run(dates, labels, features):
    return generate(features, labels, dates[40:70], dates,
                    [dict(id='X', feature='x', ridge=1.)], clock='nominal', horizon=12,
                    minimum_training=20, max_fits=30)


def test_scalar_matches_independent_ridge_normal_equation():
    x = np.arange(40, dtype=float)
    y = .1 + .02*x + np.sin(x)*.1
    model = fit_scalar(x, y)
    z = (x-x.mean())/x.std()
    design = np.column_stack([np.ones(len(x)), z])
    coefficients = np.linalg.solve(design.T@design + np.diag([0, len(x)]), design.T@y)
    assert predict_scalar(model, 45.) == pytest.approx(coefficients@[1, (45-x.mean())/x.std()])
    assert fit_scalar(x, -y)['slope'] == 0
    assert predict_scalar(fit_scalar(np.ones(40), y), 2.) == pytest.approx(y.mean())


def test_future_features_and_unmatured_labels_cannot_change_prefix():
    dates, labels, features = fixture()
    rows, _ = run(dates, labels, features)
    altered_y, altered_x = labels.copy(), features.copy()
    at = dates[55]
    altered_y.loc[altered_y.exit_date.isna() | (altered_y.exit_date > at), 'log_excess'] = 99.
    altered_x.loc[altered_x.index > at, 'x'] = -999.
    other, _ = run(dates, altered_y, altered_x)
    assert [r for r in rows if r['signal_date'] <= at] == [r for r in other if r['signal_date'] <= at]
    for r in rows:
        trained = labels.set_index('signal_date').loc[r['training_signal_dates']]
        assert (trained.exit_date <= r['predicted_at']).all()
        mature = labels.loc[labels.exit_date.notna() & (labels.exit_date <= r['predicted_at'])]
        assert r['baseline_prediction'] == pytest.approx(mature.log_excess.mean())


def test_missing_feature_uses_declared_baseline_and_budget_rejects():
    dates, labels, features = fixture()
    features.loc[dates[42], 'x'] = np.nan
    rows, audits = run(dates, labels, features)
    assert rows[2]['prediction'] == rows[2]['baseline_prediction']
    assert audits[2]['reason'] == 'missing_feature_baseline_fallback'
    with pytest.raises(ValueError, match='budget'):
        generate(features, labels, dates[40:70], dates, [dict(id='X', feature='x', ridge=1.)],
                 clock='nominal', horizon=12, minimum_training=20, max_fits=29)


def test_short_training_stays_missing_and_duplicate_identity_rejected():
    dates, labels, features = fixture()
    candidates = [dict(id='X', feature='x', ridge=1.)]
    rows, _ = generate(features, labels, dates[:20], dates, candidates,
                       clock='nominal', horizon=36, max_fits=20)
    assert all(r['prediction'] is None for r in rows)
    with pytest.raises(ValueError, match='unique candidates'):
        generate(features, labels, dates[:20], dates, candidates*2,
                 clock='nominal', horizon=12, max_fits=40)
