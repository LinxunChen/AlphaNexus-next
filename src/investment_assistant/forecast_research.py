"""Shared v2 evaluation of imported, immutable forecasts; never fits a model."""
from pathlib import Path

import numpy as np
import pandas as pd

VERSION = 'score-review-standard-v2-20261024'
ANNUAL_VERSION = 'score-review-standard-v3-20261024'
FINAL_VERSION = 'score-review-standard-v4-20261024'
COMPARISON_VERSION = 'score-review-standard-v5-20261025'
OPPORTUNITY_VERSION = 'score-review-standard-v6-20261025'
GROUPS = ('low', 'middle', 'high')
SUPPORT = ('minimum_mature_training_origins', 'minimum_common_evaluation_origins',
           'minimum_origins_per_group', 'minimum_entry_year_coverage',
           'minimum_remaining_support_after_each_deletion')


def enabled(plan):
    return Path(plan.get('evaluation_standard', '')).name in (
        'score-review-standard-v2.json', 'score-review-standard-v3.json', 'score-review-standard-v4.json', 'score-review-standard-v5.json', 'score-review-standard-v6.json')


def annual(plan):
    return Path(plan.get('evaluation_standard', '')).name in ('score-review-standard-v3.json', 'score-review-standard-v4.json', 'score-review-standard-v5.json', 'score-review-standard-v6.json')


def finalized(plan):
    return Path(plan.get('evaluation_standard', '')).name in ('score-review-standard-v4.json', 'score-review-standard-v5.json', 'score-review-standard-v6.json')


def paired_review(plan):
    return Path(plan.get('evaluation_standard', '')).name == 'score-review-standard-v5.json'


def opportunity(plan):
    return Path(plan.get('evaluation_standard', '')).name == 'score-review-standard-v6.json'


def candidate_forecast_spec(bundle, horizon, candidate_id, default=None):
    """Keep legacy ranking signals distinct from new ordinary-return means."""
    return bundle.get('candidate_forecast_contracts', {}).get(candidate_id, {}).get(str(horizon), default)


