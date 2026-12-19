"""Bounded next experiment over the unchanged shared score research kernel."""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime
from pathlib import Path

from .dividend_optimization import (
    CASES,
    canonical,
    evaluate_pool,
    extend_pool,
    focused,
    progress,
    read_frozen,
    review_candidate,
    signature,
)
from .native_score_research import sha
from .score_evaluation import ROOT, STANDARD, fingerprint, rank_candidates
from .score_experiments import code_fingerprint, output_directory
from .score_sources import write_json

PROFILE = ROOT / "research/contracts/assets/563020-boundary-v4.json"


def boundary_pool(profile: dict, references: list[dict]) -> list[dict]:
    unique: dict[tuple, dict] = {}
    for family in profile["coarse_families"]:
        for weights in itertools.product(*family.values()):
            coefficients = canonical(dict(zip(family, weights, strict=True)))
            if coefficients:
                unique[signature(coefficients)] = coefficients
    for row in references:
        unique[signature(row["coefficients"])] = canonical(row["coefficients"])
    return [{"candidate_id": f"B{i + 1:04}", "coefficients": coefficients} for i, coefficients in enumerate(unique.values())]


def select_seeds(rows: list[dict]) -> list[dict]:
    ranking = rank_candidates(rows)
    selected = [*ranking[:2], *[r for r in ranking if focused(r)][:2], *[r for r in ranking if r["active_expression_count"] <= 2][:2]]
    return list({r["candidate_id"]: r for r in selected}.values())


def second_technical_pool(seeds: list[dict], existing: list[dict], profile: dict) -> list[dict]:
    seen = {signature(row["coefficients"]) for row in existing}
    result: list[dict] = []
    for seed in seeds:
        config = seed["coefficients"]
        for key, weight in itertools.product(profile["second_technical"]["alternatives"], profile["second_technical"]["coefficients"]):
            if key in config:
                continue
            changed = dict(config)
            if len(changed) >= profile["maximum_active_expressions"]:
                removable = [k for k in changed if k.startswith(("dy_", "cn", "term_"))]
                if not removable:
                    continue
                del changed[min(removable, key=lambda k: (changed[k], k))]
            changed[key] = weight
            changed = canonical(changed)
            token = signature(changed)
            if token in seen:
                continue
            seen.add(token)
            result.append({"candidate_id": f"B{len(existing) + len(result) + 1:04}", "coefficients": changed})
    if len(result) > profile["second_technical"]["maximum_new_candidates"]:
        raise ValueError("second technical budget exceeded")
    return result


def verify_previous(directory: Path) -> dict:
    manifest = json.loads((directory / "evidence-manifest.json").read_text())
    for name, digest in manifest["files"].items():
        path = (directory / name).resolve()
        if not path.is_relative_to(directory.resolve()) or sha(path) != digest:
            raise ValueError("previous experiment fingerprint mismatch")
    report = json.loads((directory / "report.json").read_text())
    if report["standard_sha256"] != sha(STANDARD):
        raise ValueError("previous common standard differs")
    return report


