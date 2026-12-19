"""One-time constrained linear forecasts over a small, declared feature set."""
from datetime import date
from itertools import combinations

import numpy as np

from .robust_forecasts import fit_huber, validate_loss


def validate_basis(basis, feature_count):
    """A fixed, low-dimensional shape; no learned cutoffs or future scaling."""
    if basis is None:
        return
    if isinstance(basis, dict) and basis.get('kind') == 'split_linear':
        if (set(basis) != {'kind', 'index', 'knot'}
                or type(basis['index']) is not int or not 0 <= basis['index'] < feature_count
                or basis['knot'] not in ('zero', 'training_median')):
            raise ValueError('split basis requires a valid input index and fixed knot rule')
        return
    if (not isinstance(basis, dict) or set(basis) != {'kind', 'width'}
            or basis['kind'] not in ('saturating', 'joint_weak')
            or not isinstance(basis['width'], (int, float))
            or not np.isfinite(basis['width']) or basis['width'] <= 0
            or (basis['kind'] == 'joint_weak' and feature_count != 2)):
        raise ValueError('valid fixed basis kind/width and feature count required')


def basis_terms(features, basis=None):
    validate_basis(basis, len(features))
    terms = list(features)
    if basis and basis['kind'] == 'split_linear':
        i = basis['index']
        terms[i] = features[i] + '_left'
        terms.append(features[i] + '_right')
    if basis and basis['kind'] == 'joint_weak':
        terms.append('joint_weak(' + ','.join(features) + ')')
    if len(set(terms)) != len(terms):
        raise ValueError('unique basis terms required')
    return terms


def basis_values(basis, x, *, linearize=()):
    """Evaluate frozen training-only scaling; optional map deletion never refits."""
    x = np.asarray(x, float)
    if (x.ndim != 2 or x.shape[1] != len(basis['raw_center'])
            or not np.isfinite(x).all()):
        raise ValueError('finite matrix with original feature count required')
    z = (x - basis['raw_center']) / basis['raw_scale']
    if basis['kind'] == 'split_linear':
        i = basis['index']
        if linearize and tuple(linearize) != (i,):
            raise ValueError('only the split input can be linearized')
        cut = (basis['cut'] - basis['raw_center'][i]) / basis['raw_scale'][i]
        right = np.maximum(z[:, i] - cut, 0.)
        left = np.minimum(z[:, i], cut)
        if linearize:
            # Training-frequency average slope, anchored at the training mean.
            # Keep every fitted coefficient and scale; do not fit a replacement.
            weight = basis['left_fraction']
            left = basis['left_mean'] + weight*z[:, i]
            right = basis['right_mean'] + (1-weight)*z[:, i]
        z[:, i] = left
        return np.column_stack([z, right])
    if basis['kind'] == 'saturating':
        if any(type(i) is not int or not 0 <= i < x.shape[1] for i in linearize):
            raise ValueError('valid linearized input indices required')
        values = basis['width'] * np.tanh(z / basis['width'])
        for i in linearize:
            values[:, i] = z[:, i]
        return values
    if linearize:
        raise ValueError('map deletion is only defined for saturating basis')
    weak = .5 * (1 - np.tanh(z / basis['width']))
    return np.column_stack([z, -weak[:, 0] * weak[:, 1]])