def validate(plan, bundle, rows, labels, sources, training_labels=None):
    """Reject malformed evidence/leakage, retain missing forecasts as insufficient."""
    from . import long_horizon_research as lh
    from . import score_research_workflow as w
    standard = lh._resolve(plan['evaluation_standard'])
    method = plan.get('research_method', {})
    method_path = lh._resolve(method.get('path', ''))
    is_annual = annual(plan)
    version = OPPORTUNITY_VERSION if opportunity(plan) else COMPARISON_VERSION if paired_review(plan) else FINAL_VERSION if finalized(plan) else ANNUAL_VERSION if is_annual else VERSION
    expected = 'score-review-standard-v6.json' if opportunity(plan) else 'score-review-standard-v5.json' if paired_review(plan) else 'score-review-standard-v4.json' if finalized(plan) else 'score-review-standard-v3.json' if is_annual else 'score-review-standard-v2.json'
    if (standard != lh.ROOT / 'research/contracts' / expected
            or w.read(standard)['version'] != version or method.get('version') != version
            or method_path != standard.with_suffix('.md') or plan['horizons'] != ([12, 36] if is_annual else [36, 12, 60])
            or lh._resolve(plan.get('evaluation_contract', '')) != lh.ROOT / 'research/contracts/long-horizon-evaluation-v4.json'):
        raise ValueError('forecast must bind shared method, standard and horizon-specific v4 labels')
    if is_annual:
        specs = bundle.get('forecast_contracts')
        if not isinstance(specs, dict) or not specs or not set(specs) <= {'12', '36'} or bundle.get('forecast_contract'):
            raise ValueError('v3 requires explicit horizon-specific forecast_contracts')
        if not isinstance(plan['selection'], dict) or plan['selection'].get('primary_clock') not in plan['clocks']:
            raise ValueError('predeclare primary_clock for the single primary decision and chart')
        if any(type(row.get('horizon_months')) is not int or str(row['horizon_months']) not in specs for row in rows):
            raise ValueError('each forecast must identify a declared horizon_months')
        overrides = bundle.get('candidate_forecast_contracts', {})
        ids = {c['id'] for c in bundle['candidates']}
        if (not isinstance(overrides, dict) or (overrides and not opportunity(plan))
                or not set(overrides) <= ids
                or any(not isinstance(v, dict) or not v or not set(v) <= set(specs)
                       or any(not isinstance(s, dict) for s in v.values()) for v in overrides.values())
                or any(row.get('candidate_id') not in ids for row in rows)):
            raise ValueError('candidate forecast contracts require declared v6 candidates and horizons')
        if overrides and sorted(plan['selection'].get('simplicity_order', [])) != sorted(ids):
            raise ValueError('predeclare G_tolerance and unique simplicity order')
        paths = 0
        for key, spec in specs.items():
            h = int(key)
            subsets = bundle['candidates'] if overrides else [None]
            for candidate in subsets:
                local_plan, local_bundle, local_spec = plan, bundle, spec
                subset = [row for row in rows if row['horizon_months'] == h]
                if candidate is not None:
                    local_spec = candidate_forecast_spec(bundle, h, candidate['id'], spec)
                    if local_spec.get('validation_status') != spec.get('validation_status'):
                        raise ValueError('candidate forecast evidence status must match the common horizon')
                    local_bundle = {**bundle, 'candidates': [candidate]}
                    local_plan = {**plan, 'selection': {**plan['selection'], 'simplicity_order': [candidate['id']]}}
                    subset = [row for row in subset if row['candidate_id'] == candidate['id']]
                paths += _validate_horizon(local_plan, local_bundle, subset,
                                           labels[h], sources, local_spec, h,
                                           training_labels[h] if training_labels is not None else None)['forecast_paths']
        if paths > plan['budget'].get('max_forecast_paths', -1) or len(rows) > plan['budget'].get('max_forecast_rows', -1):
            raise ValueError('forecast budget exceeded across horizons')
        extra = {}
        if finalized(plan):
            from .forecast_development import validate_protocol
            extra['development_review'] = validate_protocol(plan, bundle, sources)
        if paired_review(plan):
            from .forecast_comparison import validate as validate_comparison
            extra['comparison_review'] = validate_comparison(plan, bundle, labels[12], w.read(standard))
        if opportunity(plan):
            from .forecast_opportunity import validate as validate_opportunity
            extra['opportunity_review'] = validate_opportunity(plan, bundle, labels[12], w.read(standard))
        return [standard, method_path], dict(forecast_paths=paths, forecast_rows=len(rows), new_fits=0, **extra)
    return [standard, method_path], _validate_horizon(plan, bundle, rows, labels[36], sources,
                                                     bundle.get('forecast_contract', {}), 36)


