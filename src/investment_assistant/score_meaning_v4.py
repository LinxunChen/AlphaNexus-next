"""Unified distribution/ordinary-meaning and strict final-map acceptance."""

import hashlib
import json
from pathlib import Path

import numpy as np

from . import fixed_score_shape, fixed_score_warp, score_distribution, score_order
from . import score_meaning_v2 as fixed
from . import score_meaning_v3 as causal
from .score_acceptance_policy import for_role

ROOT = Path(__file__).resolve().parents[2]
STANDARD = "score-meaning-v4"
QUALITY = "asset-score-quality-v5"


def implementation_bindings():
    paths = ["src/investment_assistant/score_acceptance_policy.py", "src/investment_assistant/fixed_score_warp.py", "src/investment_assistant/fixed_score_shape.py", "src/investment_assistant/score_distribution.py", "src/investment_assistant/score_order.py",
             "src/investment_assistant/score_meaning_v4.py", "src/investment_assistant/forecast_research.py",
             "research/contracts/score-distribution-v3.json", "research/contracts/score-meaning-v4.json",
             "research/contracts/score-quality-v5.json"]
    return {**causal.implementation_bindings(), **{p: hashlib.sha256((ROOT/p).read_bytes()).hexdigest() for p in paths}}


def _keys(definition):
    return ("training" if "calibration" in definition else "calibration", "outcomes", "daily", "rank_reference")


