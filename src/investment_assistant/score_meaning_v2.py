"""Recomputable opportunity-scale acceptance, separate from historical rank quality.

No source acquisition, fitting to evaluation returns, account writes or promotion.
Fixed calibration families are deliberately small; new families need a versioned
implementation and behavioral tests rather than a trusted continuous=True flag.
"""

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from .artifact_store import copy_file, copy_tree
from .forecast_opportunity import risk_compare, risk_metrics
from .market_clock import sessions

ROOT = Path(__file__).resolve().parents[2]
STANDARD = "score-meaning-v2"
QUALITY = "asset-score-quality-v4"


def implementation_bindings():
    paths = ["src/investment_assistant/score_meaning_v2.py", "src/investment_assistant/forecast_opportunity.py",
             "src/investment_assistant/artifact_store.py", "src/investment_assistant/artifact_jobs.py",
             "src/investment_assistant/market_clock.py", "research/contracts/score-review-standard-v6.json",
             "research/contracts/score-meaning-v2.json", "research/contracts/score-quality-v4.json"]
    return {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in paths}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _frame(rows, fields, date="signal_date"):
    frame = pd.DataFrame(rows).copy()
    if not len(frame) or frame[date].duplicated().any():
        raise ValueError("nonempty unique dated records required")
    if not np.isfinite(frame[fields].to_numpy(dtype=float)).all():
        raise ValueError("missing or infinite observations cannot be removed or imputed")
    for field in [date, *[f for f in ("entry_date", "exit_date") if f in frame and f != date]]:
        parsed = pd.to_datetime(frame[field], errors="raise")
        if parsed.isna().any() or not (parsed.dt.strftime("%Y-%m-%d") == frame[field]).all():
            raise ValueError("complete ISO dates required")
    return frame.sort_values(date).reset_index(drop=True)


def calibration_parameters(calibration, definition):
    frame = _frame(calibration, ["raw_signal", "simple_excess"])
    ref, mapping = definition["reference"], definition["mapping"]
    if frame.signal_date.tolist() != ref["signal_dates"]:
        raise ValueError("calibration origin registry changed")
    if (frame.exit_date > ref["cutoff"]).any() or not (frame.signal_date < frame.entry_date).all() or not (frame.entry_date < frame.exit_date).all():
        raise ValueError("calibration must use already matured visible origins")
    if len(frame) < ref["minimum_n"] or frame.entry_date.str[:4].nunique() < ref["minimum_years"]:
        raise ValueError("calibration support insufficient")
    if mapping["kind"] not in {"median_iqr_tanh", "mean_iqr_tanh"}:
        raise ValueError("unsupported fixed calibration family")
    multiplier = mapping["width_multiplier"]
    if not np.isfinite(multiplier) or multiplier <= 0:
        raise ValueError("positive finite declared mapping width required")
    raw = frame.raw_signal
    center = float(raw.median() if mapping["kind"] == "median_iqr_tanh" else raw.mean())
    iqr = float(raw.quantile(.75) - raw.quantile(.25))
    scale = iqr / (2 * np.arctanh(.6)) * multiplier
    if not np.isfinite(scale) or scale <= 0:
        raise ValueError("constant calibration cannot define an opportunity scale")
    return dict(center=center, scale=float(scale), n=len(frame), cutoff=ref["cutoff"],
                ordinary_calibration_return=float(frame.simple_excess.mean()),
                first_signal=frame.signal_date.min(), latest_exit=frame.exit_date.max())


def map_scores(raw, parameters):
    values = np.asarray(raw, dtype=float)
    if not np.isfinite(values).all():
        raise ValueError("mapping requires finite raw inputs")
    return 5 + 5 * np.tanh((values - parameters["center"]) / parameters["scale"])


