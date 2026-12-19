"""Paired iteration claims must survive frozen-group influence/holding checks."""
from copy import deepcopy
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from investment_assistant import forecast_comparison as c
from investment_assistant import forecast_research as f
from investment_assistant import score_research_workflow as w

RULES = w.read(Path(__file__).resolve().parents[1]/'research/contracts/score-review-standard-v5.json')['comparison_review']
SUPPORT = dict(zip(f.SUPPORT, [2, 12, 2, 2, 6], strict=True))
SELECTION = dict(J_tolerance=.005)


def cells(n=60):
    rng = np.random.default_rng(25)
    entry = pd.date_range('2016-01-01', periods=n, freq='MS')
    target = rng.uniform(.02, .3, n)
    frame = pd.DataFrame(dict(signal_date=(entry-pd.Timedelta(days=1)).strftime('%Y-%m-%d'),
        entry_date=entry.strftime('%Y-%m-%d'), exit_date=(entry+pd.DateOffset(years=1)-pd.Timedelta(days=1)).strftime('%Y-%m-%d'),
        log_excess=target, log_return=target+.01, baseline_prediction=0., training_n=60))
    result = []
    for name, error in [('A', .04), ('B', .01)]:
        full = frame.assign(prediction=target-error)
        summary, full = f.screen(full, SUPPORT)
        result.append(dict(candidate_id=name, clock='c', scope='common', **summary, rows=full.to_dict('records')))
    return result


def review(a, b):
    return c.compare(b, a, SUPPORT, SELECTION, RULES, 100000)


def test_better_calibration_same_groups_is_prediction_only_and_preserves_inputs():
    a, b = cells()
    before = deepcopy([a, b])
    result = review(a, b)
    assert result['prediction_conclusion'] == 'improved'
    assert result['investment_conclusion'] == 'unchanged'
    assert result['robustness_conclusion'] == 'passed'
    assert result['overall_conclusion'] == 'prediction_only'
    assert result['full']['high_group_unchanged']
    assert [a, b] == before


def test_single_winning_case_cannot_grant_overall_upgrade():
    a, b = cells()
    frame = pd.DataFrame(a['rows'])
    frame.loc[0, ['log_excess', 'log_return', 'prediction']] = [.8, .81, .1]
    aa, fa = f.screen(frame, SUPPORT)
    fb = frame.copy()
    fb.loc[0, 'prediction'] = .79
    bb, fb = f.screen(fb, SUPPORT)
    a.update(**aa, rows=fa.to_dict('records'))
    b.update(**bb, rows=fb.to_dict('records'))
    result = review(a, b)
    assert result['prediction_conclusion'] == 'improved'
    assert result['robustness_conclusion'] == 'not_passed'
    assert result['overall_conclusion'] == 'no_robust_upgrade'
    single = next(r for r in result['tests'] if r['test'] == 'single:'+frame.loc[0, 'signal_date'])
    assert abs(single['J_gain']) < 1e-12


def test_consistent_prediction_and_return_gain_can_pass_all_three_reviews():
    a, b = cells()
    frame = pd.DataFrame(a['rows'])
    rank = frame.log_excess.rank(method='first')
    frame['prediction'] = np.where(rank <= 20, .02, np.where(rank <= 40, .2, .1))
    aa, fa = f.screen(frame, SUPPORT)
    a.update(**aa, rows=fa.to_dict('records'))
    result = review(a, b)
    assert result['prediction_conclusion'] == 'improved'
    assert result['investment_conclusion'] == 'supported'
    assert result['robustness_conclusion'] == 'passed'
    assert result['overall_conclusion'] == 'overall_upgrade_supported'


def test_holding_year_removes_cross_year_origins_and_keeps_original_groups():
    a, b = cells()
    result = review(a, b)
    deleted = next(r for r in result['tests'] if r['test'] == 'holding_year:2018')
    expected = [r['signal_date'] for r in b['rows'] if r['entry_date'] <= '2018-12-31' and r['exit_date'] >= '2018-01-01']
    assert deleted['removed'] == sorted(expected) and len(expected) > 12
    remaining = [r for r in b['rows'] if r['signal_date'] not in expected]
    high = [r['log_excess'] for r in remaining if r['group'] == 'high']
    low = [r['log_excess'] for r in remaining if r['group'] == 'low']
    assert deleted['candidate']['delta'] == pytest.approx(np.mean(high)-np.mean(low))


