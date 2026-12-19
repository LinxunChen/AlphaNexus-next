"""Causal empirical residual semiscales over the shared weighted calibration."""

import math
from copy import deepcopy

import numpy as np

from . import weighted_score_calibration as weighted
from .score_meaning_v2 import _frame, digest

CONTRACT = "causal-score-calibration-v3"
POLICY = "asymmetric_empirical_dispersion"


def generate(training, daily, spec):
    if spec.get("generator_contract") != CONTRACT or spec.get("scale_policy") != POLICY:
        raise ValueError("explicit asymmetric empirical calibration version/policy required")
    base_spec = dict(spec, generator_contract=weighted.CONTRACT, scale_policy="initial")
    result, trace = weighted.generate(training, daily, base_spec)
    history = _frame(training, ["raw_signal", "simple_excess"]).set_index("signal_date")
    old_ids = {}
    for state in trace["states"]:
        old_id = state.pop("state_id")
        part = history.loc[state["signal_dates"]]
        residual = part.simple_excess.to_numpy()-state["intercept"]-state["slope"]*part.raw_signal.to_numpy()
        divisor = 1-2/state["effective_n"]
        for side, sign in [("negative", -1), ("positive", 1)]:
            square = math.fsum(w*max(sign*v, 0.)**2 for w, v in zip(state["weights"], residual, strict=True))
            state["residual_scale_"+side] = math.sqrt(2*square/divisor)
        state["parent_weighted_state_id"] = old_id
        state["state_id"] = digest(state)
        old_ids[old_id] = state
    states = [old_ids[key] for key in result.state_id]
    result["state_id"] = [state["state_id"] for state in states]
    difference = (result.numeric_prediction-result.ordinary_reference).to_numpy()
    for side in ["negative", "positive"]:
        result["normalization_distance_"+side] = [math.hypot(trace["initial_distance"], state["residual_scale_"+side]) for state in states]
    result["normalization_distance"] = np.where(difference < 0, result.normalization_distance_negative, result.normalization_distance_positive)
    result["score"] = 5+5*np.tanh(np.arctanh(.6)*difference/(result.normalization_distance*spec["width_multiplier"]))
    trace.update(generator_contract=CONTRACT, scale_policy=POLICY, base_calibration=deepcopy(base_spec))
    return result, trace
