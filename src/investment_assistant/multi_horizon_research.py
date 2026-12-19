"""Experimental fixed multi-horizon signals; shared holding and G kernels only.

The blend is an annualized opportunity estimate, never a one-year forecast or
an investable account. Observed blends require all declared outcomes to mature.
"""
import math
from pathlib import Path

import numpy as np
import pandas as pd

from . import forecast_generation as gen
from . import forecast_opportunity as g
from . import linear_forecasts as linear
from .score_research_workflow import clean, read, sha, write

TARGET = 'fixed_weight_multi_horizon_annualized_simple_cash_excess_return'


def validate_weights(weights, horizons):
    if not isinstance(weights, dict) or set(weights) != {str(h) for h in horizons}:
        raise ValueError('every declared horizon requires an explicit fixed weight')
    if any(type(v) not in (int, float) or not np.isfinite(v) or v < 0 for v in weights.values()):
        raise ValueError('finite nonnegative weights required')
    if not math.isclose(sum(weights.values()), 1., rel_tol=0, abs_tol=1e-12):
        raise ValueError('fixed weights must sum to one; never renormalize missing labels')


def validate_definition(plan):
    horizons = plan['horizons']
    if (not horizons or horizons != sorted(set(horizons)) or horizons[0] != 12
            or len(horizons) < 2 or any(type(h) is not int or not 12 <= h <= 60 for h in horizons)
            or plan['target'] != gen.TARGETS[0]):
        raise ValueError('explicit ordered horizons with one-year base and ordinary annualized targets required')
    definition = plan.get('multi_horizon', {})
    if (definition.get('contract') != gen.MULTI_CONTRACT or definition.get('base_horizon') != 12
            or definition.get('missing') != 'remain_missing_no_reweight'):
        raise ValueError('multi-horizon contract, one-year base and fixed missing policy required')
    validate_weights(definition.get('weights'), horizons)
    minimum = plan['training'].get('minimum_n_by_horizon', {})
    if (set(minimum) != {str(h) for h in horizons}
            or any(type(n) is not int or n < 2 for n in minimum.values())):
        raise ValueError('explicit separate mature support for every head required')
    if plan['training'].get('update_schedule') is not None:
        raise ValueError('multi-horizon v1 fits once only')
    cfg = definition.get('review', {})
    for name in ('central_id', 'head_id', 'reference_id', 'reference_forecasts', 'standard'):
        if not isinstance(cfg.get(name), str) or not cfg[name]:
            raise ValueError('explicit frozen review setting required: '+name)
    if cfg['central_id'] not in cfg['variants'] or cfg['variants'][cfg['central_id']] != definition['weights']:
        raise ValueError('central blend must equal the registered target definition')
    for weights in cfg['variants'].values():
        validate_weights(weights, horizons)
    if len(cfg['variants'])+1 > cfg['max_paths'] or cfg['max_stress_tests'] < 1 or cfg['G_tolerance'] < 0:
        raise ValueError('explicit finite path/stress budgets and nonnegative G tolerance required')
    if cfg['reference_id'] in cfg['variants']:
        raise ValueError('reference must not be overwritten by a blend')
    if not 1 <= len(plan['candidates']) <= 1 or plan['candidates'][0]['id'] != cfg['head_id']:
        raise ValueError('multi-horizon v1 reviews exactly one predeclared family of heads')


def blend(frame, weights):
    """Strict rowwise blend; no missing horizon may change a row's definition."""
    keys = list(weights)
    validate_weights(weights, [int(k) for k in keys])
    values = frame.reindex(columns=keys).astype(float)
    result = values.mul(pd.Series(weights)).sum(axis=1, min_count=len(keys))
    return result.where(np.isfinite(values).all(axis=1))


def registered_source(directory, name):
    registration = read(Path(directory)/'registration.json')
    hits = [v for v in registration['files'].values() if v['source'] == name]
    if len(hits) != 1:
        raise ValueError('review dependency must be uniquely frozen: '+str(name))
    return Path(directory)/hits[0]['path']


