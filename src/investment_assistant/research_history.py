"""Extend a research input's history while protecting its existing observations."""
import numpy as np
import pandas as pd

from .native_score_research import align_observations


def extend_aligned_series(observed, calendar, existing, *, lag, carry):
    """Reuse the established event clock; an overlap revision blocks admission."""
    aligned = align_observations(observed, pd.DatetimeIndex(calendar), lag=lag, carry=carry)
    overlap = existing.dropna()
    rebuilt = aligned.value.reindex(pd.DatetimeIndex(overlap.index))
    if not np.allclose(overlap.to_numpy(), rebuilt.to_numpy(), rtol=0, atol=1e-12):
        raise ValueError('history extension differs from existing aligned observations')
    return aligned


def complete_difference_feature(existing, aligned, price_calendar, *, periods, sign, unit_scale):
    """Compute in the original price calendar; fill gaps, never revise old values."""
    if (type(periods) is not int or periods < 1 or sign not in (-1, 1)
            or not np.isfinite(unit_scale) or unit_scale <= 0):
        raise ValueError('declared difference period, direction and unit scale required')
    values = aligned.value.reindex(pd.DatetimeIndex(price_calendar))
    expected = (sign*values.diff(periods)/unit_scale).reindex(pd.DatetimeIndex(existing.index))
    old = existing.to_numpy(dtype=float)
    new = expected.to_numpy(dtype=float)
    finite = np.isfinite(old)
    if not np.allclose(old[finite], new[finite], rtol=0, atol=1e-14):
        raise ValueError('history extension changes an existing feature')
    result = existing.copy()
    result.loc[~finite] = new[~finite]
    source = aligned.source_date.reindex(pd.DatetimeIndex(price_calendar))
    evidence = pd.DataFrame(dict(current_source=source, previous_source=source.shift(periods)))
    evidence = evidence.reindex(pd.DatetimeIndex(existing.index))
    evidence.index = existing.index
    return result, evidence


def rebase_frozen_forecasts(rows, labels, eligible_dates):
    """A common expanded benchmark; preserve frozen predictions and training lists."""
    if not eligible_dates or len(eligible_dates) != len(set(eligible_dates)):
        raise ValueError('unique baseline eligible dates required')
    grids = {h: frame.set_index('signal_date').loc[eligible_dates] for h, frame in labels.items()}
    output, changes = [], []
    for row in rows:
        history = grids[row['horizon_months']]
        at = row['predicted_at']
        mature = history.loc[history.exit_date.notna() & (history.exit_date <= at)]
        if not (mature.index < at).all() or mature.log_excess.isna().any():
            raise ValueError('only prior mature labels may update the benchmark')
        baseline = float(mature.log_excess.mean()) if len(mature) else None
        output.append(dict(row, baseline_prediction=baseline))
        changes.append(dict(candidate_id=row['candidate_id'], clock=row['clock'], horizon_months=row['horizon_months'],
            signal_date=row['signal_date'], previous_baseline=row['baseline_prediction'], baseline=baseline,
            mature_n=len(mature)))
    return output, dict(predictions_changed=0, training_lists_changed=0, changes=changes)
