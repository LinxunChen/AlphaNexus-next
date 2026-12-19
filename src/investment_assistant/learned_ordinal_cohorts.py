"""Mature labelled cohorts with explicit subjects and model-specific fixed state metrics."""
from pathlib import Path

import numpy as np
import pandas as pd

from .cohort_origin_research import bounds, eligible
from .learned_ordinal_research import estimate

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / 'research/contracts/learned-ordinal-research-v2.json'
SUPPORTED_CONTRACT = CONTRACT.with_name('learned-ordinal-research-v3.json')
LINEAR_CONTRACT = CONTRACT.with_name('learned-ordinal-research-v4.json')
PARTIAL_CONTRACT = CONTRACT.with_name('learned-ordinal-research-v5.json')
ORIGIN_CONTRACT = CONTRACT.with_name('learned-ordinal-research-v6.json')
BASIS_CONTRACT = CONTRACT.with_name('learned-ordinal-research-v7.json')


def generate(query, cohorts, models, feature_sets, policies):
    q = pd.DataFrame(query).copy()
    if not q.index.is_unique or q.index.tolist() != sorted(q.index):
        raise ValueError('unique ordered query feature dates required')
    records, frames, cohort_ids, economic_keys = [], [], set(), set()
    for cohort in cohorts:
        cid, subject = cohort['id'], cohort['subject']
        if not cid or ':' in cid or cid in cohort_ids or not subject:
            raise ValueError('unique unambiguous cohort identifiers and subjects required')
        cohort_ids.add(cid)
        labels = pd.DataFrame(cohort['labels']).copy()
        limits = bounds(cohort)
        labels = labels.loc[labels.signal_date.map(lambda day, limits=limits: eligible(day, limits))].copy()
        features = pd.DataFrame(cohort['features']).copy()
        if (not features.index.is_unique or features.index.tolist() != sorted(features.index)
                or labels.signal_date.duplicated().any()):
            raise ValueError('unique original training origins/features required')
        labels = labels.loc[labels.exit_date.notna() & labels.log_return.notna() & labels.log_excess.notna()].copy()
        if not (labels.signal_date.lt(labels.entry_date) & labels.entry_date.lt(labels.exit_date)).all():
            raise ValueError('training holding identities are not chronologically valid')
        labels['case_id'] = [cid + ':' + day for day in labels.signal_date]
        for row in labels.itertuples():
            key = subject, row.signal_date, row.entry_date, row.exit_date
            if key in economic_keys:
                raise ValueError('same subject/holding case counted twice across cohorts')
            economic_keys.add(key)
        selected = features.reindex(labels.signal_date).copy()
        selected.index = labels.case_id
        labels['cohort_id'], labels['subject'] = cid, subject
        labels['simple_excess'] = np.expm1(labels.log_return) - np.expm1(labels.log_return - labels.log_excess)
        records.append(labels)
        frames.append(selected)
    if not records:
        raise ValueError('explicit nonempty training-cohort definitions required')
    history = pd.concat(records, ignore_index=True)
    history = history.sort_values(['exit_date', 'subject', 'signal_date', 'cohort_id']).reset_index(drop=True)
    train = pd.concat(frames).reindex(history.case_id)
    matrices, transforms = {}, {}
    for name, spec in feature_sets.items():
        columns = spec['columns']
        center, scale = np.asarray(spec['center'], float), np.asarray(spec['scale'], float)
        if (not 1 <= len(columns) <= 8 or len(set(columns)) != len(columns)
                or center.shape != (len(columns),) or scale.shape != center.shape
                or not set(columns) <= set(q) or not set(columns) <= set(train)
                or not np.isfinite(center).all() or not np.isfinite(scale).all() or (scale <= 0).any()):
            raise ValueError('bound feature columns and positive fixed scales required')
        values = train[columns].to_numpy(dtype=float)
        if not np.isfinite(values).all() or not np.isfinite(q[columns]).all().all():
            raise ValueError('missing state features cannot shrink training or query cohorts')
        matrices[name] = np.column_stack([(values-center)/scale, history.simple_excess, -history.drawdown])
        transforms[name] = columns, center, scale
    for policy in policies.values():
        if policy.get('mode') not in {'expanding', 'fixed_cutoff'}:
            raise ValueError('predeclared expanding or fixed-cutoff policy required')
        if policy['mode'] == 'fixed_cutoff':
            day = policy.get('cutoff')
            if not isinstance(day, str) or pd.Timestamp(day).strftime('%Y-%m-%d') != day:
                raise ValueError('fixed cutoff must be an explicit ISO date')
    for model in models.values():
        if 'dual_speed' in model and ('linear' not in model or policies.get(model.get('policy'), {}).get('mode') != 'expanding'):
            raise ValueError('dual-speed overlay requires an expanding mature linear estimator')
        if 'linear' in model and 'support' in model:
            raise ValueError('linear and local-support estimators must be separate declared models')
        if model['feature_set'] not in feature_sets or model['policy'] not in policies:
            raise ValueError('every model must use a declared feature set and maturity policy')
    has_partial = any('dual_speed' in model for model in models.values())
    if has_partial:
        from .partial_risk_research import compose, paths, visible
        if 'partial_risk' in policies:
            raise ValueError('partial_risk is reserved for separate evidence')
        partial_paths = paths(cohorts, feature_sets)
    output: dict
    registry: dict
    fits: dict
    output, audit, registry, fits = {}, [], {}, {}
    for day, row in q.iterrows():
        if not isinstance(day, str) or pd.Timestamp(day).strftime('%Y-%m-%d') != day:
            raise ValueError('query dates must be ISO signal-close dates')
        masks, counts, latest = {}, {}, {}
        registry[day], output[day] = {}, {}
        if has_partial:
            active_partial = visible(partial_paths, day)
            registry[day]['partial_risk'] = {}
        for key, policy in policies.items():
            cutoff = min(day, policy['cutoff']) if policy['mode']=='fixed_cutoff' else day
            masks[key] = history.exit_date.le(cutoff).to_numpy()
            part = history.loc[masks[key]]
            registry[day][key] = part.case_id.tolist()
            counts[key] = part.cohort_id.value_counts().to_dict()
            latest[key] = part.exit_date.max() if len(part) else None
        for cid, model in models.items():
            mask, key = masks[model['policy']], model['feature_set']
            columns, center, scale = transforms[key]
            state = (row[columns].to_numpy(dtype=float)-center)/scale
            if 'linear' in model:
                from .linear_ordinal_estimate import fit, predict
                membership = tuple(registry[day][model['policy']])
                if cid not in fits or fits[cid][0] != membership:
                    fitted = fit(matrices[key][mask],
                        entry_years=history.loc[mask, 'entry_date'].str[:4].to_numpy(), **model['linear'])
                    fits[cid] = membership, fitted
                result = predict(fits[cid][1], state, **model['estimator'])
                if 'dual_speed' in model:
                    spec = dict(model['dual_speed'])
                    column = spec.pop('anchor_column')
                    result = compose(result, fits[cid][1], active_partial, feature_set=key,
                        base=float(row[column]) if column else None, **spec)
                    partial_ids = result['partial_case_ids']
                    if set(partial_ids) & set(membership):
                        raise ValueError('mature and unfinished risk cases must be disjoint')
                    registry[day]['partial_risk'][cid] = partial_ids
            elif 'support' in model:
                from .supported_ordinal_estimate import estimate as supported_estimate
                result = supported_estimate(matrices[key][mask], state,
                    entry_years=history.loc[mask, 'entry_date'].str[:4].to_numpy(),
                    support=model['support'], **model['estimator'])
            else:
                result = estimate(matrices[key][mask], state, **model['estimator'])
            output[day][cid] = result.pop('score')
            audit.append(dict(date=day, candidate_id=cid, policy=model['policy'], n=int(mask.sum()),
                latest_exit=latest[model['policy']], cohort_counts=counts[model['policy']], **result))
    return pd.DataFrame.from_dict(output, orient='index'), pd.DataFrame(audit), registry, history