def verify_completed(directory, review_directory):
    """Read-only artifact check, without running training or inheriting v6 status."""
    directory, review_directory = Path(directory), Path(review_directory)
    if read(directory/'registration-receipt.json')['sha256'] != sha(directory/'registration.json'):
        raise ValueError('generation registration differs')
    registration = read(directory/'registration.json')
    if registration['schema_version'] != gen.MULTI_SCHEMA:
        raise ValueError('multi-horizon generation schema required')
    for item in registration['files'].values():
        if sha(directory/item['path']) != item['sha256']:
            raise ValueError('frozen generation dependency differs')
    for name,key in [('preflight-training.json','preflight_sha256'),('recover.py','recovery_entry_sha256')]:
        if sha(directory/name) != registration[key]:
            raise ValueError('frozen generation recovery/preflight differs')
    if read(directory/'completion-receipt.json')['sha256'] != sha(directory/'completion.json'):
        raise ValueError('generation completion differs')
    for name,checksum in read(directory/'completion.json')['outputs'].items():
        if sha(directory/name) != checksum:
            raise ValueError('generation output differs')
    receipt = read(review_directory/'receipt.json')
    if receipt['generation'] != sha(directory/'registration.json'):
        raise ValueError('review generation differs')
    for name,checksum in receipt['outputs'].items():
        if sha(review_directory/name) != checksum:
            raise ValueError('review output differs')
    return registration['plan']['asset']


def combined_summary(outcomes, signal, weights):
    """Descriptive G/order for the joint mature cohort; no synthetic path risk."""
    actual = blend(outcomes, weights)
    valid = actual.notna() & signal.notna()
    from .forecast_research import groups
    group = groups(signal.loc[valid])
    actual = actual.loc[valid]
    means = {k: float(actual.loc[group == k].mean()) if (group == k).any() else None
             for k in ('low', 'middle', 'high')}
    means['all'] = float(actual.mean()) if len(actual) else None
    def diff(a, b):
        left, right = means[a], means[b]
        return None if left is None or right is None else left-right
    gaps = dict(middle_minus_low=diff('middle', 'low'), high_minus_middle=diff('high', 'middle'))
    return clean(dict(n=len(actual), G=diff('high', 'all'), delta=diff('high', 'low'),
        group_means=means, adjacent_gaps=gaps, group_counts=group.value_counts().to_dict(),
        order_status='insufficient' if any(v is None for v in gaps.values()) else
            'passed' if min(gaps.values()) > 1e-12 else 'not_passed',
        outcome='fixed_weight_annualized_cash_excess_not_account_return',
        risk_status='not_applicable_no_composite_holding_path', dates=list(actual.index)))


def assess(labels, signal, support, standard, training_n, *, prediction_target=TARGET, baseline=None):
    frame = labels.copy().set_index('signal_date')
    frame = frame.reindex(signal.index)
    frame.index.name = 'signal_date'
    frame['prediction'] = signal
    frame['baseline_prediction'] = np.nan if baseline is None else baseline
    frame['training_n'] = training_n
    # Retain missing and pending rows in the caller's coverage audit; never invent outcomes.
    mature = frame.log_excess.notna()
    summary, stamped = g.screen(frame.loc[mature].reset_index(), support, standard, prediction_target)
    stress = g._stress(stamped, support, standard['opportunity_review'])
    summary.update(robustness_status=stress['robustness_status'], stress=stress,
                   total_origins=len(frame), pending_n=int((~mature).sum()), missing_predictions=int(frame.prediction.isna().sum()))
    summary['holding'] = {group: dict(n=len(part), mean_total_return=float(np.expm1(part.log_return*part.horizon/12).mean()) if len(part) else None,
        median_total_return=float(np.expm1(part.log_return*part.horizon/12).median()) if len(part) else None,
        cash_outperformance=float((part.simple_excess > 0).mean()) if len(part) else None,
        **g.risk_metrics(part)) for group, part in [('all', stamped), *[(k, stamped.loc[stamped.group == k]) for k in ('low','middle','high')]]}
    return dict(**summary, rows=clean(stamped.to_dict('records')))


