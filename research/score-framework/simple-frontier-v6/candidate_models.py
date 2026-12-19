"""Finite simple structures: at most three positive-weight base expressions."""

import itertools
import json

import numpy as np
import pandas as pd

A = "ma250_deviation::low"
D = "dy_absolute::high"
E = "spread_absolute::high"
PARENTS = {"F055": {A: 1.0, D: 0.5}, "F067": {A: 1.0, D: 0.5, E: 0.5}}


def pool():
    result = [{"id": mid, "family": "parent", "mode": "linear", "coefficients": c} for mid, c in PARENTS.items()]
    seen = {json.dumps({"mode": m["mode"], "coefficients": m["coefficients"]}, sort_keys=True) for m in result}

    def add(family, coeff, mode="linear", **kwargs):
        coeff = {k: float(v) for k, v in sorted(coeff.items()) if v > 0}
        m = {"mode": mode, "coefficients": coeff, **kwargs}
        key = json.dumps(m, sort_keys=True)
        if key not in seen:
            seen.add(key)
            result.append({"id": f"SF{len(result) - 1:03}", "family": family, **m})

    # Small local controls; structure comparisons below carry the central hypotheses.
    for a, d, e in itertools.product((0.75, 1.0, 1.25), (0.5, 0.75), (0.0, 0.25, 0.5)):
        add("local_linear_control", {A: a, D: d, E: e})
    for tech in ("ma60_deviation::low", "momentum_120d::low", "drawdown_250d::low"):
        for d, e in itertools.product((0.5, 0.75), (0.0, 0.25)):
            add("replace_price_signal", {tech: 1.0, D: d, E: e})
    for extra in ("momentum_60d::high", "volatility_60d::low", "cn10y_change_60d::high", "term_spread_change_60d::low"):
        for w in (0.25, 0.5):
            add("one_extra_information", {A: 1.0, D: 0.5, extra: w}, added=extra)
    for scale, d, e in itertools.product((2.5, 5.0), (0.5, 0.75), (0.0, 0.25, 0.5)):
        add("limit_price_contribution", {A: 1.0, D: d, E: e}, mode="price_bound", scale=scale)
    for tech in ("ma60_deviation::low", "drawdown_250d::low"):
        for share, d in itertools.product((0.25, 0.5), (0.5, 0.75)):
            add("two_price_one_valuation", {A: 1 - share, tech: share, D: d})
    for gamma in (-0.5, -0.25, 0.25, 0.5):
        add("price_valuation_interaction", PARENTS["F055"], mode="interaction", pair=[A, D], gamma=gamma)
    for gamma in (0.25, 0.5):
        add("valuation_agreement", PARENTS["F067"], mode="interaction", pair=[D, E], gamma=gamma)
    for parent in PARENTS.values():
        for scale in (5.0, 7.5):
            add("single_total_soft_map", parent, mode="total_tanh", scale=scale)
    assert all(len(m["coefficients"]) <= 3 for m in result)
    return result


def path(frame, m, weights=None):
    weights = m["coefficients"] if weights is None else weights
    zero = pd.Series(0.0, index=frame.index)
    q = {k: w * (frame[k] - 5) for k, w in weights.items()}
    valid = frame[list(weights)].notna().all(axis=1)
    if m["mode"] == "price_bound" and A in q:
        q[A] = m["scale"] * np.tanh(q[A] / m["scale"])
    center = sum(q.values(), zero.copy())
    if m["mode"] == "interaction":
        first, second = m["pair"]
        center += m["gamma"] * q.get(first, zero) * q.get(second, zero) / 5
    if m["mode"] == "total_tanh":
        score = 5 + 5 * np.tanh(center / m["scale"])
    else:
        score = (5 + center).clip(0, 10)
    return score.where(valid)


def transform_neighbors(m):
    return [{**m, k: m[k] * ratio} for k in ("scale", "gamma") if k in m for ratio in (0.8, 1.2)]


def ablations(m):
    leaves = list(m["coefficients"])
    out = {}
    for size in range(1, len(leaves) + 1):
        for deleted in itertools.combinations(leaves, size):
            out["delete:" + "+".join(deleted)] = {
                **m,
                "coefficients": {k: v for k, v in m["coefficients"].items() if k not in deleted},
            }
    if m["mode"] != "linear":
        out["remove_mapping_or_interaction"] = {**m, "mode": "linear"}
    return out