def _validate_horizon(plan, bundle, rows, labels, sources, spec, horizon, training_labels=None):
    from . import long_horizon_research as lh
    from .frozen_signal_review import MODE, ordinal
    support = plan.get('support', {})
    if any(type(support.get(k)) is not int or support[k] < 1 for k in SUPPORT):
        raise ValueError('predeclare positive integer support requirements')
    ids = [c['id'] for c in bundle['candidates']]
    selection = plan['selection']
    tolerance_key = 'G_tolerance' if opportunity(plan) else 'J_tolerance'
    if (not isinstance(selection, dict) or type(selection.get(tolerance_key)) not in (float, int)
            or not np.isfinite(selection[tolerance_key]) or selection[tolerance_key] < 0
            or sorted(selection.get('simplicity_order', [])) != sorted(ids)):
        raise ValueError('predeclare ' + tolerance_key + ' and unique simplicity order')
    target = spec.get('target') if isinstance(spec, dict) else None
    ordinary = target == 'annualized_simple_cash_excess_return'
    score_only=ordinal(spec)
    if opportunity(plan):
        if (not isinstance(spec, dict) or spec.get('horizon_months') != horizon
                or (not ordinary and not ((target == 'annualized_log_cash_excess_return' or score_only) and spec.get('prediction_use') == 'ranking_only'))):
            raise ValueError('v6 requires ordinary cash-excess mean forecasts or explicit legacy-log ranking_only')
        learned_mode = plan.get('source_mode') == 'learned_ordinal_research'
        allowed_requirement = (spec.get('training_requirement') in ('not_applicable_fixed_formula', 'explicit_mature_case_estimator')
                               if learned_mode else spec.get('training_requirement') == 'not_applicable_fixed_formula')
        if score_only and (plan.get('source_mode') not in (MODE, 'fixed_formula_research', 'mixed_formula_research', 'learned_ordinal_research') or not allowed_requirement
                or spec.get('score_direction')!='higher_more_attractive' or spec.get('score_bounds')!=[0,10]):
            raise ValueError('ordinal score requires bound frozen formula, direction and 0-10 units')
    elif not isinstance(spec, dict) or target != 'annualized_log_cash_excess_return' or spec.get('horizon_months') != horizon:
        raise ValueError(f'forecasts must estimate the {horizon}-month annualized log cash excess mean')
    for name in ('validation_status', 'prediction_timing', 'fees', 'dividends', 'price_convention', 'prediction_evidence'):
        if not spec.get(name):
            raise ValueError('forecast contract missing ' + name)
    if spec['validation_status'] not in ('reused_history', 'held_out', 'synthetic'):
        raise ValueError('unknown forecast validation status')
    if lh._resolve(spec['prediction_evidence'], sources['bundle'].parent) not in sources.values():
        raise ValueError('prediction implementation/availability evidence must be frozen')
    display = bundle.get('display_score_contract')
    if display is not None:
        if (not isinstance(display, dict) or display.get('mapping') != 'fixed_strictly_increasing' or not display.get('version')
                or lh._resolve(display.get('evidence', ''), sources['bundle'].parent) not in sources.values()):
            raise ValueError('display score needs a frozen fixed monotonic mapping contract')
    scored: dict[tuple, list[tuple]] = {}
    grid = labels.set_index('signal_date')
    training_grid = grid if training_labels is None else training_labels.set_index('signal_date')
    cohort = plan.get('evaluation_signal_dates')
    if cohort is not None:
        if not plan.get('cohort_evidence') or set(cohort) != set(plan['clocks']):
            raise ValueError('explicit evaluation origins need every clock and frozen cohort evidence')
        if lh._resolve(plan['cohort_evidence'], sources['bundle'].parent) not in sources.values():
            raise ValueError('cohort evidence must be frozen')
        for dates in cohort.values():
            if not dates or len(set(dates)) != len(dates) or not set(dates) <= set(grid.index):
                raise ValueError('invalid evaluation origin registry')
    eligible = spec.get('baseline_eligible_signal_dates', {})
    if not score_only and set(eligible) != set(plan['clocks']):
        raise ValueError('baseline eligibility must be declared for every clock')
    for dates in eligible.values():
        if not dates or len(set(dates)) != len(dates) or not set(dates) <= set(training_grid.index):
            raise ValueError('invalid baseline eligible origin registry')
    keys = set()
    for row in rows:
        if row.get('horizon_months', horizon) != horizon:
            raise ValueError('forecast row horizon differs from contract')
        key = tuple(row[k] for k in ('candidate_id', 'clock', 'signal_date'))
        if key in keys or key[0] not in ids or key[1] not in plan['clocks'] or key[2] not in grid.index:
            raise ValueError('duplicate or unknown forecast identity')
        keys.add(key)
        at = row.get('predicted_at', '')
        if not isinstance(at, str) or len(at) != 10 or pd.Timestamp(at).strftime('%Y-%m-%d') != at or at > key[2]:
            raise ValueError('future or invalid forecast availability')
        if at != key[2]:
            raise ValueError('forecast availability must equal the registered signal-close clock')
        for name in ('prediction', 'baseline_prediction'):
            value = row.get(name)
            if value is not None and (type(value) not in (int, float) or not np.isfinite(value)):
                raise ValueError('forecast numbers must be finite or null')
        score = row.get('display_score')
        if score is not None:
            if (display is None or type(score) not in (int, float) or not np.isfinite(score)
                    or not 0 <= score <= 10 or row.get('prediction') is None):
                raise ValueError('display score must be frozen, finite, within 0-10 and bound to a prediction')
            scored.setdefault(key[:2], []).append((row['prediction'], score))
        train = row.get('training_signal_dates', [])
        case_ids = row.get('training_case_ids', [])
        partial_ids = row.get('partial_case_ids', [])
        partial_format = plan.get('learned_ordinal_contract') in {'research/contracts/learned-ordinal-research-v5.json', 'research/contracts/learned-ordinal-research-v6.json', 'research/contracts/learned-ordinal-research-v7.json'}
        if (partial_ids and not partial_format or not isinstance(partial_ids, list)
                or len(partial_ids) != len(set(partial_ids))
                or partial_ids and (not isinstance(case_ids, list) or set(partial_ids) & set(case_ids))):
            raise ValueError('separate unique unfinished risk identities require the v5 contract')
        cohort_format = (plan.get('source_mode') == 'learned_ordinal_research'
                         and plan.get('learned_ordinal_contract') in {'research/contracts/learned-ordinal-research-v2.json',
                                                                   'research/contracts/learned-ordinal-research-v5.json',
                                              'research/contracts/learned-ordinal-research-v6.json',
                                              'research/contracts/learned-ordinal-research-v7.json',
                                                                   'research/contracts/learned-ordinal-research-v4.json',
                                                                   'research/contracts/learned-ordinal-research-v3.json'})
        if case_ids and not cohort_format:
            raise ValueError('training case identities require the explicit multi-cohort contract')
        if score_only:
            learned = plan.get('source_mode') == 'learned_ordinal_research' and spec.get('training_requirement') == 'explicit_mature_case_estimator'
            if cohort_format and (train or not isinstance(case_ids, list) or len(case_ids) != len(set(case_ids))):
                raise ValueError('multi-cohort forecasts require unique case IDs, not ambiguous date lists')
            if (train and not learned) or row.get('baseline_prediction') is not None or (row.get('prediction') is not None and not 0<=row['prediction']<=10):
                raise ValueError('ordinal score must not fabricate return training/baseline or change score scale')
            continue
        if len(set(train)) != len(train) or not set(train) <= set(eligible[key[1]]):
            raise ValueError('invalid forecast training origins')
        if row.get('prediction') is not None and not train:
            raise ValueError('finite forecast needs training origin evidence')
        history = training_grid.loc[eligible[key[1]]]
        mature = history.loc[history.exit_date.notna() & (history.exit_date <= at)]
        if not set(train) <= set(mature.index):
            raise ValueError('training label not mature at prediction time')
        baseline = row.get('baseline_prediction')
        outcomes = np.expm1(mature.log_return) - np.expm1(mature.log_return - mature.log_excess) if ordinary else mature.log_excess
        if baseline is not None and (mature.empty or not np.isclose(
                baseline, outcomes.mean(), rtol=0, atol=1e-12)):
            raise ValueError('baseline differs from all eligible matured-history mean')
    paths = len(ids) * len(plan['clocks'])
    for values in scored.values():
        pairs = sorted(values)
        for (p0, s0), (p1, s1) in zip(pairs, pairs[1:], strict=False):
            if (p0 == p1 and s0 != s1) or (p0 < p1 and s0 >= s1):
                raise ValueError('display score does not preserve the fixed strictly increasing prediction mapping')
    for k, used in [('max_forecast_paths', paths), ('max_forecast_rows', len(rows))]:
        if type(plan['budget'].get(k)) is not int or used > plan['budget'][k]:
            raise ValueError('forecast budget exceeded: ' + k)
    if any(plan['budget'].get(k, 0) for k in ('max_new_fits', 'max_bootstrap_draws', 'max_portfolio_replays')):
        raise ValueError('import evaluator cannot fit, bootstrap or replay portfolios')
    return dict(forecast_paths=paths, forecast_rows=len(rows), new_fits=0)


