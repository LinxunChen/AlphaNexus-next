"""Compose declared linear forecasts in a fixed initial coordinate reference.

No fitting, date selection, display mapping or financial evaluation occurs here.
The caller must bind the actually available initial and active model versions.
"""

import math

import numpy as np


def _coordinates(model):
    if model.get("basis"):
        raise ValueError("only plain linear models have raw-coordinate slopes")
    center, scale, beta = [np.asarray(model[key], dtype=float) for key in ("center", "scale", "coefficient")]
    mean = float(model["mean"])
    if (
        center.ndim != 1
        or not len(center)
        or center.shape != scale.shape
        or center.shape != beta.shape
        or not np.isfinite(mean)
        or not all(np.isfinite(v).all() for v in [center, scale, beta])
        or (scale <= 0).any()
        or (beta < 0).any()
    ):
        raise ValueError("finite matching vectors, positive scales and nonnegative coefficients required")
    return mean, center, scale, beta / scale


def anchor_model(initial, active, *, mode):
    """Return a model for the shared predictor and an explicit zero-slope fallback.

    Modes: fixed initial mean/center (anchor); also fixed raw L1 slope sum
    (direction); or fixed initial slope/center with active mean only (level).
    Raw input units and ordering must match, a provenance duty of the caller.
    """
    if mode not in {"anchor", "direction", "level"}:
        raise ValueError("declared anchor, direction or level mode required")
    m0, c0, s0, a0 = _coordinates(initial)
    mt, ct, _, at = _coordinates(active)
    if c0.shape != ct.shape:
        raise ValueError("initial and active feature counts must match")
    fallback = None
    mean, slopes = m0, at
    if mode == "level":
        mean, slopes = mt, a0
    elif mode == "direction":
        total = math.fsum(map(float, at))
        if total == 0:
            slopes, fallback = a0, "zero_active_slope_use_initial"
        else:
            slopes = at * (math.fsum(map(float, a0)) / total)
    coefficient = slopes * s0
    if not np.isfinite(coefficient).all():
        raise ValueError("finite composed coefficients required")
    return dict(mean=mean, center=c0.tolist(), scale=s0.tolist(), coefficient=coefficient.tolist()), fallback
