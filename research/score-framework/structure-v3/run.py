# ruff: noqa: E402
"""Research-only bounded structural experiment and fixed weekly execution diagnostic."""

import gzip
import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src"), str(Path(__file__).parent), str(ROOT / "research/score-framework/common")]
import models
from score_quality import audit

from investment_assistant.dividend_optimization import CASES, quantitative_constraints, read_frozen
from investment_assistant.market_clock import sessions
from investment_assistant.native_score_research import sha
from investment_assistant.replay import (
    batch_monthly_replay,
    consecutive_year_guard,
    replay_daily,
    rolling_and_stage_guard,
    worst_rolling_excess,
)
from investment_assistant.score_evaluation import metrics, neighbors, rank_candidates, score_meaning
from investment_assistant.x0599_model import COEFFICIENTS

spec = importlib.util.spec_from_file_location("v18_run", ROOT / "research/score-framework/smoothing-v2/run.py")
v18 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v18)
economic, dump, scope = v18.economic, v18.dump, v18.scope
OUT = ROOT / "data/local-artifacts/score-research/563020/structure-v19"
SOURCE = v18.SOURCE


def all_scenes(inputs, ss):
    return {
        f"lag{lag}_cost{cost:g}": economic(inputs, ss, lag=lag, cost=cost)[0]
        for lag in (0, 1)
        for cost in (0, 0.0005, 0.001)
    }


def trade_stats(inputs, r, scores):
    shares = r.daily_weight * r.daily_nav / inputs.closes
    signed = []
    day_ids = []
    for i in inputs.execution_indices[1:]:
        v = (shares[i] - shares[i - 1]) * inputs.opens[i] / r.daily_nav[i - 1]
        if abs(v) > 1e-12:
            signed.append(float(v))
            day_ids.append(int(i))
    # FIFO matching of opposite normalized notionals within 20 native sessions.
    queue = []
    matched = 0.0
    for day, value in zip(day_ids, signed, strict=True):
        queue = [(d, v) for d, v in queue if day - d <= 20 and abs(v) > 1e-12]
        for j, (d, v) in enumerate(queue):
            if v * value < 0:
                amount = min(abs(v), abs(value))
                matched += amount
                queue[j] = (d, v - np.sign(v) * amount)
                value -= np.sign(value) * amount
        if abs(value) > 1e-12:
            queue.append((day, value))
    gross = sum(map(abs, signed))
    years = (pd.Timestamp(str(inputs.dates[-1])) - pd.Timestamp(str(inputs.dates[0]))).days / 365.25
    changes = np.diff(scores)
    nz = changes[np.abs(changes) > 1e-12]
    return {
        "actual_trade_count_ex_entry": len(signed),
        "annual_one_way_turnover": gross / years,
        "opposite_matched_20session_fraction": 2 * matched / gross if gross else 0.0,
        "opposite_matched_20session_annual_turnover": 2 * matched / years,
        "max_executed_trade_fraction": max(map(abs, signed), default=0.0),
        "target_direction_reversals": int((nz[1:] * nz[:-1] < 0).sum()),
        "target_step_max": float(abs(changes).max()) * 0.05 if len(changes) else 0.0,
    }


def weekly_inputs(inputs):
    d = pd.DatetimeIndex(inputs.dates)
    cal = pd.DatetimeIndex(sessions(str(d[0].date()), str((d[-1] + pd.Timedelta(days=10)).date()), "CN"))
    ends = [x for j, x in enumerate(cal[:-1]) if x.to_period("W-FRI") != cal[j + 1].to_period("W-FRI") and x < d[-1]]
    ex = [0] + [d.get_loc(x) + 1 for x in ends if x in d]
    decisions = [str(inputs.decision_dates[0])] + [str(d[i - 1].date()) for i in ex[1:]]
    blockends = np.array([i - 1 for i in ex[1:]] + [len(d) - 1])
    return replace(
        inputs,
        decision_dates=np.array(decisions, dtype=object),
        execution_indices=np.array(ex),
        month_end_indices=blockends,
        current_scores=np.full(len(ex), 5.0),
    )


def weekly_scores(s, inputs, lag):
    out = []
    first = pd.Timestamp(str(inputs.decision_dates[0]))
    for val in inputs.decision_dates:
        date = pd.Timestamp(str(val))
        wanted = (
            date
            if lag == "none"
            else date - pd.DateOffset(months=1)
            if lag == "calendar_month"
            else date - pd.Timedelta(days=7)
        )
        if wanted < first:
            out.append(5.0)
        else:
            loc = s.index.searchsorted(wanted, side="right") - 1
            out.append(float(s.iloc[loc]) if loc >= 0 else np.nan)
    return np.array(out)


