"""Frozen fusion and rank-preserving total-score experiments; research only."""

import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd

from investment_assistant.x0599_model import COEFFICIENTS

spec = importlib.util.spec_from_file_location(
    "structure_v19_models", Path(__file__).parents[1] / "structure-v3/models.py"
)
v19 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v19)
old = v19.old
A = {"kind": "leaf_bound", "leaf_scale": 2.5, "scale": 7.5}
B = {"kind": "robust", "shape": "signed_rms", "scale": 10.0}
T = {"drawdown_250d::low": 3.0, "dy_change_60d::high": 0.5, "ma60_deviation::low": 1.0, "spread_absolute::high": 2.25}


def coefficients(m):
    return T if m["kind"] == "t0619" else COEFFICIENTS


def pool():
    p = [
        {"id": "X0599", "kind": "identity"},
        {"id": "SQ060", **v19.SQ},
        {"id": "SR008", **A},
        {"id": "SR024", **B},
        {"id": "T0619", "kind": "t0619"},
    ]
    maps = [
        dict(kind="total_map", source=s, shape=h, scale=a)
        for s in ("clipped", "raw")
        for h in ("tanh", "atan", "rational")
        for a in (5.0, 10.0, 15.0)
    ]
    p += [{"id": f"MP{j:03}", **m} for j, m in enumerate(maps, 1)]
    hybrids = [dict(kind="output_mix", share=a) for a in (0.25, 0.5, 0.75)]
    hybrids += [dict(kind="cross", technical=t, scale=s) for t in ("A", "B") for s in (7.5, 10.0)]
    hybrids += [dict(kind="nested", order=o, scale=s) for o in ("leaf_rms", "rms_leaf") for s in (7.5, 10.0)]
    hybrids += [dict(kind="output_mean", shape=s) for s in ("geometric", "harmonic")]
    hybrids += [dict(kind="soft_defense", gap=g) for g in (1.0, 2.0)]
    hybrids += [dict(kind="conviction", driver=k) for k in ("technical", "valuation")]
    p += [{"id": f"HY{j:03}", **m} for j, m in enumerate(hybrids, 1)]
    return p


def raw(frame, weights):
    return 5 + sum((w * (frame[k] - 5) for k, w in weights.items()), pd.Series(0.0, index=frame.index))


def parts(frame, weights):
    zero = pd.Series(0.0, index=frame.index)
    q = {k: w * (frame[k] - 5) for k, w in weights.items()}
    terms = [v for k, v in q.items() if old.technical(k)]
    fast = [v for k, v in q.items() if old.fast(k)]
    rest = sum((v for k, v in q.items() if not old.technical(k) and not old.fast(k)), zero.copy())
    t = sum(terms, zero.copy())
    f = sum(fast, zero.copy())
    at = sum((2.5 * np.tanh(v / 2.5) for v in terms), zero.copy())
    af = sum((2.5 * np.tanh(v / 2.5) for v in fast), zero.copy())
    if terms:
        ar = pd.concat(terms, axis=1)
        rms = np.sqrt((ar**2).mean(axis=1, skipna=False))
        bt = 5 * np.tanh(len(terms) * np.tanh(t / 5) * rms / 5)
    else:
        bt = zero.copy()
    bf = 5 * np.tanh(f / 5)
    return at, af, bt, bf, rest, t, terms


