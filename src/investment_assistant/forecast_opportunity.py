"""G-first evaluation of immutable forecasts, with separate evidence strength.

No fitting or score calibration is performed here. A legacy log-mean prediction
can rank cases, but cannot masquerade as a simple-return mean prediction.
"""
import math
from pathlib import Path

import numpy as np
import pandas as pd

from . import forecast_research as f
from .frozen_signal_review import ORDINAL_TARGET

VERSION = 'score-review-standard-v6-20261025'
SIMPLE_TARGET = 'annualized_simple_cash_excess_return'

RISK_FIELDS = ('principal_loss_frequency', 'mean_principal_shortfall', 'mean_holding_drawdown')
GAP_FIELDS = ('middle_minus_low', 'high_minus_middle')


def enabled(plan):
    return Path(plan.get('evaluation_standard', '')).name == 'score-review-standard-v6.json'


def simple_outcomes(frame):
    """Difference of annualized simple total and matched cash returns.

For twelve months this is the ordinary holding-return difference. For thirty-six
months it is the difference of the two CAGRs, not their log-return difference.
"""
    frame = frame.copy()
    frame['simple_excess'] = np.expm1(frame.log_return) - np.expm1(frame.log_return-frame.log_excess)
    return frame


def _finite(series):
    values = pd.to_numeric(series, errors='coerce').to_numpy(dtype=float)
    return bool(len(values) and np.isfinite(values).all())


def _mean(series):
    return float(series.mean()) if _finite(series) else None


def _horizon(frame):
    values = frame['horizon'].dropna().unique() if 'horizon' in frame else []
    if len(values) > 1:
        raise ValueError('opportunity cell mixes holding horizons')
    return int(values[0]) if len(values) else 12


def support_checks(frame, support, deletion=False):
    complete = bool(len(frame)) and all(_finite(frame[k]) for k in ('simple_excess', 'prediction'))
    applies=frame.get('training_applicable',pd.Series(True,index=frame.index)).fillna(True)
    minimum_group = support.get('minimum_origins_per_group_after_each_deletion', support[f.SUPPORT[2]]) if deletion else support[f.SUPPORT[2]]
    if type(minimum_group) is not int or minimum_group < 1:
        raise ValueError('positive explicit per-group support required')
    return dict(complete=complete,
                training=bool(len(frame) and ((frame.training_n >= support[f.SUPPORT[0]]) | ~applies.astype(bool)).all()),
                origins=len(frame) >= support[f.SUPPORT[4] if deletion else f.SUPPORT[1]],
                groups=all(int((frame.group == g).sum()) >= minimum_group for g in f.GROUPS),
                entry_years=bool(len(frame)) if deletion else bool(len(frame) and
                    frame.entry_date.str[:4].nunique() >= support[f.SUPPORT[3]]))


def risk_metrics(frame):
    result: dict[str, float | None] = {k: None for k in RISK_FIELDS}
    if not _finite(frame.log_return):
        return result
    total = np.expm1(frame.log_return * _horizon(frame)/12)
    if not np.isfinite(total).all():
        return result
    result.update(principal_loss_frequency=float((total < 0).mean()),
                  mean_principal_shortfall=float(np.maximum(-total, 0).mean()))
    if 'drawdown' in frame and _finite(frame.drawdown) and frame.drawdown.between(-1, 0).all():
        result['mean_holding_drawdown'] = float((-frame.drawdown).mean())
    return result


def risk_compare(candidate, reference, rules):
    differences = {k: None if candidate[k] is None or reference[k] is None else candidate[k]-reference[k]
                   for k in RISK_FIELDS}
    failures = [k for k, v in differences.items() if v is not None and
                v > rules['risk_tolerances'][k] + rules['numeric_tolerance']]
    missing = [k for k, v in differences.items() if v is None]
    return dict(status='not_passed' if failures else 'insufficient' if missing else 'passed',
                differences=differences, failures=failures, missing=missing)


