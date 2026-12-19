# ruff: noqa: E402
"""Required diagnostics for the entire eight-model new-information substudy."""

import gzip
import json
from pathlib import Path

import candidate_models as models
import numpy as np
import pandas as pd
import run

from investment_assistant.replay import replay_daily
from investment_assistant.score_evaluation import metrics, score_meaning

OUT = run.OUT
registration = json.loads((OUT / "extra-diagnostics-registration.json").read_text())
assert run.sha(Path(__file__)) == registration["script_sha256"]
assert not (OUT / "extra-information-diagnostics.json").exists()
_, data = run.read_frozen(run.SOURCE)
qualified = json.load(gzip.open(OUT / "qualified-reviews.json.gz", "rt"))
results, curves, audits = {}, {}, {}
for m in (m for m in models.pool() if m["family"] == "one_extra_information"):
    rows = {}
    for case, (inputs, frame) in data.items():
        score, ss = run.signals(frame, inputs, m)
        _, r, baseline = run.shared.economic(inputs, ss)
        row = {
            "last5_and_target": run.shared.v18.sensitivity(score, inputs, ss),
            "score_meaning": score_meaning(inputs, ss),
            "quantitative_constraints": run.quantitative_constraints(inputs, r, baseline),
            "monthly_3_30": run.shared.economic(inputs, ss, drift_3_30=True)[0],
            "zero_cash_interest": run.shared.economic(inputs, ss, zero_cash_interest=True)[0],
            "same_average_weight": {
                "posthoc": True,
                "metrics": metrics(
                    inputs, replay_daily(inputs, np.full(len(ss), (float(r.daily_weight.mean()) - 0.5) / 0.05))
                ),
            },
            "all_reentries": [],
        }
        if m["id"] in qualified:
            row["checks"] = qualified[m["id"]][case]["checks"]
            row["neighbors"] = qualified[m["id"]][case]["neighbors"]
        else:
            row["not_eligible_for_neighbor_review"] = "new quality or financial screen failed; no qualification claimed"
        for entry in range(len(ss)):
            a = replay_daily(inputs, ss, entry_month=entry)
            b = replay_daily(inputs, np.full(len(ss), 5.0), entry_month=entry)
            row["all_reentries"].append(
                {
                    "entry": entry,
                    "total_excess": float(a.daily_nav[-1] - b.daily_nav[-1]),
                    "extra_drawdown": b.max_drawdown - a.max_drawdown,
                }
            )
        rows[case] = row
        pd.DataFrame(
            {"date": inputs.dates, "nav": r.daily_nav, "baseline_nav": baseline.daily_nav, "weight": r.daily_weight}
        ).to_csv(OUT / f"{m['id']}-{case}-daily.csv.gz", index=False)
        if case == run.CASES[2]:
            current = score.loc["2025-01-02":"2026-10-16"].copy()
            current.index = current.index.strftime("%Y-%m-%d")
            curves[m["id"]] = current.to_dict()
            audits[m["id"]] = run.audit(current, "CN")
    results[m["id"]] = rows
run.dump(OUT / "extra-information-diagnostics.json", results)
run.dump(OUT / "extra-native-current-curves.json", curves)
run.dump(OUT / "extra-native-current-audits.json", audits)
print("extra diagnostics", len(results))
