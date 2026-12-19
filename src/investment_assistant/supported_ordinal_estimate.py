"""Fixed similarity/support shrinkage for mature-case ordinal research only."""
import numpy as np

from .learned_ordinal_research import estimate as legacy_estimate


def quantile(values, weights, probability):
    """Left-continuous empirical inverse CDF, retaining all observations and ties."""
    order = np.argsort(values, kind='stable')
    index = np.searchsorted(np.cumsum(weights[order]), probability, side='left')
    return float(values[order[min(index, len(order) - 1)]])


def estimate(history, query, *, entry_years, support, kind, bandwidth, penalty, width):
    # Reuse the existing shape, finite-value, scale and economic-unit checks.
    legacy = legacy_estimate(history, query, kind=kind, bandwidth=bandwidth, penalty=penalty, width=width)
    if kind not in {'conditional_relative_return', 'conditional_relative_joint', 'conditional_risk'}:
        raise ValueError('supported estimator requires relative return/joint or relative risk')
    if set(support) != {'mode', 'prior_years', 'risk_quantile'}:
        raise ValueError('explicit support mode, prior years and risk quantile required')
    mode, prior, probability = support['mode'], support['prior_years'], support['risk_quantile']
    if (mode not in {'nearest_similarity', 'nearest_similarity_entry_year'}
            or not np.isfinite(prior) or prior <= 0
            or probability is not None and (not np.isfinite(probability) or not 0 < probability < 1)):
        raise ValueError('fixed valid support/quantile parameters required')
    h, q = np.asarray(history, float), np.asarray(query, float)
    years = np.asarray(entry_years, str)
    if years.shape != (len(h),) or any(len(y) != 4 or not y.isdigit() for y in years):
        raise ValueError('one explicit entry year per mature case required')
    result = dict(legacy, nearest_similarity=0., year_effective_n=0., shrinkage=0.,
                  local_return=None, local_drawdown=None, local_stress_drawdown=None,
                  stress_drawdown=None, reference_stress_drawdown=None, risk_quantile=probability,
                  risk_statistic='mean' if probability is None else 'empirical_upper_quantile')
    if len(h) < 2:
        return result
    exponent = -np.sum((h[:, :-2] - q) ** 2, axis=1) / (2 * bandwidth ** 2)
    weights = np.exp(exponent - exponent.max())
    weights /= weights.sum()
    similarity = float(np.exp(exponent.max()))
    year_weights = np.asarray([weights[years == year].sum() for year in np.unique(years)])
    year_n = float(1 / sum(float(weight) ** 2 for weight in year_weights))
    alpha = similarity * (year_n / (year_n + prior) if mode == 'nearest_similarity_entry_year' else 1.)
    local_y, local_d = weights @ h[:, -2], weights @ h[:, -1]
    base_y, base_d = h[:, -2:].mean(axis=0)
    if probability is None:
        local_risk, base_risk = local_d, base_d
    else:
        local_risk = quantile(h[:, -1], weights, probability)
        base_risk = quantile(h[:, -1], np.full(len(h), 1 / len(h)), probability)
    predicted_y = base_y + alpha * (local_y - base_y)
    predicted_d = base_d + alpha * (local_d - base_d)
    stress_d = base_risk + alpha * (local_risk - base_risk)
    # Difference form avoids cancellation when alpha is nearly zero.
    utility = alpha * (local_y - base_y)
    if kind == 'conditional_relative_joint':
        utility -= penalty * alpha * (local_risk - base_risk)
    elif kind == 'conditional_risk':
        utility = -alpha * (local_risk - base_risk)
    result.update(score=float(5 + 5 * np.tanh(utility / width)), predicted_return=float(predicted_y),
                  predicted_drawdown=float(predicted_d), reference_return=float(base_y),
                  reference_drawdown=float(base_d), relative_utility=float(utility),
                  nearest_similarity=similarity, year_effective_n=year_n, shrinkage=float(alpha),
                  local_return=float(local_y), local_drawdown=float(local_d),
                  local_stress_drawdown=float(local_risk), stress_drawdown=float(stress_d),
                  reference_stress_drawdown=float(base_risk))
    return result
