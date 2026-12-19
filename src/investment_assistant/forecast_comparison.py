"""Versioned paired forecast/holding/stability review; no fitting or new scores."""
import math

import numpy as np
import pandas as pd

from . import forecast_research as f

VERSION = 'score-review-standard-v5-20261025'


def calendar_years(frame):
    if frame.empty:
        return []
    return list(range(int(frame.entry_date.min()[:4]), int(frame.exit_date.max()[:4])+1))


def required_budget(plan, bundle, labels):
    ids = [c['id'] for c in bundle['candidates']]
    frame = labels.loc[labels.signal_date.between(*plan['scopes']['common']) & labels.log_excess.notna()]
    if 'evaluation_signal_dates' in plan:
        sizes = []
        for clock in plan['clocks']:
            part = frame.loc[frame.signal_date.isin(plan['evaluation_signal_dates'][clock])]
            sizes.append(len(part)+2+len(calendar_years(part)))
    else:
        sizes = [len(frame)+2+len(calendar_years(frame))]*len(plan['clocks'])
    return (len(ids)-1)*sum(sizes)


def validate(plan, bundle, labels, rules):
    """Predeclare the comparator and count every deletion before evaluation."""
    ids = [c['id'] for c in bundle['candidates']]
    if plan['selection'].get('reference_candidate') not in ids:
        raise ValueError('v5 requires a predeclared reference_candidate algorithm')
    cases = required_budget(plan, bundle, labels)
    budget = plan['budget'].get('max_stress_comparisons')
    if type(budget) is not int or budget < cases:
        raise ValueError(f'v5 stress comparison budget exceeded: need {cases}')
    if rules['comparison_review']['deletions']['influential_fraction'] != .05:
        raise ValueError('v5 must use the shared influential-case rule')
    return dict(reference_candidate=plan['selection']['reference_candidate'],
                stress_comparisons=cases, new_fits=0)


def _frame(cell):
    frame = pd.DataFrame([r for r in cell['rows'] if r.get('included_in_evaluation', True)
                          and pd.notna(r['log_excess'])])
    if frame.empty:
        return pd.DataFrame(columns=['signal_date', 'entry_date', 'exit_date', 'prediction',
                                     'baseline_prediction', 'log_excess', 'log_return', 'group', 'training_n'])
    return frame.sort_values('signal_date').reset_index(drop=True)


def snapshot(frame, support, principal, *, deletion=False):
    """Delegate predictive arithmetic/support to the existing common kernel."""
    result = f.metrics(frame)
    result['support'] = f.support_checks(frame, support, deletion=deletion)
    result['sufficient'] = all(result['support'].values())
    result['group_counts'] = {g: int((frame.group == g).sum()) for g in f.GROUPS}
    high = frame.loc[frame.group == 'high']
    complete = len(high) > 0 and high[['log_return', 'log_excess']].notna().all().all()
    wealth = principal*np.exp(high.log_return)  # This module evaluates only the annual decision.
    result['high'] = dict(n=len(high),
        mean_terminal=float(wealth.mean()) if complete else None,
        median_terminal=float(wealth.median()) if complete else None,
        beat_cash=float((high.log_excess > 0).mean()) if complete else None,
        principal_loss=float((high.log_return < 0).mean()) if complete else None)
    return result


def investment(candidate, reference, rules, principal):
    """Consistent observed return improvement is separate from calibration gain."""
    if not candidate['sufficient'] or not reference['sufficient']:
        return dict(status='insufficient', differences={})
    differences = {k: candidate['high'][k]-reference['high'][k]
                   for k in ('mean_terminal', 'median_terminal', 'beat_cash', 'principal_loss')}
    differences['delta'] = candidate['delta']-reference['delta']
    eps = rules['numeric_tolerance']
    money = rules['amount_tolerance_per_principal']*principal
    oriented = dict(differences, principal_loss=-differences['principal_loss'])
    signs = {k: 0 if abs(v) <= (money if k.endswith('_terminal') else eps) else 1 if v > 0 else -1
             for k, v in oriented.items()}
    if all(v == 0 for v in signs.values()):
        status = 'unchanged'
    elif all(v <= 0 for v in signs.values()):
        status = 'not_improved'
    elif any(v < 0 for v in signs.values()):
        status = 'tradeoff'
    elif signs['median_terminal'] > 0 or signs['beat_cash'] > 0:
        status = 'supported'
    else:
        status = 'limited'  # Only mean wealth / mean gap / loss count improved.
    return dict(status=status, differences=differences, signs=signs)


def _gap(candidate, reference, key):
    return None if candidate[key] is None or reference[key] is None else candidate[key]-reference[key]


