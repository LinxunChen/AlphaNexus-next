"""Versioned single-signal calibration from then-mature outcomes; research only."""

import math

import numpy as np
import pandas as pd

from .market_clock import sessions
from .score_meaning_v2 import _frame, digest


def _fit(part, cutoff, initial_slope=None):
    x = part.raw_signal.to_numpy()
    y = part.simple_excess.to_numpy()
    mx, my = math.fsum(x) / len(x), math.fsum(y) / len(y)
    variance = math.fsum((v - mx) ** 2 for v in x)
    if variance <= 0:
        raise ValueError("constant training input cannot calibrate returns")
    estimated = math.fsum((u - mx) * (v - my) for u, v in zip(x, y, strict=True)) / variance
    slope = estimated if initial_slope is None else initial_slope
    if not math.isfinite(slope) or slope <= 0:
        raise ValueError("positive response mechanism failed at " + cutoff)
    value = dict(cutoff=cutoff, signal_dates=part.signal_date.tolist(), n=len(part),
                 first_origin=part.signal_date.min(), latest_exit=part.exit_date.max(),
                 input_mean=mx, ordinary_reference=my, intercept=my-slope*mx,
                 slope=slope, estimated_slope=estimated)
    value["state_id"] = digest(value)
    return value


def generate(training, daily, spec):
    """Generate only through the supplied daily prefix; future labels never fit."""
    history = _frame(training, ["raw_signal", "simple_excess"])
    days = _frame(daily, ["raw_signal"], date="date")
    if history.signal_date.tolist() != spec["training_signal_dates"]:
        raise ValueError("training origin registry differs")
    if not (history.signal_date < history.entry_date).all() or not (history.entry_date < history.exit_date).all():
        raise ValueError("training holding dates invalid")
    if "horizon" in history and not history.horizon.eq(12).all():
        raise ValueError("one-year labels required")
    anchor = spec["initial_cutoff"]
    market = spec["market"]
    if anchor != sessions(anchor[:7]+"-01", str(pd.Timestamp(anchor)+pd.offsets.MonthEnd(0))[:10], market)[-1]:
        raise ValueError("initial cutoff must be a native month end")
    if days.date.min() <= anchor or days.date.tolist() != sessions(days.date.min(), days.date.max(), market):
        raise ValueError("complete native daily history after calibration required")
    if spec["mode"] not in {"fixed", "expanding", "recent"} or spec["slope_mode"] not in {"estimated", "initial"}:
        raise ValueError("unsupported calibration mechanism")
    for key in ("minimum_n", "minimum_years", "every_months"):
        if type(spec[key]) is not int or spec[key] < 1:
            raise ValueError("positive declared training/schedule support required")
    if spec["mode"] == "recent" and (type(spec["window_n"]) is not int or spec["window_n"] < spec["minimum_n"]):
        raise ValueError("recent calibration window lacks declared support")
    width = spec["width_multiplier"]
    if not math.isfinite(width) or width <= 0:
        raise ValueError("positive finite score distance multiplier required")

    def mature(cutoff):
        part = history.loc[history.exit_date <= cutoff]
        if spec["mode"] == "recent":
            part = part.tail(spec["window_n"])
        if len(part) < spec["minimum_n"] or part.entry_date.str[:4].nunique() < spec["minimum_years"]:
            raise ValueError("mature calibration support insufficient at " + cutoff)
        return part

    initial = mature(anchor)
    if initial.signal_date.tolist() != spec["initial_signal_dates"]:
        raise ValueError("initial mature origin registry differs")
    first = _fit(initial, anchor)
    distance = first["slope"] * (float(initial.raw_signal.quantile(.75))-float(initial.raw_signal.quantile(.25))) / 2
    if not math.isfinite(distance) or distance <= 0:
        raise ValueError("initial forecast distance undefined")
    states = [first]
    if spec["mode"] != "fixed":
        step = spec["every_months"]
        for months in range(step, 12001, step):
            month = pd.Timestamp(anchor)+pd.DateOffset(months=months)
            if str(month.to_period("M")) > days.date.max()[:7]:
                break
            cutoff = sessions(str(month.to_period("M"))+"-01", str(month+pd.offsets.MonthEnd(0))[:10], market)[-1]
            if cutoff > days.date.max():
                break
            part = mature(cutoff)
            if part.signal_date.tolist() == states[-1]["signal_dates"]:
                raise ValueError("scheduled update has no newly mature inputs: " + cutoff)
            states.append(_fit(part, cutoff, first["slope"] if spec["slope_mode"] == "initial" else None))
    if len(states) > spec["max_states"]:
        raise ValueError("declared calibration fit budget exceeded")
    cuts = np.asarray([s["cutoff"] for s in states])
    ix = np.searchsorted(cuts, days.date.to_numpy(), side="right")-1
    result = days.copy()
    for column, source in [("ordinary_reference", "ordinary_reference"), ("slope", "slope"),
                           ("intercept", "intercept"), ("state_id", "state_id"), ("calibration_cutoff", "cutoff")]:
        result[column] = np.asarray([s[source] for s in states])[ix]
    result["numeric_prediction"] = result.intercept+result.slope*result.raw_signal
    result["score"] = 5+5*np.tanh(np.arctanh(.6)*(result.numeric_prediction-result.ordinary_reference)/(distance*width))
    # The common numerical forecast baseline uses all mature outcomes, even for
    # recent-window models, and is separate from the product's ordinary reference.
    ordered = history.sort_values(["exit_date", "signal_date"])
    counts = np.searchsorted(ordered.exit_date.to_numpy(), result.date.to_numpy(), side="right")
    means = np.r_[0., np.cumsum(ordered.simple_excess.to_numpy())] / np.maximum(1, np.arange(len(ordered)+1))
    if (counts == 0).any():
        raise ValueError("no mature unconditional return baseline")
    result["baseline_prediction"] = means[counts]
    return result, dict(states=states, initial_distance=distance, calibration_fits=len(states),
                        training_clock=spec["training_clock"], inference_clock=spec["inference_clock"])