def snapshot(frame, support, rules, *, deletion=False):
    means = {g: _mean(frame.loc[frame.group == g, 'simple_excess']) for g in f.GROUPS}
    means['all'] = _mean(frame.simple_excess)
    def difference(a, b):
        return None if means[a] is None or means[b] is None else means[a]-means[b]
    gaps = dict(middle_minus_low=difference('middle', 'low'), high_minus_middle=difference('high', 'middle'))
    counts = {g: int((frame.group == g).sum()) for g in f.GROUPS}
    checks = support_checks(frame, support, deletion)
    eps = rules['numeric_tolerance']
    order = ('insufficient' if any(v is None for v in gaps.values()) else
             'passed' if all(v > eps for v in gaps.values()) else 'not_passed')
    high_risk, all_risk = risk_metrics(frame.loc[frame.group == 'high']), risk_metrics(frame)
    risk = risk_compare(high_risk, all_risk, rules)
    risk.update(high=high_risk, all=all_risk)
    return dict(n=len(frame), valid_n=int(frame.simple_excess.notna().sum()),
                G=difference('high', 'all'), delta=difference('high', 'low'),
                group_means=means, adjacent_gaps=gaps, group_counts=counts,
                support=checks, sufficient=all(checks.values()), order_status=order,
                risk=risk, risk_status=risk['status'])


def prediction_diagnostics(frame, prediction_target):
    result: dict[str, float | None] = dict(J=None, RMSE=None, baseline_RMSE=None)
    if prediction_target==ORDINAL_TARGET:
        return dict(**result,prediction_diagnostic_status='not_applicable_ordinal_score')
    if prediction_target != SIMPLE_TARGET:
        return dict(**result, prediction_diagnostic_status='insufficient' if prediction_target is None
                    else 'not_available_target_mismatch')
    if not all(k in frame and _finite(frame[k]) for k in ('simple_excess', 'prediction', 'baseline_prediction')):
        return dict(**result, prediction_diagnostic_status='insufficient')
    mse = float(np.mean((frame.simple_excess-frame.prediction)**2))
    base_mse = float(np.mean((frame.simple_excess-frame.baseline_prediction)**2))
    result.update(RMSE=math.sqrt(mse), baseline_RMSE=math.sqrt(base_mse),
                  J=1-mse/base_mse if base_mse > 0 else None)
    return dict(**result, prediction_diagnostic_status='available' if base_mse > 0 else 'insufficient')


def screen(frame, support, standard, prediction_target=SIMPLE_TARGET):
    frame = simple_outcomes(frame)
    frame['group'] = f.groups(frame.prediction)
    rules = standard['opportunity_review']
    full = snapshot(frame, support, rules)
    full.update(prediction_diagnostics(frame, prediction_target))
    failures, missing = [], []
    eps = rules['numeric_tolerance']
    for key, value in [('G', full['G']), ('high_cash_excess', full['group_means']['high'])]:
        if value is None:
            missing.append(key)
        elif value <= eps:
            failures.append(key+'_not_positive')
    if full['delta'] is None:
        missing.append('delta')
    elif full['delta'] + eps < standard['required_checks']['delta_at_least']:
        failures.append('delta_below_minimum')
    for key in ('order_status', 'risk_status'):
        if full[key] == 'not_passed':
            failures.append(key)
        elif full[key] == 'insufficient':
            missing.append(key)
    missing += ['support_'+k for k, value in full['support'].items() if not value]
    deletions = []
    for year in sorted(frame.entry_date.str[:4].unique()):
        remainder = frame.loc[frame.entry_date.str[:4] != year]
        item = snapshot(remainder, support, rules, deletion=True)
        item.update(prediction_diagnostics(remainder, prediction_target))
        deletions.append(dict(deleted_entry_year=year, **item))
    minimum = min((r['delta'] for r in deletions), default=None) if all(r['delta'] is not None for r in deletions) else None
    full.update(status='not_passed' if failures else 'insufficient' if missing else 'passed',
                failures=failures, missing_requirements=missing, leave_entry_year=deletions,
                min_leave_year_J=None, min_leave_year_delta=minimum,
                prediction_target=prediction_target)
    if 'training_applicable' in frame and not frame.training_applicable.any():
        full['training_support_status']='not_applicable_fixed_formula'
    return full, frame


def _frame(cell):
    columns = ['signal_date', 'entry_date', 'exit_date', 'prediction', 'baseline_prediction',
               'log_excess', 'log_return', 'group', 'training_n', 'drawdown', 'horizon']
    frame = pd.DataFrame([r for r in cell['rows'] if r.get('included_in_evaluation', True)
                          and pd.notna(r['log_excess'])])
    if frame.empty:
        frame = pd.DataFrame(columns=columns)
    return simple_outcomes(frame).sort_values('signal_date').reset_index(drop=True)


def calendar_years(frame):
    if frame.empty:
        return []
    return list(range(int(frame.entry_date.min()[:4]), int(frame.exit_date.max()[:4])+1))


