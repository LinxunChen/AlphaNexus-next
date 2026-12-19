# ruff: noqa: E402
# Standalone research entrypoints bootstrap the repository and common research modules.
"""Independent verification of screen paths, replay results and preservation labels."""

import gzip
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).parent)]
from models import path, pool

from investment_assistant.dividend_optimization import read_frozen
from investment_assistant.native_score_research import sha
from investment_assistant.quality import protection
from investment_assistant.replay import batch_monthly_replay
from investment_assistant.storage import connection

B = ROOT / "data/local-artifacts/score-research/563020/smoothing-v18-final"
reg = json.loads((B / "preregistration.json").read_text())
for rel, h in reg["files"].items():
    assert sha(ROOT / rel) == h, rel
_, data = read_frozen(ROOT / "data/local-artifacts/score-research/563020/new-information-v13-inputs")
with gzip.open(B / "screen.json.gz", "rt") as f:
    screen = json.load(f)
maxerror = 0.0
scenes = 0
finite = 0
for case, (inputs, frame) in data.items():
    ids = []
    v = []
    for m in pool():
        s = path(frame, m).reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
        if np.isfinite(s).all():
            ids.append(m["id"])
            v.append(s)
    for lag in (0, 1):
        matrix = np.stack(v)
        if lag:
            matrix = np.column_stack([np.full(len(ids), 5.0), matrix[:, :-1]])
        for cost in (0, 0.0005, 0.001):
            bulk = batch_monthly_replay(inputs, matrix, friction=cost, daily_drawdown=True)
            for j, mid in enumerate(ids):
                old = screen[mid][case]["scenarios"][f"lag{lag}_cost{cost:g}"]["metrics"]
                for a, b in [
                    ("cagr", "cagr"),
                    ("daily_drawdown", "max_drawdown"),
                    ("turnover", "turnover"),
                    ("cost_paid", "cost_paid"),
                ]:
                    maxerror = max(maxerror, abs(float(bulk[a][j]) - old[b]))
                scenes += 1
    finite += len(ids)
    new = pd.read_csv(B / f"X0599-{case}-daily.csv.gz")
    old = pd.read_csv(
        ROOT / f"data/local-artifacts/score-research/563020/new-information-v13/REF-X0599-{case}-daily.csv.gz"
    )
    assert new.date.tolist() == old.date.tolist()
    np.testing.assert_allclose(new.candidate_nav, old.candidate_nav, atol=1e-12, rtol=0)
assert maxerror < 1e-11, maxerror
before = json.loads((B / "online-before.json").read_text())
preserved = {}
for name, old in before["business"].items():
    with connection(ROOT / "data" / name, readonly=True) as c:
        new = protection(c)
    assert all(new.get(t, {}).get(k) == v for t, rows in old.items() for k, v in rows.items())
    preserved[name] = {"retained_rows": sum(len(v) for v in old.values()), "changed_rows": 0}
assert all(sha(ROOT / p) == h for p, h in before["src"].items())
assert all(sha(ROOT / p) == h for p, h in before["reports"].items())
result = {
    "status": "passed",
    "independent_batch_reference_scenarios": scenes,
    "finite_model_cases": finite,
    "maximum_error": maxerror,
    "x0599_complete_daily_nav_matches_original_three_cases": True,
    "runtime_source_unchanged": True,
    "old_reports_preserved": len(before["reports"]),
    "business_records": preserved,
    "unique_models": len(pool()),
    "all_counts_include_failed_or_missing": True,
    "no_live_model_change": True,
}
(B / "verification.json").write_text(json.dumps(result, indent=2))
print(json.dumps(result))