def groups(prediction):
    result = pd.Series(None, index=prediction.index, dtype=object)
    if prediction.isna().any() or prediction.nunique() < 2:
        return result
    position = (prediction.rank(method='average') - .5) / len(prediction)
    return pd.Series(np.where(position < 1/3, 'low', np.where(position < 2/3, 'middle', 'high')),
                     index=prediction.index)


def metrics(frame):
    valid = frame[['log_excess', 'prediction', 'baseline_prediction']].notna().all(axis=1)
    result: dict[str, float | None] = dict(n=len(frame), valid_n=int(valid.sum()), J=None, RMSE=None, baseline_RMSE=None, delta=None)
    if frame.empty or not valid.all():
        return result
    error = frame.log_excess - frame.prediction
    baseline = frame.log_excess - frame.baseline_prediction
    mse, base_mse = float(np.mean(error**2)), float(np.mean(baseline**2))
    result.update(RMSE=float(np.sqrt(mse)), baseline_RMSE=float(np.sqrt(base_mse)),
                  J=1 - mse/base_mse if base_mse > 0 else None)
    high, low = frame.loc[frame.group == 'high'], frame.loc[frame.group == 'low']
    if len(high) and len(low):
        result['delta'] = float(high.log_excess.mean() - low.log_excess.mean())
    return result