def required_budget(plan, bundle, labels):
    base = labels.loc[labels.signal_date.between(*plan['scopes']['common']) & labels.log_excess.notna()]
    count, candidates = 0, len(bundle['candidates'])
    for clock in plan['clocks']:
        frame = base if 'evaluation_signal_dates' not in plan else base.loc[
            base.signal_date.isin(plan['evaluation_signal_dates'][clock])]
        tests = len(frame)+3+frame.entry_date.str[:4].nunique()+len(calendar_years(frame))
        count += candidates*tests + (candidates-1)*(tests+1)
    return int(count)


def validate(plan, bundle, labels, standard):
    selection = plan['selection']
    ids = [c['id'] for c in bundle['candidates']]
    if selection.get('reference_candidate') not in ids:
        raise ValueError('v6 requires a predeclared reference_candidate')
    tolerance = selection.get('G_tolerance')
    if type(tolerance) not in (int, float) or not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError('v6 requires finite nonnegative G_tolerance')
    rules = standard['opportunity_review']
    eps = rules['numeric_tolerance']
    if type(eps) not in (int, float) or not math.isfinite(eps) or eps < 0:
        raise ValueError('v6 requires finite nonnegative numeric tolerance')
    if rules['deletions']['influential_fraction'] != .05:
        raise ValueError('v6 requires the shared influential-case fraction')
    if set(rules['risk_tolerances']) != set(RISK_FIELDS) or any(
            type(v) not in (int, float) or not math.isfinite(v) or v < 0
            for v in rules['risk_tolerances'].values()):
        raise ValueError('v6 requires explicit finite risk tolerances')
    cases = required_budget(plan, bundle, labels)
    budget = plan['budget'].get('max_stress_comparisons')
    if type(budget) is not int or budget < cases:
        raise ValueError(f'v6 stress comparison budget exceeded: need {cases}')
    return dict(reference_candidate=selection['reference_candidate'], stress_comparisons=cases, new_fits=0)


def _positive_checks(snap, eps):
    values = dict(G=snap['G'], high_cash_excess=snap['group_means']['high'], **snap['adjacent_gaps'])
    failures = [key+'_not_positive' for key, value in values.items() if value is not None and value <= eps]
    missing = [key for key, value in values.items() if value is None]
    if not snap['sufficient']:
        missing.append('remaining_support')
    return failures, missing


def _stress(frame, support, rules, reference=None):
    """Delete matching dates and retain the original group membership."""
    base = snapshot(frame, support, rules)
    ref_base = snapshot(reference, support, rules) if reference is not None else None
    eps, tests = rules['numeric_tolerance'], []

    def gap(a, b):
        return None if a['G'] is None or b['G'] is None else a['G']-b['G']

    def deletion(name, removed, unavailable=False):
        part = frame.loc[~frame.signal_date.isin(removed)]
        candidate = snapshot(part, support, rules, deletion=True)
        failures, missing = _positive_checks(candidate, eps)
        supported = candidate['sufficient']
        row = dict(test=name, removed=sorted(removed), candidate=candidate)
        if reference is not None:
            other = snapshot(reference.loc[~reference.signal_date.isin(removed)], support, rules, deletion=True)
            row.update(reference=other, G_gain=gap(candidate, other),
                       risk_comparison=risk_compare(candidate['risk']['high'], other['risk']['high'], rules))
            if not other['sufficient']:
                missing.append('reference_remaining_support')
            supported = supported and other['sufficient']
            if row['G_gain'] is None:
                missing.append('G_gain')
            elif row['G_gain'] <= eps:
                failures.append('G_gain_not_positive')
        if unavailable:
            missing.append('influence_not_computable')
        # Keep observed reversals visible, but an unsupported remainder cannot
        # establish dependency. It is still required evidence, never a pass.
        row.update(failures=failures, missing=missing, supported=supported,
                   status='dependent' if failures and supported else 'insufficient' if missing else 'stable')
        tests.append(row)
        return row

    singles = [deletion('single:'+day, [day]) for day in frame.signal_date]
    count = max(1, math.floor(len(frame)*rules['deletions']['influential_fraction']))
    measures = ['G', *GAP_FIELDS] + (['G_gain'] if reference is not None else [])
    for measure in measures:
        def value(item, *, measure=measure):
            if measure == 'G_gain':
                return item['G_gain']
            cell = item['candidate']
            return cell['G'] if measure == 'G' else cell['adjacent_gaps'][measure]
        full_value = (gap(base, ref_base) if measure == 'G_gain' else
                      base['G'] if measure == 'G' else base['adjacent_gaps'][measure])
        available = full_value is not None and bool(singles) and all(value(row) is not None for row in singles)
        ordered = sorted(singles, key=lambda row: (-abs(full_value-value(row)), row['removed'][0])) if available else []
        deletion('influential:'+measure, [row['removed'][0] for row in ordered[:count]], not available)
    for year in sorted(frame.entry_date.str[:4].unique()):
        deletion('entry_year:'+str(year), frame.loc[frame.entry_date.str[:4] == year, 'signal_date'].tolist())
    for year in calendar_years(frame):
        mask = (frame.entry_date <= f'{year}-12-31') & (frame.exit_date >= f'{year}-01-01')
        deletion('holding_year:'+str(year), frame.loc[mask, 'signal_date'].tolist())
    failures = [r['test'] for r in tests if r['status'] == 'dependent']
    missing = [r['test'] for r in tests if r['status'] == 'insufficient']
    key = 'G_gain' if reference is not None else 'G'
    get = (lambda r: r['G_gain']) if reference is not None else (lambda r: r['candidate']['G'])
    weakest = min((r for r in tests if get(r) is not None), key=get, default=None)
    return dict(robustness_status='dependent' if failures else 'insufficient' if missing or not tests else 'stable',
                **{'min_stress_'+key: get(weakest) if weakest is not None else None},
                weakest_test=None if weakest is None else weakest['test'],
                failed_tests=failures, insufficient_tests=missing, tests=tests)


