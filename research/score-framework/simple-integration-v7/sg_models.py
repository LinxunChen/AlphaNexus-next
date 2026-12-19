"""Finite integration inside three independently counted score expressions."""

import itertools
import json

import numpy as np
import pandas as pd

A = "ma250_deviation::low"
D = "dy_absolute::high"
E = "spread_absolute::high"
T = "term_spread_change_60d::low"
R = "cn10y_change_60d::high"
PARENTS = {
    "SF008": {A: 1.0, D: 0.75},
    "SF013": {A: 1.25, D: 0.5, E: 0.5},
    "SF036": {A: 1.0, D: 0.5, T: 0.5},
    "F055": {A: 1.0, D: 0.5},
    "F067": {A: 1.0, D: 0.5, E: 0.5},
}


def pool():
    result = [{"id": mid, "family": "parent", "mode": "linear", "coefficients": c} for mid, c in PARENTS.items()]
    seen = {json.dumps({"mode": "linear", "coefficients": c}, sort_keys=True) for c in PARENTS.values()}

    def add(family, coeff, mode="linear", **kwargs):
        m = {"mode": mode, "coefficients": {k: float(v) for k, v in sorted(coeff.items()) if v > 0}, **kwargs}
        key = json.dumps(m, sort_keys=True)
        if key not in seen:
            seen.add(key)
            result.append({"id": f"SG{len(result) - 4:03}", "family": family, **m})

    for a, d, t in itertools.product((0.75, 1.0, 1.25), (0.5, 0.75), (0.25, 0.5, 0.75)):
        add("replace_equity_spread_with_curve", {A: a, D: d, T: t})
    for a, t, pair, gamma in itertools.product((1.0, 1.25), (0.25, 0.5), ((A, T), (D, T)), (-0.5, 0.5)):
        add("single_curve_interaction", {A: a, D: 0.75, T: t}, mode="interaction", pair=list(pair), gamma=gamma)
    for a, t, gamma in itertools.product((1.0, 1.25), (0.0, 0.25, 0.5), (-0.25, 0.25)):
        add("smooth_asymmetric_price_gain", {A: a, D: 0.75, T: t}, mode="asymmetric", gamma=gamma)
    for tech, d, t in itertools.product(("momentum_120d::low", "drawdown_250d::low"), (0.5, 0.75), (0.25, 0.5)):
        add("replace_single_price_expression", {tech: 1.0, D: d, T: t})
    for a, r in itertools.product((1.0, 1.25), (0.25, 0.5)):
        add("yield_change_control", {A: a, D: 0.75, R: r})
    assert all(len(m["coefficients"]) <= 3 for m in result)
    assert all(not (E in m["coefficients"] and T in m["coefficients"]) for m in result)
    return result


def path(frame, m, weights=None):
    weights = m["coefficients"] if weights is None else weights
    zero = pd.Series(0.0, index=frame.index)
    q = {k: w * (frame[k] - 5) for k, w in weights.items()}
    valid = frame[list(weights)].notna().all(axis=1)
    if m["mode"] == "asymmetric" and A in q:
        q[A] = q[A] * (1 + m["gamma"] * np.tanh(q[A] / 5))
    center = sum(q.values(), zero.copy())
    if m["mode"] == "interaction":
        first, second = m["pair"]
        center += m["gamma"] * q.get(first, zero) * q.get(second, zero) / 5
    return (5 + center).clip(0, 10).where(valid)


def transform_neighbors(m):
    return [{**m, "gamma": m["gamma"] * ratio} for ratio in (0.8, 1.2)] if "gamma" in m else []


def ablations(m):
    keys = list(m["coefficients"])
    result = {}
    for size in range(1, len(keys) + 1):
        for deleted in itertools.combinations(keys, size):
            result["delete:" + "+".join(deleted)] = {
                **m,
                "coefficients": {k: v for k, v in m["coefficients"].items() if k not in deleted},
            }
    if m["mode"] != "linear":
        result["remove_mapping_or_interaction"] = {**m, "mode": "linear"}
    return result
