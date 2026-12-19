"""Causal, one-time affine return calibration with explicit degeneracy.

The same nonnegative affine function applies to all later finite inputs. Zero
slopes preserve weak order but lose discrimination; no positive floor is imposed.
Evaluation and candidate selection remain in the shared forecast evaluator.
"""
from __future__ import annotations

import numpy as np


def fit_fixed(x, y, years, *, mode, ridge=1.0):
    x, y, years = np.asarray(x, float), np.asarray(y, float), np.asarray(years)
    if (x.ndim != 1 or y.shape != x.shape or years.shape != x.shape or len(x) < 2
            or not np.isfinite(x).all() or not np.isfinite(y).all()
            or not np.isfinite(ridge) or ridge < 0 or mode not in ('level', 'within_year')):
        raise ValueError('finite paired data, years, mode and nonnegative ridge required')
    center, mean = float(x.mean()), float(y.mean())
    dx, dy = x - center, y - mean
    if mode == 'within_year':
        dx, dy = dx.copy(), dy.copy()
        for year in np.unique(years):
            mask = years == year
            dx[mask] = x[mask] - x[mask].mean()
            dy[mask] = y[mask] - y[mask].mean()
    scale = float(np.sqrt(np.mean(dx**2)))
    covariance = float(np.mean(dx * dy))
    beta = max(0., covariance / (scale * scale)) / (1. + ridge) if scale > 0 else 0.
    return dict(mode=mode, ridge=float(ridge), center=center, mean=mean, beta=beta,
                scale=scale, raw_covariance=covariance, n=len(x),
                ordering='strictly_increasing' if beta > 0 else 'constant_insufficient_discrimination')


def generate_fixed(features, labels, origins, eligible_dates, candidates, *, clock,
                   horizon, minimum_training=60, max_fits):
    """Freeze each scalar calibration at its FIRST sufficiently mature origin.

    Initial calibration uses every then-mature eligible row with a known input.
    Later labels update only the benchmark. Missing current inputs use that same
    origin's benchmark, recorded as an exception outside the order guarantee.
    """
    if (not features.index.is_unique or list(features.index) != sorted(features.index)
            or not labels.signal_date.is_unique or len(set(origins)) != len(origins)
            or list(origins) != sorted(origins) or len(set(eligible_dates)) != len(eligible_dates)):
        raise ValueError('unique ordered feature and origin registries required')
    if (type(minimum_training) is not int or minimum_training < 2
            or type(max_fits) is not int or len(candidates) > max_fits):
        raise ValueError('explicit training and sufficient fit budget required')
    ids = [c['id'] for c in candidates]
    if not ids or len(set(ids)) != len(ids):
        raise ValueError('unique candidates required')
    for c in candidates:
        if (c['feature'] not in features or c['mode'] not in ('level', 'within_year')
                or not np.isfinite(c['ridge']) or c['ridge'] < 0):
            raise ValueError('invalid candidate feature, mode or ridge')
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
                model = fit_fixed(x.loc[train.index], train.log_excess,
                                  train.entry_date.str[:4], mode=c['mode'], ridge=c['ridge'])
                frozen[c['id']] = dict(model=model, calibration_date=day,
                                       training_dates=train.index.tolist(), last_exit=train.exit_date.max())
            spec = frozen.get(c['id'])
            current = features.at[day, c['feature']] if day in features.index else np.nan
            prediction, reason = None, 'insufficient_training'
            if spec:
                if np.isfinite(current):
                    model = spec['model']
                    prediction = float(model['mean'] + model['beta'] * (current - model['center']))
                    reason = 'frozen_calibration'
                else:
                    prediction, reason = baseline, 'missing_feature_baseline_fallback'
            if prediction is not None and not np.isfinite(prediction):
                raise ValueError('nonfinite extrapolation; no clipping or replacement allowed')
            rows.append(dict(candidate_id=c['id'], clock=clock, horizon_months=horizon,
                             signal_date=day, predicted_at=day, prediction=prediction,
                             baseline_prediction=baseline,
                             training_signal_dates=spec['training_dates'] if spec else train.index.tolist()))
            audits.append(dict(candidate_id=c['id'], clock=clock, horizon_months=horizon,
                               signal_date=day, reason=reason,
                               feature_value=float(current) if np.isfinite(current) else None,
                               calibration_date=spec['calibration_date'] if spec else None,
                               training_last_exit=spec['last_exit'] if spec else None))
    return rows, audits, frozen
