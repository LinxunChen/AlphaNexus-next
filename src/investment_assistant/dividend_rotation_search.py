"""Finite expression substitutions using the unchanged common evaluator."""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from .dividend_boundary_search import boundary_pool
from .dividend_optimization import (
    CASES,
    canonical,
    evaluate_pool,
    focused,
    progress,
    read_frozen,
    review_candidate,
    signature,
)
from .native_score_research import sha
from .replay import batch_monthly_replay, replay_daily
from .score_evaluation import ROOT, STANDARD, fingerprint, rank_candidates, score_path
from .score_experiments import code_fingerprint, output_directory
from .score_sources import write_json

PROFILE = ROOT / "research/contracts/assets/563020-rotation-v5.json"


def delay_audit(pool: list[dict], data: dict) -> dict:
    result = {}
    for case, (inputs, daily) in data.items():
        atoms = {key: daily.reindex(pd.DatetimeIndex(inputs.decision_dates))[key].to_numpy() for key in daily}
        scores = np.stack([score_path(row["coefficients"], atoms) for row in pool])
        delayed = np.column_stack([np.full(len(pool), 5.0), scores[:, :-1]])
        batch = batch_monthly_replay(inputs, delayed, daily_drawdown=True)
        baseline = replay_daily(inputs, np.full(scores.shape[1], 5.0))
        result[case] = {row["candidate_id"]: {"cagr": float(batch["cagr"][i]), "max_drawdown": float(batch["daily_drawdown"][i]),
                                           "baseline_cagr": baseline.cagr, "baseline_max_drawdown": baseline.max_drawdown,
                                           "double_improvement": bool(batch["cagr"][i] > baseline.cagr and batch["daily_drawdown"][i] > baseline.max_drawdown)}
                        for i, row in enumerate(pool)}
    return result


def select_reviews(records: dict, delays: dict, reference: dict) -> tuple[list[dict], dict]:
    ranking = rank_candidates(records[CASES[0]])
    by_case = {case: {r["candidate_id"]: r for r in rows} for case, rows in records.items()}

    def lag_ok(row):
        return all(delays[case][row["candidate_id"]]["double_improvement"] for case in CASES)

    gain = [r for r in ranking if lag_ok(r) and all(by_case[c][r["candidate_id"]]["metrics"]["cagr"] > reference[c]["metrics"]["cagr"] + 1e-12 for c in CASES)]
    risk = [r for r in ranking if lag_ok(r) and all(by_case[c][r["candidate_id"]]["metrics"]["max_drawdown"] > reference[c]["metrics"]["max_drawdown"] + 1e-12 for c in CASES)
            and all(by_case[c][r["candidate_id"]]["metrics"]["cagr"] >= reference[c]["metrics"]["cagr"] - 0.005 for c in (CASES[0], CASES[2]))]
    selected = [*ranking[:2], *[r for r in ranking if focused(r) and r["active_expression_count"] == 3][:2],
                *[r for r in ranking if r["active_expression_count"] <= 2][:2], *gain[:1], *risk[:1]]
    unique = list({r["candidate_id"]: {"candidate_id": r["candidate_id"], "coefficients": r["coefficients"]} for r in selected}.values())
    return unique, {"gain_comparison_ids": [r["candidate_id"] for r in gain], "risk_comparison_ids": [r["candidate_id"] for r in risk],
                    "comparisons_are_diagnostic_not_new_gates": True}


def joint_delay_audit(pool: list[dict], data: dict, costs: list[float]) -> dict:
    """Compose existing delay and cost scenarios without changing economics."""
    result = {}
    for case, (inputs, daily) in data.items():
        atoms = {key: daily.reindex(pd.DatetimeIndex(inputs.decision_dates))[key].to_numpy() for key in daily}
        scores = np.stack([score_path(row["coefficients"], atoms) for row in pool])
        delayed = np.column_stack([np.full(len(pool), 5.0), scores[:, :-1]])
        rows: dict = {row["candidate_id"]: {"joint": []} for row in pool}
        for cost in costs:
            batch = batch_monthly_replay(inputs, delayed, friction=cost, daily_drawdown=True)
            baseline = replay_daily(inputs, np.full(scores.shape[1], 5.0), friction=cost)
            for i, row in enumerate(pool):
                rows[row["candidate_id"]]["joint"].append({"friction": cost, "cagr": float(batch["cagr"][i]), "max_drawdown": float(batch["daily_drawdown"][i]),
                                                          "baseline_cagr": baseline.cagr, "baseline_max_drawdown": baseline.max_drawdown,
                                                          "double_improvement": bool(batch["cagr"][i] > baseline.cagr and batch["daily_drawdown"][i] > baseline.max_drawdown)})
        batch = batch_monthly_replay(inputs, scores, friction=0.001, daily_drawdown=True)
        baseline = replay_daily(inputs, np.full(scores.shape[1], 5.0), friction=0.001)
        for i, row in enumerate(pool):
            rows[row["candidate_id"]]["original_cost_001"] = {"cagr": float(batch["cagr"][i]), "max_drawdown": float(batch["daily_drawdown"][i]),
                                                             "baseline_cagr": baseline.cagr, "baseline_max_drawdown": baseline.max_drawdown,
                                                             "double_improvement": bool(batch["cagr"][i] > baseline.cagr and batch["daily_drawdown"][i] > baseline.max_drawdown)}
        result[case] = rows
    return result