def support_checks(frame, support, deletion=False):
    return dict(
        complete=bool(len(frame) and frame[['log_excess', 'prediction', 'baseline_prediction']].notna().all().all()),
        training=bool(len(frame) and (frame.training_n >= support[SUPPORT[0]]).all()),
        origins=len(frame) >= support[SUPPORT[4] if deletion else SUPPORT[1]],
        groups=all(int((frame.group == g).sum()) >= support[SUPPORT[2]] for g in GROUPS),
        entry_years=bool(len(frame)) if deletion else frame.entry_date.str[:4].nunique() >= support[SUPPORT[3]],
    )


def screen(frame, support, delta_min=.02):
    """No row dropping or rebinning during leave-entry-year evaluation."""
    frame = frame.copy()
    frame['group'] = groups(frame.prediction)
    full = metrics(frame)
    checks = support_checks(frame, support)
    deletions = []
    for year in sorted(frame.entry_date.str[:4].unique()):
        remaining = frame.loc[frame.entry_date.str[:4] != year]
        deletions.append(dict(deleted_entry_year=year, **metrics(remaining),
                              support=support_checks(remaining, support, deletion=True),
                              group_counts={g: int((remaining.group == g).sum()) for g in GROUPS}))
    # Observed failures take precedence, but a missing requirement can never pass.
    failures = []
    if full['J'] is not None and full['J'] <= 0:
        failures.append('J_not_positive')
    if full['delta'] is not None and full['delta'] < delta_min:
        failures.append('delta_below_minimum')
    for row in deletions:
        for key in ('J', 'delta'):
            if row[key] is not None and row[key] <= 0:
                failures.append(f"delete_{row['deleted_entry_year']}_{key}_not_positive")
    missing = [k for k in ('J', 'delta') if full[k] is None]
    missing += ['support_' + k for k, ok in checks.items() if not ok]
    for row in deletions:
        missing += [f"delete_{row['deleted_entry_year']}_{k}" for k in ('J', 'delta') if row[k] is None]
        missing += [f"delete_{row['deleted_entry_year']}_support_{k}" for k, ok in row['support'].items() if not ok]
    if not deletions:
        missing.append('no_entry_years')
    def minimum(key):
        return min(row[key] for row in deletions) if deletions and all(row[key] is not None for row in deletions) else None
    return dict(**full, support=checks, leave_entry_year=deletions,
                min_leave_year_J=minimum('J'), min_leave_year_delta=minimum('delta'),
                status='not_passed' if failures else 'insufficient' if missing else 'passed',
                failures=failures, missing_requirements=missing), frame


def distribution(values):
    values = pd.Series(values, dtype=float).dropna()
    if not len(values):
        return dict(n=0, mean=None, median=None, minimum=None, maximum=None, p10=None, p90=None)
    return dict(n=len(values), mean=float(values.mean()), median=float(values.median()),
                minimum=float(values.min()), maximum=float(values.max()),
                p10=float(values.quantile(.1)), p90=float(values.quantile(.9)))