def run():
    reg = json.loads((OUT / "preregistration.json").read_text())
    assert not (OUT / "screen.json.gz").exists()
    for rel, h in reg["files"].items():
        assert sha(ROOT / rel) == h, rel
    _, data = read_frozen(SOURCE)
    results = {}
    paths = {}
    errors = []
    old = json.loads(gzip.open(v18.OUT / "screen.json.gz", "rt").read())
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
    new = [mid for mid in eligible if mid.startswith("SR")]

    def known_ok(mid):
        return not any(
            v is False for c in results[mid].values() for sc in c["scenarios"].values() for v in sc["checks"].values()
        )

    available = [mid for mid in new if known_ok(mid)]
    selected = ["X0599", "SQ060", "SQ050"]
    for key in (
        lambda x: -results[x][CASES[0]]["metrics"]["cagr"],
        lambda x: -results[x][CASES[2]]["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"],
        lambda x: -results[x][CASES[2]]["metrics"]["max_drawdown"],
    ):
        if available:
            selected.append(sorted(available, key=lambda x: (key(x), x))[0])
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
        for case, (inputs, frame) in data.items():
            row = results[mid][case]
            s, ss = paths[mid, case]
            _, r, b = economic(inputs, ss)
            configs = neighbors(COEFFICIENTS, list(frame), {}, transfer=0.05)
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
            groups = {
                "technical": tuple(k for k in COEFFICIENTS if models.old.technical(k)),
                "fast": tuple(k for k in COEFFICIENTS if models.old.fast(k)),
            }
            drops = (
                {k: (k,) for k in COEFFICIENTS} | groups | {"technical_and_fast": groups["technical"] + groups["fast"]}
            )
            row["ablations"] = {}
            if mid.startswith("SR") or mid == "SQ060":
                for name, keys in drops.items():
                    w = {k: v for k, v in COEFFICIENTS.items() if k not in keys}
                    av = models.path(frame, m, w).reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
                    row["ablations"]["drop_" + name] = all_scenes(inputs, av)
                for name, am in models.deletions(m).items():
                    av = models.path(frame, am).reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
                    row["ablations"][name] = all_scenes(inputs, av)
            pd.DataFrame(
                {"date": inputs.dates, "nav": r.daily_nav, "baseline_nav": b.daily_nav, "weight": r.daily_weight}
            ).to_csv(OUT / f"{mid}-{case}-daily.csv.gz", index=False)
            review[case] = row
        reviews[mid] = review
        dump(OUT / f"{mid}-review.json", review)
        dump(OUT / "status.json", {"stage": "review", "completed": mid, "selected": selected})
    weekly = {}
    weeklyerrors = []
    for mid in selected:
        weekly[mid] = {}
        for case, (inputs, _frame) in data.items():
            w = weekly_inputs(inputs)
            s, _ = paths[mid, case]
            scenes = {}
            for lag in ("none", "calendar_month", "week"):
                ss = weekly_scores(s, w, lag)
                assert np.isfinite(ss).all()
                for cost in (0, 0.0005, 0.001):
                    r = replay_daily(w, ss, friction=cost)
                    b = replay_daily(w, np.full(len(ss), 5.0), friction=cost)
                    bulk = batch_monthly_replay(w, ss[None, :], friction=cost, daily_drawdown=True)
                    weeklyerrors.extend(
                        [
                            abs(float(bulk["cagr"][0]) - r.cagr),
                            abs(float(bulk["daily_drawdown"][0]) - r.max_drawdown),
                            abs(float(bulk["turnover"][0]) - r.turnover),
                        ]
                    )
                    # All 24/36-month guards retain real calendar months, never treat weeks as months.
                    r.month_nav = r.daily_nav[inputs.month_end_indices]
                    b.month_nav = b.daily_nav[inputs.month_end_indices]
                    scenes[f"{lag}_cost{cost:g}"] = {
                        "metrics": metrics(inputs, r),
                        "baseline": metrics(inputs, b),
                        "checks": {
                            "return": r.cagr > b.cagr,
                            "full_drawdown": r.max_drawdown > b.max_drawdown,
                            "rolling_stage": rolling_and_stage_guard(inputs, r, b, maximum_extra=0.02),
                            "consecutive_years": consecutive_year_guard(inputs, r, b, shortfall=0.02),
                        },
                        "trade": trade_stats(w, r, ss),
                        "worst_rolling_excess": worst_rolling_excess(r, b),
                    }
            weekly[mid][case] = {
                "periods": len(w.execution_indices),
                "decisions": w.decision_dates.tolist(),
                "scenarios": scenes,
                "score_quality_unchanged": results[mid][case]["quality"],
                "diagnostic_only": True,
            }
    dump(OUT / "weekly.json", weekly)
    dump(
        OUT / "verification.json",
        {
            "monthly_scenarios": len(errors) // 4,
            "monthly_max_error": max(errors),
            "weekly_scenarios": len(weeklyerrors) // 3,
            "weekly_max_error": max(weeklyerrors),
            "parents_reproduced": True,
            "weekly_uses_calendar_month_guards": True,
        },
    )
    assert max(errors + weeklyerrors) < 1e-11
    rows = [
        {
            "candidate_id": mid,
            "metrics": reviews[mid][CASES[0]]["metrics"],
            "worst_rolling_excess": reviews[mid][CASES[0]]["metrics"]["worst_rolling_excess"],
            "active_expression_count": 7,
            "checks": reviews[mid][CASES[0]]["checks"],
            "standard_id": "asset-score-evaluation-v1",
            "standard_sha256": sha(ROOT / "research/contracts/score-evaluation-v1.json"),
            "experiment_id": reg["experiment_id"],
        }
        for mid in selected
    ]
    dump(OUT / "ranking.json", rank_candidates(rows))
    for rel, h in reg["files"].items():
        assert sha(ROOT / rel) == h, rel
    dump(OUT / "status.json", {"status": "complete", "selected": selected, "models": len(models.pool())})


if __name__ == "__main__":
    run()