def path(frame, m, weights=None):
    weights = coefficients(m) if weights is None else weights
    kind = m["kind"]
    valid = frame[list(weights)].notna().all(axis=1)
    if kind == "t0619":
        return raw(frame, weights).clip(0, 10).where(valid)
    if kind in ("identity", "group_tanh", "leaf_bound", "robust"):
        return v19.path(frame, m, weights).where(valid)
    r = raw(frame, weights)
    if kind == "total_map":
        x = r.clip(0, 10) if m["source"] == "clipped" else r
        z = (x - 5) / m["scale"]
        if m["shape"] == "tanh":
            v = 5 + 5 * np.tanh(z)
        elif m["shape"] == "atan":
            v = 5 + 10 / np.pi * np.arctan(np.pi * z / 2)
        elif m["shape"] == "rational":
            v = 5 + 5 * z / np.sqrt(1 + z * z)
        else:
            raise ValueError(m["shape"])
        return v.where(valid)
    a = v19.path(frame, A, weights)
    b = v19.path(frame, B, weights)
    at, af, bt, bf, rest, t, terms = parts(frame, weights)
    if m.get("disable_A"):
        a = b
        at = bt
        af = bf
    if m.get("disable_B"):
        b = a
        bt = at
        bf = af
    if m.get("disable_both"):
        return old.path(frame, v19.SQ, weights).where(valid)
    if kind == "output_mix":
        v = m["share"] * a + (1 - m["share"]) * b
    elif kind == "output_mean":
        v = np.sqrt(a * b) if m["shape"] == "geometric" else 2 * a * b / (a + b)
    elif kind == "soft_defense":
        v = (a + b) / 2 - (np.sqrt((a - b) ** 2 + m["gap"] ** 2) - m["gap"]) / 2
    elif kind == "conviction":
        driver = t if m["driver"] == "technical" else rest
        blend = (1 + np.tanh(driver / 5)) / 2
        v = blend * a + (1 - blend) * b
    elif kind == "cross":
        z = at + bf + rest if m["technical"] == "A" else bt + af + rest
        v = (5 + z).clip(0, 10) if m.get("remove_output") else 5 + 5 * np.tanh(z / m["scale"])
    elif kind == "nested":
        if terms:
            ar = pd.concat(terms, axis=1)
            if m["order"] == "leaf_rms":
                leaf = 2.5 * np.tanh(ar / 2.5)
                tech = 5 * np.tanh(
                    len(terms)
                    * np.tanh(leaf.sum(axis=1, skipna=False) / 5)
                    * np.sqrt((leaf**2).mean(axis=1, skipna=False))
                    / 5
                )
            else:
                sign = np.tanh(ar.sum(axis=1, skipna=False) / 5)
                tech = sum((2.5 * np.tanh(sign * v.abs() / 2.5) for v in terms), pd.Series(0.0, index=frame.index))
        else:
            tech = pd.Series(0.0, index=frame.index)
        if m.get("disable_A"):
            tech = bt
        if m.get("disable_B"):
            tech = at
        z = tech + af + rest
        v = (5 + z).clip(0, 10) if m.get("remove_output") else 5 + 5 * np.tanh(z / m["scale"])
    else:
        raise ValueError(kind)
    return v.where(valid)


def transform_neighbors(m):
    if m["kind"] == "t0619":
        return []
    if m["kind"] in ("identity", "group_tanh", "leaf_bound", "robust"):
        return v19.transform_neighbors(m)
    return [{**m, k: v * ratio} for k, v in m.items() if type(v) in (int, float) for ratio in (0.8, 1.2)]


def deletions(m):
    if m["kind"] == "total_map":
        return {"remove_map": {"kind": "identity"}}
    if m["id"].startswith("HY"):
        return {
            "remove_A": {**m, "disable_A": True},
            "remove_B": {**m, "disable_B": True},
            "remove_A_and_B": {**m, "disable_both": True},
            "parent_A": A,
            "parent_B": B,
            **({"remove_output": {**m, "remove_output": True}} if m["kind"] in ("cross", "nested") else {}),
        }
    return {}


def ablation_paths(frame, m):
    coeff = coefficients(m)
    groups = {"technical": tuple(k for k in coeff if old.technical(k)), "fast": tuple(k for k in coeff if old.fast(k))}
    drops = {k: (k,) for k in coeff} | groups | {"technical_and_fast": groups["technical"] + groups["fast"]}
    result = {
        "drop_" + n: path(frame, m, {k: v for k, v in coeff.items() if k not in keys}) for n, keys in drops.items()
    }
    result.update({n: path(frame, am, coeff) for n, am in deletions(m).items()})
    return result
