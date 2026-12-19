# ruff: noqa: E402
"""Final frozen simple-structure experiment using shared financial and quality evaluators."""

import functools
import gzip
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data/local-artifacts/score-research/563020/final-simple-v24"
SOURCE = OUT.parent / "independent-information-v17-inputs"
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "research/score-framework/common")]
import final_models as models
import score_quality

from investment_assistant.dividend_optimization import CASES, quantitative_constraints, read_frozen
from investment_assistant.native_score_research import sha
from investment_assistant.replay import batch_monthly_replay, replay_daily
from investment_assistant.score_evaluation import metrics, neighbors, rank_candidates, score_meaning

spec = importlib.util.spec_from_file_location(
    "simple_shared_helpers", ROOT / "research/score-framework/structure-v3/run.py"
)
shared = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shared)
score_quality.sessions = functools.lru_cache(maxsize=256)(score_quality.sessions)
audit, dump = score_quality.audit, shared.dump


def save_compressed(path, obj):
    with gzip.open(path, "wt") as target:
        json.dump(shared.v18.clean(obj), target, ensure_ascii=False, allow_nan=False)


def signals(frame, inputs, model, weights=None):
    score = models.path(frame, model, weights)
    return score, score.reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()


def qualified(row):
    return all(
        case["quality"]["status"] == "passed"
        and len(case.get("scenarios", {})) == 6
        and all(scene["dual_improvement"] for scene in case["scenarios"].values())
        for case in row.values()
    )


def ranking(rows, models_by_id, registration):
    records = [
        {
            "candidate_id": mid,
            "metrics": row[CASES[0]]["metrics"],
            "active_expression_count": len(models_by_id[mid]["coefficients"]),
            "checks": row[CASES[0]]["checks"],
            "standard_id": "asset-score-evaluation-v1",
            "standard_sha256": sha(ROOT / "research/contracts/score-evaluation-v1.json"),
            "experiment_id": registration["experiment_id"],
        }
        for mid, row in rows.items()
    ]
    return rank_candidates(records)


