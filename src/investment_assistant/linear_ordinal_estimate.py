"""Signed, fixed-regularization mature-case estimates for ordinal research."""
import hashlib
import math

import numpy as np


def fit(history, *, entry_years, regularization, weighting):
    h = np.array(history, dtype=float, order='C', copy=True)
    years = np.asarray(entry_years, str)
    if (h.ndim != 2 or not 3 <= h.shape[1] <= 10 or not np.isfinite(h).all()
            or years.shape != (len(h),) or any(len(y) != 4 or not y.isdigit() for y in years)
            or (h[:, -1] < 0).any() or (h[:, -1] > 1).any()):
        raise ValueError('finite state/return/drawdown cases and explicit entry years required')
    if (not np.isfinite(regularization) or regularization <= 0
            or weighting not in {'case_equal', 'entry_year_equal'}):
        raise ValueError('fixed positive regularization and declared weighting required')
    identity = hashlib.sha256(h.tobytes() + '|'.join(years).encode()
        + repr((regularization, weighting)).encode()).hexdigest()
    if len(h) < 2:
        return dict(n=len(h), dimensions=h.shape[1]-2, fit_id=identity, analytic_seed=True)
    weights = np.full(len(h), 1 / len(h))
    if weighting == 'entry_year_equal':
        unique, counts = np.unique(years, return_counts=True)
        by_year = dict(zip(unique, counts, strict=False))
        weights = np.asarray([1 / (len(unique) * by_year[year]) for year in years])
    # Fixed scalar reductions keep full-path, cached and single-query fits identical.
    center = np.asarray([math.fsum(float(w*v) for w, v in zip(weights, column, strict=False)) for column in h.T])
    x, y = h[:, :-2] - center[:-2], h[:, -2:] - center[-2:]
    p = x.shape[1]
    gram = np.asarray([[math.fsum(float(w*a*b) for w, a, b in zip(weights, x[:, i], x[:, j], strict=False))
                        for j in range(p)] for i in range(p)])
    cross = np.asarray([[math.fsum(float(w*a*b) for w, a, b in zip(weights, x[:, i], y[:, j], strict=False))
                         for j in range(2)] for i in range(p)])
    gram += np.eye(p) * regularization
    coefficients = np.linalg.solve(gram, cross)
    return dict(n=len(h), dimensions=p, fit_id=identity, analytic_seed=False, center=center,
                coefficients=coefficients, effective_n=1 / math.fsum(float(w*w) for w in weights),
                normal_equation_error=float(np.max(np.abs(gram @ coefficients - cross))))


def predict(fitted, query, *, kind, bandwidth, penalty, width):
    q = np.asarray(query, float)
    if (q.shape != (fitted['dimensions'],) or not np.isfinite(q).all()
            or kind not in {'conditional_relative_return', 'conditional_relative_joint'}
            or not np.isfinite(width) or width <= 0 or not np.isfinite(penalty) or penalty < 0
            or bandwidth != 1.):
        raise ValueError('relative linear estimator with valid scale and bandwidth=1 placeholder required')
    result = dict(fit_id=fitted['fit_id'], analytic_seed=fitted['analytic_seed'])
    if fitted['analytic_seed']:
        return dict(result, score=5., predicted_return=None, predicted_drawdown=None, effective_n=0.)
    center, coef = fitted['center'], fitted['coefficients']
    delta = q - center[:-2]
    predictions = center[-2:] + np.asarray([math.fsum(float(a*b) for a, b in zip(delta, column, strict=False)) for column in coef.T])
    risk_raw = float(predictions[1])
    risk = float(np.clip(risk_raw, 0., 1.))
    utility = float(predictions[0] - center[-2])
    if kind == 'conditional_relative_joint':
        utility -= penalty * (risk - center[-1])
    result.update(score=float(5 + 5*np.tanh(utility/width)), predicted_return=float(predictions[0]),
        predicted_drawdown=risk, unbounded_drawdown=risk_raw, drawdown_clipped=risk != risk_raw,
        reference_return=float(center[-2]), reference_drawdown=float(center[-1]), relative_utility=utility,
        effective_n=fitted['effective_n'], coefficient_return=coef[:, 0].tolist(),
        coefficient_drawdown=coef[:, 1].tolist(), state_center=center[:-2].tolist(),
        normal_equation_error=fitted['normal_equation_error'])
    return result