def select_focus_reviews(records: dict, delays: dict, joint: dict, reference: dict) -> tuple[list[dict], dict]:
    ranking = rank_candidates(records[CASES[0]])
    by_case = {c: {r["candidate_id"]: r for r in rows} for c, rows in records.items()}
    focused_rows = [r for r in ranking if
                    all(by_case[c][r["candidate_id"]]["metrics"]["max_drawdown"] > reference[c]["metrics"]["max_drawdown"] + 1e-12 for c in CASES)
                    and by_case[CASES[2]][r["candidate_id"]]["metrics"]["cagr"] > reference[CASES[2]]["metrics"]["cagr"] + 1e-12
                    and all(not any(v is False for v in by_case[c][r["candidate_id"]]["checks"].values()) for c in CASES)
                    and all(delays[c][r["candidate_id"]]["double_improvement"] and joint[c][r["candidate_id"]]["original_cost_001"]["double_improvement"]
                            and all(v["double_improvement"] for v in joint[c][r["candidate_id"]]["joint"]) for c in CASES)]
    risk = sorted(focused_rows, key=lambda r: -min(by_case[c][r["candidate_id"]]["metrics"]["max_drawdown"] for c in CASES))[:1]
    native = sorted(focused_rows, key=lambda r: -by_case[CASES[2]][r["candidate_id"]]["metrics"]["cagr"])[:1]
    selected = [*ranking[:2], *focused_rows[:2], *risk, *native]
    unique = list({r["candidate_id"]: {"candidate_id": r["candidate_id"], "coefficients": r["coefficients"]} for r in selected}.values())
    return unique, {"focus_ids_in_common_order": [r["candidate_id"] for r in focused_rows], "risk_representative_ids": [r["candidate_id"] for r in risk],
                    "strict_native_representative_ids": [r["candidate_id"] for r in native], "comparisons_are_diagnostic_not_new_gates": True}


def structural_pool(profile: dict, references: list[dict]) -> list[dict]:
    unique: dict[tuple, dict] = {}

    def add(coefficients, family):
        coefficients = canonical(coefficients)
        token = signature(coefficients)
        if token not in unique:
            unique[token] = {"coefficients": coefficients, "families": []}
        if family not in unique[token]["families"]:
            unique[token]["families"].append(family)

    for template in profile["structural_templates"]:
        for keys in itertools.product(*template["slots"]):
            if len({k.split("::")[0] for k in keys}) != len(keys):
                continue
            for weights in template["weights"]:
                add(dict(zip(keys, weights, strict=True)), template["name"])
    for row in profile.get("fixed_controls", []):
        add(row, "fixed_control")
    for row in references:
        add(row["coefficients"], "frozen_reference")
    return [{"candidate_id": f"T{i + 1:04}", **row} for i, row in enumerate(unique.values())]


