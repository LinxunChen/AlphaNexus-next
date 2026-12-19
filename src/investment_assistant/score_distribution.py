"""Approved full-period distribution acceptance, independent of score profitability."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from .market_clock import sessions
from .score_meaning_v2 import _frame

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT/"research/contracts/score-distribution-v3.json"


def policy():
    return json.loads(CONTRACT.read_text())


def active_policy():
    return json.loads(CONTRACT.with_name("score-distribution-v4.json").read_text())


def _run(mask):
    padded = np.r_[False, np.asarray(mask, dtype=bool), False].astype(int)
    edges = np.flatnonzero(np.diff(padded))
    return int(max(edges[1::2]-edges[::2], default=0))


def _shape(values, rules):
    values = np.asarray(values, dtype=float)
    ordered = np.sort(values)
    size = len(values)
    counts = np.histogram(values, bins=rules["fixed_bin_edges"])[0]
    width = rules["sliding_interval_width"]
    right = 0
    maximum, interval = 0, [0., width]
    for left in range(size):
        while right < size and ordered[right] <= ordered[left]+width:
            right += 1
        if right-left > maximum:
            maximum = right-left
            start = float(min(ordered[left], 10-width))
            interval = [start, start+width]
    ranks = np.arange(1, size+1)/size
    uniform = ordered/10
    cdf_distance = max(float(np.max(ranks-uniform)), float(np.max(uniform-(ranks-1/size))))
    lower, upper = rules["near_endpoint_bounds"]
    near_low, near_high = values <= lower, values >= upper
    p05, median, p95 = np.quantile(values, [.05, .5, .95], method=rules["quantile_method"])
    return dict(n=size, median=float(median), p05=float(p05), p95=float(p95), p95_p05=float(p95-p05),
                fixed_bin_counts=counts.tolist(), fixed_bin_masses=(counts/size).tolist(),
                maximum_sliding_interval_mass=maximum/size, most_crowded_interval=interval,
                uniform_cdf_distance=cdf_distance, near_lower_mass=float(near_low.mean()),
                near_upper_mass=float(near_high.mean()), near_endpoint_mass=float((near_low | near_high).mean()),
                exact_endpoint_mass=float(((values == 0) | (values == 10)).mean()),
                maximum_daily_step=float(np.max(np.abs(np.diff(values)))) if size > 1 else 0.,
                longest_near_lower_run=_run(near_low), longest_near_upper_run=_run(near_high))


def review(daily, *, market, start, end, rules=None):
    rules = policy() if rules is None else rules
    frame = _frame(daily, ["score"], date="date")
    if frame.date.tolist() != sessions(start, end, market):
        raise ValueError("distribution requires every predeclared native session; no trimming or imputation")
    if not frame.score.between(0, 10).all():
        raise ValueError("distribution scores must be finite values inside [0,10]")
    values = _shape(frame.score.to_numpy(), rules)
    complete_years = []
    annual = {}
    for year, part in frame.groupby(frame.date.str[:4]):
        complete = part.date.tolist() == sessions(year+"-01-01", year+"-12-31", market)
        if complete:
            complete_years.append(year)
        annual[year] = dict(**_shape(part.score.to_numpy(), rules), complete_calendar_year=complete)
    rolling = {}
    for _, month in frame.groupby(frame.date.str[:7]):
        last = month.date.iloc[-1]
        cutoff = str((pd.Timestamp(last)-pd.DateOffset(months=12)).date())
        part = frame.loc[frame.date.gt(cutoff) & frame.date.le(last)]
        expected = sessions(str((pd.Timestamp(cutoff)+pd.Timedelta(days=1)).date()), last, market)
        rolling[last] = dict(**_shape(part.score.to_numpy(), rules),
                             complete_calendar_window=part.date.tolist() == expected)
    eps = rules["numeric_tolerance"]
    mass_low, mass_high = rules["fixed_bin_mass_bounds"]
    def yes(flag):
        return "passed" if flag else "not_passed"
    checks = dict(
        complete_year_support="passed" if len(complete_years) >= rules["minimum_complete_calendar_years"] else "insufficient",
        median=yes(rules["median_bounds"][0]-eps <= values["median"] <= rules["median_bounds"][1]+eps),
        all_fixed_bins=yes(all(mass_low-eps <= p <= mass_high+eps for p in values["fixed_bin_masses"])),
        sliding_concentration=yes(values["maximum_sliding_interval_mass"] <= rules["maximum_sliding_interval_mass"]+eps),
        uniform_cdf=yes(values["uniform_cdf_distance"] <= rules["maximum_uniform_cdf_distance"]+eps),
        near_endpoints=yes(values["near_endpoint_mass"] <= rules["maximum_near_endpoint_combined_mass"]+eps
                           and max(values["near_lower_mass"], values["near_upper_mass"]) <= rules["maximum_near_endpoint_each_mass"]+eps),
        exact_endpoints=yes(values["exact_endpoint_mass"] <= rules["maximum_exact_endpoint_mass"]+eps))
    status = "insufficient" if checks["complete_year_support"] == "insufficient" else "passed" if all(v == "passed" for v in checks.values()) else "not_passed"
    diagnostics = dict(central_span=dict(value=values["p95_p05"], reference=rules["p95_p05_diagnostic_reference"],
        reference_met=values["p95_p05"]+eps >= rules["p95_p05_diagnostic_reference"], qualification_gate=False))
    if rules.get("shape_policy") == "diagnostic":
        diagnostics["historical_shape_references"] = dict(
            checks=checks, status=status, qualification_gate=False,
            use="investigate meaning, input drift and numeric saturation; no automatic remapping")
        checks = dict(complete_native_sessions="passed", finite_0_10_values="passed")
        status = "passed"
    return dict(standard_id=rules["standard_id"], status=status, checks=checks, diagnostics=diagnostics, full_period=values,
                complete_calendar_years=complete_years, annual=annual, rolling_12_month=rolling,
                annual_uniformity_required=False, rules=rules)
