# ruff: noqa: E402
# Standalone research entrypoints bootstrap the repository and common research modules.
"""Finite research using the existing financial replay/evaluation primitives only."""

import gzip
import json
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "research/score-framework/common")]
from models import path, pool, transform_neighbors
from score_quality import audit

from investment_assistant.dividend_optimization import CASES, quantitative_constraints, read_frozen
from investment_assistant.native_score_research import parity, sha
from investment_assistant.replay import (
    batch_monthly_replay,
    consecutive_year_guard,
    replay_daily,
    rolling_and_stage_guard,
    worst_rolling_excess,
)
from investment_assistant.score_evaluation import STANDARD, metrics, neighbors, score_meaning, smoothness
from investment_assistant.x0599_model import COEFFICIENTS

OUT = ROOT / "data/local-artifacts/score-research/563020/smoothing-v18-final"
SOURCE = ROOT / "data/local-artifacts/score-research/563020/new-information-v13-inputs"


def dump(p, v):
    p.write_text(json.dumps(clean(v), ensure_ascii=False, allow_nan=False, indent=2) + "\n")


def clean(v):
    if isinstance(v, dict):
        return {str(k): clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [clean(x) for x in v]
    if isinstance(v, np.ndarray):
        return clean(v.tolist())
    if isinstance(v, np.generic):
        return clean(v.item())
    if isinstance(v, float) and not np.isfinite(v):
        return None
    return v


def scope(s, inputs):
    v = s.loc[str(inputs.decision_dates[0]) : str(inputs.dates[-1])].copy()
    v.index = v.index.strftime("%Y-%m-%d")
    return v


def economic(inputs, ss, *, lag=0, cost=0, **kwargs):
    if lag:
        ss = np.r_[5.0, ss[:-1]]
    r = replay_daily(inputs, ss, friction=cost, **kwargs)
    b = replay_daily(inputs, np.full(len(ss), 5.0), friction=cost, **kwargs)
    guard = rolling_and_stage_guard(inputs, r, b, maximum_extra=0.02)
    m = metrics(inputs, r)
    m.update(
        total_return=float(r.daily_nav[-1] - 1),
        trade_count_ex_initial=r.trade_count - 1,
        cost_paid=r.cost_paid,
        worst_rolling_excess=worst_rolling_excess(r, b),
    )
    checks = {
        "return": r.cagr > b.cagr,
        "full_drawdown": r.max_drawdown > b.max_drawdown,
        "rolling_stage": guard["passes"],
        "consecutive_years": consecutive_year_guard(inputs, r, b, shortfall=0.02),
    }
    return (
        {
            "metrics": m,
            "baseline": {**metrics(inputs, b), "total_return": float(b.daily_nav[-1] - 1)},
            "checks": checks,
            "window_guard": guard,
        },
        r,
        b,
    )


def sensitivity(s, inputs, score):
    values = []
    for d in inputs.decision_dates:
        at = s.index.get_loc(pd.Timestamp(str(d)))
        v = s.iloc[max(0, at - 4) : at + 1]
        values.append(float(v.max() - v.min()) * 0.05)
    steps = np.diff(score)
    nz = steps[np.abs(steps) > 1e-12]
    return {
        "last5_target_range_average": float(np.mean(values)),
        "last5_target_range_maximum": float(np.max(values)),
        "monthly_target_reversals": int((nz[1:] * nz[:-1] < 0).sum()),
        "target_step_mean": float(np.abs(steps).mean() * 0.05),
        "target_step_maximum": float(np.abs(steps).max() * 0.05),
    }


def main():
    models = pool()
    std = json.loads(STANDARD.read_text())
    assert OUT.exists() and not (OUT / "screen.json.gz").exists()
    registration = json.loads((OUT / "preregistration.json").read_text())
    for rel, h in registration["files"].items():
        assert sha(ROOT / rel) == h, rel
    _, data = read_frozen(SOURCE)
    originals = json.loads(
        (ROOT / "data/local-artifacts/score-research/563020/dual-macro-v11/X0599-review.json").read_text()
    )
    latest_original = json.loads(
        (ROOT / "data/local-artifacts/score-research/563020/new-information-v13/REF-X0599-review.json").read_text()
    )
    exp = registration["experiment_id"]
    all_rows = {}
    paths = {}
    for model in models:
        cases = {}
        for case, (inputs, frame) in data.items():
            s = path(frame, model)
            daily = scope(s, inputs)
            ss = s.reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
            paths[(model["id"], case)] = (s, ss)
            if not np.isfinite(ss).all():
                cases[case] = {
                    "status": "missing_signals",
                    "missing_signal_dates": inputs.decision_dates[~np.isfinite(ss)].tolist(),
                }
                continue
            scenes = {}
            for lag in (0, 1):
                for cost in (0, 0.0005, 0.001):
                    scenes[f"lag{lag}_cost{cost:g}"] = economic(inputs, ss, lag=lag, cost=cost)[0]
            r = {**scenes["lag0_cost0"], "checks": dict(scenes["lag0_cost0"]["checks"])}
            r.update(
                asset="563020",
                case_id=case,
                candidate_id=model["id"],
                experiment_id=exp,
                standard_id=std["standard_id"],
                standard_sha256=sha(STANDARD),
                active_expression_count=7,
                score_quality_v2=audit(daily, "CN"),
                smoothness=smoothness(daily, market="CN", continuous_mapping=True),
                scenarios=scenes,
                trade_diagnostics=sensitivity(s, inputs, ss),
                formal_promotion=False,
            )
            r["checks"].update(
                friction_0005=all(scenes["lag0_cost0.0005"]["checks"][k] for k in ("return", "full_drawdown")),
                neighbors=None,
            )
            cases[case] = r
            if model["id"] == "X0599":
                for key in ("cagr", "max_drawdown", "turnover", "average_weight", "volatility", "sharpe"):
                    assert abs(r["metrics"][key] - originals[case]["metrics"][key]) < 1e-12, (case, key)
        all_rows[model["id"]] = cases
        dump(OUT / "status.json", {"stage": "screen", "completed": len(all_rows), "total": len(models)})
    for _mid, cases in all_rows.items():
        for case, r in cases.items():
            if r.get("status") == "missing_signals":
                continue
            ref = all_rows["X0599"][case]
            preserved = {}
            for name, v in r["scenarios"].items():
                a, b = v["metrics"], ref["scenarios"][name]["metrics"]
                preserved[name] = {
                    "return": a["cagr"] >= b["cagr"] - 1e-10,
                    "drawdown": a["max_drawdown"] >= b["max_drawdown"] - 1e-10,
                    "turnover": a["turnover"] <= b["turnover"] + 1e-10,
                }
            r["x0599_preservation"] = preserved
    with gzip.open(OUT / "screen.json.gz", "wt") as f:
        json.dump(clean(all_rows), f, ensure_ascii=False, allow_nan=False)
    # Selection rules fixed in preregistration; selecting comparison examples isn't promotion.
    ids = [m["id"] for m in models if all(all_rows[m["id"]][k].get("status") != "missing_signals" for k in CASES)]

    def quality(mid):
        return all(all_rows[mid][k]["score_quality_v2"]["status"] == "passed" for k in CASES)

    def preserve(mid):
        return all(
            all(v for v in check.values()) for k in CASES for check in all_rows[mid][k]["x0599_preservation"].values()
        )

    def violation(mid):
        return sum(
            v is False
            for k in CASES
            for row in [
                all_rows[mid][k]["score_quality_v2"]["full"],
                *all_rows[mid][k]["score_quality_v2"]["annual"].values(),
            ]
            for v in row["checks"].values()
        )

    def mainreturn(mid):
        return all_rows[mid][CASES[0]]["metrics"]["cagr"]

    def static(mid):
        return next(m for m in models if m["id"] == mid)["kind"] in (
            "tanh",
            "softsign",
            "asym",
            "group",
            "group_tanh",
        )

    selected = ["X0599"]
    for eligible, key in [
        ([x for x in ids if quality(x)], lambda x: (-mainreturn(x), x)),
        (
            [x for x in ids if quality(x)],
            lambda x: (-all_rows[x][CASES[2]]["scenarios"]["lag1_cost0.001"]["metrics"]["cagr"], x),
        ),
        ([x for x in ids if quality(x) and static(x)], lambda x: (-mainreturn(x), x)),
        ([x for x in ids if preserve(x)], lambda x: (violation(x), -mainreturn(x), x)),
        ([x for x in ids if x != "X0599"], lambda x: (violation(x), -mainreturn(x), x)),
        ([x for x in ids if static(x)], lambda x: (violation(x), -mainreturn(x), x)),
    ]:
        if eligible:
            selected.append(sorted(eligible, key=key)[0])
    # Predeclared transparent controls: unmodified clipping+EMA5, stateless tanh10, and .5 shrink.
    for condition in [
        lambda m: m["kind"] == "ema" and m["span"] == 5,
        lambda m: m["kind"] == "tanh" and m["scale"] == 10,
        lambda m: m["kind"] == "shrink" and m["scale"] == 0.5,
    ]:
        selected.append(next(m["id"] for m in models if condition(m)))
    selected = list(dict.fromkeys(selected))
    assert len(selected) <= 10
    dump(
        OUT / "review-selection.json",
        {
            "ids": selected,
            "screen_sha256": sha(OUT / "screen.json.gz"),
            "quality_passed": [x for x in ids if quality(x)],
            "x0599_all_preserved": [x for x in ids if preserve(x)],
            "selection_before_reviews": True,
        },
    )
    for mid in selected:
        model = next(m for m in models if m["id"] == mid)
        review = {}
        for case, (inputs, frame) in data.items():
            row = all_rows[mid][case]
            s, ss = paths[(mid, case)]
            configurations = neighbors(COEFFICIENTS, list(frame), {}, transfer=0.05)
            matrix = []
            unknown = 0
            for coeff in configurations:
                v = path(frame, model, coeff).reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
                if np.isfinite(v).all():
                    matrix.append(v)
                else:
                    unknown += 1
            for alternative in transform_neighbors(model):
                v = path(frame, alternative).reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
                if np.isfinite(v).all():
                    matrix.append(v)
                else:
                    unknown += 1
            count = len(matrix) + unknown
            b = replay_daily(inputs, np.full(len(ss), 5.0))
            bulk = batch_monthly_replay(inputs, np.stack(matrix), daily_drawdown=True) if matrix else None
            passed = int(((bulk["cagr"] > b.cagr) & (bulk["daily_drawdown"] > b.max_drawdown)).sum()) if bulk else 0
            row["neighbors"] = {
                "passed": passed,
                "count": count,
                "unknown": unknown,
                "fraction": passed / count,
                "original_coefficient_neighbors": len(configurations),
                "transform_parameter_neighbors": len(transform_neighbors(model)),
            }
            row["checks"]["neighbors"] = (
                passed / count >= 0.8 if passed / count >= 0.8 or (passed + unknown) / count < 0.8 else None
            )
            row["classification"] = (
                "historical_constraint_failure"
                if any(v is False for v in row["checks"].values())
                else "incomplete"
                if any(v is None for v in row["checks"].values())
                else "historical_constraints_passed"
            )
            base, r, b = economic(inputs, ss)
            row["quantitative_constraints"] = quantitative_constraints(inputs, r, b)
            row["score_meaning"] = score_meaning(inputs, ss)
            diags = {}
            for name, kw in [
                ("monthly_3_30", {"drift_3_30": True}),
                ("zero_cash_interest", {"zero_cash_interest": True}),
            ]:
                diags[name] = economic(inputs, ss, **kw)[0]
            avg = float(np.mean(r.daily_weight))
            rr = replay_daily(inputs, np.full(len(ss), (avg - 0.5) / 0.05))
            diags["same_average_weight"] = {"weight": avg, "posthoc": True, "metrics": metrics(inputs, rr)}
            entries = []
            for month in range(len(ss)):
                c = replay_daily(inputs, ss, entry_month=month)
                bb = replay_daily(inputs, np.full(len(ss), 5.0), entry_month=month)
                annual = (
                    pd.Timestamp(str(inputs.dates[-1]))
                    - pd.Timestamp(str(inputs.dates[inputs.execution_indices[month]]))
                ).days >= 365
                entries.append(
                    {
                        "month": month,
                        "annualized": annual,
                        "excess_return": c.cagr - bb.cagr if annual else c.daily_nav[-1] - bb.daily_nav[-1],
                        "extra_drawdown": bb.max_drawdown - c.max_drawdown,
                    }
                )
            diags["all_reentries"] = entries
            ablations = {}
            drops = [(k,) for k in COEFFICIENTS] + [
                tuple(k for k in COEFFICIENTS if technical_key(k)),
                tuple(
                    k
                    for k in COEFFICIENTS
                    if k in ("cn10y_change_60d::high", "dy_change_60d::high", "term_spread_change_60d::low")
                ),
            ]
            for keys in drops:
                w = {k: v for k, v in COEFFICIENTS.items() if k not in keys}
                p = path(frame, model, w).reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
                ablations[" + ".join(keys)] = economic(inputs, p)[0]
            # Operator deletions keep the seven coefficients fixed.
            for name, m in operator_deletions(model).items():
                p = path(frame, m).reindex(pd.DatetimeIndex(inputs.decision_dates)).to_numpy()
                ablations[name] = economic(inputs, p)[0]
            diags["single_and_joint_ablations"] = ablations
            row["diagnostics"] = diags
            row["batch_reference_parity"] = parity(inputs, np.stack([ss, np.full(len(ss), 5.0)]))
            # Check full economic path adapter reproduces old shared evaluator on X0599.
            if mid == "X0599":
                assert row["neighbors"]["passed"] == latest_original[case]["neighbors"]["passed"]
                assert row["neighbors"]["count"] == latest_original[case]["neighbors"]["count"]
            pd.DataFrame(
                {
                    "date": inputs.dates,
                    "candidate_nav": r.daily_nav,
                    "baseline_nav": b.daily_nav,
                    "candidate_weight": r.daily_weight,
                }
            ).to_csv(OUT / f"{mid}-{case}-daily.csv.gz", index=False)
            review[case] = row
        dump(OUT / f"{mid}-review.json", review)
        dump(OUT / "status.json", {"stage": "review", "completed_id": mid, "review_selection": selected})
    # Current strictly native 431-day display sample, input already immutable from task20.
    before = ROOT / "data/local-artifacts/x0599-remediation-v2/563020-observation.sqlite.before"
    with sqlite3.connect(f"file:{before}?mode=ro", uri=True) as c:
        record = json.loads(c.execute("select payload from score_records order by rowid desc limit 1").fetchone()[0])
        snap = json.loads(
            c.execute("select payload from score_snapshots where id=?", (record["input_snapshot_id"],)).fetchone()[0]
        )
    from investment_assistant.x0599_model import frames

    current = frames(snap)
    curves = {}
    audits = {}
    for mid in selected:
        model = next(m for m in models if m["id"] == mid)
        v = path(current, model).loc["2025-01-02":"2026-10-16"]
        v.index = v.index.strftime("%Y-%m-%d")
        curves[mid] = {str(k): float(x) for k, x in v.items()}
        audits[mid] = audit(v, "CN")
    dump(OUT / "native-current-curves.json", curves)
    dump(OUT / "native-current-audits.json", audits)
    # Shared re-audit: Nasdaq frozen daily paths, no new source/price collection.
    from investment_assistant.score_experiments import qqqm_review

    temporary = OUT / "qqqm-frozen-reaudit"
    qqqm_review(temporary)
    from investment_assistant.market_clock import sessions
    from investment_assistant.r006_model import map_r006_inputs
    from investment_assistant.research import shared_inputs

    bundle = ROOT / "research/qqq-r006-v1"
    cap = temporary / "captures"
    shared = shared_inputs(bundle, cap)
    shared.pop("DFF")
    qbars = pd.DataFrame(json.loads((cap / "QQQM.json").read_text())["rows"]).set_index("date")
    qbars.index = pd.DatetimeIndex(qbars.index)
    mapped = map_r006_inputs(
        {**shared, "adj_close": qbars.adj_close}, pd.DatetimeIndex(sessions("2006-05-04", str(qbars.index[-1].date())))
    )
    qprofile = json.loads((ROOT / "research/contracts/assets/QQQM.json").read_text())
    q = mapped.loc["2025-12-31" : qprofile["end"], "score"].copy()
    q.index = q.index.strftime("%Y-%m-%d")
    from investment_assistant.score_evaluation import score_path

    daily = pd.read_csv(bundle / "frozen/daily-atoms.csv.gz", index_col="date", float_precision="round_trip")
    reference = json.loads((bundle / "frozen/reference-candidate.json").read_text())
    qqq = score_path(reference["coefficients"], {k: daily[k] for k in reference["coefficients"]}).loc[
        "2016-04-29":"2026-08-31"
    ]
    dump(
        OUT / "shared-reaudit.json",
        {"QQQ-R006": audit(qqq, "US"), "QQQM-R006": audit(q, "US"), "563020-X0599": audits["X0599"]},
    )
    dump(
        OUT / "summary.json",
        {
            "experiment_id": exp,
            "models": len(models),
            "screen_cases": len(models) * 3,
            "screen_scenarios": len(models) * 3 * 6,
            "reviewed": selected,
            "new_quality_all_three_pass": [x for x in ids if quality(x)],
            "all_x0599_preserved": [x for x in ids if preserve(x)],
            "online_changed": False,
        },
    )
    for rel, h in registration["files"].items():
        assert sha(ROOT / rel) == h
    dump(OUT / "status.json", {"status": "complete", "experiment_id": exp, "reviewed": selected})


def technical_key(k):
    return k.startswith(("drawdown_", "ma60_", "momentum_"))


def operator_deletions(m):
    out = {"delete_all_new_operators": {"kind": "identity"}}
    if m["kind"] == "tanh_ema":
        out.update(
            delete_time_smoother={"kind": "tanh", "scale": m["scale"]},
            delete_soft_mapping={"kind": "ema", "span": m["span"]},
        )
    if m["kind"] == "tanh_slew":
        out.update(
            delete_rate_limit={"kind": "tanh", "scale": m["scale"]},
            delete_soft_mapping={"kind": "slew", "step": m["step"]},
        )
    if m["kind"] == "group_tanh":
        out.update(
            delete_group_bound={"kind": "tanh", "scale": m["scale"]},
            delete_soft_mapping={"kind": "group", "scope": m["scope"], "scale": m["group_scale"]},
        )
    return out


if __name__ == "__main__":
    main()