def test_influential_fraction_uses_pair_gap_not_candidate_own_error():
    a, b = cells()
    result = review(a, b)
    singles = [r for r in result['tests'] if r['test'].startswith('single:')]
    for metric in ['J', 'delta']:
        key = metric+'_gain'
        expected = sorted(singles, key=lambda r: (-abs(result['full'][key]-r[key]), r['removed'][0]))[:3]
        joint = next(r for r in result['tests'] if r['test'] == 'influential:'+metric)
        assert joint['removed'] == sorted(r['removed'][0] for r in expected)


def test_missing_prediction_or_zero_baseline_retains_insufficiency():
    a, b = cells()
    b['rows'][0]['prediction'] = None
    result = review(a, b)
    assert result['full']['candidate']['n'] == 60 and result['prediction_conclusion'] == 'insufficient'
    assert result['overall_conclusion'] == 'insufficient'
    a, b = cells()
    for cell in [a, b]:
        for row in cell['rows']:
            row['baseline_prediction'] = row['log_excess']
    result = review(a, b)
    assert result['full']['J_gain'] is None
    assert result['robustness_conclusion'] == 'insufficient'


def test_insufficient_remaining_support_is_never_skipped():
    a, b = cells(12)
    result = review(a, b)
    empty = next(r for r in result['tests'] if r['candidate']['n'] == 0)
    assert empty['status'] == 'insufficient'
    assert empty['test'] in result['insufficient_tests']
    assert result['robustness_conclusion'] != 'passed'


def test_mean_only_gain_is_limited_typical_improvement_supported_risk_tradeoff():
    a, _ = cells()
    base = c.snapshot(pd.DataFrame(a['rows']), SUPPORT, 100000)
    improved = deepcopy(base)
    improved['high']['mean_terminal'] += 1000
    assert c.investment(improved, base, RULES, 100000)['status'] == 'limited'
    improved['high']['median_terminal'] += 100
    assert c.investment(improved, base, RULES, 100000)['status'] == 'supported'
    improved['high']['principal_loss'] += .05
    assert c.investment(improved, base, RULES, 100000)['status'] == 'tradeoff'


def test_pair_cohort_mismatch_rejected():
    a, b = cells()
    b['rows'][0]['baseline_prediction'] += .001
    with pytest.raises(ValueError, match='identical cohorts'):
        review(a, b)


def test_pending_nan_or_null_labels_never_enter_matured_comparison():
    a, b = cells()
    expected = review(a, b)
    for missing in [None, float('nan')]:
        extended = deepcopy([a, b])
        for cell in extended:
            cell['rows'].append(dict(cell['rows'][-1], signal_date='2026-08-31', entry_date='2026-09-01',
                exit_date=None, log_excess=missing, log_return=missing, group=None))
        assert review(*extended) == expected


def test_registration_requires_comparator_and_complete_deletion_budget():
    a, b = cells()
    labels = pd.DataFrame(a['rows'])
    plan = dict(selection={}, scopes={'common': [labels.signal_date.min(), labels.signal_date.max()]}, clocks=['c'], budget={})
    bundle = dict(candidates=[dict(id='A'), dict(id='B')])
    rules = dict(comparison_review=RULES)
    with pytest.raises(ValueError, match='reference_candidate'):
        c.validate(plan, bundle, labels, rules)
    plan['selection']['reference_candidate'] = 'A'
    with pytest.raises(ValueError, match='budget exceeded'):
        c.validate(plan, bundle, labels, rules)
    plan['budget']['max_stress_comparisons'] = 100
    result = c.validate(plan, bundle, labels, rules)
    assert result['stress_comparisons'] == 60+2+6