def select_structural_reviews(records: dict, delays: dict, joint: dict, reference: dict, profile: dict) -> tuple[list[dict], dict]:
    ranking = rank_candidates(records[CASES[0]])
    by_case = {c: {r["candidate_id"]: r for r in rows} for c, rows in records.items()}
    _, old = select_focus_reviews(records, delays, joint, reference)
    qualified = [r for r in ranking if all(not any(v is False for v in by_case[c][r["candidate_id"]]["checks"].values())
                                           and by_case[c][r["candidate_id"]]["smoothness"]["status"] == "passed"
                                           and delays[c][r["candidate_id"]]["double_improvement"]
                                           and joint[c][r["candidate_id"]]["original_cost_001"]["double_improvement"]
                                           and all(x["double_improvement"] for x in joint[c][r["candidate_id"]]["joint"]) for c in CASES)]
    focus = [r for r in qualified if r["candidate_id"] in old["focus_ids_in_common_order"]]
    material = [r for r in focus if by_case[CASES[2]][r["candidate_id"]]["metrics"]["cagr"] >= reference[CASES[2]]["metrics"]["cagr"] + profile["material_comparison"]["native_cagr_gain"]
                and by_case[CASES[2]][r["candidate_id"]]["metrics"]["max_drawdown"] >= reference[CASES[2]]["metrics"]["max_drawdown"] + profile["material_comparison"]["native_drawdown_improvement"]]
    risk = sorted(focus, key=lambda r: -min(by_case[c][r["candidate_id"]]["metrics"]["max_drawdown"] for c in CASES))[:1]
    native = sorted(focus, key=lambda r: -by_case[CASES[2]][r["candidate_id"]]["metrics"]["cagr"])[:1]
    qualified_native = sorted(qualified, key=lambda r: -by_case[CASES[2]][r["candidate_id"]]["metrics"]["cagr"])[:1]
    selected = [*ranking[:1], *material[:2], *focus[:2], *risk, *native, *qualified_native]
    chosen = list({r["candidate_id"]: {"candidate_id": r["candidate_id"], "coefficients": r["coefficients"]} for r in selected}.values())
    return chosen, {"focus_ids_in_common_order": [r["candidate_id"] for r in focus], "material_ids_in_common_order": [r["candidate_id"] for r in material],
                    "qualified_ids_in_common_order": [r["candidate_id"] for r in qualified], "risk_representative_ids": [r["candidate_id"] for r in risk],
                    "strict_native_representative_ids": [r["candidate_id"] for r in native], "qualified_native_representative_ids": [r["candidate_id"] for r in qualified_native],
                    "comparisons_are_diagnostic_not_new_gates": True}


def select_consensus_reviews(records: dict, delays: dict, joint: dict, references: dict, reference_delays: dict, reference_joint: dict, profile: dict) -> tuple[list[dict], dict]:
    ranking = rank_candidates(records[CASES[0]])
    by_case = {c: {r["candidate_id"]: r for r in rows} for c, rows in records.items()}
    nominal = references[profile["benchmarks"]["nominal"]]
    anchor = references[profile["benchmarks"]["anchor"]]
    pressure_id = profile["reference_prefix"] + profile["benchmarks"]["pressure"]
    nominal_id = profile["reference_prefix"] + profile["benchmarks"]["nominal"]
    strict = CASES[2]

    def pressure_beats(key, benchmark):
        return delays[strict][key]["cagr"] > reference_delays[strict][benchmark]["cagr"] + 1e-12 and all(
            x["cagr"] > y["cagr"] + 1e-12 for x, y in zip(joint[strict][key]["joint"], reference_joint[strict][benchmark]["joint"], strict=True))

    qualified = [r for r in ranking if all(not any(v is False for v in by_case[c][r["candidate_id"]]["checks"].values())
                                           and by_case[c][r["candidate_id"]]["smoothness"]["status"] == "passed"
                                           and delays[c][r["candidate_id"]]["double_improvement"]
                                           and joint[c][r["candidate_id"]]["original_cost_001"]["double_improvement"]
                                           and all(x["double_improvement"] for x in joint[c][r["candidate_id"]]["joint"]) for c in CASES)]
    eligible = [r for r in qualified if by_case[CASES[0]][r["candidate_id"]]["metrics"]["cagr"] > nominal[CASES[0]]["metrics"]["cagr"] + 1e-12
                and by_case[strict][r["candidate_id"]]["metrics"]["cagr"] > anchor[strict]["metrics"]["cagr"] + 1e-12
                and all(by_case[c][r["candidate_id"]]["metrics"]["max_drawdown"] > anchor[c]["metrics"]["max_drawdown"] + 1e-12 for c in CASES)]
    execution = [r for r in eligible if pressure_beats(r["candidate_id"], pressure_id)]
    preserve = [r for r in execution if by_case[strict][r["candidate_id"]]["metrics"]["cagr"] >= nominal[strict]["metrics"]["cagr"] - 1e-12
                and all(by_case[c][r["candidate_id"]]["metrics"]["max_drawdown"] >= nominal[c]["metrics"]["max_drawdown"] - 1e-12 for c in CASES)]
    recovery = [r for r in execution if r["metrics"]["cagr"] >= anchor[CASES[0]]["metrics"]["cagr"] - 1e-12]
    partial = [r for r in eligible if by_case[strict][r["candidate_id"]]["metrics"]["cagr"] >= nominal[strict]["metrics"]["cagr"] - 1e-12
               and pressure_beats(r["candidate_id"], nominal_id)]
    def worst_pressure(row):
        key = row["candidate_id"]
        return min(delays[strict][key]["cagr"], *[x["cagr"] for x in joint[strict][key]["joint"]])

    strongest_pressure = sorted(qualified, key=lambda r: -worst_pressure(r))[:1]
    risk = sorted(execution, key=lambda r: -min(by_case[c][r["candidate_id"]]["metrics"]["max_drawdown"] for c in CASES))[:1]
    picked = [*ranking[:1], *preserve[:2], *execution[:2], *recovery[:1], *partial[:1], *strongest_pressure, *risk]
    chosen = list({r["candidate_id"]: {"candidate_id": r["candidate_id"], "coefficients": r["coefficients"]} for r in picked}.values())
    return chosen, {"qualified_ids_in_common_order": [r["candidate_id"] for r in qualified], "execution_ids_in_common_order": [r["candidate_id"] for r in execution],
                    "preserve_ids_in_common_order": [r["candidate_id"] for r in preserve], "recovery_ids_in_common_order": [r["candidate_id"] for r in recovery],
                    "partial_ids_in_common_order": [r["candidate_id"] for r in partial], "strongest_pressure_ids": [r["candidate_id"] for r in strongest_pressure],
                    "risk_representative_ids": [r["candidate_id"] for r in risk], "comparisons_are_diagnostic_not_new_gates": True}


