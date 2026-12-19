"""Causal soft-forgetting calibration with explicit empirical dispersion scales."""

import math
from collections import OrderedDict
from copy import deepcopy

import numpy as np
import pandas as pd

from .market_clock import sessions
from .score_meaning_v2 import _frame, digest

CONTRACT = "causal-score-calibration-v2"
_MODELS: OrderedDict = OrderedDict()
_WORK = dict(compilations=0, fits=0, hits=0)


def compilation_work():
    return dict(_WORK)


def _weighted_fit(part, weights, cutoff, initial_slope=None):
    weights = np.asarray(weights, dtype=float)
    if len(weights) != len(part) or not np.isfinite(weights).all() or (weights <= 0).any():
        raise ValueError("positive finite registered training weights required")
    weights = weights / math.fsum(weights)
    x, y = part.raw_signal.to_numpy(), part.simple_excess.to_numpy()
    mx = math.fsum(w*v for w, v in zip(weights, x, strict=True))
    my = math.fsum(w*v for w, v in zip(weights, y, strict=True))
    variance = math.fsum(w*(v-mx)**2 for w, v in zip(weights, x, strict=True))
    if variance <= 0:
        raise ValueError("constant calibration input")
    fitted = math.fsum(w*(u-mx)*(v-my) for w, u, v in zip(weights, x, y, strict=True)) / variance
    slope = fitted if initial_slope is None else initial_slope
    if not math.isfinite(slope) or slope <= 0:
        raise ValueError("nonpositive applied response at " + cutoff)
    intercept = my-slope*mx
    effective_n = 1/math.fsum(w*w for w in weights)
    if effective_n <= 2:
        raise ValueError("insufficient weight concentration support")
    residual = math.fsum(w*(v-intercept-slope*u)**2 for w, u, v in zip(weights, x, y, strict=True))
    sigma = math.sqrt(max(0., residual)/(1-2/effective_n))
    state = dict(cutoff=cutoff, signal_dates=part.signal_date.tolist(), weights=weights.tolist(), n=len(part),
                 effective_n=effective_n, latest_exit=part.exit_date.max(), first_origin=part.signal_date.min(),
                 input_mean=mx, ordinary_reference=my, slope=slope, estimated_slope=fitted,
                 intercept=intercept, residual_scale=sigma)
    state["state_id"] = digest(state)
    return state


def soft_weights(initial_n, new_n, memory_n):
    """Uniform initial cohort then one decay per newly matured registered case."""
    if type(memory_n) is not int or memory_n <= 2:
        raise ValueError("declared soft-memory target must exceed two")
    alpha = 2/(memory_n+1)
    values = [(1-alpha)**new_n/initial_n]*initial_n
    values += [alpha*(1-alpha)**(new_n-i-1) for i in range(new_n)]
    return values


def compile_models(training, spec, end):
    history = _frame(training, ["raw_signal", "simple_excess"])
    if history.signal_date.tolist() != spec["training_signal_dates"]:
        raise ValueError("registered training origins changed")
    if not (history.signal_date < history.entry_date).all() or not (history.entry_date < history.exit_date).all():
        raise ValueError("training dates invalid")
    if "horizon" in history and not history.horizon.eq(12).all():
        raise ValueError("one-year calibration outcomes required")
    if spec.get("generator_contract") != CONTRACT:
        raise ValueError("explicit weighted generator version required")
    if spec["mode"] not in {"fixed", "exponential"} or spec["slope_mode"] not in {"estimated", "initial"}:
        raise ValueError("unknown weighted calibration mechanism")
    if spec["scale_policy"] not in {"initial", "predictive_dispersion"}:
        raise ValueError("unknown scale policy")
    for key in ("minimum_n", "minimum_years", "every_months", "max_states"):
        if type(spec[key]) is not int or spec[key] <= 0:
            raise ValueError("positive declared support/schedule budget required")
    anchor, market = spec["initial_cutoff"], spec["market"]
    if anchor != sessions(anchor[:7]+"-01", str(pd.Timestamp(anchor)+pd.offsets.MonthEnd(0))[:10], market)[-1]:
        raise ValueError("initial calibration must finish at native month end")
    initial = history.loc[history.exit_date <= anchor].copy()
    if initial.signal_date.tolist() != spec["initial_signal_dates"]:
        raise ValueError("initial mature registry differs")

    def supported(part):
        if len(part) < spec["minimum_n"] or part.entry_date.str[:4].nunique() < spec["minimum_years"]:
            raise ValueError("mature training support insufficient")

    supported(initial)
    first = _weighted_fit(initial, np.ones(len(initial)), anchor)
    distance = first["slope"]*(float(initial.raw_signal.quantile(.75))-float(initial.raw_signal.quantile(.25)))/2
    if not math.isfinite(distance) or distance <= 0:
        raise ValueError("initial distance undefined")
    states = [first]
    if spec["mode"] == "exponential":
        step = spec["every_months"]
        for months in range(step, 12001, step):
            period = pd.Timestamp(anchor)+pd.DateOffset(months=months)
            if str(period.to_period("M")) > end[:7]:
                break
            cutoff = sessions(str(period.to_period("M"))+"-01", str(period+pd.offsets.MonthEnd(0))[:10], market)[-1]
            if cutoff > end:
                break
            part = history.loc[history.exit_date <= cutoff].sort_values(["exit_date", "signal_date"]).copy()
            if part.signal_date.tolist()[:len(initial)] != initial.signal_date.tolist():
                raise ValueError("initial cohort cannot be reordered by later maturities")
            supported(part)
            if len(part) == states[-1]["n"]:
                raise ValueError("scheduled update has no newly matured case")
            weights = soft_weights(len(initial), len(part)-len(initial), spec["memory_n"])
            states.append(_weighted_fit(part, weights, cutoff, first["slope"] if spec["slope_mode"] == "initial" else None))
    if len(states) > spec["max_states"]:
        raise ValueError("declared weighted fit budget exceeded")
    return dict(states=states, initial_distance=distance, calibration_fits=len(states),
                training_clock=spec["training_clock"], inference_clock=spec["inference_clock"],
                generator_contract=CONTRACT, scale_policy=spec["scale_policy"])


