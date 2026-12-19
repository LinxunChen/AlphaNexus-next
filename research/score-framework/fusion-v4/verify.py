# ruff: noqa: E402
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
ids = json.loads((B / "selection.json").read_text())["selected"]
count = 0
maximum = 0.0
unknown = 0
for mid in ids:
    m = next(x for x in models.pool() if x["id"] == mid)
    review = json.loads((B / f"{mid}-review.json").read_text())
    for case, (i, f) in data.items():
        for name, s in models.ablation_paths(f, m).items():
            ss = s.reindex(pd.DatetimeIndex(i.decision_dates)).to_numpy()
            if not np.isfinite(ss).all():
                unknown += 6
                continue
            for lag in (0, 1):
                v = np.r_[5.0, ss[:-1]] if lag else ss
                for cost in (0, 0.0005, 0.001):
                    bulk = run.batch_monthly_replay(i, v[None, :], friction=cost, daily_drawdown=True)
                    r = review[case]["ablations"][name][f"lag{lag}_cost{cost:g}"]["metrics"]
                    for a, b in [("cagr", "cagr"), ("daily_drawdown", "max_drawdown"), ("turnover", "turnover")]:
                        maximum = max(maximum, abs(float(bulk[a][0]) - r[b]))
                    count += 1
        if mid in ("X0599", "T0619"):
            source = (
                run.v19.OUT / f"{mid}-{case}-daily.csv.gz"
                if mid == "X0599"
                else R / f"data/local-artifacts/score-research/563020/structural-v7/T0619-{case}-daily.csv.gz"
            )
            a = pd.read_csv(B / f"{mid}-{case}-daily.csv.gz")
            b = pd.read_csv(source)
            assert a.date.tolist() == b.date.tolist()
            col = "nav" if mid == "X0599" else "candidate_nav"
            np.testing.assert_allclose(a.nav, b[col], atol=1e-12, rtol=0)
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
        "ablation_scenarios": count,
        "unknown_scenarios": unknown,
        "maximum_error": maximum,
        "business": checked,
        "runtime_source_unchanged": True,
        "original_reports_preserved": len(proof["reports"]),
        "X0599_and_T0619_three_full_daily_nav_reproduced": True,
    },
)
print(count, maximum, checked)