def pair(candidate, reference, support, standard, *, tolerance, clock, horizon):
    rules = standard['opportunity_review']
    a, b = pd.DataFrame(candidate['rows']), pd.DataFrame(reference['rows'])
    identity = ['signal_date','entry_date','exit_date','log_return','log_excess']
    if not a[identity].equals(b[identity]):
        raise ValueError('paired results require identical mature origins')
    stress = g._stress(a, support, rules, b)
    gain = candidate['G']-reference['G'] if candidate['G'] is not None and reference['G'] is not None else None
    risk = g.risk_compare(candidate['risk']['high'], reference['risk']['high'], rules)
    valid = (candidate['sufficient'] and reference['sufficient'] and
             candidate['group_counts']['high'] == reference['group_counts']['high'])
    direction = 'insufficient' if gain is None or not valid else 'improved' if gain > tolerance+rules['numeric_tolerance'] else 'worse' if gain < -tolerance-rules['numeric_tolerance'] else 'tied'
    return dict(clock=clock, horizon_months=horizon, G_gain=gain, opportunity_conclusion=direction,
        risk_comparison=risk, paired_robustness=stress,
        overall_conclusion='upgrade_supported' if direction=='improved' and candidate['status']=='passed'
            and candidate['robustness_status']=='stable' and stress['robustness_status']=='stable'
            and risk['status']=='passed' else 'no_upgrade')


