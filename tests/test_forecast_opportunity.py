"""Independent arithmetic and adverse cases for the G-first evaluator."""
from copy import deepcopy

import numpy as np
import pandas as pd
import pytest

from investment_assistant import forecast_opportunity as g
from investment_assistant import forecast_research as f

RULES = dict(numeric_tolerance=1e-12, risk_tolerances={key: 0. for key in g.RISK_FIELDS},
             deletions=dict(influential_fraction=.05))
STANDARD = dict(opportunity_review=RULES, required_checks=dict(delta_at_least=.02),
                holding_presentation=dict(same_principal_example=100000))
SUPPORT = dict(zip(f.SUPPORT, [2, 12, 2, 2, 6], strict=True))
SELECTION = dict(reference_candidate='A', G_tolerance=.005, simplicity_order=['A', 'B'])


def cases(n=60):
    dates = pd.date_range('2014-01-01', periods=n, freq='MS')
    # Every calendar phase contains all three groups: no one year creates order.
    excess = np.resize(np.array([.04, .08, .12]), n)
    cash = np.linspace(.005, .025, n)
    total = excess+cash
    return pd.DataFrame(dict(signal_date=(dates-pd.Timedelta(days=1)).strftime('%Y-%m-%d'),
        entry_date=dates.strftime('%Y-%m-%d'),
        exit_date=(dates+pd.DateOffset(years=1)-pd.Timedelta(days=1)).strftime('%Y-%m-%d'),
        horizon=12, prediction=excess-.01, baseline_prediction=excess+.02,
        training_n=60, log_return=np.log1p(total), log_excess=np.log1p(total)-np.log1p(cash),
        entry_loss=-.02, drawdown=-.03))


def cell(name='A', frame=None, target=g.SIMPLE_TARGET):
    summary, frame = g.screen(cases() if frame is None else frame, SUPPORT, STANDARD, target)
    return dict(candidate_id=name, clock='c', scope='common', **summary, rows=frame.to_dict('records'))


def test_simple_cash_excess_G_and_J_independent_oracle():
    result = cell()
    assert result['group_means'] == pytest.approx(dict(low=.04, middle=.08, high=.12, all=.08))
    assert result['G'] == pytest.approx(.04)
    assert result['delta'] == pytest.approx(.08)
    assert result['adjacent_gaps'] == pytest.approx(dict(middle_minus_low=.04, high_minus_middle=.04))
    assert result['J'] == pytest.approx(.75)
    assert result['RMSE'] == pytest.approx(.01)
    assert result['baseline_RMSE'] == pytest.approx(.02)
    assert result['status'] == result['order_status'] == result['risk_status'] == 'passed'


def test_same_G_can_hide_middle_inversion_and_cannot_pass():
    frame = cases()
    frame['prediction'] = np.resize([.08, .04, .12], len(frame))
    result = cell(frame=frame)
    assert result['G'] == pytest.approx(.04)
    assert result['delta'] > .02
    assert result['adjacent_gaps']['middle_minus_low'] == pytest.approx(-.04)
    assert result['order_status'] == result['status'] == 'not_passed'


def test_log_mean_only_ranks_without_fake_simple_forecast_diagnostics():
    frame = cases()
    legacy = cell(frame=frame, target='annualized_log_cash_excess_return')
    assert legacy['G'] == pytest.approx(.04)
    assert legacy['status'] == 'passed'
    assert legacy['J'] is legacy['RMSE'] is legacy['baseline_RMSE'] is None
    assert legacy['prediction_diagnostic_status'] == 'not_available_target_mismatch'
    absent = cell(frame=frame.assign(prediction=np.nan), target=None)
    assert absent['status'] == 'insufficient' and absent['G'] is None


def test_zero_baseline_error_does_not_block_G_qualification():
    frame = cases()
    frame['baseline_prediction'] = g.simple_outcomes(frame).simple_excess
    result = cell(frame=frame)
    assert result['baseline_RMSE'] == 0 and result['J'] is None
    assert result['prediction_diagnostic_status'] == 'insufficient'
    assert result['status'] == 'passed'


def test_risk_missing_does_not_disappear_from_denominator():
    frame = cases()
    frame.loc[2, 'drawdown'] = np.nan
    result = cell(frame=frame)
    assert result['risk']['high']['mean_holding_drawdown'] is None
    assert result['risk_status'] == 'insufficient'
    assert result['status'] == 'insufficient'
    risky = cases()
    risky.loc[risky.prediction > .1, 'drawdown'] = -.5
    result = cell(frame=risky)
    assert result['risk_status'] == result['status'] == 'not_passed'


def test_principal_shortfall_is_unconditional_not_mean_loss_only():
    frame = cases().iloc[:3].copy()
    frame['log_return'] = np.log1p([-.2, .1, .3])
    result = g.risk_metrics(frame)
    assert result['principal_loss_frequency'] == pytest.approx(1/3)
    assert result['mean_principal_shortfall'] == pytest.approx(.2/3)


