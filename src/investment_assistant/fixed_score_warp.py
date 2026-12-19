"""Predeclared continuous monotone warp of an existing frozen final score.

No evaluation distribution or return enters parameters or pointwise inference.
The caller must bind and exactly compare raw_signal to the original score path.
"""

import numpy as np

from . import score_meaning_v2 as common

KIND = "fixed_score_tail_warp_v1"
ANCHOR_KIND = "fixed_score_anchor_map_v1"
KINDS = {KIND, ANCHOR_KIND}


def parameters(calibration, definition):
    ref, spec = definition["reference"], definition["mapping"]
    if spec["kind"] == ANCHOR_KIND:
        source = np.asarray(spec["source_anchors"], dtype=float)
        target = np.asarray(spec["target_anchors"], dtype=float)
        if (source.ndim != 1 or target.ndim != 1 or len(source) < 2 or len(source) != len(target)
                or not np.isfinite(source).all() or not np.isfinite(target).all()
                or source[0] != 0 or source[-1] != 10 or target[0] != 0 or target[-1] != 10
                or not np.all(np.diff(source) > 0) or not np.all(np.diff(target) > 0)):
            raise ValueError("finite strictly increasing paired anchors from 0 to 10 required")
        if (spec.get("parameter_source") != "predeclared" or len(calibration) or ref["signal_dates"]
                or ref["minimum_n"] != 0 or ref["minimum_years"] != 0):
            raise ValueError("predeclared anchors require empty calibration and zero training registry")
        return dict(kind=ANCHOR_KIND, source_anchors=source.tolist(), target_anchors=target.tolist(),
                    n=0, cutoff=ref["cutoff"], learned_parameters=0,
                    training="not_applicable_predeclared_fixed_formula")
    power, upper = spec["lower_power"], spec["upper_anchor"]
    if spec["kind"] != KIND or not np.isfinite([power, upper]).all() or power <= 0 or not 5 < upper < 10:
        raise ValueError("finite positive tail power and ordered interior upper anchor required")
    if spec.get("parameter_source") == "predeclared":
        if len(calibration) or ref["signal_dates"] or ref["minimum_n"] != 0 or ref["minimum_years"] != 0:
            raise ValueError("predeclared fixed parameters require empty calibration and zero training registry")
        return dict(kind=KIND, lower_power=float(power), upper_anchor=float(upper),
                    n=0, cutoff=ref["cutoff"], learned_parameters=0,
                    training="not_applicable_predeclared_fixed_formula")
    if spec.get("parameter_source") is not None:
        raise ValueError("unsupported fixed parameter source")
    frame = common._frame(calibration, ["raw_signal", "simple_excess"])
    if frame.signal_date.tolist() != ref["signal_dates"]:
        raise ValueError("calibration origin registry changed")
    if ((frame.exit_date > ref["cutoff"]).any() or not (frame.signal_date < frame.entry_date).all()
            or not (frame.entry_date < frame.exit_date).all()):
        raise ValueError("already matured reference calibration required")
    if len(frame) < ref["minimum_n"] or frame.entry_date.str[:4].nunique() < ref["minimum_years"]:
        raise ValueError("reference calibration support insufficient")
    if spec["kind"] != KIND or not frame.raw_signal.between(0, 10).all():
        raise ValueError("warp input must be the original bounded final score")
    return dict(kind=KIND, lower_power=float(power), upper_anchor=float(upper),
                n=len(frame), cutoff=ref["cutoff"], first_signal=frame.signal_date.min(),
                latest_exit=frame.exit_date.max(), learned_parameters=0)


def map_scores(raw, params):
    values = np.asarray(raw, dtype=float)
    if not np.isfinite(values).all() or np.any((values < 0) | (values > 10)):
        raise ValueError("finite original scores in [0,10] required; no clipping")
    shape = values.shape
    x = values.reshape(-1)
    if params.get("kind") == ANCHOR_KIND:
        return np.interp(x, params["source_anchors"], params["target_anchors"]).reshape(shape)
    result = x.copy()
    b = params["upper_anchor"]
    low, middle, high = x < 4, (x > 5) & (x <= b), x > b
    result[low] = 4 * (x[low] / 4) ** params["lower_power"]
    result[middle] = 5 + (x[middle] - 5) / (b - 5)
    result[high] = 6 + 4 * (x[high] - b) / (10 - b)
    return result.reshape(shape)
