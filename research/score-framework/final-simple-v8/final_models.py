"""Final finite structural study: one additional smooth map, at most three inputs."""

import itertools
import json

import numpy as np
import pandas as pd

A = "ma250_deviation::low"
D = "dy_absolute::high"
E = "spread_absolute::high"
T = "term_spread_change_60d::low"
CONTROLS = {
    "SG010": {"mode": "linear", "coefficients": {A: 1.0, D: 0.75, T: 0.5}},
    "SG041": {"mode": "asymmetric", "coefficients": {A: 1.25, D: 0.75}, "gamma": 0.25},
    "SF013": {"mode": "linear", "coefficients": {A: 1.25, D: 0.5, E: 0.5}},
    "SG043": {"mode": "asymmetric", "coefficients": {A: 1.25, D: 0.75, T: 0.25}, "gamma": 0.25},
    "SF008": {"mode": "linear", "coefficients": {A: 1.0, D: 0.75}},
}


def pool():
    result = [{"id": mid, "family": "control", **m} for mid, m in CONTROLS.items()]
    seen = {json.dumps(m, sort_keys=True) for m in CONTROLS.values()}

    def add(family, m):
        m = {**m, "coefficients": {k: float(v) for k, v in sorted(m["coefficients"].items()) if v > 0}}
        key = json.dumps(m, sort_keys=True)
        if key not in seen:
            seen.add(key)
            result.append({"id": f"SH{len(result) - 4:03}", "family": family, **m})

    anchors = [{A: a, D: 0.75, T: t} for a, t in itertools.product((1.0, 1.25), (0.0, 0.25, 0.5))]
    for coeff, shape, scale in itertools.product(anchors, ("tanh", "atan", "rational"), (5.0, 7.5)):
        add("one_total_soft_map", {"mode": "total_map", "coefficients": coeff, "shape": shape, "scale": scale})
    # Three alternative asymmetric responses share the parent's quadratic local gain.
    for coeff, shape in itertools.product(anchors, ("root", "rational", "atan")):
        add("matched_curvature_price_gain", {"mode": "price_gain", "coefficients": coeff, "shape": shape, "gain": 0.25})
    for coeff in anchors:
        add("symmetric_price_asinh", {"mode": "price_asinh", "coefficients": coeff, "scale": 5.0})
    for a, scale in itertools.product((1.0, 1.25), (2.5, 5.0)):
        add(
            "bound_curve_contribution", {"mode": "curve_bound", "coefficients": {A: a, D: 0.75, T: 0.5}, "scale": scale}
        )
    for coeff in anchors:
        add("smooth_price_income_disagreement", {"mode": "disagreement", "coefficients": coeff, "penalty": 0.25})
    assert all(len(m["coefficients"]) <= 3 for m in result)
    assert all(not ({E, T} <= set(m["coefficients"])) for m in result)
    return result


def path(frame, m, weights=None):
    weights = m["coefficients"] if weights is None else weights
    zero = pd.Series(0.0, index=frame.index)
    q = {k: w * (frame[k] - 5) for k, w in weights.items()}
    valid = frame[list(weights)].notna().all(axis=1)
    mode = m["mode"]
    if A in q:
        a = q[A]
        if mode == "asymmetric":
            q[A] = a * (1 + m["gamma"] * np.tanh(a / 5))
        elif mode == "price_gain":
            if m["shape"] == "root":
                lift = 2 * (np.sqrt(a * a + 25) - 5)
            elif m["shape"] == "rational":
                lift = a * a / np.sqrt(a * a + 25)
            else:
                lift = a * (2 / np.pi) * np.arctan(np.pi * a / 10)
            q[A] = a + m["gain"] * lift
        elif mode == "price_asinh":
            q[A] = m["scale"] * np.arcsinh(a / m["scale"])
    if mode == "curve_bound" and T in q:
        q[T] = m["scale"] * np.tanh(q[T] / m["scale"])
    center = sum(q.values(), zero.copy())
    if mode == "disagreement":
        difference = q.get(A, zero) - q.get(D, zero)
        center -= m["penalty"] * (np.sqrt(difference * difference + 1) - 1)
    if mode == "total_map":
        z = center / m["scale"]
        if m["shape"] == "tanh":
            score = 5 + 5 * np.tanh(z)
        elif m["shape"] == "atan":
            score = 5 + 10 / np.pi * np.arctan(np.pi * z / 2)
        else:
            score = 5 + 5 * z / np.sqrt(1 + z * z)
    else:
        score = (5 + center).clip(0, 10)
    return score.where(valid)


def transform_neighbors(m):
    return [{**m, k: m[k] * ratio} for k in ("scale", "gamma", "gain", "penalty") if k in m for ratio in (0.8, 1.2)]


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
        result["remove_added_mapping"] = {**m, "mode": "linear"}
    return result
