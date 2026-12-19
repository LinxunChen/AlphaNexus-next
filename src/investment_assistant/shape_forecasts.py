"""Frozen monotone response curves on one existing scalar factor."""
from itertools import combinations

import numpy as np


def basis(values, shape, knot=None):
    x = np.asarray(values, float).reshape(-1)
    if shape == 'linear':
        result = x[:, None]
    elif shape == 'ps_reciprocal':
        result = np.exp(x)[:, None]  # input is -ln(PS), never raw PS
    elif shape == 'credit_log':
        if np.any(x <= 0):
            raise ValueError('log-credit requires positive observed spreads')
        result = np.log(x)[:, None]
    elif shape == 'credit_stress':
        if knot is None or not np.isfinite(knot):
            raise ValueError('stress curve requires a frozen knot')
        result = np.column_stack([x, np.maximum(x - knot, 0.)])
    else:
        raise ValueError('unknown monotone shape')
    if not np.isfinite(result).all():
        raise ValueError('finite input and transformed basis required')
    return result


def fit_shape(x, y, *, shape, ridge=1., knot_quantile=.75):
    """Unique nonnegative ridge optimum; active sets solve the convex problem.

    The stress knot uses only the initial calibration inputs. It is never moved
    by observed evaluation returns. All basis terms are nondecreasing in x.
    """
    x, y = np.asarray(x, float), np.asarray(y, float)
    if (x.ndim != 1 or y.shape != x.shape or len(x) < 2
            or not np.isfinite(x).all() or not np.isfinite(y).all()
            or not np.isfinite(ridge) or ridge <= 0 or not 0 < knot_quantile < 1):
        raise ValueError('finite paired training and positive fixed ridge required')
    knot = float(np.quantile(x, knot_quantile)) if shape == 'credit_stress' else None
    design = basis(x, shape, knot)
    center, scale, mean = design.mean(0), design.std(0), float(y.mean())
    scale = np.where(scale > 0, scale, 1.)
    z = (design - center) / scale
    gram = z.T @ z / len(x) + ridge * np.eye(z.shape[1])
    rhs = z.T @ (y - mean) / len(x)
    best = None
    for size in range(z.shape[1] + 1):
        for active in combinations(range(z.shape[1]), size):
            coefficient = np.zeros(z.shape[1])
            if active:
                ix = list(active)
                coefficient[ix] = np.linalg.solve(gram[np.ix_(ix, ix)], rhs[ix])
            if np.any(coefficient < 0):
                continue
            loss = float(np.mean((y - mean - z @ coefficient)**2) + ridge * (coefficient @ coefficient))
            if best is None or loss < best[0]:
                best = loss, coefficient
    if best is None:
        raise ValueError('缺少可选拟合结果')
    loss, coefficient = best
    gradient = gram @ coefficient - rhs
    assert np.all(gradient[coefficient == 0] >= -1e-12)
    assert np.all(np.abs(gradient[coefficient > 0]) < 1e-12)
    strict = coefficient[0] > 0
    return dict(shape=shape, ridge=float(ridge), knot=knot, mean=mean,
                center=center.tolist(), scale=scale.tolist(), coefficient=coefficient.tolist(),
                n=len(x), loss=loss, raw_min=float(x.min()), raw_max=float(x.max()),
                ordering='strictly_increasing' if strict else 'constant' if not coefficient.any() else 'nondecreasing_with_flat_region',
                solver_active_sets=2 ** z.shape[1])


def predict_shape(model, values):
    design = basis(values, model['shape'], model['knot'])
    return model['mean'] + ((design - model['center']) / model['scale']) @ np.asarray(model['coefficient'])


def generate_shapes(features, labels, origins, eligible_dates, candidates, *, clock,
                    horizon, minimum_training=60, max_fits):
    """Fit once at first sufficient maturity, then keep every curve fixed."""
    if (not features.index.is_unique or list(features.index) != sorted(features.index)
            or not labels.signal_date.is_unique or list(origins) != sorted(set(origins))
            or len(set(eligible_dates)) != len(eligible_dates)):
        raise ValueError('unique ordered origins/features required')
    if (type(max_fits) is not int or len(candidates) > max_fits
            or type(minimum_training) is not int or minimum_training < 2):
        raise ValueError('explicit fit budget and training support required')
    ids = [c['id'] for c in candidates]
    if not ids or len(set(ids)) != len(ids):
        raise ValueError('unique candidates required')
    for c in candidates:
        if c['feature'] not in features or c['shape'] not in ('ps_reciprocal', 'credit_log', 'credit_stress'):
            raise ValueError('invalid candidate feature/shape')
        if not np.isfinite(c['ridge']) or c['ridge'] <= 0:
            raise ValueError('positive ridge required')
    grid = labels.set_index('signal_date')
    if not set(origins) <= set(grid.index) or not set(eligible_dates) <= set(grid.index):
        raise ValueError('unknown origin')
    history = grid.loc[eligible_dates].sort_index()
    frozen, rows, audits = {}, [], []
    for day in origins:
        mature = history.loc[history.exit_date.notna() & (history.exit_date <= day)]
        if mature.log_excess.isna().any() or not (mature.index < day).all():
            raise ValueError('invalid matured history')
        baseline = float(mature.log_excess.mean()) if len(mature) else None
        for c in candidates:
            x = features[c['feature']].reindex(mature.index)
            train = mature.loc[np.isfinite(x)]
            if c['id'] not in frozen and len(train) >= minimum_training:
                model = fit_shape(x.loc[train.index].to_numpy(), train.log_excess.to_numpy(),
                                  shape=c['shape'], ridge=c['ridge'])
                frozen[c['id']] = dict(model=model, calibration_date=day,
                                       training_dates=train.index.tolist(), last_exit=train.exit_date.max())
            spec = frozen.get(c['id'])
            value = features.at[day, c['feature']] if day in features.index else np.nan
            prediction, reason = None, 'insufficient_training'
            if spec:
                if np.isfinite(value):
                    prediction = float(predict_shape(spec['model'], [value])[0])
                    reason = 'frozen_shape'
                else:
                    prediction, reason = baseline, 'missing_feature_baseline_fallback'
            rows.append(dict(candidate_id=c['id'], clock=clock, horizon_months=horizon,
                             signal_date=day, predicted_at=day, prediction=prediction,
                             baseline_prediction=baseline,
                             training_signal_dates=spec['training_dates'] if spec else train.index.tolist()))
            audits.append(dict(candidate_id=c['id'], clock=clock, horizon_months=horizon,
                               signal_date=day, reason=reason,
                               feature_value=float(value) if np.isfinite(value) else None,
                               calibration_date=spec['calibration_date'] if spec else None))
    return rows, audits, frozen
