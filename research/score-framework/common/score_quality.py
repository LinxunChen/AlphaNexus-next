"""Research-only common score quality overlay; no runtime or business writes."""

import json
from pathlib import Path

import numpy as np

from investment_assistant.market_clock import sessions

ROOT = Path(__file__).resolve().parents[3]
CONTRACT = ROOT / "research/contracts/score-quality-v2.json"


def longest(mask):
    run = best = 0
    for v in mask:
        run = run + 1 if v else 0
        best = max(run, best)
    return best


def audit(daily, market, *, continuous=True):
    c = json.loads(CONTRACT.read_text())
    step = c["daily_step"]
    disc = c["discrimination"]
    s = daily.copy()
    s.index = s.index.astype(str)
    s = s.reindex(sessions(s.index[0], s.index[-1], market))
    valid = s.dropna()
    if not np.isfinite(valid).all() or not valid.between(0, 10).all():
        raise ValueError("invalid score scale")
    delta = s.diff().abs().iloc[1:]

    def window(v, changes, *, full=False):
        n = len(v)
        x = v.dropna()
        denom = len(changes)
        exact = (v == 0) | (v == 10)
        near = (v <= disc["near_endpoint_width"]) | (v >= 10 - disc["near_endpoint_width"])
        p05, p95 = (float(x.quantile(0.05)), float(x.quantile(0.95))) if len(x) else (None, None)
        stats = {
            "days": n,
            "valid_days": len(x),
            "missing_days": n - len(x),
            "pairs": denom,
            "unknown_pairs": int(changes.isna().sum()),
            "fraction_le1_lower_bound": float((changes <= 1 + 1e-12).sum() / denom) if denom else None,
            "fraction_le2_lower_bound": float((changes <= 2 + 1e-12).sum() / denom) if denom else None,
            "mean_move": float(changes.mean()) if changes.notna().any() else None,
            "max_move": float(changes.max()) if changes.notna().any() else None,
            "over1": int((changes > 1 + 1e-12).sum()),
            "over2": int((changes > 2 + 1e-12).sum()),
            "zero_fraction": float((v == 0).sum() / n),
            "ten_fraction": float((v == 10).sum() / n),
            "endpoint_fraction": float(exact.sum() / n),
            "near_endpoint_fraction": float(near.sum() / n),
            "longest_near_endpoint_run": longest(near),
            "longest_zero_run": longest(v == 0),
            "p05": p05,
            "p95": p95,
            "central_range": p95 - p05 if p95 is not None else None,
        }
        checks = {
            "fraction_le1": stats["fraction_le1_lower_bound"] >= step["minimum_fraction"] - 1e-12 if denom else None,
            "maximum_step": stats["max_move"] <= step["maximum_observed_step"] + 1e-12
            if stats["max_move"] is not None
            else None,
            "endpoint_fraction": stats["endpoint_fraction"] <= disc["exact_endpoint_total_fraction_maximum"] + 1e-12,
            "near_endpoint_fraction": stats["near_endpoint_fraction"]
            <= disc["near_endpoint_total_fraction_maximum"] + 1e-12,
            "longest_near_endpoint_run": stats["longest_near_endpoint_run"]
            <= disc["longest_near_endpoint_run_maximum_sessions"],
        }
        if full:
            checks["central_range"] = (
                stats["central_range"] >= disc["p95_minus_p05_minimum"] - 1e-12 if len(x) else None
            )
        stats["checks"] = checks
        return stats

    full = window(s, delta, full=True)
    annual = {}
    for y in range(int(s.index[0][:4]), int(s.index[-1][:4]) + 1):
        expected = sessions(f"{y}-01-01", f"{y}-12-31", market)
        if expected and set(expected) <= set(s.index):
            annual[str(y)] = window(s.loc[expected], delta.loc[delta.index.str.startswith(str(y))])
    flags = [continuous, *full["checks"].values(), *[v for r in annual.values() for v in r["checks"].values()]]
    input_complete = full["missing_days"] == 0 and full["unknown_pairs"] == 0
    complete = bool(annual) and input_complete and continuous is True
    status = (
        "failed"
        if any(v is False for v in flags)
        else "passed"
        if complete and all(v is True for v in flags)
        else "unverified"
    )
    return {
        "standard_id": c["standard_id"],
        "status": status,
        "input_complete": input_complete,
        "qualification_complete": complete,
        "continuous_mapping": continuous,
        "full": full,
        "annual": annual,
    }
