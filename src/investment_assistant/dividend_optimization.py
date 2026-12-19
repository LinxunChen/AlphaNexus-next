"""Finite combination search and complete reports over frozen shared inputs."""

from __future__ import annotations

import gzip
import itertools
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from .bounded_dividend_research import segment_metrics
from .frozen_inputs import ResearchInputs
from .native_score_research import parity, sha
from .replay import replay_daily
from .score_evaluation import (
    ROOT,
    STANDARD,
    evaluate_candidate,
    fingerprint,
    rank_candidates,
    score_path,
    validate_inputs,
)
from .score_experiments import code_fingerprint, output_directory
from .score_research_diagnostics import quantitative_constraints
from .score_sources import write_json

PROFILE = ROOT / "research/contracts/assets/563020-combination-v3.json"
CASES = ("capped_proxy_39m", "native_returns_33m", "strict_native_21m")


def canonical(coefficients: dict) -> dict:
    return {k: float(v) for k, v in sorted(coefficients.items()) if v > 1e-12}


def signature(coefficients: dict) -> tuple:
    return tuple(canonical(coefficients).items())


def coarse_pool(profile: dict) -> list[dict]:
    grid = profile["coarse"]
    unique: dict[tuple, dict] = {}
    for dy, spread, tech in itertools.product(grid["dividend"], grid["spread"], grid["technical"]):
        for weights in itertools.product(grid["coefficient_levels"], repeat=3):
            coefficients = canonical(dict(zip((dy, spread, tech), weights, strict=True)))
            if coefficients:
                unique[signature(coefficients)] = coefficients
    return [{"candidate_id": f"O{i + 1:04}", "coefficients": coefficients} for i, coefficients in enumerate(unique.values())]


def focused(row: dict) -> bool:
    return "dy_percentile_10y::high" in row["coefficients"] and "ma250_deviation::low" in row["coefficients"] and any(k.startswith("spread_") for k in row["coefficients"])


def choose_seeds(rows: list[dict], profile: dict) -> list[dict]:
    ranking = rank_candidates(rows)
    chosen = [*ranking[:3], *[r for r in ranking if focused(r)][:3]]
    return list({r["candidate_id"]: r for r in chosen}.values())[:profile["fine"]["maximum_seeds"]]


def extend_pool(seeds: list[dict], existing: list[dict], profile: dict, *, additional: bool) -> list[dict]:
    seen = {signature(row["coefficients"]) for row in existing}
    result: list[dict] = []
    for seed in seeds:
        config = seed["coefficients"]
        proposals = []
        if additional:
            for key, value in itertools.product(profile["additional_factor"]["expressions"], profile["additional_factor"]["coefficients"]):
                if key not in config:
                    proposals.append({**config, key: value})
        else:
            lower, upper = profile["fine"]["coefficient_bounds"]
            for offsets in itertools.product(profile["fine"]["coefficient_offsets"], repeat=len(config)):
                changed = {k: round(value + offset, 12) for (k, value), offset in zip(config.items(), offsets, strict=True)}
                if all(lower <= v <= upper for v in changed.values()):
                    proposals.append(changed)
        for proposal in proposals:
            coefficients = canonical(proposal)
            token = signature(coefficients)
            if not coefficients or token in seen or len(coefficients) > profile["maximum_active_expressions"]:
                continue
            seen.add(token)
            result.append({"candidate_id": f"O{len(existing) + len(result) + 1:04}", "coefficients": coefficients})
    limit = profile["additional_factor" if additional else "fine"]["maximum_new_candidates"]
    if len(result) > limit:
        raise ValueError("adaptive-stage budget exceeded")
    return result


