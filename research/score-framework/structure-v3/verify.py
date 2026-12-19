# ruff: noqa: E402
"""Post-run independent evidence checks; no business writes."""

import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[3] / "src")]
import json

import models
import numpy as np
import pandas as pd
import run

from investment_assistant.quality import protection
from investment_assistant.storage import connection

B, R = run.OUT, run.ROOT
reg = json.loads((B / "preregistration.json").read_text())
assert json.loads((B / "status.json").read_text())["status"] == "complete"
for p, h in {**reg["files"], **reg["inputs"]}.items():
    assert run.sha(R / p) == h, p
_, data = run.read_frozen(run.SOURCE)
selection = json.loads((B / "selection.json").read_text())["selected"]
count = 0
maximum = 0.0
for mid in selection:
    m = next(x for x in models.pool() if x["id"] == mid)
    review = json.loads((B / f"{mid}-review.json").read_text())
    for case, (inputs, frame) in data.items():
        groups = {
            "technical": tuple(k for k in models.COEFFICIENTS if models.old.technical(k)),
            "fast": tuple(k for k in models.COEFFICIENTS if models.old.fast(k)),
        }
        drops = (
            {k: (k,) for k in models.COEFFICIENTS}
            | groups
            | {"technical_and_fast": groups["technical"] + groups["fast"]}
        )
        paths = {}
        if mid.startswith("SR") or mid == "SQ060":
            for name, keys in drops.items():
                paths["drop_" + name] = (
                    models.path(frame, m, {k: v for k, v in models.COEFFICIENTS.items() if k not in keys})
                    .reindex(pd.DatetimeIndex(inputs.decision_dates))
                    .to_numpy()
                )
            for name, am in models.deletions(m).items():
                paths[name] = models.path(frame, am).reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
        for name, ss in paths.items():
            for lag in (0, 1):
                v = np.r_[5.0, ss[:-1]] if lag else ss
                for cost in (0, 0.0005, 0.001):
                    bulk = run.batch_monthly_replay(inputs, v[None, :], friction=cost, daily_drawdown=True)
                    ref = review[case]["ablations"][name][f"lag{lag}_cost{cost:g}"]["metrics"]
                    for a, b in [("cagr", "cagr"), ("daily_drawdown", "max_drawdown"), ("turnover", "turnover")]:
                        maximum = max(maximum, abs(float(bulk[a][0]) - ref[b]))
                    count += 1
        if mid == "X0599":
            a = pd.read_csv(B / f"{mid}-{case}-daily.csv.gz")
            b = pd.read_csv(run.v18.OUT / f"X0599-{case}-daily.csv.gz")
            assert a.date.tolist() == b.date.tolist()
            np.testing.assert_allclose(a.nav, b.candidate_nav, atol=1e-12, rtol=0)
assert maximum < 1e-11
proof = json.loads((B / "online-before.json").read_text())
checked = {}
for name, old in proof["business"].items():
    with connection(R / "data" / name, readonly=True) as c:
        new = protection(c)
    assert all(new.get(t, {}).get(k) == v for t, rows in old.items() for k, v in rows.items())
    checked[name] = {"old_rows_retained": sum(map(len, old.values())), "old_rows_changed": 0}
for p, h in {**proof["src"], **proof["reports"]}.items():
    assert run.sha(R / p) == h, p
run.dump(
    B / "preservation-and-ablation-verification.json",
    {
        "ablations_scenarios": count,
        "max_error": maximum,
        "business": checked,
        "source_unchanged": True,
        "original_reports_preserved": len(proof["reports"]),
        "X0599_three_full_nav_paths_reproduced": True,
    },
)
print(count, maximum, checked)
