# ruff: noqa: E402
"""Explicit post-screen F055 review and diagnostics for fixed historic representatives."""

import json
from pathlib import Path

import numpy as np
import pandas as pd
import run
from investment_assistant.replay import replay_daily
from investment_assistant.score_evaluation import metrics, score_meaning

O, R, B = run.O, run.R, run.B
h, dump = run.h, run.dump
reg = json.loads((O / "supplement-registration.json").read_text())
assert run.sha(Path(__file__)) == reg["script_sha256"]
assert not (O / "F055-review.json").exists()
_, data = run.read_frozen(run.SOURCE)
inv = json.loads((O / "inventory.json").read_text())
m = next(m for m in inv["models"] if "F055" in m["aliases"])
review = {}
errors = []
for case, (i, f) in data.items():
    s = run.path(f, m["coefficients"])
    ss = s.reindex(pd.DatetimeIndex(i.decision_dates)).to_numpy()
    scenes = h.all_scenes(i, ss)
    _, r, b = h.economic(i, ss)
    cfg = run.neighbors(m["coefficients"], list(f), {}, transfer=0.05)
    vals = [run.path(f, w).reindex(pd.DatetimeIndex(i.decision_dates)).to_numpy() for w in cfg]
    good = [v for v in vals if np.isfinite(v).all()]
    bulk = run.batch_monthly_replay(i, np.stack(good), daily_drawdown=True)
    n = int(((bulk["cagr"] > b.cagr) & (bulk["daily_drawdown"] > b.max_drawdown)).sum())
    review[case] = {
        "id": "F055",
        "coefficients": m["coefficients"],
        "metrics": scenes["lag0_cost0"]["metrics"],
        "scenarios": scenes,
        "quality": run.audit(h.scope(s, i), "CN"),
        "trade": h.trade_stats(i, r, ss),
        "neighbors": {
            "universe_size": len(f.columns),
            "count": len(cfg),
            "unknown": len(cfg) - len(good),
            "fraction": n / len(cfg),
        },
        "checks": {
            **scenes["lag0_cost0"]["checks"],
            "friction_0005": all(scenes["lag0_cost0.0005"]["checks"][k] for k in ("return", "full_drawdown")),
            "neighbors": n / len(cfg) >= 0.8,
        },
    }
    for lag in (0, 1):
        for cost in (0, 0.0005, 0.001):
            v = np.r_[5.0, ss[:-1]] if lag else ss
            bulk = run.batch_monthly_replay(i, v[None, :], friction=cost, daily_drawdown=True)
            rr = scenes[f"lag{lag}_cost{cost:g}"]["metrics"]
            errors.extend(
                abs(float(bulk[a][0]) - rr[b])
                for a, b in [("cagr", "cagr"), ("daily_drawdown", "max_drawdown"), ("turnover", "turnover")]
            )
    pd.DataFrame({"date": i.dates, "nav": r.daily_nav, "baseline_nav": b.daily_nav, "weight": r.daily_weight}).to_csv(
        O / f"F055-{case}-daily.csv.gz", index=False
    )
    pd.DataFrame({"date": s.index.strftime("%Y-%m-%d"), "score": s}).to_csv(
        O / f"F055-{case}-scores.csv.gz", index=False
    )
dump(O / "F055-review.json", review)
ids = json.loads((O / "selection.json").read_text())["ids"] + ["F055"]
diag = {}
curves = {}
audits = {}
old_nav_errors = []
for mid in ids:
    m = next(m for m in inv["models"] if m["id"] == mid)
    diag[mid] = {}
    for case, (i, f) in data.items():
        s = run.path(f, m["coefficients"])
        ss = s.reindex(pd.DatetimeIndex(i.decision_dates)).to_numpy()
        _, r, b = h.economic(i, ss)
        diag[mid][case] = {
            "last5_and_targets": h.v18.sensitivity(s, i, ss),
            "score_meaning": score_meaning(i, ss),
            "monthly_3_30": h.economic(i, ss, drift_3_30=True)[0],
            "zero_cash_interest": h.economic(i, ss, zero_cash_interest=True)[0],
            "same_average_weight": {
                "posthoc": True,
                "metrics": metrics(i, replay_daily(i, np.full(len(ss), (float(r.daily_weight.mean()) - 0.5) / 0.05))),
            },
            "all_reentries": [],
        }
        for j in range(len(ss)):
            a = replay_daily(i, ss, entry_month=j)
            bb = replay_daily(i, np.full(len(ss), 5.0), entry_month=j)
            diag[mid][case]["all_reentries"].append(
                {
                    "entry": j,
                    "total_excess": float(a.daily_nav[-1] - bb.daily_nav[-1]),
                    "extra_drawdown": bb.max_drawdown - a.max_drawdown,
                }
            )
        if mid.startswith("F"):
            old = pd.read_csv(B / "extension-v2-verified" / case / "daily-nav.csv.gz", float_precision="round_trip")
            np.testing.assert_array_equal(old.date.to_numpy(), i.dates)
            err = float(abs(old[mid].to_numpy() - r.daily_nav).max())
            assert err < 1e-11
            old_nav_errors.append({"id": mid, "case": case, "maximum_error": err})
        if case == run.CASES[2]:
            z = s.loc["2025-01-02":"2026-10-16"].copy()
            z.index = z.index.strftime("%Y-%m-%d")
            curves[mid] = z.to_dict()
            audits[mid] = run.audit(z, "CN")
    dump(O / "status-supplement.json", {"stage": "diagnostics", "id": mid})
print("complete", len(ids), flush=True)
dump(O / "diagnostics.json", diag)
dump(O / "native-current-curves.json", curves)
dump(O / "native-current-audits.json", audits)
assert max(errors) < 1e-11
dump(
    O / "supplement-verification.json",
    {
        "F055_scenarios": 18,
        "maximum_error": max(errors),
        "original_F_daily_nav_parity": old_nav_errors,
        "current_curve_days": len(next(iter(curves.values()))),
        "complete": True,
    },
)
