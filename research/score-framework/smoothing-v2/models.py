"""Finite frozen map families. Same seven factors, no fitted data thresholds."""

import numpy as np
import pandas as pd

from investment_assistant.x0599_model import COEFFICIENTS


def pool():
    p = [{"id": "X0599", "kind": "identity"}]
    p += [{"kind": "shrink", "scale": v} for v in (0.5, 0.75, 1 / sum(COEFFICIENTS.values()))]
    p += [{"kind": "ema", "span": v} for v in (3, 5, 10, 20)]
    p += [{"kind": "sma", "span": v} for v in (5, 10, 20)]
    p += [{"kind": "tanh", "scale": v} for v in (5, 7.5, 10, 15)]
    p += [{"kind": "softsign", "scale": v} for v in (5, 10)]
    p += [
        {"kind": "asym", "negative_scale": a, "positive_scale": b}
        for a, b in ((5, 7.5), (7.5, 5), (5, 10), (10, 5), (7.5, 10), (10, 7.5))
    ]
    p += [{"kind": "group", "scope": s, "scale": v} for s in ("technical", "fast", "both") for v in (2.5, 5, 7.5)]
    p += [{"kind": "factor_ema", "scope": s, "span": v} for s in ("technical", "fast", "all") for v in (5, 10)]
    p += [{"kind": "tanh_ema", "scale": a, "span": b} for a in (5, 7.5, 10) for b in (3, 5, 10)]
    p += [{"kind": "tanh_slew", "scale": a, "step": b} for a in (7.5, 10) for b in (0.5, 1)]
    p += [{"kind": "slew", "step": v} for v in (0.5, 1)]
    p += [
        {"kind": "group_tanh", "scope": s, "group_scale": v, "scale": a}
        for s in ("technical", "both")
        for v in (2.5, 5)
        for a in (5, 10)
    ]
    for j, m in enumerate(p[1:], 1):
        m["id"] = f"SQ{j:03}"
    return p


def causal_ema(s, span):
    out = np.full(len(s), np.nan)
    state = None
    started = False
    alpha = 2 / (span + 1)
    for j, v in enumerate(s):
        if not np.isfinite(v):
            if started:
                state = np.nan
            continue
        if not started:
            state = v
            started = True
        else:
            state = alpha * v + (1 - alpha) * state
        out[j] = state
    return pd.Series(out, index=s.index)


def slew(s, step):
    out = np.full(len(s), np.nan)
    state = None
    started = False
    for j, v in enumerate(s):
        if not np.isfinite(v):
            if started:
                state = np.nan
            continue
        if not started:
            state = v
            started = True
        else:
            state = state + np.clip(v - state, -step, step)
        out[j] = state
    return pd.Series(out, index=s.index)


def technical(k):
    return k.startswith(("drawdown_", "ma60_", "ma250_", "momentum_"))


def fast(k):
    return k in {"cn10y_change_60d::high", "dy_change_60d::high", "term_spread_change_60d::low"}


def path(frame, m, weights=None):
    weights = COEFFICIENTS if weights is None else weights
    q = {k: w * (frame[k] - 5) for k, w in weights.items()}
    raw = 5 + sum(q.values())
    base = raw.clip(0, 10)
    kind = m["kind"]
    if kind == "identity":
        return base
    if kind == "shrink":
        return (5 + (raw - 5) * m["scale"]).clip(0, 10)
    if kind == "ema":
        return causal_ema(base, m["span"])
    if kind == "sma":
        return base.rolling(int(round(m["span"])), min_periods=int(round(m["span"]))).mean()
    if kind in ("tanh", "tanh_ema", "tanh_slew"):
        v = 5 + 5 * np.tanh((raw - 5) / m["scale"])
    elif kind == "softsign":
        v = 5 + 5 * (raw - 5) / (m["scale"] + (raw - 5).abs())
    elif kind == "asym":
        v = 5 + 5 * np.tanh((raw - 5) / np.where(raw < 5, m["negative_scale"], m["positive_scale"]))
    elif kind in ("group", "group_tanh"):
        scale = m.get("group_scale", m["scale"])
        scope = m["scope"]
        groups = []
        remaining = dict(q)
        for tag, pred in [("technical", technical), ("fast", fast)]:
            if scope not in (tag, "both"):
                continue
            keys = [k for k in remaining if pred(k)]
            if keys:
                groups.append(scale * np.tanh(sum(remaining.pop(k) for k in keys) / scale))
        r = sum([*groups, *remaining.values()]) + 5
        v = (5 + 5 * np.tanh((r - 5) / m["scale"])) if kind == "group_tanh" else r.clip(0, 10)
    elif kind == "factor_ema":
        terms = [
            causal_ema(v, m["span"])
            if m["scope"] == "all" or (m["scope"] == "technical" and technical(k)) or (m["scope"] == "fast" and fast(k))
            else v
            for k, v in q.items()
        ]
        return (5 + sum(terms)).clip(0, 10)
    elif kind == "slew":
        return slew(base, m["step"])
    else:
        raise ValueError(kind)
    if kind == "tanh_ema":
        return causal_ema(v, m["span"])
    if kind == "tanh_slew":
        return slew(v, m["step"])
    return v


def transform_neighbors(m):
    out = []
    for key in ("scale", "negative_scale", "positive_scale", "group_scale", "span", "step"):
        if key in m:
            for ratio in (0.8, 1.2):
                out.append({**m, key: m[key] * ratio})
    return out
