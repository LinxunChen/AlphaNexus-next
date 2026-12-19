import numpy as np
import pytest

from investment_assistant.supported_ordinal_estimate import estimate, quantile


def run(history, query, years, *, mode='nearest_similarity_entry_year', probability=None, kind='conditional_relative_joint'):
    return estimate(history, query, entry_years=years,
        support=dict(mode=mode, prior_years=1., risk_quantile=probability),
        kind=kind, bandwidth=.5, penalty=4., width=.1)


def test_absolute_distance_controls_confidence_even_when_relative_weights_are_identical():
    h = np.array([[0., 0., .1, .1], [1., 0., .3, .2]])
    near = run(h, [0., 0.], ['2018', '2019'])
    far = run(h, [0., 2.], ['2018', '2019'])
    assert far['local_return'] == pytest.approx(near['local_return'])
    assert far['effective_n'] == pytest.approx(near['effective_n'])
    assert far['shrinkage'] / near['shrinkage'] == pytest.approx(np.exp(-8))
    assert abs(far['score'] - 5) < abs(near['score'] - 5)


def test_one_entry_year_does_not_become_many_independent_years_by_duplicate_rows():
    h = np.array([[0., .1, .1], [0., .3, .2]])
    a = run(h, [0.], ['2018', '2018'])
    b = run(np.tile(h, (12, 1)), [0.], ['2018'] * 24)
    assert a['year_effective_n'] == pytest.approx(1)
    assert b['year_effective_n'] == pytest.approx(1)
    assert a['shrinkage'] == pytest.approx(b['shrinkage'])
    c = run(h, [0.], ['2018', '2019'])
    assert c['year_effective_n'] == pytest.approx(2)
    assert c['shrinkage'] > a['shrinkage']


def test_quantile_stress_is_separate_from_predicted_mean():
    h = np.array([[0., .1, .01], [0., .2, .1], [1., .5, .8]])
    a = run(h, [0.], ['2017', '2018', '2019'])
    b = run(h, [0.], ['2017', '2018', '2019'], probability=.75)
    assert a['predicted_drawdown'] == b['predicted_drawdown']
    assert b['risk_statistic'] == 'empirical_upper_quantile'
    assert b['local_stress_drawdown'] == .1
    assert b['reference_stress_drawdown'] == .8
    assert a['score'] != b['score']
    assert quantile(np.array([.1, .1, .3]), np.array([.25, .25, .5]), .5) == .1


def test_seed_and_underflow_preserve_finite_neutral_score():
    seed = run(np.empty((0, 3)), [0.], [])
    assert seed['analytic_seed'] and seed['predicted_drawdown'] is None
    far = run(np.array([[0., .1, .1], [1., .2, .2]]), [100.], ['2018', '2019'])
    assert far['score'] == 5 and far['shrinkage'] == 0


@pytest.mark.parametrize('years, probability', [(['2018'], None), (['bad', '2019'], None), (['2018', '2019'], 1.)])
def test_invalid_support_inputs_rejected(years, probability):
    with pytest.raises(ValueError):
        run(np.array([[0., .1, .1], [1., .2, .2]]), [0.], years, probability=probability)
