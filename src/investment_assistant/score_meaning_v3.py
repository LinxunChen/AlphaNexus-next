"""Research audit of explicit causal calibration versions; common objectives unchanged."""

import hashlib
from pathlib import Path

import numpy as np

from . import score_meaning_v2 as common
from .asymmetric_score_calibration import generate as generate_asymmetric
from .causal_score_calibration import generate
from .market_clock import sessions
from .weighted_score_calibration import generate as generate_weighted

ROOT = Path(__file__).resolve().parents[2]
STANDARD = "score-meaning-v3-causal-research"
INPUTS = ("training", "outcomes", "daily")


def implementation_bindings():
    names = ["src/investment_assistant/causal_score_calibration.py", "src/investment_assistant/score_meaning_v3.py",
             "research/contracts/causal-score-calibration-v1.json", "src/investment_assistant/weighted_score_calibration.py",
             "research/contracts/causal-score-calibration-v2.json", "src/investment_assistant/asymmetric_score_calibration.py",
             "research/contracts/causal-score-calibration-v3.json"]
    return {**common.implementation_bindings(), **{p: hashlib.sha256((ROOT/p).read_bytes()).hexdigest() for p in names}}


def review(definition, training, rows, daily):
    common._validate_definition(definition)
    f = common._frame(rows, ["raw_signal", "score", "simple_excess", "log_return", "drawdown"])
    days = common._frame(daily, ["raw_signal", "score", "numeric_prediction", "ordinary_reference", "baseline_prediction"], date="date")
    if f.signal_date.tolist() != definition["evaluation_signal_dates"]:
        raise ValueError("evaluation origin registry changed")
    if days.date.tolist() != sessions(definition["daily_start"], definition["daily_end"], definition["market"]):
        raise ValueError("daily history is incomplete or trimmed")
    if not (f.signal_date < f.entry_date).all() or not (f.entry_date < f.exit_date).all() or (f.exit_date > definition["evaluation_cutoff"]).any():
        raise ValueError("evaluation holdings invalid or unmatured")
    if not f.drawdown.between(-1, 0).all():
        raise ValueError("invalid drawdown convention")
    spec = definition["calibration"]
    if spec["market"] != definition["market"] or spec["initial_cutoff"] != definition["reference"]["cutoff"]:
        raise ValueError("calibration market/cutoff identity differs")
    version = spec.get("generator_contract")
    weighted = version in ("causal-score-calibration-v2", "causal-score-calibration-v3")
    if version not in (None, "causal-score-calibration-v1", "causal-score-calibration-v2", "causal-score-calibration-v3"):
        raise ValueError("unsupported calibration version")
    generator = generate_asymmetric if version == "causal-score-calibration-v3" else generate_weighted if weighted else generate
    computed, trace = generator(training, days[["date", "raw_signal"]], spec)
    numeric_fields = ["score", "numeric_prediction", "ordinary_reference", "baseline_prediction"] + (["normalization_distance"] if weighted else [])
    if version == "causal-score-calibration-v3":
        numeric_fields += ["normalization_distance_negative", "normalization_distance_positive"]
    for field in numeric_fields:
        if not np.allclose(days[field], computed[field], rtol=0, atol=1e-12):
            raise ValueError("daily path differs from causal calibration: " + field)
    for field in ("state_id", "calibration_cutoff"):
        if days[field].tolist() != computed[field].tolist():
            raise ValueError("daily calibration version differs: " + field)
    joined = f.set_index("signal_date").join(computed.set_index("date"), rsuffix="_daily")
    for field in ["raw_signal", *numeric_fields]:
        if not np.array_equal(joined[field], joined[field+"_daily"]):
            raise ValueError("monthly/daily observations differ: " + field)
    for field in ("state_id", "calibration_cutoff"):
        if joined[field].tolist() != joined[field+"_daily"].tolist():
            raise ValueError("monthly model association differs")
    measures = common.evaluate_objective(definition, f, days, integrity="passed")
    checks = measures["checks"]
    overall = "passed" if all(v == "passed" for v in checks.values()) else "not_passed" if "not_passed" in checks.values() else "insufficient"
    return dict(standard_id=STANDARD, asset=definition["asset"], model_definition_id=definition["model_definition_id"],
                audit_completed=True, objective_status=overall, **measures, definition=definition,
                calibration_trace=trace, implementation=implementation_bindings(),
                research_only=True, release_eligible=False, engineering_status="not_evaluated", independent_evidence="unverified",
                economic_reassessment="required_actual_score_ordering_no_rank_inheritance")


def audit_file(plan_path, directory):
    return common.audit_file(plan_path, directory, reviewer=review, input_keys=INPUTS)


def verify_artifact(path):
    path = Path(path)
    plan, inputs = common._inputs(path.parent/"plan.json", INPUTS)
    actual = review(plan["definition"], *(inputs[k] for k in INPUTS))
    if actual != common.json.loads(path.read_text()):
        raise ValueError("causal score review differs from recomputation")
    return actual