def select_defense_reviews(records: dict, delays: dict, joint: dict, references: dict, reference_delays: dict, reference_joint: dict, profile: dict) -> tuple[list[dict], dict]:
    """Predeclared asset comparisons; common ranking and qualification are unchanged."""
    ranking = rank_candidates(records[CASES[0]])
    by_case = {c: {r["candidate_id"]: r for r in rows} for c, rows in records.items()}
    anchor = references[profile["benchmarks"]["anchor"]]
    target = references[profile["benchmarks"]["target"]]
    risk_anchor = references[profile.get("risk_anchor", profile["benchmarks"]["anchor"])]
    anchor_id = profile["reference_prefix"] + profile.get("pressure_anchor", profile["benchmarks"]["anchor"])
    strict = CASES[2]

    def pressure_kept(key, loss=0.0):
        return delays[strict][key]["cagr"] >= reference_delays[strict][anchor_id]["cagr"] - loss - 1e-12 and all(
            x["cagr"] >= y["cagr"] - loss - 1e-12 for x, y in zip(joint[strict][key]["joint"], reference_joint[strict][anchor_id]["joint"], strict=True))

    qualified = [r for r in ranking if all(not any(v is False for v in by_case[c][r["candidate_id"]]["checks"].values())
                                           and by_case[c][r["candidate_id"]]["smoothness"]["status"] == "passed"
                                           and delays[c][r["candidate_id"]]["double_improvement"]
                                           and joint[c][r["candidate_id"]]["original_cost_001"]["double_improvement"]
                                           and all(x["double_improvement"] for x in joint[c][r["candidate_id"]]["joint"]) for c in CASES)]
    def risk_kept(row):
        if profile.get("risk_drawdown_strict", True):
            return all(by_case[c][row["candidate_id"]]["metrics"]["max_drawdown"] > risk_anchor[c]["metrics"]["max_drawdown"] + 1e-12 for c in CASES)
        return all(by_case[c][row["candidate_id"]]["metrics"]["max_drawdown"] >= risk_anchor[c]["metrics"]["max_drawdown"] - 1e-12 for c in CASES)

    risk = [r for r in qualified if risk_kept(r)]
    execution = [r for r in risk if r["metrics"]["cagr"] >= anchor[CASES[0]]["metrics"]["cagr"] - 1e-12
                 and by_case[strict][r["candidate_id"]]["metrics"]["cagr"] >= target[strict]["metrics"]["cagr"] - 1e-12 and pressure_kept(r["candidate_id"])]
    preserve = [r for r in execution if by_case[strict][r["candidate_id"]]["metrics"]["cagr"] >= anchor[strict]["metrics"]["cagr"] - 1e-12]
    reach = [r for r in preserve if all(by_case[c][r["candidate_id"]]["metrics"]["max_drawdown"] >= target[c]["metrics"]["max_drawdown"] - 1e-12 for c in CASES)]
    loss = profile["near_view_maximum_cagr_loss"]
    near = [r for r in risk if r["metrics"]["cagr"] >= anchor[CASES[0]]["metrics"]["cagr"] - loss - 1e-12
            and by_case[strict][r["candidate_id"]]["metrics"]["cagr"] >= target[strict]["metrics"]["cagr"] - 1e-12 and pressure_kept(r["candidate_id"], loss)]
    defensive = sorted(execution, key=lambda r: -min(by_case[c][r["candidate_id"]]["metrics"]["max_drawdown"] for c in CASES))[:1]
    boundary = sorted(risk, key=lambda r: -min(by_case[c][r["candidate_id"]]["metrics"]["max_drawdown"] for c in CASES))[:1]
    picked = [*ranking[:1], *reach[:2], *preserve[:2], *execution[:2], *near[:2], *defensive, *boundary]
    extra = {}
    if profile.get("review_partial_frontier", False):
        risk_first = risk[:1]
        pressure_risk = sorted(risk, key=lambda r: -min(delays[strict][r["candidate_id"]]["cagr"], *[x["cagr"] for x in joint[strict][r["candidate_id"]]["joint"]]))[:1]
        pressure_first = [r for r in qualified if r["metrics"]["cagr"] >= anchor[CASES[0]]["metrics"]["cagr"] - 1e-12 and pressure_kept(r["candidate_id"])][:1]
        picked.extend([*risk_first, *pressure_risk, *pressure_first])
        extra = {"risk_first_representative_ids": [r["candidate_id"] for r in risk_first], "pressure_risk_representative_ids": [r["candidate_id"] for r in pressure_risk],
                 "pressure_first_representative_ids": [r["candidate_id"] for r in pressure_first]}
    chosen = list({r["candidate_id"]: {"candidate_id": r["candidate_id"], "coefficients": r["coefficients"]} for r in picked}.values())
    return chosen, {"qualified_ids_in_common_order": [r["candidate_id"] for r in qualified], "risk_ids_in_common_order": [r["candidate_id"] for r in risk],
                    "execution_ids_in_common_order": [r["candidate_id"] for r in execution], "preserve_ids_in_common_order": [r["candidate_id"] for r in preserve],
                    "reach_ids_in_common_order": [r["candidate_id"] for r in reach], "near_ids_in_common_order": [r["candidate_id"] for r in near],
                    "defensive_representative_ids": [r["candidate_id"] for r in defensive], "boundary_representative_ids": [r["candidate_id"] for r in boundary],
                    "comparisons_are_diagnostic_not_new_gates": True, **extra}