def read_frozen(source: Path) -> tuple[dict, dict]:
    """Read labels from hash-bound CSV, never unpickle old object date arrays."""
    source = source.resolve()
    if not source.is_relative_to(ROOT / "data/local-artifacts"):
        raise ValueError("frozen input must be in local research artifacts")
    manifest = json.loads((source / "evidence-manifest.json").read_text())
    for name, digest in manifest["files"].items():
        path = (source / name).resolve()
        if not path.is_relative_to(source) or sha(path) != digest:
            raise ValueError("frozen optimization input fingerprint mismatch")
    registration = json.loads((source / "preregistration.json").read_text())
    if registration["standard_sha256"] != sha(STANDARD) or registration["profile"]["proxy"]["maximum_months_including_price_warmup"] != 18:
        raise ValueError("source common standard or proxy cap differs")
    prices = pd.read_csv(source / "stitched-prices.csv.gz", usecols=["date", "price_subject"])
    if prices.date.min() != "2022-06-14" or not prices.loc[prices.date >= "2023-12-14", "price_subject"].astype(str).eq("563020").all():
        raise ValueError("proxy cap or post-listing subject mismatch")
    data = {}
    for case in CASES:
        path = source / case
        labels = pd.read_csv(path / "daily-nav.csv.gz", usecols=["date"])
        monthly = pd.read_csv(path / "monthly-scores.csv", usecols=["signal_date"])
        old = json.loads((path / "report.json").read_text())
        with np.load(path / "inputs.npz", allow_pickle=False) as saved:
            values = {key: saved[key].copy() for key in ("opens", "closes", "cash_daily_factor", "execution_indices", "month_end_indices", "factors", "current_scores")}
        inputs = ResearchInputs(dates=labels.date.to_numpy(dtype="U10"), decision_dates=monthly.signal_date.to_numpy(dtype="U10"),
                                market="CN", stages=tuple(tuple(s) for s in old["stages"]), **values)
        validate_inputs(inputs)
        daily = pd.read_csv(path / "daily-atoms.csv.gz", index_col="date", float_precision="round_trip")
        daily.index = pd.DatetimeIndex(daily.index)
        data[case] = (inputs, daily)
    return registration, data


def save_compressed(path: Path, value) -> None:
    with path.open("xb") as stream:
        stream.write(gzip.compress(json.dumps(value, ensure_ascii=False, allow_nan=False).encode(), mtime=0))


def progress(directory: Path, **values) -> None:
    (directory / "status.json").write_text(json.dumps({"updated_at": datetime.now(UTC).isoformat(), **values}, ensure_ascii=False, indent=2) + "\n")


def evaluate_pool(pool: list[dict], data: dict, experiment_id: str, directory: Path, stage: str) -> dict:
    outputs = {}
    for case, (inputs, daily) in data.items():
        atoms = {key: daily.reindex(pd.DatetimeIndex(inputs.decision_dates))[key].to_numpy() for key in daily}
        rows = []
        for index, row in enumerate(pool):
            score_daily = pd.Series(score_path(row["coefficients"], {k: daily[k] for k in row["coefficients"]}), index=daily.index)
            score_daily = score_daily.loc[(score_daily.index >= pd.Timestamp(str(inputs.decision_dates[0]))) & (score_daily.index <= pd.Timestamp(str(inputs.dates[-1])))]
            score_daily.index = score_daily.index.strftime("%Y-%m-%d")
            result = evaluate_candidate(inputs, row["coefficients"], atoms, universe=list(daily), aliases={},
                                        identity={"asset": "563020", "case_id": case, "candidate_id": row["candidate_id"], "experiment_id": experiment_id},
                                        daily_scores=score_daily, continuous_mapping=True, diagnostics=False)
            rows.append(result)
            if (index + 1) % 50 == 0:
                progress(directory, status="running", stage=stage, case=case, completed=index + 1, stage_candidates=len(pool))
        outputs[case] = rows
        save_compressed(directory / f"{stage}-{case}.json.gz", rows)
        progress(directory, status="running", stage=stage, case=case, completed=len(pool), stage_candidates=len(pool))
    return outputs