def rank_reuse(before, after):
    """Exact same cohort/outcomes and tie partitions, not merely high correlation."""
    fields = ["prediction", "simple_excess", "log_return", "drawdown"]
    a, b = _frame(before, fields), _frame(after, fields)
    unchanged = ["signal_date", "entry_date", "exit_date", "simple_excess", "log_return", "drawdown"]
    if not a[unchanged].equals(b[unchanged]):
        raise ValueError("rank evidence reuse requires the identical cohort, outcomes and clock")
    same = bool(a.prediction.rank(method="average").equals(b.prediction.rank(method="average")))
    return dict(status="passed" if same else "not_passed", n=len(a),
                before_sha256=digest(a[unchanged + ["prediction"]].to_dict("records")),
                after_sha256=digest(b[unchanged + ["prediction"]].to_dict("records")),
                ordering_and_ties_equal=same,
                reusable="rank-based metrics on this exact cohort only" if same else None,
                not_reusable=["fixed_score_bands", "score_meaning", "strategy", "other_cohorts", "independence"])


def _validate_definition(d):
    if d["objective"] != "ordinary_return_opportunity" or d["horizon_months"] != 12 or d["return_definition"] != "annualized_simple_cash_excess_return":
        raise ValueError("ordinary one-year cash-excess opportunity definition required")
    if not d["asset"] or not d["model_definition_id"] or d["reference"]["comparison"] != "unselected_same_cohort":
        raise ValueError("asset, model and ordinary opportunity reference required")
    s, r = d["support"], d["rules"]
    for key in ("minimum_n", "minimum_years", "minimum_remaining_n"):
        if type(s[key]) is not int or s[key] < 2:
            raise ValueError("positive meaningful predeclared support required")
    for key in ("neutral_tolerance", "neutral_stress_tolerance", "minimum_delta", "minimum_central_range", "maximum_two_point_mass", "maximum_endpoint_mass"):
        if not np.isfinite(r[key]) or r[key] < 0:
            raise ValueError("finite nonnegative predeclared acceptance rules required")
    if not (0 < r["maximum_two_point_mass"] < 1 and 0 <= r["maximum_endpoint_mass"] < 1 and 0 < r["minimum_central_range"] <= 10):
        raise ValueError("distribution criteria cannot disable discrimination")
    if not (0 <= r["median_bounds"][0] < 5 < r["median_bounds"][1] <= 10):
        raise ValueError("median tolerance must surround ordinary midpoint")
    if not (0 < d["neutral_bounds"][0] < 5 < d["neutral_bounds"][1] < 10):
        raise ValueError("three nonempty predeclared score regions required")


def review(definition, calibration, rows, daily, *, calibrator=None, mapper=None):
    _validate_definition(definition)
    p = (calibrator or calibration_parameters)(calibration, definition)
    f = _frame(rows, ["raw_signal", "score", "simple_excess", "log_return", "drawdown"])
    days = _frame(daily, ["raw_signal", "score"], date="date")
    if f.signal_date.tolist() != definition["evaluation_signal_dates"]:
        raise ValueError("evaluation origin registry changed; missing labels cannot shrink the cohort")
    if (f.signal_date <= p["cutoff"]).any() or (days.date <= p["cutoff"]).any():
        raise ValueError("evaluation must follow frozen calibration, never backfill the new scale")
    if not (f.signal_date < f.entry_date).all() or not (f.entry_date < f.exit_date).all() or (f.exit_date > definition["evaluation_cutoff"]).any():
        raise ValueError("invalid or unmatured evaluation holding interval")
    if not f.drawdown.between(-1, 0).all():
        raise ValueError("drawdown must use the declared negative-return convention")
    expected = sessions(definition["daily_start"], definition["daily_end"], definition["market"])
    if days.date.tolist() != expected:
        raise ValueError("daily history must include every native session")
    for frame in (f, days):
        if not np.allclose(frame.score, (mapper or map_scores)(frame.raw_signal, p), rtol=0, atol=1e-12):
            raise ValueError("scores differ from the actual frozen calibration mapping")
    joined = f.set_index("signal_date").join(days.set_index("date"), rsuffix="_daily", how="left")
    if not np.array_equal(joined.score, joined.score_daily) or not np.array_equal(joined.raw_signal, joined.raw_signal_daily):
        raise ValueError("monthly outcomes and daily mapping must use identical raw observations")
    reuse = rank_reuse(f.assign(prediction=f.raw_signal), f.assign(prediction=f.score))
    measurements = evaluate_objective(definition, f, days, integrity=reuse["status"])
    checks = measurements["checks"]
    result = dict(standard_id=STANDARD, quality_standard=QUALITY, asset=definition["asset"],
                  model_definition_id=definition["model_definition_id"], audit_completed=True,
                  objective_status="passed" if all(v == "passed" for v in checks.values()) else "not_passed" if "not_passed" in checks.values() else "insufficient",
                  definition=definition, parameters=p, **measurements, rank_reuse=reuse,
                  implementation=implementation_bindings(), engineering_status="not_evaluated", independent_evidence="unverified")
    return result


