"""Causal, explicitly scheduled expanding fits using the shared linear solver."""

import math

import numpy as np

from . import linear_forecasts as linear


def generate(
    features,
    labels,
    origins,
    eligible_dates,
    candidates,
    *,
    clock,
    horizon,
    minimum_training,
    max_fits,
    every_origins,
    training_eligible_dates=None,
    required_training_states=None,
):
    if type(every_origins) is not int or every_origins < 1:
        raise ValueError("positive original-origin update interval required")
    if list(origins) != sorted(set(origins)) or not set(origins) <= set(labels.signal_date):
        raise ValueError("ordered unique own-calendar origins required")
    # Reuse candidate, input, maturity-pool and state validation without fitting.
    linear.generate_linear(
        features,
        labels,
        [],
        eligible_dates,
        candidates,
        clock=clock,
        horizon=horizon,
        minimum_training=minimum_training,
        max_fits=len(candidates),
        training_eligible_dates=training_eligible_dates,
        required_training_states=required_training_states,
    )
    ceiling = len(candidates) * math.ceil(len(origins) / every_origins)
    if type(max_fits) is not int or max_fits < ceiling:
        raise ValueError("scheduled fit budget insufficient before fitting")
    grid = labels.set_index("signal_date")
    history = grid.loc[eligible_dates].sort_index()
    pool = eligible_dates if training_eligible_dates is None else training_eligible_dates
    states = required_training_states or []
    active: dict
    anchors: dict[str, int]
    active, anchors = {}, {}
    fits: list[dict]
    rows, audits, fits = [], [], []
    for origin_index, day in enumerate(origins):
        mature = history.loc[history.exit_date.notna() & (history.exit_date <= day)]
        if mature.log_excess.isna().any() or not (mature.index < day).all():
            raise ValueError("only finite mature prior outcomes may train")
        baseline = float(mature.log_excess.mean()) if len(mature) else None
        for candidate in candidates:
            cid, keys = candidate["id"], candidate["features"]
            x = features.reindex(mature.index)[keys]
            train = mature.loc[np.isfinite(x).all(axis=1) & mature.index.isin(pool)]
            covered = all(r["sufficient"] for r in linear.training_state_coverage(features, train.index, states))
            ready = day >= candidate.get("fit_not_before", "") and len(train) >= minimum_training and covered
            previous = active.get(cid)
            due = cid not in anchors or (origin_index - anchors[cid]) % every_origins == 0
            changed = previous is None or train.index.tolist() != previous["training_dates"]
            update_reason = "not_scheduled"
            if due:
                update_reason = (
                    "insufficient_training_or_state"
                    if not ready
                    else "no_new_mature_labels"
                    if not changed
                    else "fitted"
                )
                if ready and changed:
                    if len(fits) >= max_fits:
                        raise ValueError("actual scheduled fit budget exceeded")
                    if candidate.get("training_loss"):
                        model = linear.fit_huber(
                            x.loc[train.index].to_numpy(),
                            train.log_excess.to_numpy(),
                            ridge=candidate["ridge"],
                            loss=candidate["training_loss"],
                        )
                    else:
                        model = linear.fit_linear(
                            x.loc[train.index].to_numpy(),
                            train.log_excess.to_numpy(),
                            ridge=candidate["ridge"],
                            basis=candidate.get("basis"),
                        )
                    fitted = dict(
                        candidate_id=cid,
                        clock=clock,
                        horizon_months=horizon,
                        model=model,
                        features=keys,
                        calibration_date=day,
                        training_dates=train.index.tolist(),
                        last_exit=train.exit_date.max(),
                        origin_index=origin_index,
                        model_version=f"{cid}:{clock}:{horizon}:{day}",
                    )
                    if candidate.get("basis"):
                        fitted["terms"] = linear.basis_terms(keys, candidate["basis"])
                    fits.append(fitted)
                    active[cid] = fitted
                    anchors.setdefault(cid, origin_index)
            spec = active.get(cid)
            current = features.reindex([day])[keys].to_numpy()
            prediction, reason = None, "insufficient_training_or_state"
            if spec:
                if np.isfinite(current).all():
                    prediction = float(linear.predict_linear(spec["model"], current)[0])
                    reason = "scheduled_frozen_version"
                else:
                    prediction, reason = baseline, "missing_feature_baseline_fallback"
            rows.append(
                dict(
                    candidate_id=cid,
                    clock=clock,
                    horizon_months=horizon,
                    signal_date=day,
                    predicted_at=day,
                    prediction=prediction,
                    baseline_prediction=baseline,
                    training_signal_dates=spec["training_dates"] if spec else train.index.tolist(),
                )
            )
            audits.append(
                dict(
                    candidate_id=cid,
                    clock=clock,
                    horizon_months=horizon,
                    signal_date=day,
                    reason=reason,
                    update_reason=update_reason,
                    calibration_date=spec["calibration_date"] if spec else None,
                    model_version=spec["model_version"] if spec else None,
                    training_n=len(spec["training_dates"]) if spec else len(train),
                )
            )
    return rows, audits, active, fits