def holding(frame, horizon=36, principal=100000):
    """Each origin is a separate investment; aggregate actual terminal wealth."""
    valid = frame.log_return.notna() & frame.log_excess.notna()
    part = frame.loc[valid]
    total = np.expm1(part.log_return * horizon/12)
    wealth = principal * (1 + total)
    cash = principal * np.exp((part.log_return - part.log_excess) * horizon/12)
    losses = total.loc[total < 0]
    return dict(n=len(frame), valid_n=len(part), missing_n=int((~valid).sum()),
                entry_years=sorted(frame.entry_date.str[:4].unique()),
                first_entry=None if frame.empty else frame.entry_date.min(),
                last_entry=None if frame.empty else frame.entry_date.max(),
                total_return=distribution(total), annualized_log_excess=distribution(part.log_excess),
                terminal_amount=distribution(wealth), cash_terminal_amount=distribution(cash),
                principal_loss_frequency=float((total < 0).mean()) if len(part) else None,
                cash_outperformance_frequency=float((part.log_excess > 0).mean()) if len(part) else None,
                terminal_loss=distribution(-losses),
                entry_loss=distribution(-part.entry_loss), holding_drawdown=distribution(-part.drawdown),
                risk_missing={k: int(part[k].isna().sum()) for k in ('entry_loss', 'drawdown')})


def evaluate(directory, registration, bundle, labels):
    from . import score_research_workflow as w
    if not annual(registration['plan']):
        return _evaluate_horizon(directory, registration, bundle, labels)
    standard = w.read(Path(directory) / 'recovery/research/contracts' / Path(registration['plan']['evaluation_standard']).name)
    all_rows = w.read(Path(directory) / registration['inputs']['forecasts']['path'])
    evaluations = {}
    for horizon in (12, 36):
        spec = bundle['forecast_contracts'].get(str(horizon))
        rows = [row for row in all_rows if row['horizon_months'] == horizon]
        evaluation = _evaluate_horizon(directory, registration, bundle, labels, horizon, rows, spec, standard)
        evaluation['forecast_available'] = spec is not None
        evaluations[horizon] = evaluation
    primary = evaluations[12]
    primary['auxiliary_evaluations'] = {'36': evaluations[36]}
    primary['decision_clock'] = registration['plan']['selection']['primary_clock']
    if finalized(registration['plan']):
        primary['development_review'] = registration['preflight']['development_review']
        if opportunity(registration['plan']):
            from .forecast_opportunity import same_score_holding
            primary['same_score_three_year'] = same_score_holding(primary, registration['plan']['support'], standard)
        else:
            from .forecast_development import same_score_holding as development_holding
            primary['same_score_three_year'] = development_holding(primary, registration['plan']['support'])
    if paired_review(registration['plan']):
        from .forecast_comparison import evaluate as review
        primary['comparison_review'] = review(primary, registration['plan'], standard)
    if opportunity(registration['plan']):
        from .forecast_opportunity import evaluate as review
        primary['opportunity_review'] = review(primary, registration['plan'], standard)
    return primary