def evaluate_objective(definition, f, days, *, integrity):
    """Shared fixed-band/return/risk/shape checks; input causality is verified by each mapping version."""
    _validate_definition(definition)
    f = f.copy()
    low, high = definition["neutral_bounds"]
    masks = {"low": f.score < low, "middle": f.score.between(low, high), "high": f.score > high}
    s, r = definition["support"], definition["rules"]
    all_mean = float(f.simple_excess.mean())
    risk_rules = json.loads((ROOT / "research/contracts/score-review-standard-v6.json").read_text())["opportunity_review"]
    f["horizon"] = 12
    all_risk = risk_metrics(f)
    bands = {}
    for name, mask in masks.items():
        part = f.loc[mask]
        actual = float(part.simple_excess.mean()) if len(part) else None
        bands[name] = dict(n=len(part), years=int(part.entry_date.str[:4].nunique()),
                           sufficient=bool(len(part) >= s["minimum_n"] and part.entry_date.str[:4].nunique() >= s["minimum_years"]),
                           actual_mean=actual, advantage=None if actual is None else actual-all_mean,
                           risk=risk_compare(risk_metrics(part), all_risk, risk_rules))
    tests = []
    removals = [("entry:"+y, f.entry_date.str[:4] == y) for y in sorted(f.entry_date.str[:4].unique())]
    removals += [("holding:"+str(y), (f.entry_date <= f"{y}-12-31") & (f.exit_date >= f"{y}-01-01"))
                 for y in range(int(f.entry_date.min()[:4]), int(f.exit_date.max()[:4])+1)]
    for name, removed in removals:
        left, middle = f.loc[~removed], f.loc[~removed & masks["middle"]]
        difference = float(middle.simple_excess.mean()-left.simple_excess.mean()) if len(middle) and len(left) else None
        tests.append(dict(test=name, n=len(middle), sufficient=len(middle) >= s["minimum_remaining_n"], difference=difference))
    values = days.score.to_numpy()
    def shape(v):
        counts = np.histogram(v, bins=np.arange(0, 11, 2))[0]
        return dict(n=len(v), median=float(np.median(v)), central_range=float(np.quantile(v,.95)-np.quantile(v,.05)),
                    two_point_counts=counts.tolist(), maximum_two_point_mass=float(counts.max()/len(v)),
                    endpoint_mass=float(((v == 0) | (v == 10)).mean()),
                    maximum_step=float(np.max(np.abs(np.diff(v)))) if len(v)>1 else 0.)
    distribution = shape(values)
    distribution["annual"] = {y: shape(part.score.to_numpy()) for y, part in days.groupby(days.date.str[:4])}
    means = [bands[k]["actual_mean"] for k in ("low", "middle", "high")]
    supported = all(b["sufficient"] for b in bands.values())
    checks = dict(integrity=integrity,
        band_support="passed" if supported else "insufficient",
        neutrality="insufficient" if not bands["middle"]["sufficient"] else "passed" if abs(bands["middle"]["advantage"]) <= r["neutral_tolerance"] else "not_passed",
        band_order="insufficient" if not supported else "passed" if means[0] < means[1] < means[2] and means[2]-means[0] >= r["minimum_delta"] else "not_passed",
        high_group_risk="insufficient" if not bands["high"]["sufficient"] else bands["high"]["risk"]["status"],
        neutral_year_sensitivity="insufficient" if not all(t["sufficient"] for t in tests) else "passed" if all(abs(t["difference"]) <= r["neutral_stress_tolerance"] for t in tests) else "not_passed",
        distribution="passed" if (r["median_bounds"][0] <= distribution["median"] <= r["median_bounds"][1]
            and distribution["central_range"] >= r["minimum_central_range"]
            and distribution["maximum_two_point_mass"] <= r["maximum_two_point_mass"]
            and distribution["endpoint_mass"] <= r["maximum_endpoint_mass"]) else "not_passed")
    return dict(checks=checks, n=len(f), all_mean=all_mean, bands=bands, neutral_year_tests=tests, distribution=distribution)


