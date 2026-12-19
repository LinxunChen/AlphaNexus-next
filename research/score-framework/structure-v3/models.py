"""Fixed structural alternatives; seven unchanged leaves and no future-fitted thresholds."""

import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd

from investment_assistant.x0599_model import COEFFICIENTS

spec = importlib.util.spec_from_file_location("old_models", Path(__file__).parents[1] / "smoothing-v2/models.py")
old = importlib.util.module_from_spec(spec)
spec.loader.exec_module(old)
SQ = {"kind": "group_tanh", "scope": "both", "group_scale": 5.0, "scale": 10.0}


def pool():
    p = [
        {"id": "X0599", "kind": "identity"},
        {"id": "SQ060", **SQ},
        {"id": "SQ050", "kind": "tanh_slew", "scale": 10.0, "step": 1.0},
    ]
    new = []
    for shape in ("arctan", "rational", "asinh"):
        for scale in (7.5, 10.0):
            new.append(dict(kind="shape", shape=shape, scale=scale))
    for leaf_scale in (2.5, 5.0):
        for scale in (5.0, 7.5, 10.0):
            new.append(dict(kind="leaf_bound", leaf_scale=leaf_scale, scale=scale))
    for scope in ("technical", "fast"):
        for scale in (7.5, 10.0):
            new.append(dict(kind="consensus", scope=scope, scale=scale))
    for span in (10.0, 20.0):
        for residual in (1.0, 2.5):
            new.append(dict(kind="anchor", span=span, residual=residual, scale=7.5))
    for shape in ("median", "signed_rms"):
        for scale in (7.5, 10.0):
            new.append(dict(kind="robust", shape=shape, scale=scale))
    for gain in (1.5, 2.0):
        for scale in (7.5, 10.0):
            new.append(dict(kind="directional", gain=gain, scale=scale))
    for m in new:
        p.append({"id": f"SR{len(p) - 2:03}", **m})
    return p


def path(frame, m, weights=None):
    if m["kind"] in ("identity", "group_tanh", "tanh_slew"):
        return old.path(frame, m, weights)
    weights = COEFFICIENTS if weights is None else weights
    zero = pd.Series(0.0, index=frame.index)
    q = {k: w * (frame[k] - 5) for k, w in weights.items()}
    t = sum((v for k, v in q.items() if old.technical(k)), zero.copy())
    f = sum((v for k, v in q.items() if old.fast(k)), zero.copy())
    rest = sum((v for k, v in q.items() if not old.technical(k) and not old.fast(k)), zero.copy())

    def bound(x):
        return 5 * np.tanh(x / 5)

    a, b = bound(t), bound(f)
    kind = m["kind"]
    if not m.get("delete_structure"):
        if kind == "shape":
            fun = {
                "arctan": lambda x: 10 / np.pi * np.arctan(np.pi * x / 10),
                "rational": lambda x: x / np.sqrt(1 + (x / 5) ** 2),
                "asinh": lambda x: 5 * np.arcsinh(x / 5),
            }[m["shape"]]
            a, b = fun(t), fun(f)
        elif kind == "leaf_bound":
            z = m["leaf_scale"]
            a = sum((z * np.tanh(v / z) for k, v in q.items() if old.technical(k)), zero.copy())
            b = sum((z * np.tanh(v / z) for k, v in q.items() if old.fast(k)), zero.copy())
        elif kind == "consensus":
            agreement = (1 + np.tanh(t / 5) * np.tanh(f / 5)) / 2
            if m["scope"] == "technical":
                a *= agreement
            else:
                b *= agreement
        elif kind == "anchor":
            slow = old.causal_ema(t, m["span"])
            a = bound(slow) + m["residual"] * np.tanh((t - slow) / m["residual"])
        elif kind == "robust":
            terms = [v for k, v in q.items() if old.technical(k)]
            if terms:
                ar = pd.concat(terms, axis=1)
                center = (
                    ar.median(axis=1)
                    if m["shape"] == "median"
                    else np.sign(ar.sum(axis=1)) * np.sqrt((ar**2).mean(axis=1))
                )
                # signed RMS is made continuous around zero; no sign discontinuity.
                if m["shape"] == "signed_rms":
                    center = np.tanh(ar.sum(axis=1) / 5) * np.sqrt((ar**2).mean(axis=1))
                a = bound(len(terms) * center)
        elif kind == "directional":
            # Smooth direction-sensitive gain, identity at zero, no constant bias.
            a = bound(t) * (1 + (m["gain"] - 1) * (1 - np.tanh(t / 5)) / 2)
        else:
            raise ValueError(kind)
    r = a + b + rest
    if m.get("delete_output"):
        return (5 + r).clip(0, 10)
    return 5 + 5 * np.tanh(r / m["scale"])


def transform_neighbors(m):
    if m["kind"] in ("identity", "group_tanh", "tanh_slew"):
        return old.transform_neighbors(m)
    return [{**m, k: v * r} for k, v in m.items() if k not in ("id",) and type(v) in (int, float) for r in (0.8, 1.2)]


def deletions(m):
    return (
        {
            "remove_structure": {**m, "delete_structure": True},
            "remove_output": {**m, "delete_output": True},
            "remove_both": {**m, "delete_structure": True, "delete_output": True},
            "parent_SQ060": SQ,
            "parent_X0599": {"kind": "identity"},
        }
        if m["kind"] not in ("identity", "group_tanh", "tanh_slew")
        else {}
    )