def compare(candidate_cell, reference_cell, support, selection, rules):
    candidate, reference = _frame(candidate_cell), _frame(reference_cell)
    identity = ['signal_date', 'entry_date', 'exit_date', 'log_excess', 'log_return']
    if not candidate[identity].equals(reference[identity]):
        raise ValueError('G comparison requires identical cohorts and holding outcomes')
    if int((candidate.group == 'high').sum()) != int((reference.group == 'high').sum()):
        # Ties are never forcibly split merely to make coverage equal.
        coverage_equal = False
    else:
        coverage_equal = True
    a, b = snapshot(candidate, support, rules), snapshot(reference, support, rules)
    gain = None if a['G'] is None or b['G'] is None else a['G']-b['G']
    eps, tol = rules['numeric_tolerance'], selection['G_tolerance']
    opportunity = ('insufficient' if gain is None or not a['sufficient'] or not b['sufficient'] or not coverage_equal
                   else 'improved' if gain > tol+eps else 'worse' if gain < -tol-eps else 'tied')
    risk = risk_compare(a['risk']['high'], b['risk']['high'], rules)
    stress = _stress(candidate, support, rules, reference)
    if opportunity == 'insufficient' or candidate_cell['status'] == 'insufficient' or risk['status'] == 'insufficient':
        overall = 'insufficient'
    elif (opportunity == 'improved' and candidate_cell['status'] == 'passed' and risk['status'] == 'passed'
          and candidate_cell.get('robustness_status') != 'dependent' and stress['robustness_status'] != 'dependent'
          and 'insufficient' in (candidate_cell.get('robustness_status'), stress['robustness_status'])):
        overall = 'insufficient'
    elif (opportunity == 'improved' and candidate_cell['status'] == 'passed' and
          candidate_cell.get('robustness_status') == 'stable' and risk['status'] == 'passed' and
          stress['robustness_status'] == 'stable'):
        overall = 'upgrade_supported'
    else:
        overall = 'no_upgrade'
    return dict(candidate_id=candidate_cell['candidate_id'], reference_id=reference_cell['candidate_id'],
                clock=candidate_cell['clock'], scope='common', horizon_months=12,
                full=dict(candidate=a, reference=b, G_gain=gain, risk_comparison=risk,
                          coverage_equal=coverage_equal),
                opportunity_conclusion=opportunity, risk_conclusion=risk['status'],
                robustness_conclusion=('not_applicable_no_positive_advantage' if gain is not None and gain <= eps
                                       else stress['robustness_status']),
                stress_status=stress['robustness_status'],
                positive_advantage_established=gain is not None and gain > eps,
                overall_conclusion=overall,
                **{k: v for k, v in stress.items() if k != 'robustness_status'})


def _rank(cells, selection):
    remaining, ordered = list(cells), []
    while remaining:
        best = max(row['G'] for row in remaining)
        tied = [row for row in remaining if best-row['G'] <= selection['G_tolerance']]
        tied.sort(key=lambda row: selection['simplicity_order'].index(row['candidate_id']))
        ordered += [row['candidate_id'] for row in tied]
        selected = {row['candidate_id'] for row in tied}
        remaining = [row for row in remaining if row['candidate_id'] not in selected]
    return ordered


