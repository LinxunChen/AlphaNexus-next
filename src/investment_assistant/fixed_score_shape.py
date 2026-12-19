"""One frozen training-CDF blend; evaluation observations never fit its shape."""

from copy import deepcopy

import numpy as np

from . import score_meaning_v2 as fixed

KIND = "fixed_training_cdf_blend_v1"


def _probability(values, p):
    x, q = np.asarray(p["knots"], dtype=float), np.asarray(p["probabilities"], dtype=float)
    values = np.asarray(values, dtype=float)
    result = np.interp(values, x, q)
    # Only evaluate tails on their respective side, avoiding exponential overflow.
    left, right = values < x[0], values > x[-1]
    result = np.asarray(result)
    result[left] = q[0] * np.exp((values[left]-x[0])/p["left_tail_scale"])
    result[right] = 1-(1-q[-1])*np.exp(-(values[right]-x[-1])/p["right_tail_scale"])
    return result


def parameters(calibration, definition):
    d = deepcopy(definition)
    m = d["mapping"]
    if m["kind"] != KIND or not np.isfinite(m["blend"]) or not 0 < m["blend"] < 1:
        raise ValueError("supported fixed shape and finite blend strictly between zero and one required")
    m["kind"] = "mean_iqr_tanh"
    p = fixed.calibration_parameters(calibration, d)
    frame = fixed._frame(calibration, ["raw_signal", "simple_excess"])
    x, counts = np.unique(frame.raw_signal.to_numpy(), return_counts=True)
    q = (np.cumsum(counts)-counts/2)/len(frame)
    p.update(kind=KIND, width=float(m["width_multiplier"]), blend=float(m["blend"]),
             knots=x.tolist(), probabilities=q.tolist(),
             left_tail_scale=float((x[1]-x[0])*q[0]/(q[1]-q[0])),
             right_tail_scale=float((x[-1]-x[-2])*(1-q[-1])/(q[-1]-q[-2])))
    p["center_probability"] = float(_probability(np.asarray([p["center"]]), p)[0])
    if not 0 < p["center_probability"] < 1:
        raise ValueError("finite interior training center probability required")
    return p


def map_scores(raw, p):
    values = np.asarray(raw, dtype=float)
    if not np.isfinite(values).all():
        raise ValueError("fixed shape requires finite raw inputs")
    original_shape = values.shape
    z = p["center"]+(values.reshape(-1)-p["center"])/p["width"]
    q = _probability(z, p)
    q0 = p["center_probability"]
    anchored = np.where(z <= p["center"], 5*q/q0, 5+5*(q-q0)/(1-q0))
    base = fixed.map_scores(values.reshape(-1), p)
    result = (1-p["blend"])*base+p["blend"]*anchored
    return result.reshape(original_shape)