def run_boundary(directory: Path) -> dict:
    directory = output_directory(directory)
    profile = json.loads(PROFILE.read_text())
    source, previous = ROOT / profile["frozen_source"], ROOT / profile["previous_experiment"]
    source_registration, data = read_frozen(source)
    previous_report = verify_previous(previous)
    references = []
    for key in profile["previous_reference_ids"]:
        saved = json.loads((previous / f"{key}-review.json").read_text())
        references.append({"candidate_id": "REF-V3-" + key, "coefficients": saved[CASES[0]]["coefficients"]})
    pool = boundary_pool(profile, references)
    if len(pool) != profile["expected_initial_unique_candidates"]:
        raise ValueError("registered initial count differs")
    registration = {"registered_at": datetime.now(UTC).isoformat(), "profile": profile, "profile_sha256": sha(PROFILE),
                    "standard_sha256": sha(STANDARD), "common_code": code_fingerprint(), "optimizer_sha256": sha(Path(__file__)),
                    "helpers": {name: sha(ROOT / "src/investment_assistant" / name) for name in ["dividend_optimization.py", "bounded_dividend_research.py", "native_score_research.py"]},
                    "source_manifest_sha256": sha(source / "evidence-manifest.json"), "source_experiment_id": source_registration["experiment_id"],
                    "previous_manifest_sha256": sha(previous / "evidence-manifest.json"), "previous_experiment_id": previous_report["experiment_id"],
                    "coarse_candidates": list(pool), "previous_references": references, "evaluation_started": False}
    experiment_id = fingerprint(registration)
    write_json(directory / "preregistration.json", {"experiment_id": experiment_id, **registration})
    progress(directory, status="running", stage="coarse", completed=0, stage_candidates=len(pool))
    records = evaluate_pool(pool, data, experiment_id, directory, "coarse")
    seeds = select_seeds(records[CASES[0]])
    fine = extend_pool(seeds, pool, profile, additional=False)
    for i, row in enumerate(fine):
        row["candidate_id"] = f"B{len(pool) + i + 1:04}"
    write_json(directory / "fine-registration.json", {"experiment_id": experiment_id, "seed_ids": [r["candidate_id"] for r in seeds], "candidates": fine, "evaluation_started": False,
                                                     "source_evidence_sha256": sha(directory / f"coarse-{CASES[0]}.json.gz")})
    if fine:
        extra = evaluate_pool(fine, data, experiment_id, directory, "fine")
        for case in CASES:
            records[case].extend(extra[case])
        pool.extend(fine)
    seeds = rank_candidates(records[CASES[0]])[:3]
    additions = second_technical_pool(seeds, pool, profile)
    write_json(directory / "additional-registration.json", {"experiment_id": experiment_id, "seed_ids": [r["candidate_id"] for r in seeds], "candidates": additions,
                                                           "rule": "predeclared second-technical addition/replacement", "evaluation_started": False})
    if additions:
        extra = evaluate_pool(additions, data, experiment_id, directory, "additional")
        for case in CASES:
            records[case].extend(extra[case])
        pool.extend(additions)
    if len(pool) > profile["maximum_unique_candidates"]:
        raise ValueError("total experiment budget exceeded")
    ranking = rank_candidates(records[CASES[0]])
    selected = [*ranking[:3], *[r for r in ranking if focused(r)][:2], *[r for r in ranking if r["active_expression_count"] <= 2][:2]]
    chosen = list({r["candidate_id"]: {"candidate_id": r["candidate_id"], "coefficients": r["coefficients"]} for r in selected}.values())
    write_json(directory / "review-registration.json", {"experiment_id": experiment_id, "candidates": chosen, "references": references, "diagnostics_started": False})
    for row in [*chosen, *references]:
        progress(directory, status="running", stage="full_review", candidate_id=row["candidate_id"])
        review_candidate(row, data, experiment_id, directory)
    summaries = {case: {"evaluations": len(rows), "economic_ranking": [r["candidate_id"] for r in rank_candidates(rows)],
                        "all_available_checks_true": sum(not any(v is False for v in r["checks"].values()) for r in rows),
                        "candidate_metrics_and_checks": [{k: r[k] for k in ["candidate_id", "coefficients", "checks", "metrics", "baseline", "neighbors", "classification", "smoothness"]} for r in rows]}
                 for case, rows in records.items()}
    report: dict = {"asset": "563020", "experiment_id": experiment_id, "status": "conditional_search_and_review_completed", "standard_id": "asset-score-evaluation-v1",
              "standard_sha256": sha(STANDARD), "unique_candidates": len(pool), "coarse_count": len(registration["coarse_candidates"]), "fine_count": len(fine),
              "additional_count": len(additions), "cases": summaries, "reviewed_candidates": [r["candidate_id"] for r in [*chosen, *references]],
              "formal_promotion": False, "writes_database": False}
    write_json(directory / "report.json", report)
    progress(directory, status="complete", unique_candidates=len(pool), total_case_evaluations=len(pool) * len(CASES), reviews=len(report["reviewed_candidates"]))
    write_json(directory / "evidence-manifest.json", {"experiment_id": experiment_id, "files": {str(p.relative_to(directory)): sha(p) for p in sorted(directory.rglob("*")) if p.is_file()}})
    return {k: v for k, v in report.items() if k != "cases"}