def evaluate(primary, plan, standard):
    rules, reference_id = standard['opportunity_review'], plan['selection']['reference_candidate']
    candidates, pairs, upgrades, used = [], [], {}, 0
    for clock in plan['clocks']:
        cells = [cell for cell in primary['results'] if cell['scope'] == 'common' and cell['clock'] == clock]
        reference = next(cell for cell in cells if cell['candidate_id'] == reference_id)
        for cell in cells:
            review = _stress(_frame(cell), plan['support'], rules)
            candidates.append(dict(candidate_id=cell['candidate_id'], clock=clock, scope='common', **review))
            cell['robustness_status'] = review['robustness_status']
            used += len(review['tests'])
        current = [compare(cell, reference, plan['support'], plan['selection'], rules)
                   for cell in cells if cell['candidate_id'] != reference_id]
        pairs += current
        used += sum(len(pair['tests']) for pair in current)
        # Different realized coverage due to ties is descriptive, not a fair
        # head-to-head ranking at the declared fixed screening proportion.
        coverage = reference['group_counts']['high']
        eligible = [cell for cell in cells if cell['status'] == 'passed' and
                    cell['robustness_status'] == 'stable' and cell['group_counts']['high'] == coverage]
        primary['eligible_ranking'][clock] = _rank(eligible, plan['selection'])
        upgraded = {pair['candidate_id'] for pair in current if pair['overall_conclusion'] == 'upgrade_supported'}
        upgrades[clock] = [name for name in primary['eligible_ranking'][clock] if name in upgraded]
    if used > plan['budget']['max_stress_comparisons']:
        raise ValueError('G stress comparison budget exceeded')
    return dict(reference_candidate=reference_id, primary_horizon_months=12, results=pairs,
                candidate_reviews=candidates, upgrade_ranking=upgrades, stress_comparisons=used,
                new_fits=0, independent_evidence='unverified', strategy='not_evaluated')


def same_score_holding(primary, support, standard):
    """Use annual ranks on independently mature three-year holding outcomes."""
    secondary = {(r['candidate_id'], r['clock'], r['scope']): r
                 for r in primary['auxiliary_evaluations']['36']['results']}
    cells = []
    for annual in primary['results']:
        key = (annual['candidate_id'], annual['clock'], annual['scope'])
        future = secondary[key]
        predictions = {row['signal_date']: row for row in annual['rows'] if row.get('included_in_evaluation', True)}
        records = []
        for outcome in future['rows']:
            if not outcome.get('included_in_evaluation', True) or pd.isna(outcome['log_excess']):
                continue
            source = predictions.get(outcome['signal_date'], {})
            if source and source['entry_date'] != outcome['entry_date']:
                raise ValueError('same-score three-year entry dates differ')
            records.append({**outcome, 'prediction': source.get('prediction'),
                            'baseline_prediction': None,
                            'training_n': source.get('training_n'), 'horizon': 36,
                            **({'training_applicable':source['training_applicable']} if 'training_applicable' in source else {})})
        columns = ['signal_date', 'entry_date', 'exit_date', 'prediction', 'training_n', 'baseline_prediction',
                   'log_excess', 'log_return', 'entry_loss', 'drawdown', 'horizon']
        frame = pd.DataFrame(records) if records else pd.DataFrame(columns=columns)
        for name in ('prediction', 'training_n', 'log_excess', 'log_return'):
            frame[name] = pd.to_numeric(frame[name], errors='raise')
        summary, frame = screen(frame, support, standard, prediction_target='annual_score_three_year_diagnostic')
        direction = ('insufficient' if not summary['sufficient'] or summary['G'] is None else
                     'positive' if summary['G'] > standard['opportunity_review']['numeric_tolerance'] else 'non_positive')
        summary.update(J=None, RMSE=None, baseline_RMSE=None, prediction_diagnostic_status='not_applicable_cross_horizon')
        principal = standard['holding_presentation']['same_principal_example']
        cells.append(dict(candidate_id=key[0], clock=key[1], scope=key[2], **summary,
                          missing_prediction_n=int(frame.prediction.isna().sum()), pending_n=future['pending_n'],
                          excluded_origins=future['excluded_origins'], direction=direction,
                          holding={g: f.holding(frame.loc[frame.group == g], 36, principal) for g in f.GROUPS}
                                  | {'all': f.holding(frame, 36, principal)}, rows=frame.to_dict('records')))
    return dict(ranking_horizon_months=12, outcome_horizon_months=36,
                grouping='same_annual_prediction_rank_on_independently_mature_36m_cohort',
                return_unit='annualized_simple_cash_excess_return', affects_selection=False,
                cross_horizon_J='not_applicable', results=cells)