def _inputs(plan_path, keys=("calibration", "outcomes", "daily")):
    plan_path = Path(plan_path)
    plan = json.loads(plan_path.read_text())
    frames = {}
    for key in keys:
        ref = plan["inputs"][key]
        p = (plan_path.parent / ref["path"]).resolve(strict=True)
        if hashlib.sha256(p.read_bytes()).hexdigest() != ref["sha256"]:
            raise ValueError("meaning input fingerprint changed: " + key)
        frames[key] = pd.read_csv(p, float_precision="round_trip", dtype={
            "asset": str, "clock": str, "model_definition_id": str}).to_dict("records")
    return plan, frames


def audit_file(plan_path, directory, *, reviewer=None, input_keys=("calibration", "outcomes", "daily")):
    plan, inputs = _inputs(plan_path, input_keys)
    calculator = reviewer or review
    result = calculator(plan["definition"], *(inputs[k] for k in input_keys))
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    local = dict(plan, inputs={})
    for key in inputs:
        source = (Path(plan_path).parent / plan["inputs"][key]["path"]).resolve()
        target = directory / (key+".csv")
        copy_file(source, target)
        local["inputs"][key] = dict(path=target.name, sha256=hashlib.sha256(target.read_bytes()).hexdigest())
    (directory / "plan.json").write_text(json.dumps(local, ensure_ascii=False, indent=2)+"\n")
    (directory / "meaning-review.json").write_text(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2)+"\n")
    # A research batch may supply a shared frozen runtime; standalone CLI audits
    # retain their own runtime so active workspace edits cannot erase recovery.
    runtime = plan.get("frozen_runtime")
    if runtime:
        runtime = Path(runtime).resolve(strict=True)
        if any(not (runtime / p).is_file() or hashlib.sha256((runtime / p).read_bytes()).hexdigest() != h
               for p, h in result["implementation"].items()):
            raise ValueError("shared frozen runtime differs from executed calculator")
    else:
        runtime = directory / "recovery"
        copy_tree(ROOT / "src", runtime / "src")
        copy_tree(ROOT / "research/contracts", runtime / "research/contracts")
    (directory / "runtime.json").write_text(json.dumps(dict(path=str(runtime.resolve()), implementation=result["implementation"]), indent=2)+"\n")
    return result


def verify_artifact(report_path, asset, model_definition_id, *, root=None):
    """Recompute all decisions; a forged passed field or bound wrong model is rejected."""
    report_path = Path(report_path)
    saved = json.loads(report_path.read_text())
    if root is not None:
        root = Path(root).resolve()
        raw_plan = json.loads((report_path.parent / "plan.json").read_text())
        if any(not (report_path.parent / r["path"]).resolve().is_relative_to(root)
               for r in raw_plan["inputs"].values()):
            raise ValueError("release meaning inputs must remain within the project")
    plan, inputs = _inputs(report_path.parent / "plan.json")
    actual = review(plan["definition"], inputs["calibration"], inputs["outcomes"], inputs["daily"])
    if saved != actual or actual["asset"] != asset or actual["model_definition_id"] != model_definition_id:
        raise ValueError("meaning result/model binding differs from recomputation")
    if actual["objective_status"] != "passed":
        raise ValueError("opportunity score objective not passed: " + str(actual["checks"]))
    return actual
