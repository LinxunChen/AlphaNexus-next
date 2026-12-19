# ruff: noqa: E402
"""Disclosed exhaustive post-screen review of all four two-factor alternatives."""

import gzip
import json
from pathlib import Path

import numpy as np
import pandas as pd
import run
import sg_models as models

from investment_assistant.replay import replay_daily
from investment_assistant.score_evaluation import metrics, score_meaning

OUT = run.OUT
registration = json.loads((OUT / "two-factor-registration.json").read_text())
assert run.sha(Path(__file__)) == registration["script_sha256"]
assert not (OUT / "two-factor-reviews.json.gz").exists()
_, data = run.read_frozen(run.SOURCE)
qualified = json.load(gzip.open(OUT / "qualified-reviews.json.gz", "rt"))
pool = [m for m in models.pool() if m["family"] != "parent" and len(m["coefficients"]) == 2]
assert [m["id"] for m in pool] == registration["fixed_ids"]
results, curves, audits, errors = {}, {}, {}, []
scenario_count = 0
for m in pool:
    rows = {}
    for case, (inputs, frame) in data.items():
        score, ss = run.signals(frame, inputs, m)
        scenes = run.shared.all_scenes(inputs, ss)
        _, r, baseline = run.shared.economic(inputs, ss)
        row = {
            "model": m,
            "metrics": scenes["lag0_cost0"]["metrics"],
            "scenarios": scenes,
            "quality": run.audit(run.shared.scope(score, inputs), "CN"),
            "trade": {**run.shared.trade_stats(inputs, r, ss), **run.shared.v18.sensitivity(score, inputs, ss)},
            "quantitative_constraints": run.quantitative_constraints(inputs, r, baseline),
            "score_meaning": score_meaning(inputs, ss),
            "diagnostics": {
                "monthly_3_30": run.shared.economic(inputs, ss, drift_3_30=True)[0],
                "zero_cash_interest": run.shared.economic(inputs, ss, zero_cash_interest=True)[0],
                "same_average_weight": {
                    "posthoc": True,
                    "metrics": metrics(
                        inputs, replay_daily(inputs, np.full(len(ss), (float(r.daily_weight.mean()) - 0.5) / 0.05))
                    ),
                },
                "all_reentries": [],
            },
            "ablations": {},
        }
        if m["id"] in qualified:
            row["checks"] = qualified[m["id"]][case]["checks"]
            row["neighbors"] = qualified[m["id"]][case]["neighbors"]
        for entry in range(len(ss)):
            a = replay_daily(inputs, ss, entry_month=entry)
            b = replay_daily(inputs, np.full(len(ss), 5.0), entry_month=entry)
            row["diagnostics"]["all_reentries"].append(
                {
                    "entry": entry,
                    "total_excess": float(a.daily_nav[-1] - b.daily_nav[-1]),
                    "extra_drawdown": b.max_drawdown - a.max_drawdown,
                }
            )
        for label, altered in models.ablations(m).items():
            av, ass = run.signals(frame, inputs, altered)
            row["ablations"][label] = {
                "model": altered,
                "scenarios": run.shared.all_scenes(inputs, ass),
                "quality": run.audit(run.shared.scope(av, inputs), "CN"),
            }
        for candidate in [row, *row["ablations"].values()]:
            _, ass = run.signals(frame, inputs, candidate["model"])
            for lag in (0, 1):
                v = np.r_[5.0, ass[:-1]] if lag else ass
                for cost in (0, 0.0005, 0.001):
                    bulk = run.batch_monthly_replay(inputs, v[None, :], friction=cost, daily_drawdown=True)
                    ref = candidate["scenarios"][f"lag{lag}_cost{cost:g}"]["metrics"]
                    errors += [
                        abs(float(bulk[a][0]) - ref[b])
                        for a, b in (("cagr", "cagr"), ("daily_drawdown", "max_drawdown"), ("turnover", "turnover"))
                    ]
                    scenario_count += 1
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
run.save_compressed(OUT / "two-factor-reviews.json.gz", results)
run.dump(OUT / "two-factor-current-curves.json", curves)
run.dump(OUT / "two-factor-current-audits.json", audits)
assert max(errors) < 1e-11
run.dump(
    OUT / "two-factor-verification.json",
    {
        "models": len(pool),
        "scenarios": scenario_count,
        "maximum_error": max(errors),
        "post_screen_entire_two_factor_subset": True,
    },
)
print("two factor", len(pool), scenario_count)