def _evaluate_horizon(directory, registration, bundle, labels, horizon=36, rows=None, spec=None, standard=None):
    from . import score_research_workflow as w
    directory = Path(directory)
    plan = registration['plan']
    standard = standard or w.read(directory / 'recovery/research/contracts/score-review-standard-v2.json')
    principal = standard['holding_presentation']['same_principal_example']
    rows = rows if rows is not None else w.read(directory / registration['inputs']['forecasts']['path'])
    table = pd.DataFrame(rows, columns=['candidate_id', 'clock', 'signal_date', 'predicted_at',
                                      'prediction', 'baseline_prediction', 'training_signal_dates', 'display_score'])
    table['training_n'] = table.training_signal_dates.map(lambda x: len(x) if isinstance(x, list) else 0)
    if plan.get('learned_ordinal_contract') in {'research/contracts/learned-ordinal-research-v2.json',
                                              'research/contracts/learned-ordinal-research-v5.json',
                                              'research/contracts/learned-ordinal-research-v6.json',
                                              'research/contracts/learned-ordinal-research-v7.json',
                                              'research/contracts/learned-ordinal-research-v4.json',
                                              'research/contracts/learned-ordinal-research-v3.json'}:
        table['training_case_ids'] = [r.get('training_case_ids', []) for r in rows]
        table['training_n'] = table.training_case_ids.map(len)
    results, ranking = [], {}
    for clock in plan['clocks']:
        for scope, bounds in plan['scopes'].items():
            grid = labels[horizon].loc[labels[horizon].signal_date.between(*bounds)].copy()
            excluded = grid.iloc[:0]
            if 'evaluation_signal_dates' in plan:
                keep = grid.signal_date.isin(plan['evaluation_signal_dates'][clock])
                excluded = grid.loc[~keep]
                grid = grid.loc[keep]
            for candidate in bundle['candidates']:
                candidate_spec = candidate_forecast_spec(bundle, horizon, candidate['id'], spec)
                forecasts = table.loc[(table.clock == clock) & (table.candidate_id == candidate['id'])]
                joined = grid.merge(forecasts.drop(columns=['candidate_id', 'clock']), how='left', on='signal_date', validate='one_to_one')
                from .frozen_signal_review import ordinal
                if ordinal(candidate_spec):
                    learned = candidate_spec.get('training_requirement') == 'explicit_mature_case_estimator'
                    joined['training_applicable'] = joined['training_n'].ge(2) if learned else False
                    if not learned:
                        joined['training_n']=np.nan
                for key in ('prediction', 'baseline_prediction', 'training_n', 'display_score', 'log_return', 'log_excess'):
                    joined[key] = pd.to_numeric(joined[key], errors='raise')
                mature = joined.loc[joined.log_excess.notna()].copy()
                if opportunity(plan):
                    from .forecast_opportunity import screen as opportunity_screen
                    summary, frame = opportunity_screen(mature, plan['support'], standard,
                                                        prediction_target=(candidate_spec or {}).get('target'))
                else:
                    summary, frame = screen(mature, plan['support'], standard['required_checks']['delta_at_least'])
                all_rows = joined.merge(frame[['signal_date', 'group']], how='left', on='signal_date')
                if opportunity(plan):
                    from .forecast_opportunity import simple_outcomes
                    all_rows = simple_outcomes(all_rows)
                all_rows['included_in_evaluation'] = True
                if not excluded.empty:
                    omitted = excluded.copy()
                    for key in ('predicted_at', 'prediction', 'baseline_prediction', 'training_signal_dates', 'training_n', 'group', 'display_score'):
                        omitted[key] = np.nan
                    omitted['included_in_evaluation'] = False
                    all_rows = pd.concat([all_rows, omitted], ignore_index=True).sort_values('signal_date')
                for name, values in [('total_return', np.expm1(all_rows.log_return * (horizon/12))),
                                     ('terminal_amount', principal * np.exp(all_rows.log_return * (horizon/12))),
                                     ('cash_terminal_amount', principal * np.exp((all_rows.log_return - all_rows.log_excess) * (horizon/12)))]:
                    all_rows[name] = values
                from .forecast_visuals import diagnostics
                visual = diagnostics(w.clean(all_rows.to_dict('records')),
                                     outcome_field='simple_excess' if opportunity(plan) else 'log_excess')
                if opportunity(plan):
                    visual.update(outcome_field='simple_excess',
                                  outcome_unit='annualized_simple_cash_excess_return',
                                  prediction_unit=(candidate_spec or {}).get('target'),
                                  interpretation='association_only_not_prediction_error_or_independent_evidence')
                results.append(dict(candidate_id=candidate['id'], clock=clock, scope=scope, **summary,
                                    visual_diagnostics=visual,
                                    excluded_origins=excluded[['signal_date', 'entry_date', 'exit_date']].to_dict('records'),
                                    cohort_rule='predeclared_registry' if 'evaluation_signal_dates' in plan else 'all_monthly_origins_in_scope',
                                    pending_n=int((joined.log_excess.isna() & joined.calendar_absence_reason.isna()).sum())
                                        if 'calendar_absence_reason' in joined else int(joined.log_excess.isna().sum()),
                                    **({'calendar_absence_n': int(joined.calendar_absence_reason.notna().sum())}
                                       if 'calendar_absence_reason' in joined else {}),
                                    missing_prediction_n=int(mature.prediction.isna().sum()),
                                    holding={g: holding(frame.loc[frame.group == g], horizon=horizon, principal=principal) for g in GROUPS}
                                    | {'all': holding(frame, horizon=horizon, principal=principal)},
                                    rows=all_rows.drop(columns='training_signal_dates').to_dict('records')))
        eligible = [r for r in results if r['clock'] == clock and r['scope'] == 'common' and r['status'] == 'passed']
        ordered: list[str] = []
        while eligible:
            metric = 'G' if opportunity(plan) else 'J'
            best = max(r[metric] for r in eligible)
            ties = [r for r in eligible if best - r[metric] <= plan['selection'][metric + '_tolerance']]
            ties.sort(key=lambda r: plan['selection']['simplicity_order'].index(r['candidate_id']))
            ordered.extend(r['candidate_id'] for r in ties)
            eligible = [r for r in eligible if r not in ties]
        ranking[clock] = ordered
    auxiliary = {str(h): holding(f.loc[f.signal_date.between(*plan['scopes']['common'])], h, principal)
                 for h, f in labels.items() if h != horizon and not annual(plan)}
    return dict(standard_version=standard['version'], purpose=plan['purpose'], primary_horizon=horizon, results=results, eligible_ranking=ranking,
                report_context=dict(version=standard['reporting']['version'], asset=bundle['asset'],
                                    experiment_id=registration['experiment_id'], selection=plan['selection'],
                                    delta_min=standard['required_checks']['delta_at_least'],
                                    display_score_contract=bundle.get('display_score_contract'),
                                    valuation_policy=plan.get('valuation_policy'),
                                    **({'monthly_sampling': plan['monthly_sampling']} if 'monthly_sampling' in plan else {}),
                                    **({'calendar_absences': {str(h): f.attrs['calendar_absences'] for h, f in labels.items()}}
                                       if any('calendar_absences' in f.attrs for f in labels.values()) else {}),
                                    **({'report_options': plan['report_options']} if 'report_options' in plan else {}),
                                    scopes=plan['scopes'], support=plan['support'],
                                    **({'holding_execution': plan['holding_execution']} if 'holding_execution' in plan else {}),
                                    **({'frozen_original_sources':{cid:{clock:s['original_clock'] for clock,s in clocks.items()}
                                        for cid,clocks in bundle['frozen_signal_sources'].items()}}
                                       if plan.get('source_mode')=='frozen_algorithm_reassessment' else {})),
                auxiliary_holding=auxiliary, auxiliary_J='not_evaluated_no_horizon_specific_forecasts',
                strategy='not_evaluated', new_fits=0, new_portfolio_replays=0,
                principal=principal, currency=bundle['currency'], cash=bundle['cash'],
                conventions=spec or bundle.get('forecast_contract') or next(iter(bundle['forecast_contracts'].values())),
                historical_pit=bundle['historical_pit'], independent_evidence='unverified',
                formal_promotion=False, changes_live_state=False)


def render_report(result):
    if result['standard_version'] == OPPORTUNITY_VERSION:
        from .opportunity_reporting import render_report as render
        return render(result)
    from .forecast_reporting import render_report as render
    if result['standard_version'] in (ANNUAL_VERSION, FINAL_VERSION, COMPARISON_VERSION):
        from .forecast_reporting import render_annual_report as render
    return render(result)


def write_charts(result, directory):
    if result['standard_version'] == OPPORTUNITY_VERSION:
        from .opportunity_reporting import write_charts as render
        return render(result, directory)
    from .forecast_visuals import write_charts as render
    if result['standard_version'] in (ANNUAL_VERSION, FINAL_VERSION, COMPARISON_VERSION):
        from .forecast_reporting import render_annual_diagnostics
        from .forecast_visuals import write_annual_charts as render
        paths = render(result, directory)
        appendix = Path(directory) / 'diagnostics.md'
        appendix.write_text(render_annual_diagnostics(result), encoding='utf-8')
        return paths + [appendix]
    return render(result, directory)
