# ruff: noqa: E402
"""Re-audit immutable historical formulas, without generating new candidates."""

import functools
import gzip
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

R = Path(__file__).resolve().parents[3]
B = R / "data/local-artifacts/score-research/563020"
O = B / "retrospective-v21"
sys.path[:0] = [str(R / "src"), str(R / "research/score-framework/common")]
import score_quality
from investment_assistant.dividend_optimization import CASES, read_frozen
from investment_assistant.native_score_research import prepare_case, sha
from investment_assistant.replay import batch_monthly_replay
from investment_assistant.score_evaluation import neighbors

spec = importlib.util.spec_from_file_location("historic_helpers", R / "research/score-framework/structure-v3/run.py")
h = importlib.util.module_from_spec(spec)
spec.loader.exec_module(h)
# Calendar queries are deterministic; cache only session lists, not score statistics.
score_quality.sessions = functools.lru_cache(maxsize=256)(score_quality.sessions)
audit, dump = score_quality.audit, h.dump
SOURCE = B / "independent-information-v17-inputs"


def path(frame, coeff):
    cols = list(coeff)
    return (5 + (frame[cols] - 5).mul(pd.Series(coeff)).sum(axis=1, min_count=len(cols))).clip(0, 10)


def main():
    inv = json.loads((O / "inventory.json").read_text())
    reg = json.loads((O / "preregistration.json").read_text())
    assert not (O / "screen.json.gz").exists()
    for p, v in {**inv["sources"], **reg["files"]}.items():
        assert sha(R / p) == v, p
    _, data = read_frozen(SOURCE)
    _, prior = read_frozen(B / "new-information-v13-inputs")
    for case, (i, f) in prior.items():
        j, g = data[case]
        np.testing.assert_allclose(f, g[f.columns], atol=0, rtol=0, equal_nan=True)
        for a in (
            "dates",
            "opens",
            "closes",
            "cash_daily_factor",
            "decision_dates",
            "execution_indices",
            "month_end_indices",
        ):
            np.testing.assert_array_equal(getattr(i, a), getattr(j, a))
    models = [m for m in inv["models"] if m["kind"] != "D"]
    rows = {
        m["key"]: {
            "id": m["id"],
            "aliases": m["aliases"],
            "coefficients": m["coefficients"],
            "kind": m["kind"],
            "leaves": len(m["coefficients"]),
            "coefficient_mass": sum(abs(x) for x in m["coefficients"].values()),
            "cases": {},
        }
        for m in models
    }
    originals = []
    for case, (i, f) in data.items():
        valid, signals = [], []
        for m in models:
            s = path(f, m["coefficients"])
            ss = s.reindex(pd.DatetimeIndex(i.decision_dates)).to_numpy()
            row = {"quality": audit(h.scope(s, i), "CN")}
            rows[m["key"]]["cases"][case] = row
            if np.isfinite(ss).all():
                valid.append(m)
                signals.append(ss)
            else:
                row["status"] = "missing_signal"
                row["missing_dates"] = i.decision_dates[~np.isfinite(ss)].tolist()
        matrix = np.stack(signals)
        for lag in (0, 1):
            v = np.c_[np.full(len(matrix), 5.0), matrix[:, :-1]] if lag else matrix
            for cost in (0, 0.0005, 0.001):
                bulk = batch_monthly_replay(i, v, friction=cost, daily_drawdown=True)
                base = batch_monthly_replay(
                    i, np.full((1, len(i.decision_dates)), 5.0), friction=cost, daily_drawdown=True
                )
                for n, m in enumerate(valid):
                    mm = {k: float(bulk[k][n]) for k in ("cagr", "daily_drawdown", "turnover", "cost_paid")}
                    mm["dual_improvement"] = bool(
                        mm["cagr"] > base["cagr"][0] and mm["daily_drawdown"] > base["daily_drawdown"][0]
                    )
                    rows[m["key"]]["cases"][case].setdefault("scenarios", {})[f"lag{lag}_cost{cost:g}"] = mm
        for m in valid:
            current = rows[m["key"]]["cases"][case]["scenarios"]["lag0_cost0"]
            for old in m["old_rows"]:
                if old.get("case_id") == case and old.get("metrics"):
                    err = max(
                        abs(current[a] - old["metrics"][b])
                        for a, b in [("cagr", "cagr"), ("daily_drawdown", "max_drawdown"), ("turnover", "turnover")]
                    )
                    originals.append({"id": old["candidate_id"], "case": case, "maximum_error": err})
        dump(O / "status.json", {"stage": "screen", "case": case, "finite": len(valid)})
        print(case, "screened", len(valid), flush=True)
    with gzip.open(O / "screen.json.gz", "wt") as out:
        json.dump(h.v18.clean(rows), out, allow_nan=False)
    dump(
        O / "historical-parity.json",
        {"rows": originals, "maximum_error": max((x["maximum_error"] for x in originals), default=None)},
    )
    eligible = [
        m
        for m in models
        if len(m["coefficients"]) <= 3
        and all(
            rows[m["key"]]["cases"][c]["quality"]["status"] == "passed"
            and all(s["dual_improvement"] for s in rows[m["key"]]["cases"][c].get("scenarios", {}).values())
            and len(rows[m["key"]]["cases"][c].get("scenarios", {})) == 6
            for c in CASES
        )
    ]
    selected = []
    for name in ("F034", "F038", "F058", "F061", "F067", "F069", "O0987", "T0619", "X0599"):
        selected.append(next(m for m in models if name in m["aliases"]))
    if eligible:
        for case, scene in ((CASES[0], "lag0_cost0"), (CASES[2], "lag1_cost0.001")):
            selected.append(max(eligible, key=lambda m: rows[m["key"]]["cases"][case]["scenarios"][scene]["cagr"]))
        early = [m for m in eligible if m["kind"] == "F"]
        if early:
            selected.append(
                max(early, key=lambda m: rows[m["key"]]["cases"][CASES[0]]["scenarios"]["lag0_cost0"]["cagr"])
            )
    selected = list({m["key"]: m for m in selected}.values())
    dump(
        O / "selection.json",
        {
            "selected": [m["key"] for m in selected],
            "ids": [m["id"] for m in selected],
            "eligible_simple": [m["key"] for m in eligible],
            "rule": inv["selection"],
        },
    )
    errors = []

    def review(m, i, f, case, universe):
        s = path(f, m["coefficients"])
        ss = s.reindex(pd.DatetimeIndex(i.decision_dates)).to_numpy()
        scenes = h.all_scenes(i, ss)
        q = audit(h.scope(s, i), "CN")
        for lag in (0, 1):
            for cost in (0, 0.0005, 0.001):
                v = np.r_[5.0, ss[:-1]] if lag else ss
                bulk = batch_monthly_replay(i, v[None, :], friction=cost, daily_drawdown=True)
                rr = scenes[f"lag{lag}_cost{cost:g}"]["metrics"]
                errors.extend(
                    abs(float(bulk[a][0]) - rr[b])
                    for a, b in [("cagr", "cagr"), ("daily_drawdown", "max_drawdown"), ("turnover", "turnover")]
                )
        _, r, b = h.economic(i, ss)
        cfg = neighbors(m["coefficients"], universe, {}, transfer=0.05)
        values = [path(f, w).reindex(pd.DatetimeIndex(i.decision_dates)).to_numpy() for w in cfg]
        finite = [v for v in values if np.isfinite(v).all()]
        nb = batch_monthly_replay(i, np.stack(finite), daily_drawdown=True)
        passes = int(((nb["cagr"] > b.cagr) & (nb["daily_drawdown"] > b.max_drawdown)).sum())
        out = {
            "id": m["id"],
            "coefficients": m["coefficients"],
            "metrics": scenes["lag0_cost0"]["metrics"],
            "scenarios": scenes,
            "quality": q,
            "trade": h.trade_stats(i, r, ss),
            "neighbors": {
                "universe_size": len(universe),
                "count": len(cfg),
                "unknown": len(cfg) - len(finite),
                "fraction": passes / len(cfg),
            },
            "checks": {
                **scenes["lag0_cost0"]["checks"],
                "friction_0005": all(scenes["lag0_cost0.0005"]["checks"][k] for k in ("return", "full_drawdown")),
                "neighbors": passes / len(cfg) >= 0.8,
            },
        }
        pd.DataFrame(
            {"date": i.dates, "nav": r.daily_nav, "baseline_nav": b.daily_nav, "weight": r.daily_weight}
        ).to_csv(O / f"{m['id']}-{case}-daily.csv.gz", index=False)
        pd.DataFrame({"date": s.index.strftime("%Y-%m-%d"), "score": s}).to_csv(
            O / f"{m['id']}-{case}-scores.csv.gz", index=False
        )
        return out

    for m in selected:
        rr = {case: review(m, i, f, case, list(f.columns)) for case, (i, f) in data.items()}
        dump(O / f"{m['id']}-review.json", rr)
        print("review", m["id"], flush=True)
    dmodels = [m for m in inv["models"] if m["kind"] == "D"]
    frame = pd.read_csv(
        B / "native-v1/563020-aligned-inputs.csv.gz", index_col="date", parse_dates=True, float_precision="round_trip"
    )
    i, f, _ = prepare_case(
        frame,
        [{"candidate_id": m["id"], "coefficients": m["coefficients"]} for m in dmodels],
        as_of="2026-10-16",
        full_pool=True,
    )
    native = []
    for m in dmodels:
        s = path(f, m["coefficients"])
        ss = s.reindex(pd.DatetimeIndex(i.decision_dates)).to_numpy()
        e, _, _ = h.economic(i, ss)
        q = audit(h.scope(s, i), "CN")
        for old in m["old_rows"]:
            if old.get("metrics"):
                originals.append(
                    {
                        "id": m["id"],
                        "case": "vendor_native21",
                        "maximum_error": max(
                            abs(e["metrics"][k] - old["metrics"][k]) for k in ("cagr", "max_drawdown", "turnover")
                        ),
                    }
                )
        native.append(
            {
                "id": m["id"],
                "coefficients": m["coefficients"],
                "quality": q,
                "metrics": e["metrics"],
                "checks": e["checks"],
            }
        )
        if m["id"] in ("D017", "D042"):
            dump(O / f"{m['id']}-review.json", {"vendor_native21": review(m, i, f, "vendor_native21", list(f.columns))})
    dump(O / "vendor-native-screen.json", native)
    dump(O / "historical-parity.json", {"rows": originals, "maximum_error": max(x["maximum_error"] for x in originals)})
    assert max(errors) < 1e-11
    dump(
        O / "verification.json",
        {
            "matrix_reference_scenarios": len(errors) // 3,
            "maximum_error": max(errors),
            "v13_v17_common_features_and_execution_exact": True,
            "original_metric_max_error": max(x["maximum_error"] for x in originals),
        },
    )
    dump(
        O / "status.json",
        {
            "status": "complete",
            "linear_unique": len(models),
            "vendor_native": len(dmodels),
            "selected": [m["id"] for m in selected],
        },
    )


if __name__ == "__main__":
    main()