def fit_linear(x, y, *, ridge=1., basis=None):
    """Nonnegative least squares/ridge; unpenalized intercept, frozen scaling."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    if (x.ndim != 2 or not 1 <= x.shape[1] <= 9 or len(x) < 2 or y.shape != (len(x),)
            or not np.isfinite(x).all() or not np.isfinite(y).all()
            or not np.isfinite(ridge) or ridge < 0):
        raise ValueError('finite training matrix and nonnegative ridge required')
    validate_basis(basis, x.shape[1])
    frozen_basis = None
    if basis:
        raw_scale = x.std(0)
        frozen_basis = dict(basis, raw_center=x.mean(0).tolist(),
                            raw_scale=np.where(raw_scale > 0, raw_scale, 1.).tolist())
        if basis['kind'] == 'split_linear':
            i = basis['index']
            cut = 0. if basis['knot'] == 'zero' else float(np.median(x[:, i]))
            if not (np.any(x[:, i] < cut) and np.any(x[:, i] > cut)):
                raise ValueError('split knot requires training support on both sides')
            z = (x[:, i]-frozen_basis['raw_center'][i])/frozen_basis['raw_scale'][i]
            kz = (cut-frozen_basis['raw_center'][i])/frozen_basis['raw_scale'][i]
            frozen_basis.update(cut=cut, left_fraction=float(np.mean(x[:, i] <= cut)),
                                left_mean=float(np.minimum(z, kz).mean()),
                                right_mean=float(np.maximum(z-kz, 0.).mean()))
        x = basis_values(frozen_basis, x)
    center, scale, mean = x.mean(0), x.std(0), float(y.mean())
    scale = np.where(scale > 0, scale, 1.)
    z = (x-center)/scale
    gram = z.T@z/len(x) + ridge*np.eye(x.shape[1])
    rhs = z.T@(y-mean)/len(x)
    best = None
    for size in range(x.shape[1]+1):
        for active in combinations(range(x.shape[1]), size):
            beta = np.zeros(x.shape[1])
            if active:
                ix = list(active)
                beta[ix] = (np.linalg.lstsq(z[:, ix], y-mean, rcond=None)[0] if ridge == 0 else
                            np.linalg.solve(gram[np.ix_(ix, ix)], rhs[ix]))
            if (beta < 0).any():
                continue
            loss = float(np.mean((y-mean-z@beta)**2) + ridge*(beta@beta))
            if best is None or loss < best[0]:
                best = loss, beta
    if best is None:
        raise ValueError('缺少可选拟合结果')
    loss, beta = best
    gradient = gram@beta-rhs
    assert np.all(gradient[beta == 0] >= -1e-12)
    assert np.all(np.abs(gradient[beta > 0]) < 1e-12)
    model = dict(mean=mean, center=center.tolist(), scale=scale.tolist(), coefficient=beta.tolist(),
                 ridge=float(ridge), n=len(x), loss=loss, solver_active_sets=2**x.shape[1])
    if frozen_basis:
        model['basis'] = frozen_basis
    return model


def predict_linear(model, x, *, linearize=()):
    x = np.asarray(x, float)
    if model.get('basis'):
        x = basis_values(model['basis'], x, linearize=linearize)
    elif linearize:
        raise ValueError('no nonlinear map to delete')
    if (x.ndim != 2 or x.shape[1] != len(model['coefficient']) or not np.isfinite(x).all()):
        raise ValueError('finite matrix with fitted feature count required')
    return model['mean'] + ((x-model['center'])/model['scale'])@np.asarray(model['coefficient'])


def training_state_coverage(features, training_dates, states):
    """Count only declared, input-known states in the current mature training pool."""
    result = []
    for rule in states:
        if (rule.get('feature') not in features or rule.get('operator') not in ('lt', 'ge')
                or not np.isfinite(rule.get('threshold', np.nan))
                or type(rule.get('minimum_n')) is not int or rule['minimum_n'] < 1):
            raise ValueError('valid predeclared training states required')
        values = features.reindex(training_dates)[rule['feature']].to_numpy(dtype=float)
        mask = values < rule['threshold'] if rule['operator'] == 'lt' else values >= rule['threshold']
        count = int((np.isfinite(values) & mask).sum())
        result.append(dict(**rule, n=count, sufficient=count >= rule['minimum_n']))
    return result


def generate_linear(features, labels, origins, eligible_dates, candidates, *, clock,
                    horizon, minimum_training=60, max_fits, training_eligible_dates=None,
                    required_training_states=None):
    """Freeze at first sufficient mature history; missing inputs use benchmark."""
    if (not features.index.is_unique or list(features.index) != sorted(features.index)
            or not labels.signal_date.is_unique or list(origins) != sorted(set(origins))
            or len(set(eligible_dates)) != len(eligible_dates)):
        raise ValueError('unique ordered features, labels and origins required')
    if (type(max_fits) is not int or len(candidates) > max_fits
            or type(minimum_training) is not int or minimum_training < 2):
        raise ValueError('explicit fit budget and training support required')
    states = required_training_states or []
    training_state_coverage(features, [], states)
    ids = [c['id'] for c in candidates]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError('unique candidates required')
    for c in candidates:
        if (not c['features'] or len(c['features']) != len(set(c['features']))
                or not set(c['features']) <= set(features) or len(c['features']) > 9
                or not np.isfinite(c['ridge']) or c['ridge'] < 0):
            raise ValueError('valid declared features and ridge required')
        validate_basis(c.get('basis'), len(c['features']))
        if c.get('training_loss'):
            validate_loss(c['training_loss'])
            if c.get('basis') or c['ridge'] <= 0:
                raise ValueError('Huber research requires linear inputs and positive ridge')
        start = c.get('fit_not_before')
        if start is not None:
            try:
                valid_start = isinstance(start, str) and date.fromisoformat(start).isoformat() == start
            except (ValueError, TypeError):
                valid_start = False
            if not valid_start:
                raise ValueError('fit_not_before must be an ISO session date')
    grid = labels.set_index('signal_date')
    if not set(origins) <= set(grid.index) or not set(eligible_dates) <= set(grid.index):
        raise ValueError('unknown origin')
    history = grid.loc[eligible_dates].sort_index()
    training_pool = eligible_dates if training_eligible_dates is None else training_eligible_dates
    if (list(training_pool) != sorted(set(training_pool))
            or not set(training_pool) <= set(eligible_dates) or not training_pool):
        raise ValueError('training eligible dates must be a nonempty ordered subset of baseline history')
    frozen, rows, audits = {}, [], []
    for day in origins:
        mature = history.loc[history.exit_date.notna() & (history.exit_date <= day)]
        if mature.log_excess.isna().any() or not (mature.index < day).all():
            raise ValueError('invalid matured history')
        baseline = float(mature.log_excess.mean()) if len(mature) else None
        for c in candidates:
            x = features.reindex(mature.index)[c['features']]
            train = mature.loc[np.isfinite(x).all(axis=1) & mature.index.isin(training_pool)]
            ready = day >= c.get('fit_not_before', '')
            covered = all(r['sufficient'] for r in training_state_coverage(features, train.index, states))
            if c['id'] not in frozen and ready and len(train) >= minimum_training and covered:
                if c.get('training_loss'):
                    model = fit_huber(x.loc[train.index].to_numpy(), train.log_excess.to_numpy(),
                                      ridge=c['ridge'], loss=c['training_loss'])
                else:
                    model = fit_linear(x.loc[train.index].to_numpy(), train.log_excess.to_numpy(),
                                       ridge=c['ridge'], basis=c.get('basis'))
                frozen[c['id']] = dict(model=model, features=c['features'], calibration_date=day,
                                       training_dates=train.index.tolist(), last_exit=train.exit_date.max())
                if c.get('basis'):
                    frozen[c['id']]['terms'] = basis_terms(c['features'], c['basis'])
            spec = frozen.get(c['id'])
            current = features.reindex([day])[c['features']].to_numpy()
            prediction, reason = None, 'insufficient_training' if ready else 'before_registered_training_date'
            if ready and len(train) >= minimum_training and not covered:
                reason = 'insufficient_state_coverage'
            if spec:
                if np.isfinite(current).all():
                    prediction = float(predict_linear(spec['model'], current)[0])
                    reason = 'frozen_nonlinear_basis' if spec.get('terms') else 'frozen_linear'
                else:
                    prediction, reason = baseline, 'missing_feature_baseline_fallback'
            rows.append(dict(candidate_id=c['id'], clock=clock, horizon_months=horizon,
                             signal_date=day, predicted_at=day, prediction=prediction,
                             baseline_prediction=baseline,
                             training_signal_dates=spec['training_dates'] if spec else train.index.tolist()))
            audits.append(dict(candidate_id=c['id'], clock=clock, horizon_months=horizon,
                               signal_date=day, reason=reason,
                               calibration_date=spec['calibration_date'] if spec else None))
    return rows, audits, frozen
