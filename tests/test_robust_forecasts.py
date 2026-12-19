import numpy as np
import pandas as pd
import pytest

from investment_assistant.forecast_score_probe import power_score
from investment_assistant.linear_forecasts import fit_linear, generate_linear, predict_linear
from investment_assistant.robust_forecasts import fit_huber


def test_huber_all_inliers_matches_ridge_and_handles_collinear_constant():
    rng = np.random.default_rng(123)
    x = rng.normal(size=(70, 1))
    x = np.column_stack([x, x, np.ones(70)])
    y = .1+.02*x[:, 0]+rng.normal(0, .01, 70)
    huber = fit_huber(x, y, ridge=.25, loss=dict(kind='huber', strength=1e5))
    ordinary = fit_linear(x, y, ridge=.25)
    np.testing.assert_allclose(predict_linear(huber, x), predict_linear(ordinary, x), atol=1e-10)
    assert huber['downweighted'] == 0


def test_huber_reduces_a_response_outlier_influence_and_jointly_fits_intercept():
    rng = np.random.default_rng(999)
    x = rng.normal(size=(80, 2))
    y = .08+.03*x[:, 0]+rng.normal(0, .01, 80)
    contaminated = y.copy()
    contaminated[0] += 3
    robust = fit_huber(x, contaminated, ridge=.25, loss=dict(kind='huber', strength=1.35))
    ordinary = fit_linear(x, contaminated, ridge=.25)
    clean = fit_linear(x, y, ridge=.25)
    assert np.mean((predict_linear(robust, x)-predict_linear(clean, x))**2) < np.mean((predict_linear(ordinary, x)-predict_linear(clean, x))**2)
    assert abs(robust['mean']-robust['training_mean']) > .01
    assert robust['kkt'] < 1e-11 and min(robust['coefficient']) >= 0
    assert robust['downweighted'] > 0


def test_fixed_huber_is_causal_and_never_retrains_on_future_labels():
    days = pd.date_range('2000-01-31', periods=12, freq='ME').strftime('%Y-%m-%d').tolist()
    frame = pd.DataFrame({'x': np.arange(12.)}, index=days)
    labels = pd.DataFrame(dict(signal_date=days, exit_date=days[1:]+[None], log_excess=np.arange(12.)/100))
    c = [dict(id='H', features=['x'], ridge=.25, training_loss=dict(kind='huber', strength=1.35))]
    rows, _, fitted = generate_linear(frame, labels, days, days, c, clock='c', horizon=12, minimum_training=4, max_fits=1)
    changed = labels.copy()
    changed.loc[5:, 'log_excess'] = 100
    other, _, again = generate_linear(frame, changed, days, days, c, clock='c', horizon=12, minimum_training=4, max_fits=1)
    assert fitted == again
    assert [r['prediction'] for r in rows] == [r['prediction'] for r in other]
    prefix, _, _ = generate_linear(frame, labels, days[:8], days, c, clock='c', horizon=12, minimum_training=4, max_fits=1)
    assert prefix == rows[:8]
    assert fitted['H']['training_dates'] == days[:4]


@pytest.mark.parametrize('strength', [0, -1, float('nan')])
def test_invalid_huber_strength_rejected(strength):
    with pytest.raises(ValueError):
        fit_huber([[0], [1]], [0., 1.], ridge=.25, loss=dict(kind='huber', strength=strength))


def test_power_score_mean_target_under_skew_and_squared_limit():
    # Median 0, mean .1. The mean must minimize the expected candidate score.
    y = np.array([0.]*9+[1.])
    grid = np.linspace(-.1, .3, 401)
    losses = np.array([power_score(y, p).mean() for p in grid])
    assert abs(grid[losses.argmin()]-y.mean()) < 1e-12
    np.testing.assert_allclose(power_score(y, .2, power=2), (y-.2)**2, atol=1e-14)
    np.testing.assert_array_equal(power_score(y, y), np.zeros(10))
    assert power_score(10., 0.)/power_score(1., 0.) < 100
    assert power_score(0., 1000.) > power_score(0., 100.)