def review_candidate(row: dict, data: dict, experiment_id: str, directory: Path) -> dict:
    reviewed = {}
    for case, (inputs, daily) in data.items():
        atoms = {key: daily.reindex(pd.DatetimeIndex(inputs.decision_dates))[key].to_numpy() for key in daily}
        coefficients = row["coefficients"]
        daily_score = pd.Series(score_path(coefficients, {k: daily[k] for k in coefficients}), index=daily.index)
        daily_score = daily_score.loc[(daily_score.index >= pd.Timestamp(str(inputs.decision_dates[0]))) & (daily_score.index <= pd.Timestamp(str(inputs.dates[-1])))]
        daily_score.index = daily_score.index.strftime("%Y-%m-%d")
        scores = np.asarray(score_path(coefficients, atoms))
        candidate, baseline = replay_daily(inputs, scores), replay_daily(inputs, np.full(len(scores), 5.0))
        result = evaluate_candidate(inputs, coefficients, atoms, universe=list(daily), aliases={},
                                    identity={"asset": "563020", "case_id": case, "candidate_id": row["candidate_id"], "experiment_id": experiment_id},
                                    daily_scores=daily_score, continuous_mapping=True, diagnostics=True)
        detailed = quantitative_constraints(inputs, candidate, baseline)
        known = [v["worst_extra_drawdown"] for v in detailed["rolling"].values() if v["count"]]
        maximum = max([*known, *[v["extra_drawdown"] for v in detailed["stages"]]], default=0.0)
        np.testing.assert_allclose(maximum, result["window_guard"]["worst_extra_drawdown"], atol=1e-13)
        if result["metrics"]["worst_rolling_excess"] is not None:
            np.testing.assert_allclose(min(v["bottom_quarter_mean_excess"] for v in detailed["rolling"].values()), result["metrics"]["worst_rolling_excess"], atol=1e-13)
        result.update(total_return=float(candidate.daily_nav[-1] - 1), baseline_total_return=float(baseline.daily_nav[-1] - 1),
                      quantitative_constraints=detailed,
                      score_distribution={"minimum": float(scores.min()), "maximum": float(scores.max()), "mean": float(scores.mean()),
                                          "zero_months": int((scores == 0).sum()), "ten_months": int((scores == 10).sum()), "months": len(scores)},
                      segments={key: {"candidate": segment_metrics(inputs, candidate, a, b), "baseline": segment_metrics(inputs, baseline, a, b)}
                                for key, a, b in [("proxy", "2023-07-03", "2023-12-13"), ("conversion", "2023-12-14", "2023-12-14"), ("native", "2023-12-15", "2026-09-30")]},
                      batch_reference_parity=parity(inputs, np.stack([np.full(len(scores), 5.0), scores])), historical_pit="unverified",
                      independent_evidence="unverified", formal_promotion=False)
        reviewed[case] = result
        pd.DataFrame({"date": inputs.dates, "candidate_nav": candidate.daily_nav, "baseline_nav": baseline.daily_nav,
                      "candidate_weight": candidate.daily_weight}).to_csv(directory / f"{row['candidate_id']}-{case}-daily.csv.gz", index=False)
    write_json(directory / f"{row['candidate_id']}-review.json", reviewed)
    return reviewed