def test_same_group_calibration_improvement_does_not_create_G_upgrade():
    a = cell()
    frame = cases().assign(prediction=lambda frame: g.simple_outcomes(frame).simple_excess)
    b = cell('B', frame)
    b['robustness_status'] = 'stable'
    result = g.compare(b, a, SUPPORT, SELECTION, RULES)
    assert b['J'] > a['J']
    assert result['full']['G_gain'] == pytest.approx(0)
    assert result['opportunity_conclusion'] == 'tied'
    assert result['overall_conclusion'] == 'no_upgrade'
    assert result['robustness_conclusion'] == 'not_applicable_no_positive_advantage'


def test_more_accurate_numeric_prediction_can_select_worse_high_group():
    base = cases()
    ordinary = g.simple_outcomes(base).simple_excess
    a = cell(frame=base.assign(prediction=ordinary+10))
    bframe = base.assign(prediction=ordinary.copy())
    # Exchange just two adjacent boundary cases; B remains much more accurate.
    bframe.loc[[1, 2], 'prediction'] = bframe.loc[[2, 1], 'prediction'].to_numpy()
    b = cell('B', bframe)
    b['robustness_status'] = 'stable'
    result = g.compare(b, a, SUPPORT, SELECTION, RULES)
    assert b['J'] > a['J']
    assert result['full']['G_gain'] < 0
    assert result['overall_conclusion'] != 'upgrade_supported'


def test_deletion_fixed_groups_and_holding_year_overlap():
    original = cell()
    before = deepcopy(original)
    review = g._stress(g._frame(original), SUPPORT, RULES)
    assert review['robustness_status'] == 'stable'
    deletion = next(row for row in review['tests'] if row['test'] == 'holding_year:2016')
    removed = [row['signal_date'] for row in original['rows']
               if row['entry_date'] <= '2016-12-31' and row['exit_date'] >= '2016-01-01']
    assert deletion['removed'] == sorted(removed) and len(removed) > 12
    remaining = [row for row in original['rows'] if row['signal_date'] not in removed]
    high = [row['simple_excess'] for row in remaining if row['group'] == 'high']
    assert deletion['candidate']['G'] == pytest.approx(np.mean(high)-np.mean([row['simple_excess'] for row in remaining]))
    assert original == before
    assert {row['test'] for row in review['tests'] if row['test'].startswith('influential:')} == {
        'influential:G', 'influential:middle_minus_low', 'influential:high_minus_middle'}


def test_outlier_driven_high_group_advantage_is_labeled_dependent():
    frame = cases()
    total = np.resize([.04, .08, .06], len(frame))
    total[2] = 2.
    frame['log_return'] = np.log1p(total)
    frame['log_excess'] = frame.log_return
    result = cell(frame=frame)
    assert result['status'] == 'passed'
    review = g._stress(g._frame(result), SUPPORT, RULES)
    assert review['robustness_status'] == 'dependent'
    assert any(row['test'] == 'single:'+frame.signal_date.iloc[2] and
               'high_minus_middle_not_positive' in row['failures'] for row in review['tests'])


def test_insufficient_remaining_groups_are_not_skipped():
    result = cell()
    review = g._stress(g._frame(result), dict(SUPPORT, minimum_origins_per_group=20), RULES)
    assert review['robustness_status'] == 'insufficient'
    assert review['insufficient_tests']


def test_unsupported_negative_remainder_is_insufficient_not_certified_dependency():
    frame = cases()
    total = np.resize([.04, .08, .06], len(frame))
    total[2] = 2.
    frame['log_return'] = np.log1p(total)
    frame['log_excess'] = frame.log_return
    candidate = cell(frame=frame)
    strict_support = dict(SUPPORT, minimum_origins_per_group=20)
    for reference in (None, g._frame(candidate)):
        review = g._stress(g._frame(candidate), strict_support, RULES, reference)
        deletion = next(row for row in review['tests'] if row['test'] == 'single:'+frame.signal_date.iloc[2])
        assert deletion['candidate']['adjacent_gaps']['high_minus_middle'] < 0
        assert deletion['failures'] and not deletion['supported']
        assert deletion['status'] == review['robustness_status'] == 'insufficient'
        assert review['failed_tests'] == [] and review['insufficient_tests']


def test_comparison_rejects_mismatched_outcomes():
    a, b = cell(), cell('B')
    b['rows'][0]['log_return'] += .001
    with pytest.raises(ValueError, match='identical cohorts'):
        g.compare(b, a, SUPPORT, SELECTION, RULES)


def test_three_year_simple_excess_is_difference_of_cagrs_and_risk_full_horizon():
    frame = cases().iloc[:3].copy()
    frame['horizon'] = 36
    frame['log_return'] = np.log([.8, 1.3, 2.])/3
    frame['log_excess'] = frame.log_return-np.log(1.1)/3
    converted = g.simple_outcomes(frame)
    assert converted.simple_excess.to_numpy() == pytest.approx(np.array([.8, 1.3, 2.])**(1/3)-1.1**(1/3))
    assert g.risk_metrics(frame)['mean_principal_shortfall'] == pytest.approx(.2/3)