def review(directory, destination):
    """Use exact frozen generation sources, with independent per-horizon maturation."""
    directory, destination = Path(directory), Path(destination)
    if not (directory/'completion.json').exists():
        raise ValueError('review requires completed generation; it never starts training')
    completion = gen.run(directory)  # Verifies bindings and reuses sealed outputs; never refits a completed run.
    registration = read(directory/'registration.json')
    plan = registration['plan']
    if plan['schema_version'] != gen.MULTI_SCHEMA or completion['incomplete_candidates']:
        raise ValueError('completed fixed multi-horizon heads required')
    cfg = plan['multi_horizon']['review']
    if destination.exists():
        receipt = read(destination/'receipt.json')
        if receipt['generation'] != sha(directory/'registration.json'):
            raise ValueError('review generation changed')
        for name, checksum in receipt['outputs'].items():
            if sha(destination/name) != checksum:
                raise ValueError('review output differs: '+name)
        return read(destination/'report.json')
    standard = read(registered_source(directory, cfg['standard']))
    support = cfg['support']
    arrays = gen.labels.load_inputs(directory/registration['files']['inputs']['path'], plan['market'])
    # Frozen source lookup uses recorded absolute origins, not the active working tree.
    forecasts = read(directory/'forecasts.json')
    head_id = cfg['head_id']
    clocks = list(plan['features'])
    origins = plan['origins']
    labels = {h: gen.holding_labels(plan, arrays, h) for h in plan['horizons']}
    reference = read(registered_source(directory, cfg['reference_forecasts']))
    calibrations = [m for m in read(directory/'calibrations.json') if m['candidate_id'] == head_id]
    if any(m['calibration_date'] != plan['training']['fit_not_before'] for m in calibrations):
        raise ValueError('head fit time must remain fixed')
    if len(clocks) != 1:
        raise ValueError('review v1 uses one declared information clock; duplicate inputs are not independent evidence')
    clock = clocks[0]
    heads = pd.DataFrame({str(h): pd.Series({r['signal_date']: r['prediction'] for r in forecasts
        if r['candidate_id']==head_id and r['clock']==clock and r['horizon_months']==h}) for h in plan['horizons']}).reindex(origins)
    base = pd.Series({r['signal_date']:r['prediction'] for r in reference if r['candidate_id']==cfg['reference_id'] and r['clock']==clock}).reindex(origins)
    if not np.allclose(heads['12'], base, rtol=0, atol=1e-12, equal_nan=True):
        raise ValueError('one-year base reproduction differs from immutable reference')
    variants = cfg['variants']
    if len(variants)+1 > cfg['max_paths']:
        raise ValueError('frozen blend path budget exceeded')
    signals = {cfg['reference_id']:base}
    for name, weights in variants.items():
        validate_weights(weights, plan['horizons'])
        signals[name] = blend(heads, weights)
    results, comparisons, diagnostic = {}, {}, {}
    ntrain = min(len(m['training_dates']) for m in calibrations)
    reference_counts = {len(r['training_signal_dates']) for r in reference
        if r['candidate_id']==cfg['reference_id'] and r['clock']==clock and r['signal_date'] in origins}
    if len(reference_counts) != 1 or base.isna().any():
        raise ValueError('complete fixed reference with original training evidence required')
    reference_n = reference_counts.pop()
    for h, grid in labels.items():
        cells = {}
        mature = grid.set_index('signal_date')
        history = mature.loc[plan['eligible_dates']]
        history['actual'] = np.expm1(history.log_return)-np.expm1(history.log_return-history.log_excess)
        baseline = pd.Series({d:float(history.loc[history.exit_date.notna() & (history.exit_date<=d), 'actual'].mean()) for d in origins})
        for name, signal in signals.items():
            cells[name] = assess(grid, signal, support, standard, reference_n if name==cfg['reference_id'] else ntrain,
                prediction_target=g.SIMPLE_TARGET if name==cfg['reference_id'] and h==12 else TARGET,
                baseline=baseline if name==cfg['reference_id'] and h==12 else None)
        results[str(h)] = cells
        comparisons[str(h)] = {name:pair(cells[name], cells[cfg['reference_id']], support, standard,
            tolerance=cfg['G_tolerance'],clock=clock,horizon=h) for name in variants}
        head_n = next(len(m['training_dates']) for m in calibrations if m['horizon_months']==h)
        diagnostic[str(h)] = assess(grid, heads[str(h)], support, standard, head_n,
                                   prediction_target=g.SIMPLE_TARGET, baseline=baseline)
    outcomes = pd.DataFrame({str(h):g.simple_outcomes(t.set_index('signal_date')).simple_excess for h,t in labels.items()}).reindex(origins)
    composite = {name:combined_summary(outcomes, signal, plan['multi_horizon']['weights']) for name,signal in signals.items()}
    additional = {}
    for sample in cfg.get('additional_samples', []):
        native = gen.labels.load_inputs(registered_source(directory, sample['inputs']), plan['market'])
        features = pd.read_csv(registered_source(directory, sample['features']), index_col=0, float_precision='round_trip')
        days = sample['origins']
        native_heads = pd.DataFrame({str(m['horizon_months']):linear.predict_linear(m['model'], features.loc[days,m['features']].to_numpy()) for m in calibrations}, index=days)
        native_signals = {cfg['reference_id']:native_heads['12'], **{k:blend(native_heads,w) for k,w in variants.items()}}
        native_results, native_pairs = {}, {}
        for h in plan['horizons']:
            table = gen.holding_labels(plan,native,h)
            cells = {name:assess(table,signal,support,standard,reference_n if name==cfg['reference_id'] else ntrain)
                     for name,signal in native_signals.items()}
            native_results[str(h)] = cells
            native_pairs[str(h)] = {name:pair(cells[name],cells[cfg['reference_id']],support,standard,
                tolerance=cfg['G_tolerance'],clock=sample['id'],horizon=h) for name in variants}
        additional[sample['id']] = dict(results=native_results, comparisons=native_pairs,
            signals=clean(pd.DataFrame(native_signals).reset_index(names='signal_date').to_dict('records')))
    all_results = [results, *[x['results'] for x in additional.values()]]
    all_pairs = [comparisons, *[x['comparisons'] for x in additional.values()]]
    stress_n = sum(len(c['stress']['tests']) for result in all_results for cells in result.values() for c in cells.values()) + sum(len(c['paired_robustness']['tests']) for result in all_pairs for cells in result.values() for c in cells.values())
    if stress_n > cfg['max_stress_tests']:
        raise ValueError('full stress budget exceeded; no truncation')
    report = clean(dict(schema_version='multi-horizon-review-v1', asset=plan['asset'], target=TARGET,
        weights=plan['multi_horizon']['weights'], primary_clock=clock, results=results, comparisons=comparisons,
        composite=composite, head_diagnostics=diagnostic, training=calibrations, additional_samples=additional, stress_tests=stress_n,
        primary_v6_conclusion=comparisons['12'][cfg['central_id']]['overall_conclusion'],
        independent_evidence='unverified', historical_pit=plan['historical_pit'], changes_live_state=False))
    destination.mkdir(parents=True)
    write(destination/'signals.json', clean(dict(heads=heads.reset_index(names='signal_date').to_dict('records'),
        signals=pd.DataFrame(signals).reset_index(names='signal_date').to_dict('records'),
        outcomes=outcomes.reset_index(names='signal_date').to_dict('records'))), exclusive=True)
    write(destination/'report.json',report,exclusive=True)
    write(destination/'receipt.json',dict(generation=sha(directory/'registration.json'),
        outputs={name:sha(destination/name) for name in ['report.json','signals.json']}),exclusive=True)
    return report
