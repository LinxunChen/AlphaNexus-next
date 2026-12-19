# ruff: noqa: E402
"""Fixed monthly fusion and total-score map study; reuses shared evaluation and replay."""

import gzip
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).parent), str(ROOT / "research/score-framework/common")]
import models
from score_quality import audit

from investment_assistant.dividend_optimization import CASES, quantitative_constraints, read_frozen
from investment_assistant.native_score_research import sha
from investment_assistant.replay import batch_monthly_replay, replay_daily
from investment_assistant.score_evaluation import metrics, neighbors, rank_candidates, score_meaning

spec = importlib.util.spec_from_file_location("v19_run", ROOT / "research/score-framework/structure-v3/run.py")
v19 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v19)
v18 = v19.v18
economic, dump, scope, all_scenes, trade_stats = v19.economic, v19.dump, v19.scope, v19.all_scenes, v19.trade_stats
OUT = ROOT / "data/local-artifacts/score-research/563020/fusion-v20"
SOURCE = v19.SOURCE


def run():
    reg = json.loads((OUT / "preregistration.json").read_text())
    assert not (OUT / "screen.json.gz").exists()
    for rel, h in reg["files"].items():
        assert sha(ROOT / rel) == h, rel
    _, data = read_frozen(SOURCE)
    results = {}
    paths = {}
    errors = []
    old = json.loads(gzip.open(v19.OUT / "screen.json.gz", "rt").read())
    t_reference = json.loads(
        (ROOT / "data/local-artifacts/score-research/563020/structural-v7/T0619-review.json").read_text()
    )
    for m in models.pool():
        cases = {}
        for case, (inputs, frame) in data.items():
            s = models.path(frame, m)
            ss = s.reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
            paths[m["id"], case] = (s, ss)
            if not np.isfinite(ss).all():
                cases[case] = {"status": "missing", "missing_dates": inputs.decision_dates[~np.isfinite(ss)].tolist()}
                continue
            scenes = all_scenes(inputs, ss)
            if m["id"] == "T0619":
                for k in ("cagr", "max_drawdown", "turnover", "average_weight"):
                    assert abs(scenes["lag0_cost0"]["metrics"][k] - t_reference[case]["metrics"][k]) < 1e-12, (case, k)
            q = audit(scope(s, inputs), "CN")
            cases[case] = {
                "metrics": scenes["lag0_cost0"]["metrics"],
                "scenarios": scenes,
                "quality": q,
                "trade": v18.sensitivity(s, inputs, ss),
            }
            if m["id"] in old:
                for name, sc in scenes.items():
                    for k in ("cagr", "max_drawdown", "turnover"):
                        assert abs(sc["metrics"][k] - old[m["id"]][case]["scenarios"][name]["metrics"][k]) < 1e-12
            # Independent vectorized reference for every finite scenario.
            for lag in (0, 1):
                v = np.r_[5.0, ss[:-1]] if lag else ss
                for cost in (0, 0.0005, 0.001):
                    bulk = batch_monthly_replay(inputs, v[None, :], friction=cost, daily_drawdown=True)
                    ref = scenes[f"lag{lag}_cost{cost:g}"]["metrics"]
                    errors += [
                        abs(float(bulk[a][0]) - ref[b])
                        for a, b in [
                            ("cagr", "cagr"),
                            ("daily_drawdown", "max_drawdown"),
                            ("turnover", "turnover"),
                            ("cost_paid", "cost_paid"),
                        ]
                    ]
        results[m["id"]] = cases
        dump(OUT / "status.json", {"stage": "screen", "completed": len(results), "total": len(models.pool())})
    with gzip.open(OUT / "screen.json.gz", "wt") as f:
        json.dump(v18.clean(results), f, ensure_ascii=False, allow_nan=False)
    eligible = [
        mid
        for mid, cases in results.items()
        if all(c.get("quality", {}).get("status") == "passed" for c in cases.values())
    ]
    new = [mid for mid in eligible if mid.startswith("HY")]

    def known_ok(mid):
        return not any(
            v is False for c in results[mid].values() for sc in c["scenarios"].values() for v in sc["checks"].values()
        )

    available = [mid for mid in new if known_ok(mid)]
    selected = ["X0599", "SQ060", "SR008", "SR024", "T0619"]
    for key in (
        lambda x: -results[x][CASES[0]]["metrics"]["cagr"],
        lambda x: -results[x][CASES[2]]["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"],
        lambda x: -results[x][CASES[2]]["metrics"]["max_drawdown"],
    ):
        if available:
            selected.append(sorted(available, key=lambda x: (key(x), x))[0])
    mapping = [mid for mid in eligible if mid.startswith("MP") and known_ok(mid)]
    if mapping:
        selected.append(max(mapping, key=lambda x: (results[x][CASES[0]]["metrics"]["cagr"], x)))
    else:

        def failures(mid):
            return sum(
                v is False
                for c in results[mid].values()
                for window in [c["quality"]["full"], *c["quality"]["annual"].values()]
                for v in window["checks"].values()
            )

        selected.append(
            min(
                [mid for mid in results if mid.startswith("MP")],
                key=lambda x: (failures(x), -results[x][CASES[0]]["metrics"]["cagr"], x),
            )
        )
    selected = list(dict.fromkeys(selected))
    dump(
        OUT / "selection.json",
        {
            "selected": selected,
            "quality_pass": eligible,
            "economic_known_screen_pass": available,
            "screen_sha256": sha(OUT / "screen.json.gz"),
            "no_promotion": True,
        },
    )
    reviews = {}
    for mid in selected:
        m = next(x for x in models.pool() if x["id"] == mid)
        review = {}
        coeff = models.coefficients(m)
        for case, (inputs, frame) in data.items():
            row = results[mid][case]
            s, ss = paths[mid, case]
            _, r, b = economic(inputs, ss)
            configs = neighbors(coeff, list(frame), {}, transfer=0.05)
            vals = [
                models.path(frame, m, w).reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy() for w in configs
            ]
            vals += [
                models.path(frame, n).reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
                for n in models.transform_neighbors(m)
            ]
            finite = [x for x in vals if np.isfinite(x).all()]
            bulk = batch_monthly_replay(inputs, np.stack(finite), daily_drawdown=True)
            passed = int(((bulk["cagr"] > b.cagr) & (bulk["daily_drawdown"] > b.max_drawdown)).sum())
            row["neighbors"] = {
                "passed": passed,
                "count": len(vals),
                "unknown": len(vals) - len(finite),
                "fraction": passed / len(vals),
            }
            row["checks"] = {
                **row["scenarios"]["lag0_cost0"]["checks"],
                "friction_0005": all(
                    row["scenarios"]["lag0_cost0.0005"]["checks"][k] for k in ("return", "full_drawdown")
                ),
                "neighbors": passed / len(vals) >= 0.8,
            }
            row["quantitative_constraints"] = quantitative_constraints(inputs, r, b)
            row["score_meaning"] = score_meaning(inputs, ss)
            row["trade"].update(trade_stats(inputs, r, ss))
            row["diagnostics"] = {
                name: economic(inputs, ss, **kw)[0]
                for name, kw in [
                    ("monthly_3_30", {"drift_3_30": True}),
                    ("zero_cash_interest", {"zero_cash_interest": True}),
                ]
            }
            avg = float(r.daily_weight.mean())
            row["diagnostics"]["same_average_weight"] = {
                "posthoc": True,
                "metrics": metrics(inputs, replay_daily(inputs, np.full(len(ss), (avg - 0.5) / 0.05))),
            }
            row["diagnostics"]["all_reentries"] = []
            for j in range(len(ss)):
                a = replay_daily(inputs, ss, entry_month=j)
                bb = replay_daily(inputs, np.full(len(ss), 5.0), entry_month=j)
                row["diagnostics"]["all_reentries"].append(
                    {
                        "entry": j,
                        "total_excess": float(a.daily_nav[-1] - bb.daily_nav[-1]),
                        "extra_drawdown": bb.max_drawdown - a.max_drawdown,
                    }
                )
            row["ablations"] = {}
            row["ablation_quality"] = {}
            for name, av in models.ablation_paths(frame, m).items():
                ass = av.reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
                if not np.isfinite(ass).all():
                    row["ablations"][name] = {"status": "missing"}
                    continue
                row["ablations"][name] = all_scenes(inputs, ass)
                row["ablation_quality"][name] = audit(scope(av, inputs), "CN")
            row["active_expression_count"] = len(coeff)
            pd.DataFrame(
                {"date": inputs.dates, "nav": r.daily_nav, "baseline_nav": b.daily_nav, "weight": r.daily_weight}
            ).to_csv(OUT / f"{mid}-{case}-daily.csv.gz", index=False)
            review[case] = row
        reviews[mid] = review
        dump(OUT / f"{mid}-review.json", review)
        dump(OUT / "status.json", {"stage": "review", "completed": mid, "selected": selected})
    rows = [
        {
            "candidate_id": mid,
            "metrics": reviews[mid][CASES[0]]["metrics"],
            "active_expression_count": len(models.coefficients(next(m for m in models.pool() if m["id"] == mid))),
            "checks": reviews[mid][CASES[0]]["checks"],
            "standard_id": "asset-score-evaluation-v1",
            "standard_sha256": sha(ROOT / "research/contracts/score-evaluation-v1.json"),
            "experiment_id": reg["experiment_id"],
        }
        for mid in selected
    ]
    dump(OUT / "ranking.json", rank_candidates(rows))
    dump(
        OUT / "verification.json",
        {
            "monthly_scenarios": len(errors) // 4,
            "monthly_max_error": max(errors),
            "parents_reproduced": True,
            "T0619_four_leaves_original_metrics_reproduced": True,
        },
    )
    assert max(errors) < 1e-11
    for rel, h in reg["files"].items():
        assert sha(ROOT / rel) == h, rel
    dump(OUT / "status.json", {"status": "complete", "selected": selected, "models": len(models.pool())})


if __name__ == "__main__":
    run()