def compare(candidate_cell, reference_cell, support, selection, rules, principal):
    candidate, reference = _frame(candidate_cell), _frame(reference_cell)
    identity = ['signal_date', 'entry_date', 'exit_date', 'log_excess', 'log_return', 'baseline_prediction']
    if not candidate[identity].equals(reference[identity]):
        raise ValueError('paired review requires identical cohorts, labels and baselines')
    a = snapshot(candidate, support, principal)
    b = snapshot(reference, support, principal)
    eps, tolerance = rules['numeric_tolerance'], selection['J_tolerance']
    gain = _gap(a, b, 'J')
    if gain is None or not a['sufficient'] or not b['sufficient']:
        prediction = 'insufficient'
    elif candidate_cell['status'] != 'passed':
        prediction = 'not_qualified'
    elif gain > tolerance+eps:
        prediction = 'improved'
    elif gain < -tolerance-eps:
        prediction = 'worse'
    else:
        prediction = 'tied'
    returns = investment(a, b, rules, principal)
    original_high = set(reference.loc[reference.group == 'high', 'signal_date'])
    new_high = set(candidate.loc[candidate.group == 'high', 'signal_date'])
    full = dict(candidate=a, reference=b, J_gain=gain, delta_gain=_gap(a, b, 'delta'), investment=returns,
                high_group_overlap=len(original_high & new_high), high_group_unchanged=original_high == new_high,
                high_group_added=sorted(new_high-original_high), high_group_removed=sorted(original_high-new_high))
    tests = []

    def deletion(name, removed, unavailable=False):
        remaining = ~candidate.signal_date.isin(removed)
        ca = snapshot(candidate.loc[remaining], support, principal, deletion=True)
        rb = snapshot(reference.loc[remaining], support, principal, deletion=True)
        row = dict(test=name, removed=sorted(removed), candidate=ca, reference=rb,
                   J_gain=_gap(ca, rb, 'J'), delta_gain=_gap(ca, rb, 'delta'),
                   investment=investment(ca, rb, rules, principal), failures=[], missing=[])
        if unavailable:
            row['missing'].append('influence_not_computable')
        if not ca['sufficient'] or not rb['sufficient']:
            row['missing'].append('remaining_support')
        if row['J_gain'] is None:
            row['missing'].append('J_gain')
        elif row['J_gain'] <= tolerance+eps:
            row['failures'].append('J_advantage_not_above_materiality')
        for key in ('J', 'delta'):
            if ca[key] is None:
                row['missing'].append('candidate_'+key)
            elif ca[key] <= eps:
                row['failures'].append('candidate_'+key+'_not_positive')
        if returns['status'] == 'supported' and row['investment']['status'] != 'supported':
            if row['investment']['status'] == 'insufficient':
                row['missing'].append('return_comparison')
            else:
                row['failures'].append('return_improvement_not_stable')
        row['status'] = 'not_passed' if row['failures'] else 'insufficient' if row['missing'] else 'passed'
        tests.append(row)
        return row

    singles = [deletion('single:'+day, [day]) for day in candidate.signal_date]
    count = max(1, math.floor(len(candidate)*rules['deletions']['influential_fraction']))
    for key in ('J', 'delta'):
        base_gap = full[key+'_gain']
        available = base_gap is not None and all(r[key+'_gain'] is not None for r in singles)
        ordered = sorted(singles, key=lambda r: (-abs(base_gap-r[key+'_gain']), r['removed'][0])) if available else []
        removed = [r['removed'][0] for r in ordered[:count]]
        deletion('influential:'+key, removed, unavailable=not available)
    for year in calendar_years(candidate):
        mask = (candidate.entry_date <= f'{year}-12-31') & (candidate.exit_date >= f'{year}-01-01')
        deletion('holding_year:'+str(year), candidate.loc[mask, 'signal_date'].tolist())
    failures = [r['test'] for r in tests if r['failures']]
    missing = [r['test'] for r in tests if r['missing']]
    worst = min((r for r in tests if r['J_gain'] is not None), key=lambda r: r['J_gain'], default=None)
    robustness = 'not_passed' if failures else 'insufficient' if missing or not tests else 'passed'
    if prediction == 'insufficient':
        overall = 'insufficient'
    elif prediction != 'improved':
        overall = 'no_prediction_upgrade'
    elif robustness != 'passed':
        overall = 'no_robust_upgrade'
    elif returns['status'] == 'supported':
        overall = 'overall_upgrade_supported'
    elif returns['status'] == 'insufficient':
        overall = 'insufficient'
    elif returns['status'] in ('tradeoff', 'not_improved'):
        overall = 'prediction_return_tradeoff'
    else:
        overall = 'prediction_only'
    return dict(candidate_id=candidate_cell['candidate_id'], reference_id=reference_cell['candidate_id'],
                clock=candidate_cell['clock'], horizon_months=12, scope='common', full=full,
                prediction_conclusion=prediction, investment_conclusion=returns['status'],
                robustness_conclusion=robustness, overall_conclusion=overall,
                min_stress_J_gain=None if worst is None else worst['J_gain'],
                weakest_test=None if worst is None else worst['test'],
                failed_tests=failures, insufficient_tests=missing, tests=tests)


def evaluate(primary, plan, standard):
    reference_id = plan['selection']['reference_candidate']
    rules = standard['comparison_review']
    comparisons, upgrade_ranking = [], {}
    for clock in plan['clocks']:
        cells = [c for c in primary['results'] if c['scope'] == 'common' and c['clock'] == clock]
        reference = next(c for c in cells if c['candidate_id'] == reference_id)
        current = [compare(c, reference, plan['support'], plan['selection'], rules, primary['principal'])
                   for c in cells if c['candidate_id'] != reference_id]
        comparisons += current
        accepted = {r['candidate_id'] for r in current if r['overall_conclusion'] == 'overall_upgrade_supported'}
        upgrade_ranking[clock] = [cid for cid in primary['eligible_ranking'][clock] if cid in accepted]
    used = sum(len(r['tests']) for r in comparisons)
    if used > plan['budget']['max_stress_comparisons']:
        raise ValueError('stress comparison budget exceeded')
    return dict(reference_candidate=reference_id, primary_horizon_months=12, results=comparisons,
                upgrade_ranking=upgrade_ranking, stress_comparisons=used, new_fits=0,
                selection_ranking_is_prediction_only=True, independent_evidence='unverified')
