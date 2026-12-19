"""Economic meaning and supported use; distribution shape is diagnostic.

The previous verifier remains intact. Its causal mapping and exact order proof
are reused, while the versioned policy explicitly replaces shape and support
scope decisions. No return model is fit and no operational state is written.
"""

import hashlib
import json
from copy import deepcopy
from pathlib import Path

from . import score_distribution, score_meaning_v2, score_meaning_v4
from .score_acceptance_policy import for_role

ROOT = Path(__file__).resolve().parents[2]
STANDARD = "score-meaning-v5"
QUALITY = "asset-score-quality-v6"


def policy():
    return json.loads((ROOT / "research/contracts/score-meaning-v5.json").read_text())


def implementation_bindings():
    names = ["src/investment_assistant/score_meaning_v5.py",
             "research/contracts/score-meaning-v5.json", "research/contracts/score-distribution-v4.json",
             "research/contracts/score-quality-v6.json"]
    return {**score_meaning_v4.implementation_bindings(),
            **{name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in names}}


def adopt(definition, *, reason="review_existing_mapping"):
    """Explicit migration helper; callers save a new plan and retain the old one."""
    d = deepcopy(definition)
    rule = policy()
    d.update(acceptance_revision=rule["revision"], distribution_standard_id="score-distribution-v4",
             mapping_change_reason=reason)
    d["support"], semantic = for_role(d["sampling_role"], version="v5")
    d["rules"].update(semantic)
    d["ordinary_reference"] = dict(
        kind="preserved_original_score_midpoint" if d.get("mapping", {}).get("kind") == "fixed_score_tail_warp_v1"
        else "frozen_calibration_center", cutoff=d["reference"]["cutoff"],
        calibration_signal_dates=d["reference"]["signal_dates"], score=5)
    if d.get("mapping", {}).get("kind") == "fixed_score_anchor_map_v1":
        d["ordinary_reference"].update(kind="predeclared_fixed_anchors",
            source_anchors=d["mapping"]["source_anchors"], target_anchors=d["mapping"]["target_anchors"])
    return d


def review(definition, calibration, rows, daily, rank_reference):
    rule = policy()
    if (definition.get("acceptance_revision") != rule["revision"]
            or definition.get("distribution_standard_id") != "score-distribution-v4"):
        raise ValueError("explicit current economic-meaning revision and distribution policy required")
    if definition.get("mapping_change_reason") not in rule["mapping_change_reasons"]:
        raise ValueError("explicit substantive mapping reason required; uniformity alone is not an objective")
    if definition.get("ordinary_reference") != adopt(definition)["ordinary_reference"]:
        raise ValueError("ordinary score reference must bind the frozen calibration or original midpoint")
    # This conversion is internal arithmetic reuse, not a historical qualification.
    legacy = deepcopy(definition)
    old_rule = json.loads((ROOT / "research/contracts/score-meaning-v4.json").read_text())
    legacy.update(acceptance_revision=old_rule["revision"], distribution_standard_id="score-distribution-v3")
    old = score_meaning_v4.review(legacy, calibration, rows, daily, rank_reference)
    base, checks = old["semantic_review"], dict(old["checks"])
    distribution = score_distribution.review(daily, market=definition["market"],
        start=definition["daily_start"], end=definition["daily_end"], rules=score_distribution.active_policy())
    checks["distribution"] = distribution["status"]
    checks.pop("band_support")
    bands = base["bands"]
    checks["ordinary_reference_support"] = "passed" if bands["middle"]["sufficient"] else "insufficient"
    comparisons = []
    for left, right in [("low", "middle"), ("middle", "high")]:
        sufficient = bands[left]["sufficient"] and bands[right]["sufficient"]
        difference = None if not sufficient else bands[right]["actual_mean"] - bands[left]["actual_mean"]
        comparisons.append(dict(left=left, right=right, supported=sufficient, difference=difference))
    checks["band_order"] = "not_passed" if any(x["supported"] and x["difference"] <= 0 for x in comparisons) else "passed"
    if bands["low"]["sufficient"] and bands["high"]["sufficient"]:
        if bands["high"]["actual_mean"] - bands["low"]["actual_mean"] < rule["semantic_rules"]["minimum_delta"]:
            checks["band_order"] = "not_passed"
    if not bands["high"]["sufficient"]:
        checks.pop("high_group_risk")
    unsupported = [name for name, b in bands.items() if not b["sufficient"]]
    status = ("not_passed" if "not_passed" in checks.values() else "insufficient"
              if "insufficient" in checks.values() else "passed")
    result = dict(old, standard_id=STANDARD, quality_standard=QUALITY, definition=definition,
        checks=checks, objective_status=status, release_eligible=status == "passed",
        acceptance_revision=rule["revision"], distribution_review=distribution,
        implementation=implementation_bindings(),
        usage_scope=dict(supported_regions=[name for name in bands if name not in unsupported],
                         unsupported_regions=unsupported, supported_comparisons=comparisons,
                         unsupported_use="no verified opportunity claim or automatic decision in unsupported regions",
                         full_scale_validated=not unsupported),
        eligibility_scope="score audit only; unsupported use restricted; v6 economics and eight release gates remain separate")
    result["diagnostics"] = dict(old["diagnostics"], legacy_shape_and_support=dict(
        checks=old["checks"], qualification_gate=False, standard_id=score_meaning_v4.STANDARD))
    return result


def audit_file(plan_path, directory):
    plan = json.loads(Path(plan_path).read_text())
    return score_meaning_v2.audit_file(plan_path, directory, reviewer=review,
                                      input_keys=score_meaning_v4._keys(plan["definition"]))


def verify_artifact(report_path, asset, model_definition_id, *, root=None):
    path = Path(report_path)
    saved = json.loads(path.read_text())
    raw = json.loads((path.parent / "plan.json").read_text())
    if root is not None and any(not (path.parent / r["path"]).resolve().is_relative_to(Path(root).resolve())
                                for r in raw["inputs"].values()):
        raise ValueError("release score inputs must remain within the project")
    keys = score_meaning_v4._keys(raw["definition"])
    plan, inputs = score_meaning_v2._inputs(path.parent / "plan.json", keys)
    actual = review(plan["definition"], *(inputs[key] for key in keys))
    if saved != actual or actual["asset"] != asset or actual["model_definition_id"] != model_definition_id:
        raise ValueError("economic score result/model binding differs from recomputation")
    if not actual["release_eligible"]:
        raise ValueError("economic score meaning/order objective not passed: " + str(actual["checks"]))
    return actual