def main():
    registration = json.loads((OUT / "preregistration.json").read_text())
    assert not (OUT / "screen.json.gz").exists()
    for path, expected in {**registration["files"], **registration["input_files"]}.items():
        assert sha(ROOT / path) == expected, path
    _, data = read_frozen(SOURCE)
    pool = json.loads((OUT / "candidate-pool.json").read_text())
    assert pool == models.pool()
    by_id = {m["id"]: m for m in pool}
    screen = {m["id"]: {} for m in pool}
    paths = {}
    for case, (inputs, frame) in data.items():
        valid = []
        for m in pool:
            score, ss = signals(frame, inputs, m)
            paths[m["id"], case] = (score, ss)
            screen[m["id"]][case] = {"quality": audit(shared.scope(score, inputs), "CN")}
            if np.isfinite(ss).all():
                valid.append(m["id"])
            else:
                screen[m["id"]][case]["missing_signal_dates"] = inputs.decision_dates[~np.isfinite(ss)].tolist()
        matrix = np.stack([paths[mid, case][1] for mid in valid])
        for lag in (0, 1):
            shifted = np.c_[np.full(len(matrix), 5.0), matrix[:, :-1]] if lag else matrix
            for cost in (0, 0.0005, 0.001):
                bulk = batch_monthly_replay(inputs, shifted, friction=cost, daily_drawdown=True)
                base = batch_monthly_replay(
                    inputs, np.full((1, len(inputs.decision_dates)), 5.0), friction=cost, daily_drawdown=True
                )
                for index, mid in enumerate(valid):
                    row = {k: float(bulk[k][index]) for k in ("cagr", "daily_drawdown", "turnover", "cost_paid")}
                    row["dual_improvement"] = bool(
                        row["cagr"] > base["cagr"][0] and row["daily_drawdown"] > base["daily_drawdown"][0]
                    )
                    screen[mid][case].setdefault("scenarios", {})[f"lag{lag}_cost{cost:g}"] = row
        dump(OUT / "status.json", {"stage": "screen", "case": case, "complete_models": len(valid)})
        print("screen", case, len(valid), flush=True)
    save_compressed(OUT / "screen.json.gz", screen)
    quality_pass = [mid for mid, row in screen.items() if all(v["quality"]["status"] == "passed" for v in row.values())]
    eligible = [mid for mid, row in screen.items() if qualified(row)]
    candidates = {}
    for mid in eligible:
        m = by_id[mid]
        reviewed = {}
        for case, (inputs, frame) in data.items():
            score, ss = paths[mid, case]
            scenes = shared.all_scenes(inputs, ss)
            _, result, baseline = shared.economic(inputs, ss)
            configs = neighbors(m["coefficients"], list(frame), {}, transfer=0.05)
            vals = [signals(frame, inputs, m, coeff)[1] for coeff in configs]
            vals += [signals(frame, inputs, altered)[1] for altered in models.transform_neighbors(m)]
            finite = [v for v in vals if np.isfinite(v).all()]
            bulk = batch_monthly_replay(inputs, np.stack(finite), daily_drawdown=True)
            passed = int(((bulk["cagr"] > baseline.cagr) & (bulk["daily_drawdown"] > baseline.max_drawdown)).sum())
            count = len(vals)
            neighbor_flag = (
                True if passed / count >= 0.8 else False if (passed + count - len(finite)) / count < 0.8 else None
            )
            reviewed[case] = {
                "metrics": scenes["lag0_cost0"]["metrics"],
                "scenarios": scenes,
                "quality": screen[mid][case]["quality"],
                "checks": {
                    **scenes["lag0_cost0"]["checks"],
                    "friction_0005": all(scenes["lag0_cost0.0005"]["checks"][k] for k in ("return", "full_drawdown")),
                    "neighbors": neighbor_flag,
                },
                "neighbors": {
                    "universe_size": len(frame.columns),
                    "passed": passed,
                    "count": count,
                    "unknown": count - len(finite),
                    "fraction": passed / count,
                },
            }
        candidates[mid] = reviewed
        dump(OUT / "status.json", {"stage": "qualification", "completed": len(candidates), "total": len(eligible)})
    save_compressed(OUT / "qualified-reviews.json.gz", candidates)
    available = [
        mid
        for mid, cases in candidates.items()
        if mid not in models.CONTROLS
        and not any(v is False for case in cases.values() for v in case["checks"].values())
        and not any(
            v is False
            for case in cases.values()
            for scene in case["scenarios"].values()
            for v in scene["checks"].values()
        )
        and all(v is True for v in cases[CASES[0]]["checks"].values())
    ]

    def strict(mid):
        row = candidates[mid][CASES[2]]
        return (
            row["metrics"]["cagr"],
            row["metrics"]["max_drawdown"],
            row["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"],
        )

    return_parent = strict("SF013")
    defense_parent = strict("SG010")
    simple_parent = strict("SG041")
    targets = (return_parent[0], defense_parent[1], defense_parent[2])
    joint = [mid for mid in available if all(a >= b - 1e-12 for a, b in zip(strict(mid), targets, strict=True))]
    stronger = [
        mid
        for mid in joint
        if candidates[mid][CASES[0]]["metrics"]["cagr"] >= candidates["SG041"][CASES[0]]["metrics"]["cagr"] - 1e-12
    ]
    ranked = ranking({mid: candidates[mid] for mid in available}, by_id, registration)
    ordered = [row["candidate_id"] for row in ranked]
    selected_new = []
    target = stronger or joint or available
    if target:
        selected_new.append(next(mid for mid in ordered if mid in target))
    if available:
        selected_new += [
            max(available, key=lambda mid: (strict(mid)[0], mid)),
            max(available, key=lambda mid: (strict(mid)[2], mid)),
        ]
    defensive = [mid for mid in available if strict(mid)[0] >= simple_parent[0] and strict(mid)[2] >= simple_parent[2]]
    if defensive:
        selected_new.append(max(defensive, key=lambda mid: (strict(mid)[1], mid)))
    two_factor = [mid for mid in ordered if len(by_id[mid]["coefficients"]) == 2]
    if two_factor:
        selected_new.append(two_factor[0])
    improve_defense = [
        mid
        for mid in ordered
        if all(a >= b - 1e-12 for a, b in zip(strict(mid), defense_parent, strict=True))
        and any(a > b + 1e-12 for a, b in zip(strict(mid), defense_parent, strict=True))
    ]
    if improve_defense:
        selected_new.append(improve_defense[0])
    selected_new = list(dict.fromkeys(selected_new))
    for mid in ordered:
        if len(selected_new) >= 6:
            break
        if mid not in selected_new:
            selected_new.append(mid)
    selected = ["SG010", "SG041", "SF013", "SG043", *selected_new]
    dump(
        OUT / "selection.json",
        {
            "quality_pass": quality_pass,
            "economic_screen_pass": eligible,
            "fully_known_eligible": available,
            "meet_three_parent_targets": joint,
            "also_preserve_SG041_main_return": stronger,
            "selected": selected,
            "shared_ranking": ranked,
        },
    )
    print("selection", selected, "quality", len(quality_pass), "joint", len(joint), flush=True)
    errors = []
    ablation_count = 0
    curves, current_audits = {}, {}
    for mid in selected:
        m = by_id[mid]
        rows = candidates[mid]
        for case, (inputs, frame) in data.items():
            row = rows[case]
            score, ss = paths[mid, case]
            _, result, baseline = shared.economic(inputs, ss)
            row["model"] = m
            row["trade"] = {**shared.trade_stats(inputs, result, ss), **shared.v18.sensitivity(score, inputs, ss)}
            row["quantitative_constraints"] = quantitative_constraints(inputs, result, baseline)
            row["score_meaning"] = score_meaning(inputs, ss)
            row["diagnostics"] = {
                "monthly_3_30": shared.economic(inputs, ss, drift_3_30=True)[0],
                "zero_cash_interest": shared.economic(inputs, ss, zero_cash_interest=True)[0],
            }
            average = float(result.daily_weight.mean())
            row["diagnostics"]["same_average_weight"] = {
                "posthoc": True,
                "metrics": metrics(inputs, replay_daily(inputs, np.full(len(ss), (average - 0.5) / 0.05))),
            }
            row["diagnostics"]["all_reentries"] = []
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
            row["ablations"] = {}
            for label, altered in models.ablations(m).items():
                av, ass = signals(frame, inputs, altered)
                scenes = shared.all_scenes(inputs, ass)
                row["ablations"][label] = {
                    "model": altered,
                    "scenarios": scenes,
                    "quality": audit(shared.scope(av, inputs), "CN"),
                }
                for lag in (0, 1):
                    v = np.r_[5.0, ass[:-1]] if lag else ass
                    for cost in (0, 0.0005, 0.001):
                        bulk = batch_monthly_replay(inputs, v[None, :], friction=cost, daily_drawdown=True)
                        reference = scenes[f"lag{lag}_cost{cost:g}"]["metrics"]
                        errors += [
                            abs(float(bulk[a][0]) - reference[b])
                            for a, b in (("cagr", "cagr"), ("daily_drawdown", "max_drawdown"), ("turnover", "turnover"))
                        ]
                        ablation_count += 1
            for lag in (0, 1):
                v = np.r_[5.0, ss[:-1]] if lag else ss
                for cost in (0, 0.0005, 0.001):
                    bulk = batch_monthly_replay(inputs, v[None, :], friction=cost, daily_drawdown=True)
                    reference = row["scenarios"][f"lag{lag}_cost{cost:g}"]["metrics"]
                    errors += [
                        abs(float(bulk[a][0]) - reference[b])
                        for a, b in (("cagr", "cagr"), ("daily_drawdown", "max_drawdown"), ("turnover", "turnover"))
                    ]
            pd.DataFrame(
                {
                    "date": inputs.dates,
                    "nav": result.daily_nav,
                    "baseline_nav": baseline.daily_nav,
                    "weight": result.daily_weight,
                }
            ).to_csv(OUT / f"{mid}-{case}-daily.csv.gz", index=False)
            if mid in models.CONTROLS:
                previous = OUT.parent / "simple-integration-v23"
                if mid == "SG041":
                    old = json.load(gzip.open(previous / "two-factor-reviews.json.gz", "rt"))[mid][case]
                else:
                    old = json.loads((previous / f"{mid}-review.json").read_text())[case]
                for key in ("cagr", "max_drawdown", "turnover", "average_weight"):
                    assert abs(row["metrics"][key] - old["metrics"][key]) < 1e-12
                old_nav = pd.read_csv(previous / f"{mid}-{case}-daily.csv.gz", float_precision="round_trip")
                np.testing.assert_allclose(result.daily_nav, old_nav.nav, atol=1e-12, rtol=0)
            if case == CASES[2]:
                current = score.loc["2025-01-02":"2026-10-16"].copy()
                current.index = current.index.strftime("%Y-%m-%d")
                curves[mid] = current.to_dict()
                current_audits[mid] = audit(current, "CN")
        dump(OUT / f"{mid}-review.json", rows)
        print("review", mid, flush=True)
    dump(OUT / "native-current-curves.json", curves)
    dump(OUT / "native-current-audits.json", current_audits)
    assert max(errors) < 1e-11
    dump(
        OUT / "verification.json",
        {
            "main_reference_scenarios": len(selected) * 18,
            "ablation_scenarios": ablation_count,
            "max_error": max(errors),
            "parent_metrics_and_twelve_daily_nav_paths_reproduced": True,
        },
    )
    dump(
        OUT / "status.json",
        {
            "status": "complete",
            "models": len(pool),
            "selected": selected,
            "quality_pass": len(quality_pass),
            "joint_improvers": len(joint),
        },
    )


if __name__ == "__main__":
    main()
