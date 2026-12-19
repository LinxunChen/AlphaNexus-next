# ruff: noqa: E402
"""Audit every fixed single-extra information control, including failed candidates."""

import json
from pathlib import Path

import candidate_models as models
import numpy as np
import run

OUT = run.OUT
registration = json.loads((OUT / "extra-ablation-registration.json").read_text())
assert run.sha(Path(__file__)) == registration["script_sha256"]
assert not (OUT / "extra-information-ablations.json.gz").exists()
_, data = run.read_frozen(run.SOURCE)
pool = [m for m in models.pool() if m["family"] == "one_extra_information"]
assert [m["id"] for m in pool] == registration["fixed_ids"]
results = {}
errors = []
count = 0
for model in pool:
    rows = {}
    for case, (inputs, frame) in data.items():
        score, ss = run.signals(frame, inputs, model)
        scenes = run.shared.all_scenes(inputs, ss)
        _, replay, _ = run.shared.economic(inputs, ss)
        rows[case] = {
            "model": model,
            "scenarios": scenes,
            "quality": run.audit(run.shared.scope(score, inputs), "CN"),
            "trade": run.shared.trade_stats(inputs, replay, ss),
            "ablations": {},
        }
        for label, altered in models.ablations(model).items():
            av, ass = run.signals(frame, inputs, altered)
            rows[case]["ablations"][label] = {
                "model": altered,
                "scenarios": run.shared.all_scenes(inputs, ass),
                "quality": run.audit(run.shared.scope(av, inputs), "CN"),
            }
        for result in [rows[case], *rows[case]["ablations"].values()]:
            _, ass = run.signals(frame, inputs, result["model"])
            for lag in (0, 1):
                v = np.r_[5.0, ass[:-1]] if lag else ass
                for cost in (0, 0.0005, 0.001):
                    bulk = run.batch_monthly_replay(inputs, v[None, :], friction=cost, daily_drawdown=True)
                    ref = result["scenarios"][f"lag{lag}_cost{cost:g}"]["metrics"]
                    errors += [
                        abs(float(bulk[a][0]) - ref[b])
                        for a, b in (("cagr", "cagr"), ("daily_drawdown", "max_drawdown"), ("turnover", "turnover"))
                    ]
                    count += 1
    results[model["id"]] = rows
    print("extra", model["id"], flush=True)
run.save_compressed(OUT / "extra-information-ablations.json.gz", results)
assert max(errors) < 1e-11
run.dump(
    OUT / "extra-ablation-verification.json", {"models": len(pool), "scenarios": count, "maximum_error": max(errors)}
)