def validate(plan, bundle, sources):
    from . import long_horizon_research as lh
    from .score_research_workflow import read
    contracts = {str(p.relative_to(ROOT)): p for p in [CONTRACT, SUPPORTED_CONTRACT, LINEAR_CONTRACT, PARTIAL_CONTRACT, ORIGIN_CONTRACT, BASIS_CONTRACT]}
    if (plan.get('source_mode') != 'learned_ordinal_research' or plan.get('purpose') != 'information_research'
            or plan.get('learned_ordinal_contract') not in contracts):
        raise ValueError('explicit versioned learned-cohort research contract required')
    contract = contracts[plan['learned_ordinal_contract']]
    definition = bundle.get('learned_ordinal', {})

    def bound(path):
        value = lh._resolve(path or '', sources['bundle'].parent)
        if value not in sources.values() or not value.is_file():
            raise ValueError('freeze every cohort definition/profile/input/features/output')
        return value

    config = read(bound(definition.get('definition')))
    if contract != BASIS_CONTRACT and any({'risk_basis', 'encoding'} & set(model.get('dual_speed', {})) for model in config['models'].values()):
        raise ValueError('risk basis and research encoding require the v7 research contract')
    if contract not in {ORIGIN_CONTRACT, BASIS_CONTRACT} and any('origin_eligibility' in spec for spec in config['cohorts']):
        raise ValueError('origin eligibility requires the v6 research contract')
    if contract not in {PARTIAL_CONTRACT, ORIGIN_CONTRACT, BASIS_CONTRACT} and any('dual_speed' in model for model in config['models'].values()):
        raise ValueError('partial risk evidence requires the v5 research contract')
    if contract not in {LINEAR_CONTRACT, PARTIAL_CONTRACT, ORIGIN_CONTRACT, BASIS_CONTRACT} and any('linear' in model for model in config['models'].values()):
        raise ValueError('signed linear estimation requires the v4 research contract')
    if contract == CONTRACT and any('support' in model for model in config['models'].values()):
        raise ValueError('support shrinkage requires the v3 research contract')
    identity = config['identity']
    if (identity.get('product_subject') != bundle.get('asset') or identity.get('currency') != bundle.get('currency')
            or identity.get('cash') != bundle.get('cash') or identity.get('market') not in {'CN', 'US'}):
        raise ValueError('query product identity, market, currency and cash must match the bundle')
    bound(definition.get('availability_evidence'))
    cohorts = []
    for spec in config['cohorts']:
        profile = read(bound(spec['profile']))
        if (profile.get('asset') != spec.get('subject') or profile.get('market') != identity['market']
                or profile.get('currency') != identity['currency'] or profile.get('cash') != identity['cash']):
            raise ValueError('training cohort profile differs from declared identity/cash')
        arrays = lh.load_inputs(bound(spec['inputs']), identity['market'])
        if spec.get('frozen_before') and str(arrays['dates'][-1]) > spec['frozen_before']:
            raise ValueError('training source exceeds declared pre-inception cutoff')
        timing = spec.get('holding_execution', 'next_session_open')
        if timing not in {'next_session_open', 'next_session_close'}:
            raise ValueError('explicit supported cohort holding execution required')
        if spec['subject'] == bundle['asset'] and timing != plan.get('holding_execution', 'next_session_open'):
            raise ValueError('same-subject training and evaluation holding execution differ')
        labels = (lh.holding_labels(arrays, 12, entry_timing=timing) if 'holding_execution' in spec
                  else lh.holding_labels(arrays, 12))
        cohorts.append(dict(id=spec['id'], subject=spec['subject'], labels=labels,
            features=pd.read_csv(bound(spec['features']), index_col=0, float_precision='round_trip'),
            **(dict(origin_eligibility=spec['origin_eligibility']) if 'origin_eligibility' in spec else {}),
            **(dict(path_inputs=arrays, holding_execution=timing) if contract in {PARTIAL_CONTRACT, ORIGIN_CONTRACT, BASIS_CONTRACT} else {})))
    query = pd.read_csv(bound(definition.get('query_features')), index_col=0, float_precision='round_trip')
    if len(query)*len(config['models']) > config['budget']['max_daily_estimates']:
        raise ValueError('declared daily conditional-estimation budget exceeded')
    expected, _, registry, _ = generate(query, cohorts, config['models'], config['feature_sets'], config['policies'])
    references = config['references']
    ids = {c['id'] for c in bundle['candidates']}
    if set(config['models']) & set(references) or set(config['models']) | set(references) != ids:
        raise ValueError('bind every learned and reference path')
    for cid, column in references.items():
        expected[cid] = query[column]
    actual = pd.read_csv(bound(definition.get('daily_output')), index_col=0, float_precision='round_trip')
    if (actual.index.tolist() != expected.index.tolist() or not set(ids) <= set(actual)
            or not np.isfinite(actual[list(ids)]).all().all() or not actual[list(ids)].ge(0).all().all()
            or not actual[list(ids)].le(10).all().all()
            or not np.allclose(actual[list(ids)], expected[list(ids)], rtol=0, atol=1e-12)):
        raise ValueError('learned cohort scores differ from complete bound reconstruction')
    for row in read(sources['forecasts']):
        cid, day = row['candidate_id'], row['signal_date']
        model = config['models'].get(cid)
        wanted = registry[day][model['policy']] if model else []
        partial = registry[day].get('partial_risk', {}).get(cid, [])
        if row.get('partial_case_ids', []) != partial:
            raise ValueError('partial risk identities differ from original visible path reconstruction')
        if (row.get('training_signal_dates') != [] or row.get('training_case_ids') != wanted
                or row.get('baseline_prediction') is not None or row.get('prediction') != float(expected.loc[day, cid])):
            raise ValueError('case IDs, maturity membership or score differ from cohort reconstruction')
    parents = ([ORIGIN_CONTRACT, PARTIAL_CONTRACT, LINEAR_CONTRACT, SUPPORTED_CONTRACT] if contract == BASIS_CONTRACT else
               [PARTIAL_CONTRACT, LINEAR_CONTRACT, SUPPORTED_CONTRACT] if contract == ORIGIN_CONTRACT else
               [LINEAR_CONTRACT, SUPPORTED_CONTRACT] if contract == PARTIAL_CONTRACT else
               [SUPPORTED_CONTRACT] if contract == LINEAR_CONTRACT else [])
    return list(dict.fromkeys([contract] + parents + [CONTRACT, CONTRACT.with_name('learned-ordinal-research-v1.json')]))
