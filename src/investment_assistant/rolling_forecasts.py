"""Small, causal single-feature forecasts; evaluation stays in forecast_research.

Callers must freeze inputs, formula, origins and fit budget before invoking this
generator. No model selection, full-sample normalization or outcome filtering.
"""
from __future__ import annotations

import numpy as np


def fit_scalar(x, y, ridge=1.0):
    """Nonnegative standardized ridge with an unpenalized intercept."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    if (x.ndim != 1 or y.shape != x.shape or len(x) < 2
            or not np.isfinite(x).all() or not np.isfinite(y).all()
            or not np.isfinite(ridge) or ridge < 0):
        raise ValueError('finite paired training data and nonnegative ridge required')
    center, scale, mean = float(x.mean()), float(x.std()), float(y.mean())
    z = (x - center) / scale if scale > 0 else np.zeros(len(x))
    slope = max(0., float(np.mean(z * (y - mean)))) / (1. + ridge) if scale > 0 else 0.
    return dict(center=center, scale=scale, mean=mean, slope=slope, ridge=float(ridge), n=len(x))


def predict_scalar(model, x):
    if not np.isfinite(x):
        raise ValueError('missing current input needs an explicit caller fallback')
    return model['mean'] + (model['slope'] * (x - model['center']) / model['scale']
                            if model['scale'] > 0 else 0.)


def generate(features, labels, origins, eligible_dates, candidates, *, clock,
             horizon, minimum_training=60, max_fits):
    """Generate frozen-import rows and audit trails for one horizon/clock.

    features: date-indexed raw features, already aligned to their availability.
    candidates: [{id, feature, ridge}]; signs belong in the frozen feature rules.
    Missing current features use the contemporaneous baseline, explicitly logged.
    Insufficient training stays null. The baseline uses ALL eligible mature labels,
    whereas fitting uses that candidate's finite historical feature observations.
    """
    if not features.index.is_unique or list(features.index) != sorted(features.index):
        raise ValueError('feature dates must be unique and ordered')
    if (type(minimum_training) is not int or minimum_training < 2
            or type(max_fits) is not int or max_fits < 0):
        raise ValueError('explicit training and fit limits required')
    grid = labels.set_index('signal_date')
    if not grid.index.is_unique:
        raise ValueError('label dates must be unique')
    if (len(set(origins)) != len(origins) or list(origins) != sorted(origins)
            or len(set(eligible_dates)) != len(eligible_dates)
            or not set(origins) <= set(grid.index) or not set(eligible_dates) <= set(grid.index)):
        raise ValueError('invalid origin registry')
    ids = [c['id'] for c in candidates]
    if not ids or len(set(ids)) != len(ids):
        raise ValueError('unique candidates required')
    for c in candidates:
        if c['feature'] not in features or not np.isfinite(c['ridge']) or c['ridge'] < 0:
            raise ValueError('invalid feature or ridge')
    # Refuse before any fitting, not partway through an oversized experiment.
    if len(origins) * len(candidates) > max_fits:
        raise ValueError('planned maximum fits exceed budget')
    history = grid.loc[eligible_dates].sort_index()
    rows, audits = [], []
    for day in origins:
        mature = history.loc[history.exit_date.notna() & (history.exit_date <= day)]
        if mature.log_excess.isna().any() or not (mature.index < day).all():
            raise ValueError('mature history must have finite prior outcomes')
        baseline = float(mature.log_excess.mean()) if len(mature) else None
        for c in candidates:
            x = features[c['feature']].reindex(mature.index)
            train = mature.loc[np.isfinite(x)]
            dates = train.index.tolist()
            current = features.at[day, c['feature']] if day in features.index else np.nan
            model, prediction, reason = None, None, 'insufficient_training'
            if len(train) >= minimum_training:
                if np.isfinite(current):
                    model = fit_scalar(x.loc[dates].to_numpy(), train.log_excess.to_numpy(), c['ridge'])
                    prediction, reason = float(predict_scalar(model, current)), 'fitted'
                else:
                    prediction, reason = baseline, 'missing_feature_baseline_fallback'
            rows.append(dict(candidate_id=c['id'], clock=clock, horizon_months=horizon,
                             signal_date=day, predicted_at=day, prediction=prediction,
                             baseline_prediction=baseline, training_signal_dates=dates))
            audits.append(dict(candidate_id=c['id'], clock=clock, horizon_months=horizon,
                               signal_date=day, reason=reason, model=model,
                               feature_value=float(current) if np.isfinite(current) else None,
                               training_n=len(train), training_last_exit=train.exit_date.max() if len(train) else None,
                               baseline_n=len(mature)))
    return rows, audits
