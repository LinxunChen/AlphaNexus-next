"""Predeclared origin eligibility, separate from outcome maturity or price end."""
import pandas as pd


def bounds(cohort):
    spec = cohort.get('origin_eligibility')
    if spec is None:
        return None, None
    if not isinstance(spec, dict) or not spec or set(spec) - {'signal_date_gte', 'signal_date_lte'}:
        raise ValueError('explicit signal-date origin eligibility required')
    for day in spec.values():
        if not isinstance(day, str) or pd.Timestamp(day).strftime('%Y-%m-%d') != day:
            raise ValueError('origin eligibility requires ISO dates')
    low, high = spec.get('signal_date_gte'), spec.get('signal_date_lte')
    if low and high and low > high:
        raise ValueError('origin eligibility bounds are reversed')
    return low, high


def eligible(signal, limits):
    low, high = limits
    return (low is None or signal >= low) and (high is None or signal <= high)
