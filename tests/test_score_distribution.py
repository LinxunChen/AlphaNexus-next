import numpy as np
import pandas as pd
import pytest

from investment_assistant import score_distribution as d
from investment_assistant.market_clock import sessions


def test_uniform_cdf_distance_is_a_statistic_including_tie_jumps():
    rules = d.policy()
    values = np.arange(.5, 10, 1)
    assert abs(d._shape(values, rules)['uniform_cdf_distance']-.05) < 1e-12
    assert d._shape(np.full(100, 5.), rules)['uniform_cdf_distance'] == .5


def test_sliding_window_finds_cross_bin_clusters_and_includes_both_ends():
    values = np.array([0., 2., 3.1, 3.9, 4., 4.9, 8., 10.])
    actual = d._shape(values, d.policy())
    brute = max(sum(a <= v <= a+2 for v in values) for a in [0., 8., *values[values <= 8]])/len(values)
    assert actual['maximum_sliding_interval_mass'] == brute == .5
    left, right = actual['most_crowded_interval']
    assert right-left == 2 and sum(left <= v <= right for v in values) == 4


def test_near_saturation_cannot_hide_by_avoiding_exact_zero_and_ten():
    actual = d._shape(np.r_[np.full(50, .01), np.full(50, 9.99)], d.policy())
    assert actual['exact_endpoint_mass'] == 0
    assert actual['near_endpoint_mass'] == 1
    assert actual['near_lower_mass'] == actual['near_upper_mass'] == .5
    assert actual['longest_near_lower_run'] == actual['longest_near_upper_run'] == 50


def test_each_fixed_bin_has_both_a_lower_and_an_upper_bound():
    dates = sessions('2014-01-02', '2019-12-31', 'US')
    scores = .6+(np.arange(len(dates))+.5)/len(dates)*8.8
    frame = pd.DataFrame(dict(date=dates, score=scores))
    passed = d.review(frame, market='US', start=dates[0], end=dates[-1])
    assert passed['status'] == 'passed'
    assert len(passed['complete_calendar_years']) == 6
    assert passed['annual_uniformity_required'] is False
    assert passed['annual']['2014']['fixed_bin_masses'][0] > .9
    assert any(x['complete_calendar_window'] for x in passed['rolling_12_month'].values())
    frame['score'] = 2+scores*.6
    failed = d.review(frame, market='US', start=dates[0], end=dates[-1])
    assert failed['checks']['all_fixed_bins'] == 'not_passed'
    assert failed['full_period']['fixed_bin_counts'][0] == failed['full_period']['fixed_bin_counts'][-1] == 0


def test_support_uses_complete_native_calendar_years_and_missing_days_block():
    dates = sessions('2017-03-01', '2020-02-28', 'CN')
    frame = pd.DataFrame(dict(date=dates, score=(np.arange(len(dates))+.5)/len(dates)*10))
    actual = d.review(frame, market='CN', start=dates[0], end=dates[-1])
    assert actual['complete_calendar_years'] == ['2018', '2019']
    assert actual['status'] == 'insufficient'
    with pytest.raises(ValueError, match='native session'):
        d.review(frame.drop(index=10), market='CN', start=dates[0], end=dates[-1])


@pytest.mark.parametrize('value', [np.nan, -0.1, 10.01])
def test_invalid_scores_are_rejected_not_trimmed(value):
    dates = sessions('2019-01-02', '2019-01-10', 'US')
    frame = pd.DataFrame(dict(date=dates, score=np.full(len(dates), 5.)))
    frame.loc[0, 'score'] = value
    with pytest.raises(ValueError):
        d.review(frame, market='US', start=dates[0], end=dates[-1])


@pytest.mark.parametrize(('low_n', 'high_n', 'status'), [(60, 60, 'passed'), (61, 60, 'not_passed'), (76, 40, 'not_passed')])
def test_approved_combined_endpoint_boundary_does_not_relax_each_side(low_n, high_n, status):
    dates = sessions('2014-01-02', '2019-12-31', 'US')[:1000]
    values = np.r_[np.full(low_n, .49), np.linspace(.51, 9.49, 1000-low_n-high_n), np.full(high_n, 9.51)]
    actual = d.review(pd.DataFrame(dict(date=dates, score=values)), market='US', start=dates[0], end=dates[-1])
    assert actual['standard_id'] == 'score-distribution-v3'
    assert actual['checks']['near_endpoints'] == status
    if low_n == high_n == 60:
        assert actual['status'] == 'passed'
        assert actual['full_period']['near_endpoint_mass'] == .12
    if low_n == 76:
        assert actual['full_period']['near_endpoint_mass'] < .12
        assert actual['full_period']['near_lower_mass'] > .075


def test_ideal_equal_spacing_passes_without_an_endpoint_margin_false_rejection():
    dates = sessions('2014-01-02', '2016-12-31', 'US')
    values = 10*(np.arange(len(dates))+.5)/len(dates)
    actual = d.review(pd.DataFrame(dict(date=dates, score=values)), market='US', start=dates[0], end=dates[-1])
    assert actual['status'] == 'passed'
    assert actual['complete_calendar_years'] == ['2014', '2015', '2016']
    assert actual['full_period']['near_endpoint_mass'] > .1
    assert all(v == 'passed' for k, v in actual['checks'].items() if k != 'complete_year_support')


def test_span_reference_is_diagnostic_and_cannot_change_qualification(monkeypatch):
    dates = sessions('2014-01-02', '2019-12-31', 'US')[:1000]
    frame = pd.DataFrame(dict(date=dates, score=np.linspace(.6, 9.4, len(dates))))
    rules = d.policy()
    rules['p95_p05_diagnostic_reference'] = 10.
    monkeypatch.setattr(d, 'policy', lambda: rules)
    actual = d.review(frame, market='US', start=dates[0], end=dates[-1])
    assert actual['status'] == 'passed'
    assert 'central_span' not in actual['checks']
    assert actual['diagnostics']['central_span']['qualification_gate'] is False
    assert actual['diagnostics']['central_span']['reference_met'] is False