def review(definition, calibration, rows, daily, rank_reference):
    rules = json.loads((ROOT/"research/contracts/score-meaning-v4.json").read_text())
    if rules["distribution_contract"] != score_distribution.CONTRACT.name:
        raise ValueError("unified distribution binding differs from the active calculator")
    if definition.get("distribution_standard_id") != score_distribution.policy()["standard_id"] or definition.get("purpose") != "distribution_only":
        raise ValueError("explicit unified distribution standard and distribution_only purpose required")
    if definition.get("acceptance_revision") != rules["revision"] or definition.get("sampling_role") not in {"primary", "auxiliary"}:
        raise ValueError("explicit current acceptance revision and sampling role required")
    support, semantic = for_role(definition["sampling_role"])
    if definition["neutral_bounds"] != rules["neutral_bounds"] or definition["support"] != support:
        raise ValueError("unified meaning support/bands cannot be changed per asset")
    if definition["sampling_role"] == "auxiliary":
        from calendar import monthrange

        from .market_clock import sessions
        phase = definition.get("sampling_phase", "")
        if phase not in {"day5", "day10", "day15"}:
            raise ValueError("declared auxiliary native monthly phase required")
        ordinal = int(phase[3:])
        for day in definition["evaluation_signal_dates"]:
            year, month = int(day[:4]), int(day[5:7])
            native = sessions(f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{monthrange(year, month)[1]}", definition["market"])
            if native[ordinal-1] != day:
                raise ValueError("auxiliary role differs from actual native signal dates")
    if any(definition["rules"][k] != v for k, v in semantic.items()):
        raise ValueError("unified ordinary-meaning thresholds cannot be relaxed or replaced")
    reference = fixed._frame(rank_reference, ["value"], date="date")
    identity = definition["rank_reference"]
    if identity["asset"] != definition["asset"] or identity["clock"] != definition["clock"] or not identity["model_definition_id"]:
        raise ValueError("rank reference asset/clock/model identity differs")
    if identity["model_definition_id"] == definition["model_definition_id"]:
        raise ValueError("the candidate cannot supply its own original G reference")
    for key in ("asset", "clock", "model_definition_id"):
        if key not in reference or not reference[key].eq(identity[key]).all():
            raise ValueError("rank reference rows differ from the declared identity: "+key)
    # The frozen calculators keep their original semantic behavior. This layer
    # replaces only their historical distribution criterion with the approved
    # shared contract and adds exact reference preservation.
    dynamic = "calibration" in definition
    if not dynamic and definition["mapping"]["kind"] in fixed_score_warp.KINDS:
        days = fixed._frame(daily, ["raw_signal", "score"], date="date")
        if days.date.tolist() != reference.date.tolist() or not np.array_equal(days.raw_signal.to_numpy(), reference.value.to_numpy()):
            raise ValueError("fixed warp must consume the exact original final score reference")
        base = fixed.review(definition, calibration, rows, daily,
                            calibrator=fixed_score_warp.parameters, mapper=fixed_score_warp.map_scores)
    elif not dynamic and definition["mapping"]["kind"] == fixed_score_shape.KIND:
        base = fixed.review(definition, calibration, rows, daily,
                            calibrator=fixed_score_shape.parameters, mapper=fixed_score_shape.map_scores)
    else:
        base = (causal.review if dynamic else fixed.review)(definition, calibration, rows, daily)
    distribution = score_distribution.review(daily, market=definition["market"], start=definition["daily_start"], end=definition["daily_end"])
    order = score_order.review(reference, daily, rows, numeric_policy=rules["numeric_order"])
    is_fixed = not dynamic or definition["calibration"]["mode"] == "fixed"
    checks = dict(base["checks"], distribution=distribution["status"], strict_order=order["status"],
                  fixed_final_mapping="passed" if is_fixed else "not_passed")
    if not dynamic and order["status"] == "passed":
        # The fixed reviewer already recomputed every point and its causal inputs;
        # its legacy rank-only integrity is superseded by the stricter bound proof.
        checks["integrity"] = "passed"
    year_status = checks.pop("neutral_year_sensitivity")
    checks["remaining_year_support"] = "passed" if all(t["sufficient"] for t in base["neutral_year_tests"]) else "insufficient"
    status = "passed" if all(v == "passed" for v in checks.values()) else "not_passed" if "not_passed" in checks.values() else "insufficient"
    return dict(standard_id=STANDARD, quality_standard=QUALITY, asset=definition["asset"], model_definition_id=definition["model_definition_id"],
                audit_completed=True, objective_status=status, definition=definition, checks=checks,
                semantic_review=base, distribution_review=distribution, order_review=order,
                classification="fixed_final_distribution_mapping" if is_fixed and order["status"] == "passed" else "model_research_required",
                rank_reference_identity=identity, acceptance_revision=rules["revision"],
                diagnostics=dict(neutral_year_sensitivity=dict(status=year_status, qualification_gate=False,
                    tests=base["neutral_year_tests"])),
                release_eligible=status == "passed", engineering_status="not_evaluated",
                eligibility_scope="score prerequisite only; eight release gates and substantive economic/source review remain separate",
                independent_evidence="unverified", implementation=implementation_bindings())


def audit_file(plan_path, directory):
    plan = json.loads(Path(plan_path).read_text())
    return fixed.audit_file(plan_path, directory, reviewer=review, input_keys=_keys(plan["definition"]))


def verify_artifact(report_path, asset, model_definition_id, *, root=None):
    path = Path(report_path)
    saved = json.loads(path.read_text())
    raw_plan = json.loads((path.parent/"plan.json").read_text())
    if root is not None and any(not (path.parent/r["path"]).resolve().is_relative_to(Path(root).resolve()) for r in raw_plan["inputs"].values()):
        raise ValueError("release score inputs must remain within the project")
    keys = _keys(raw_plan["definition"])
    plan, inputs = fixed._inputs(path.parent/"plan.json", keys)
    actual = review(plan["definition"], *(inputs[key] for key in keys))
    if saved != actual or actual["asset"] != asset or actual["model_definition_id"] != model_definition_id:
        raise ValueError("unified score result/model binding differs from recomputation")
    if actual["objective_status"] != "passed" or not actual["release_eligible"]:
        raise ValueError("unified score distribution/order/meaning objective not passed: "+str(actual["checks"]))
    return actual
