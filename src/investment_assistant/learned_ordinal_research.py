"""Reproducible mature-case state estimates; all economics stay in the shared v6 evaluator."""
from pathlib import Path

import numpy as np
import pandas as pd

MODE = 'learned_ordinal_research'
REQUIREMENT = 'explicit_mature_case_estimator'
ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / 'research/contracts/learned-ordinal-research-v1.json'


def estimate(history, query, *, kind, bandwidth, penalty, width):
    """Fixed state metric; no outcome-dependent row filters or parameter search."""
    relative = kind in {'conditional_relative_return', 'conditional_relative_joint'}
    if kind not in {'uniform_joint', 'conditional_return', 'conditional_risk', 'conditional_joint',
                    'conditional_relative_return', 'conditional_relative_joint'}:
        raise ValueError('unknown declared conditional estimator')
    if any(not np.isfinite(x) or x <= 0 for x in [bandwidth, width]) or not np.isfinite(penalty) or penalty < 0:
        raise ValueError('positive fixed bandwidth/width and nonnegative penalty required')
    h, q = np.asarray(history, float), np.asarray(query, float)
    if (q.ndim != 1 or not 1 <= len(q) <= 8 or h.ndim != 2 or h.shape[1] != len(q) + 2
            or not np.isfinite(h).all() or not np.isfinite(q).all()):
        raise ValueError('finite declared state features, excess returns and drawdown magnitudes required')
    if (h[:, -1] < 0).any() or (h[:, -1] > 1).any():
        raise ValueError('drawdown magnitudes must be in0-1')
    if len(h) < 2:
        return dict(score=5., predicted_return=None, predicted_drawdown=None, effective_n=0., analytic_seed=True)
    exponent = -np.sum((h[:, :-2] - q) ** 2, axis=1) / (2 * bandwidth ** 2)
    if not np.isfinite(exponent).all():
        raise ValueError('state distance overflows the declared numerical scale')
    weights = np.ones(len(h)) if kind == 'uniform_joint' else np.exp(exponent - exponent.max())
    weights /= weights.sum()
    returns, drawdown = weights @ h[:, -2], weights @ h[:, -1]
    if relative:
        mean_return, mean_drawdown = h[:, -2:].mean(axis=0)
        utility = returns - mean_return
        if kind == 'conditional_relative_joint':
            utility -= penalty * (drawdown - mean_drawdown)
    else:
        utility = returns if kind == 'conditional_return' else -drawdown if kind == 'conditional_risk' else returns - penalty * drawdown
    result = dict(score=float(5 + 5 * np.tanh(utility / width)), predicted_return=float(returns),
                  predicted_drawdown=float(drawdown), effective_n=float(1 / (weights @ weights)), analytic_seed=False)
    if relative:
        result.update(reference_return=float(mean_return), reference_drawdown=float(mean_drawdown),
                      relative_utility=float(utility))
    return result


def generate(query, training_features, labels, models, feature_spec):
    """One daily path, reused by every evaluation phase. Training never uses the query outcome."""
    q = pd.DataFrame(query).copy()
    t, history = pd.DataFrame(training_features).copy(), pd.DataFrame(labels).copy()
    for frame in [q, t]:
        if not frame.index.is_unique or frame.index.tolist() != sorted(frame.index):
            raise ValueError('unique ordered feature dates required')
    columns = feature_spec['columns']
    center, scale = np.asarray(feature_spec['center'], float), np.asarray(feature_spec['scale'], float)
    if (not columns or len(set(columns)) != len(columns) or not set(columns) <= set(q)
            or not set(columns) <= set(t) or center.shape != (len(columns),) or scale.shape != center.shape
            or not np.isfinite(center).all() or not np.isfinite(scale).all() or (scale <= 0).any()):
        raise ValueError('declared complete state features and positive fixed scales required')
    if history.signal_date.duplicated().any():
        raise ValueError('unique original monthly training labels required')
    history = history.loc[history.exit_date.notna() & history.log_return.notna() & history.log_excess.notna()].copy()
    history['simple_excess'] = np.expm1(history.log_return) - np.expm1(history.log_return - history.log_excess)
    values = t.reindex(history.signal_date)[columns].to_numpy()
    if not np.isfinite(values).all():
        raise ValueError('training labels lack their original known features')
    features = (values - center) / scale
    numbers = np.column_stack([features, history.simple_excess, -history.drawdown])
    output: dict
    output, audits, training = {}, [], {}
    for day, row in q.iterrows():
        available = (history.exit_date <= day).to_numpy()
        ids = history.loc[available, 'signal_date'].tolist()
        training[day] = ids
        state = (row[columns].to_numpy(dtype=float) - center) / scale
        output[day] = {}
        for cid, model in models.items():
            got = estimate(numbers[available], state, **model)
            output[day][cid] = got.pop('score')
            audits.append(dict(date=day, candidate_id=cid, n=len(ids), latest_exit=history.loc[available, 'exit_date'].max() if ids else None, **got))
    return pd.DataFrame.from_dict(output, orient='index'), pd.DataFrame(audits), training