def generate(training, daily, spec):
    days = _frame(daily, ["raw_signal"], date="date")
    if days.date.min() <= spec["initial_cutoff"] or days.date.tolist() != sessions(days.date.min(), days.date.max(), spec["market"]):
        raise ValueError("complete native daily prefix after initial calibration required")
    width = spec["width_multiplier"]
    if not math.isfinite(width) or width <= 0:
        raise ValueError("positive finite width multiplier required")
    if spec["scale_policy"] not in {"initial", "predictive_dispersion"} or type(spec["max_states"]) is not int or spec["max_states"] <= 0:
        raise ValueError("invalid scale policy or state budget")
    # Scale, width and inference clock do not affect a fitted training state.
    # Full input contents and every fitting parameter bind the bounded cache;
    # caller mutation cannot modify a subsequent audit's proof.
    fitting = {k: v for k, v in spec.items() if k not in {"width_multiplier", "scale_policy", "inference_clock", "max_states"}}
    key = digest(dict(training=pd.DataFrame(training).to_dict("records"), fitting=fitting, end=days.date.max()))
    if key in _MODELS:
        trace = deepcopy(_MODELS[key])
        _MODELS.move_to_end(key)
        _WORK["hits"] += 1
    else:
        trace = compile_models(training, spec, days.date.max())
        _WORK["compilations"] += 1
        _WORK["fits"] += trace["calibration_fits"]
        _MODELS[key] = deepcopy(trace)
        if len(_MODELS) > 32:
            _MODELS.popitem(last=False)
    if len(trace["states"]) > spec["max_states"]:
        raise ValueError("declared weighted fit budget exceeded")
    trace.update(inference_clock=spec["inference_clock"], scale_policy=spec["scale_policy"])
    states = trace["states"]
    ix = np.searchsorted(np.asarray([s["cutoff"] for s in states]), days.date.to_numpy(), side="right")-1
    result = days.copy()
    for field in ["ordinary_reference", "intercept", "slope", "state_id"]:
        result[field] = np.asarray([s[field] for s in states])[ix]
    result["calibration_cutoff"] = np.asarray([s["cutoff"] for s in states])[ix]
    distances = [math.hypot(trace["initial_distance"], s["residual_scale"]) if spec["scale_policy"] == "predictive_dispersion" else trace["initial_distance"] for s in states]
    result["normalization_distance"] = np.asarray(distances)[ix]
    result["numeric_prediction"] = result.intercept+result.slope*result.raw_signal
    result["score"] = 5+5*np.tanh(np.arctanh(.6)*(result.numeric_prediction-result.ordinary_reference)/(result.normalization_distance*width))
    history = _frame(training, ["raw_signal", "simple_excess"]).sort_values(["exit_date", "signal_date"])
    count = np.searchsorted(history.exit_date.to_numpy(), result.date.to_numpy(), side="right")
    if (count == 0).any():
        raise ValueError("unconditional mature baseline missing")
    means = np.r_[0., np.cumsum(history.simple_excess.to_numpy())]/np.maximum(1, np.arange(len(history)+1))
    result["baseline_prediction"] = means[count]
    return result, trace