def run_rotation(directory: Path, *, profile_path: Path | None = None) -> dict:
    directory = output_directory(directory)
    profile_path = profile_path or PROFILE
    profile = json.loads(profile_path.read_text())
    source_reg, data = read_frozen(ROOT / profile["frozen_source"])
    references = []
    bindings = {}
    reference_results = {}
    for item in profile["references"]:
        parent = ROOT / item["directory"]
        manifest = json.loads((parent / "evidence-manifest.json").read_text())
        for name, digest in manifest["files"].items():
            path = (parent / name).resolve()
            if not path.is_relative_to(parent.resolve()) or sha(path) != digest:
                raise ValueError("reference evidence fingerprint mismatch")
        bindings[item["directory"]] = sha(parent / "evidence-manifest.json")
        saved = json.loads((parent / (item["id"] + "-review.json")).read_text())
        if set(saved) != set(CASES) or any(r["standard_sha256"] != sha(STANDARD) for r in saved.values()):
            raise ValueError("reference common standard differs")
        reference_results[item["id"]] = saved
        references.append({"candidate_id": profile.get("reference_prefix", "REF-V4-") + item["id"], "coefficients": saved[CASES[0]]["coefficients"]})
    pool = structural_pool(profile, references) if "structural_templates" in profile else boundary_pool(profile, references)
    pool = [{**row, "candidate_id": f"{profile.get('candidate_prefix', 'C')}{i + 1:04}"} for i, row in enumerate(pool)]
    if len(pool) != profile["expected_unique_candidates"] or len(pool) > profile["maximum_unique_candidates"]:
        raise ValueError("registered finite pool differs")
    if any(len(row["coefficients"]) > profile.get("maximum_active_expressions", 4) for row in pool):
        raise ValueError("registered expression count exceeded")
    universe = set(next(iter(data.values()))[1])
    if any(not set(r["coefficients"]).issubset(universe) for r in pool):
        raise ValueError("unregistered factor expression")
    registration = {"registered_at": datetime.now(UTC).isoformat(), "profile": profile, "profile_sha256": sha(profile_path),
                    "standard_sha256": sha(STANDARD), "common_code": code_fingerprint(), "optimizer_sha256": sha(Path(__file__)),
                    "helpers": {name: sha(ROOT / "src/investment_assistant" / name) for name in ["dividend_boundary_search.py", "dividend_optimization.py", "bounded_dividend_research.py", "native_score_research.py"]},
                    "source_manifest_sha256": sha(ROOT / profile["frozen_source"] / "evidence-manifest.json"), "source_experiment_id": source_reg["experiment_id"],
                    "reference_manifest_sha256": bindings, "candidates": pool, "references": references, "evaluation_started": False}
    experiment_id = fingerprint(registration)
    write_json(directory / "preregistration.json", {"experiment_id": experiment_id, **registration})
    records = evaluate_pool(pool, data, experiment_id, directory, "coarse")
    progress(directory, status="running", stage="all_candidate_delay", candidates=len(pool))
    delays = delay_audit(pool, data)
    write_json(directory / "delay-audit.json", delays)
    if profile.get("review_mode") in ("c0471_refinement", "structural", "consensus", "defense"):
        joint = joint_delay_audit(pool, data, profile["joint_costs"])
        write_json(directory / "joint-pressure.json", joint)
        if profile["review_mode"] in ("consensus", "defense"):
            reference_delays = delay_audit(references, data)
            reference_joint = joint_delay_audit(references, data, profile["joint_costs"])
            write_json(directory / "reference-pressure.json", {"delay": reference_delays, "joint": reference_joint})
            selector = select_defense_reviews if profile["review_mode"] == "defense" else select_consensus_reviews
            chosen, comparisons = selector(records, delays, joint, reference_results, reference_delays, reference_joint, profile)
        elif profile["review_mode"] == "structural":
            chosen, comparisons = select_structural_reviews(records, delays, joint, reference_results[profile["comparison_reference"]], profile)
        else:
            chosen, comparisons = select_focus_reviews(records, delays, joint, reference_results[profile["comparison_reference"]])
    else:
        chosen, comparisons = select_reviews(records, delays, reference_results[profile["comparison_reference"]])
    if len(chosen) > profile["maximum_search_reviews"] or len(chosen) + len(references) > profile["maximum_total_reviews_including_references"]:
        raise ValueError("full review budget exceeded")
    write_json(directory / "review-registration.json", {"experiment_id": experiment_id, "candidates": chosen, "references": references, **comparisons, "diagnostics_started": False})
    for row in [*chosen, *references]:
        progress(directory, status="running", stage="full_review", candidate_id=row["candidate_id"])
        review_candidate(row, data, experiment_id, directory)
    summaries = {case: {"evaluations": len(rows), "economic_ranking": [r["candidate_id"] for r in rank_candidates(rows)],
                        "all_available_checks_true": sum(not any(v is False for v in r["checks"].values()) for r in rows),
                        "candidate_metrics_and_checks": [{k: r[k] for k in ["candidate_id", "coefficients", "checks", "metrics", "baseline", "neighbors", "classification", "smoothness"]} for r in rows]}
                 for case, rows in records.items()}
    report: dict = {"asset": "563020", "experiment_id": experiment_id, "status": "conditional_search_and_review_completed", "standard_id": "asset-score-evaluation-v1",
              "standard_sha256": sha(STANDARD), "unique_candidates": len(pool), "coarse_count": len(pool), "fine_count": 0, "additional_count": 0,
              "cases": summaries, "reviewed_candidates": [r["candidate_id"] for r in [*chosen, *references]], "comparison_diagnostics": comparisons,
              "formal_promotion": False, "writes_database": False}
    write_json(directory / "report.json", report)
    progress(directory, status="complete", unique_candidates=len(pool), total_case_evaluations=len(pool) * len(CASES), reviews=len(report["reviewed_candidates"]))
    write_json(directory / "evidence-manifest.json", {"experiment_id": experiment_id, "files": {str(p.relative_to(directory)): sha(p) for p in sorted(directory.rglob("*")) if p.is_file()}})
    return {k: v for k, v in report.items() if k != "cases"}
