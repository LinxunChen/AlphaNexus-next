# ruff: noqa: E402
"""Rank audit and necessary bound; no parameter fitting or economic selection."""

import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[3] / "src")]
import json

import models
import pandas as pd
import run

_, data = run.read_frozen(run.SOURCE)
proof = {}
rank = {}
for case, (i, f) in data.items():
    s = run.scope(models.raw(f, models.COEFFICIENTS).clip(0, 10), i)
    pairs = []
    for j in range(1, len(s)):
        a, b = sorted([float(s.iloc[j - 1]), float(s.iloc[j])])
        pairs.append(
            {
                "low": a,
                "high": b,
                "dates": [str(s.index[j - 1]), str(s.index[j])],
                "scores": [float(s.iloc[j - 1]), float(s.iloc[j])],
            }
        )
    left = max((x for x in pairs if x["low"] == 0), key=lambda x: x["high"])
    right = min((x for x in pairs if x["high"] == 10), key=lambda x: x["low"])
    overlap = left["high"] > right["low"]
    proof[case] = {
        "p05": float(s.quantile(0.05)),
        "p95": float(s.quantile(0.95)),
        "max_zero_to_high_interval": left,
        "max_low_to_ten_interval": right,
        "strict_overlap": overlap,
        "strict_increasing_full_range_less_than_four": overlap,
        "cannot_satisfy_quality_central_range4_and_maxstep2": overlap,
        "explanation": "For increasing f, endpoint range=f(h)-f(0)+f(10)-f(l)-(f(h)-f(l)). Each observed jump<=2, overlap l<h implies positive overlap width in output, hence f(10)-f(0)<4. Central90% range cannot exceed total range. Nondecreasing f permits equality only by flattening overlap, losing strict ordering.",
    }
    rank[case] = {}
    for m in models.pool():
        if m["kind"] != "total_map":
            continue
        x = models.raw(f, models.COEFFICIENTS)
        if m["source"] == "clipped":
            x = x.clip(0, 10)
        y = models.path(f, m)
        tab = pd.DataFrame({"x": run.scope(x, i), "y": run.scope(y, i)}).sort_values("x")
        unique = tab.drop_duplicates("x")
        rank[case][m["id"]] = {
            "source": m["source"],
            "no_inversions": bool((tab.y.diff().dropna() >= 0).all()),
            "strict_order_on_distinct_inputs": bool((unique.y.diff().dropna() > 0).all()),
            "equal_inputs_stay_equal": bool((tab.groupby("x").y.nunique() == 1).all()),
            "largest_tie_fraction": float(tab.y.value_counts().max() / len(tab)),
            "all_zero_days_mapped_to_one_number": bool(y.loc[x == 0].nunique() == 1)
            if m["source"] == "clipped"
            else None,
        }
        assert all(
            rank[case][m["id"]][k]
            for k in ("no_inversions", "strict_order_on_distinct_inputs", "equal_inputs_stay_equal")
        )
run.dump(run.OUT / "monotonic-bound.json", proof)
run.dump(run.OUT / "rank-audit.json", rank)
print(json.dumps(proof, ensure_ascii=False, indent=2))
