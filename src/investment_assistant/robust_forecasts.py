"""Training-only Huber loss for small nonnegative fixed linear models."""
from itertools import combinations

import numpy as np


def validate_loss(spec):
    if (not isinstance(spec, dict) or set(spec) != {'kind', 'strength'}
            or spec['kind'] != 'huber' or not isinstance(spec['strength'], (int, float))
            or not np.isfinite(spec['strength']) or spec['strength'] <= 0):
        raise ValueError('positive finite fixed Huber strength required')


def fit_huber(x, y, *, ridge, loss, max_iterations=512):
    """Minimize 2 mean Huber + ridge beta²; intercept free, beta nonnegative.

    IRLS subproblems enumerate active slope subsets. Scaling and the threshold
    use only the supplied training data. This does not robustify future inputs.
    """
    validate_loss(loss)
    x, y = np.asarray(x, float), np.asarray(y, float)
    if (x.ndim != 2 or not 1 <= x.shape[1] <= 9 or len(x) < 2 or y.shape != (len(x),)
            or not np.isfinite(x).all() or not np.isfinite(y).all()
            or not np.isfinite(ridge) or ridge <= 0
            or type(max_iterations) is not int or max_iterations < 1):
        raise ValueError('finite training data, positive ridge and iteration budget required')
    n, dimension = x.shape
    center, scale = x.mean(0), x.std(0)
    scale = np.where(scale > 0, scale, 1.)
    z = (x-center)/scale
    target_scale = max(float(1.4826*np.median(np.abs(y-np.median(y)))), 1e-6)
    tau = loss['strength']*target_scale
    intercept, beta = float(np.median(y)), np.zeros(dimension)
    last_objective = float('inf')
    for iteration in range(1, max_iterations+1):
        residual = y-intercept-z@beta
        weights = np.minimum(1., tau/np.maximum(np.abs(residual), np.finfo(float).tiny))
        best = None
        for size in range(dimension+1):
            for active in combinations(range(dimension), size):
                ix = list(active)
                design = np.column_stack([np.ones(n), z[:, ix]])
                penalty = np.diag([0.] + [ridge]*len(ix))
                solution = np.linalg.solve(design.T@(weights[:, None]*design)/n+penalty,
                                           design.T@(weights*y)/n)
                slopes = np.zeros(dimension)
                slopes[ix] = solution[1:]
                if np.any(slopes < 0):
                    continue
                value = float(np.mean(weights*(y-solution[0]-z@slopes)**2)+ridge*(slopes@slopes))
                if best is None or value < best[0]:
                    best = value, float(solution[0]), slopes
        if best is None:
            raise ValueError('缺少可选拟合结果')
        _, intercept, beta = best
        residual = y-intercept-z@beta
        clipped = np.clip(residual, -tau, tau)
        objective = float(np.mean(np.where(np.abs(residual) <= tau, residual**2,
                                          2*tau*np.abs(residual)-tau**2))+ridge*(beta@beta))
        if objective > last_objective+1e-12:
            raise ArithmeticError('Huber objective increased')
        last_objective = objective
        gradient = -z.T@clipped/n+ridge*beta
        kkt = max(abs(float(clipped.mean())),
                  float(np.max(np.where(beta > 0, np.abs(gradient), np.maximum(-gradient, 0.)))))
        if kkt < 1e-11:
            return dict(mean=intercept, training_mean=float(y.mean()), center=center.tolist(),
                        scale=scale.tolist(), coefficient=beta.tolist(), ridge=float(ridge), n=n,
                        loss=objective, training_loss=dict(loss), target_scale=target_scale, tau=tau,
                        iterations=iteration, kkt=kkt, downweighted=int(np.sum(np.abs(residual) > tau)),
                        solver_active_sets=iteration*2**dimension)
    raise ArithmeticError('Huber solver did not converge within declared budget')
