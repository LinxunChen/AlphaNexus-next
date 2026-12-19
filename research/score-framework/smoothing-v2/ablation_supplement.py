# ruff: noqa: E402
"""Post-selection fixed group deletion diagnostics; never new search candidates."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).parent)]
import numpy as np
import pandas as pd
from models import path
from run import clean, economic

from investment_assistant.dividend_optimization import read_frozen
from investment_assistant.native_score_research import sha

B = ROOT / "data/local-artifacts/score-research/563020/smoothing-v18-final"
models = [
    {"id": "SQ060-delete-technical-bound", "kind": "group_tanh", "scope": "fast", "group_scale": 5, "scale": 10},
    {"id": "SQ060-delete-fast-bound", "kind": "group_tanh", "scope": "technical", "group_scale": 5, "scale": 10},
]
registration = {
    "registered_at": datetime.now(UTC).isoformat(),
    "review_selection_sha256": sha(B / "review-selection.json"),
    "models": models,
    "budget_scenarios": 36,
    "post_selection": True,
    "purpose": "Complete matched two-group single and joint deletion controls on the already selected fixed SQ060. Joint deletion already in SQ060 review; never enter candidate rankings. No thresholds, parent coefficients, periods or selection changed.",
}
reg = B / "group-deletion-preregistration.json"
with reg.open("x") as f:
    json.dump(registration, f, ensure_ascii=False, indent=2)
_, data = read_frozen(ROOT / "data/local-artifacts/score-research/563020/new-information-v13-inputs")
out = {}
for m in models:
    out[m["id"]] = {}
    for case, (inputs, frame) in data.items():
        s = path(frame, m).reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
        assert np.isfinite(s).all()
        out[m["id"]][case] = {
            f"lag{lag}_cost{cost:g}": economic(inputs, s, lag=lag, cost=cost)[0]
            for lag in (0, 1)
            for cost in (0, 0.0005, 0.001)
        }
with (B / "group-deletion-diagnostics.json").open("x") as f:
    json.dump(clean(out), f, ensure_ascii=False, allow_nan=False, indent=2)
print("36 fixed post-selection group-deletion diagnostic scenarios complete; not candidate searches")