def validate(plan, bundle, sources):
    """Rebuild all daily estimates and bound every training subject/input and forecast row."""
    if plan.get('learned_ordinal_contract') in {'research/contracts/learned-ordinal-research-v2.json',
                                              'research/contracts/learned-ordinal-research-v5.json',
                                              'research/contracts/learned-ordinal-research-v6.json',
                                              'research/contracts/learned-ordinal-research-v7.json',
                                              'research/contracts/learned-ordinal-research-v4.json',
                                              'research/contracts/learned-ordinal-research-v3.json'}:
        from .learned_ordinal_cohorts import validate as validate_cohorts
        return validate_cohorts(plan, bundle, sources)
    from . import long_horizon_research as lh
    from .score_research_workflow import read
    if (plan.get('source_mode') != MODE or plan.get('purpose') != 'information_research'
            or plan.get('learned_ordinal_contract') != str(CONTRACT.relative_to(ROOT))):
        raise ValueError('explicit learned ordinal information contract required')
    definition = bundle.get('learned_ordinal', {})

    def bound(name):
        path = lh._resolve(definition.get(name, ''), sources['bundle'].parent)
        if path not in sources.values() or not path.is_file():
            raise ValueError('freeze every learned estimator input: ' + name)
        return path

    config = read(bound('definition'))
    identity = config['training_identity']
    if (not identity.get('subject') or not identity.get('product_subject') or identity['market'] not in {'CN', 'US'}
            or identity['currency'] != bundle['currency'] or identity['cash'] != bundle['cash']):
        raise ValueError('explicit compatible training identity/currency/cash required')
    bound('availability_evidence')
    arrays = lh.load_inputs(bound('training_inputs'), identity['market'])
    if identity.get('frozen_before') and str(arrays['dates'][-1]) > identity['frozen_before']:
        raise ValueError('training snapshot extends beyond declared transfer cutoff')
    labels = lh.holding_labels(arrays, 12)
    features = pd.read_csv(bound('query_features'), index_col=0, float_precision='round_trip')
    training_features = pd.read_csv(bound('training_features'), index_col=0, float_precision='round_trip')
    actual = pd.read_csv(bound('daily_output'), index_col=0, float_precision='round_trip')
    expected, audit, history = generate(features, training_features, labels, config['models'], config['features'])
    references = config['references']
    ids = {c['id'] for c in bundle['candidates']}
    if set(config['models']) & set(references) or set(config['models']) | set(references) != ids:
        raise ValueError('bind every model and preserved reference')
    for cid, column in references.items():
        expected[cid] = features[column]
    if expected.index.tolist() != actual.index.tolist() or not np.isfinite(actual[list(ids)]).all().all():
        raise ValueError('complete native learned paths required')
    if not np.allclose(actual[list(ids)], expected[list(ids)], rtol=0, atol=1e-12):
        raise ValueError('daily learned score differs from exact bound generation')
    if len(audit) > config['budget']['max_daily_estimates']:
        raise ValueError('conditional estimation budget exceeded')
    for row in read(sources['forecasts']):
        cid, day = row['candidate_id'], row['signal_date']
        trained = cid in config['models']
        required = history[day] if trained else []
        if (row.get('training_signal_dates') != required or row.get('baseline_prediction') is not None
                or row.get('prediction') != float(expected.loc[day, cid])):
            raise ValueError('learned score/training differs from mature frozen reconstruction')
    return [CONTRACT]