def test_frozen_budget_counts_every_evaluation_and_G_controls_ranking():
    a, b = cell(), cell('B', cases().assign(prediction=lambda frame: frame.prediction+.02))
    labels = cases()
    plan = dict(selection=SELECTION, scopes=dict(common=[labels.signal_date.min(), labels.signal_date.max()]),
                clocks=['c'], support=SUPPORT, budget=dict(max_stress_comparisons=10000))
    bundle = dict(candidates=[dict(id='A'), dict(id='B')])
    declared = g.validate(plan, bundle, labels, STANDARD)
    primary = dict(results=[a, b], eligible_ranking={'c': []})
    review = g.evaluate(primary, plan, STANDARD)
    assert review['stress_comparisons'] == declared['stress_comparisons']
    assert primary['eligible_ranking']['c'] == ['A', 'B']
    assert review['upgrade_ranking']['c'] == []
    with pytest.raises(ValueError, match='budget exceeded'):
        g.validate(dict(plan, budget=dict(max_stress_comparisons=0)), bundle, labels, STANDARD)


def test_consistent_economic_gain_with_order_and_risk_can_upgrade():
    labels = cases()
    excess = np.resize(np.array([0., .04, .08, .12, .16, .20]), len(labels))
    labels['log_return'] = np.log1p(excess+.01)
    labels['log_excess'] = labels.log_return-np.log1p(.01)
    labels['prediction'] = excess
    a_frame = labels.copy()
    a_frame['prediction'] = np.where(excess == .12, .16, np.where(excess == .16, .12, excess))
    a, b = cell('A', a_frame), cell('B', labels)
    plan = dict(selection=SELECTION, scopes=dict(common=[labels.signal_date.min(), labels.signal_date.max()]),
                clocks=['c'], support=SUPPORT, budget=dict(max_stress_comparisons=10000))
    primary = dict(results=[a, b], eligible_ranking={'c': []})
    review = g.evaluate(primary, plan, STANDARD)
    pair = review['results'][0]
    assert pair['full']['G_gain'] == pytest.approx(.02)
    assert pair['robustness_conclusion'] == 'stable'
    assert pair['overall_conclusion'] == 'upgrade_supported'
    assert review['upgrade_ranking']['c'] == ['B']
    assert primary['eligible_ranking']['c'][0] == 'B'


def test_same_score_three_year_does_not_borrow_three_year_predictions():
    one = cell()
    one.update(pending_n=11, excluded_origins=[])
    three = deepcopy(one)
    for row in three['rows']:
        row['prediction'] = None
        row['horizon'] = 36
    primary = dict(results=[one], auxiliary_evaluations={'36': dict(results=[three])})
    result = g.same_score_holding(primary, SUPPORT, STANDARD)['results'][0]
    assert result['G'] == pytest.approx(.04)
    assert result['missing_prediction_n'] == 0
    assert result['J'] is None and result['prediction_diagnostic_status'] == 'not_applicable_cross_horizon'
    assert all(row['baseline_prediction'] is None for row in result['rows'])
    one['rows'][0]['prediction'] = None
    result = g.same_score_holding(primary, SUPPORT, STANDARD)['results'][0]
    assert result['missing_prediction_n'] == 1 and result['direction'] == 'insufficient'


def test_positive_gain_but_only_stress_support_missing_is_insufficient():
    labels = cases()
    excess = np.resize(np.array([0., .04, .08, .12, .16, .20]), len(labels))
    labels['log_return'] = np.log1p(excess+.01)
    labels['log_excess'] = labels.log_return-np.log1p(.01)
    labels['prediction'] = excess
    a_frame = labels.copy()
    a_frame['prediction'] = np.where(excess == .12, .16, np.where(excess == .16, .12, excess))
    a, b = cell('A', a_frame), cell('B', labels)
    strict = dict(SUPPORT, minimum_origins_per_group=20)
    b['robustness_status'] = 'insufficient'
    pair = g.compare(b, a, strict, SELECTION, RULES)
    assert pair['opportunity_conclusion'] == 'improved'
    assert pair['risk_conclusion'] == 'passed'
    assert pair['robustness_conclusion'] == pair['overall_conclusion'] == 'insufficient'


def test_negative_full_G_gain_is_not_called_advantage_dependence():
    a = cell()
    altered = cases()
    altered.loc[[1, 2], 'prediction'] = altered.loc[[2, 1], 'prediction'].to_numpy()
    b = cell('B', altered)
    b['robustness_status'] = 'stable'
    pair = g.compare(b, a, SUPPORT, SELECTION, RULES)
    assert pair['full']['G_gain'] < 0
    assert pair['robustness_conclusion'] == 'not_applicable_no_positive_advantage'
    assert not pair['positive_advantage_established']