def run_optimization(source: Path, directory: Path) -> dict:
    directory = output_directory(directory)
    profile = json.loads(PROFILE.read_text())
    source_registration, data = read_frozen(source)
    pool = coarse_pool(profile)
    if len(pool) != profile["coarse"]["expected_unique_candidates"]:
        raise ValueError("coarse budget mismatch")
    registration = {"registered_at": datetime.now(UTC).isoformat(), "profile": profile, "profile_sha256": sha(PROFILE),
                    "standard_sha256": sha(STANDARD), "common_code": code_fingerprint(), "optimizer_sha256": sha(Path(__file__)),
                    "helpers": {name: sha(ROOT / "src/investment_assistant" / name) for name in ["bounded_dividend_research.py", "native_score_research.py"]},
                    "source_manifest_sha256": sha(source / "evidence-manifest.json"), "source_experiment_id": source_registration["experiment_id"],
                    "coarse_candidates": list(pool), "adaptive_rules_frozen": True, "evaluation_started": False}
    experiment_id = fingerprint(registration)
    write_json(directory / "preregistration.json", {"experiment_id": experiment_id, **registration})
    progress(directory, status="running", stage="coarse", completed=0, stage_candidates=len(pool))
    records = evaluate_pool(pool, data, experiment_id, directory, "coarse")
    seeds = choose_seeds(records[CASES[0]], profile)
    fine = extend_pool(seeds, pool, profile, additional=False)
    write_json(directory / "fine-registration.json", {"experiment_id": experiment_id, "seed_ids": [r["candidate_id"] for r in seeds], "candidates": fine, "coarse_evidence_sha256": sha(directory / f"coarse-{CASES[0]}.json.gz"), "evaluation_started": False})
    if fine:
        extra = evaluate_pool(fine, data, experiment_id, directory, "fine")
        for case in CASES:
            records[case].extend(extra[case])
        pool.extend(fine)
    seeds = rank_candidates(records[CASES[0]])[:3]
    additions = extend_pool(seeds, pool, profile, additional=True)
    write_json(directory / "additional-registration.json", {"experiment_id": experiment_id, "seed_ids": [r["candidate_id"] for r in seeds], "candidates": additions, "evaluation_started": False})
    if additions:
        extra = evaluate_pool(additions, data, experiment_id, directory, "additional")
        for case in CASES:
            records[case].extend(extra[case])
        pool.extend(additions)
    if len(pool) > profile["maximum_unique_search_candidates"]:
        raise ValueError("total budget exceeded")
    ranking = rank_candidates(records[CASES[0]])
    picked = [*ranking[:3], *[r for r in ranking if focused(r)][:3], *[r for r in ranking if r["active_expression_count"] <= 2][:1]]
    chosen = list({r["candidate_id"]: {"candidate_id": r["candidate_id"], "coefficients": r["coefficients"]} for r in picked}.values())
    references = [{"candidate_id": "REF-F034", "coefficients": {"ma250_deviation::low": 1.0}},
                  {"candidate_id": "REF-F067", "coefficients": {"ma250_deviation::low": 1.0, "dy_absolute::high": 0.5, "spread_absolute::high": 0.5}},
                  {"candidate_id": "REF-F069", "coefficients": {"ma250_deviation::low": 1.0, "dy_percentile_10y::high": 0.5, "spread_absolute::high": 0.5}}]
    write_json(directory / "review-registration.json", {"experiment_id": experiment_id, "review_candidates": chosen, "frozen_references": references, "diagnostics_started": False})
    reviews = {}
    for row in [*chosen, *references]:
        progress(directory, status="running", stage="full_review", candidate_id=row["candidate_id"])
        reviews[row["candidate_id"]] = review_candidate(row, data, experiment_id, directory)
    summaries = {}
    for case, rows in records.items():
        summaries[case] = {"evaluations": len(rows), "economic_ranking": [r["candidate_id"] for r in rank_candidates(rows)],
                           "all_available_checks_true": sum(not any(v is False for v in r["checks"].values()) for r in rows),
                           "candidate_metrics_and_checks": [{k: r[k] for k in ["candidate_id", "coefficients", "checks", "metrics", "baseline", "neighbors", "classification", "smoothness"]} for r in rows]}
    result = {"asset": "563020", "experiment_id": experiment_id, "status": "conditional_search_and_review_completed", "standard_id": "asset-score-evaluation-v1",
              "standard_sha256": sha(STANDARD), "unique_candidates": len(pool), "coarse_count": len(registration["coarse_candidates"]),
              "fine_count": len(fine), "additional_count": len(additions), "cases": summaries, "reviewed_candidates": list(reviews),
              "formal_promotion": False, "writes_database": False}
    write_json(directory / "report.json", result)
    progress(directory, status="complete", unique_candidates=len(pool), total_case_evaluations=len(pool) * len(CASES), reviews=len(reviews))
    write_json(directory / "evidence-manifest.json", {"experiment_id": experiment_id, "files": {str(p.relative_to(directory)): sha(p) for p in sorted(directory.rglob("*")) if p.is_file()}})
    return {k: v for k, v in result.items() if k != "cases"}
