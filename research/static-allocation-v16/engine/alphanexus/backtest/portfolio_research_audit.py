"""Independent certification for completed portfolio research artifacts.

The research result is intentionally immutable.  A certification is a
separate, reproducible statement about calculation parity, semantic input
equivalence, search convergence, robustness evidence and publication assets.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from alphanexus.backtest.portfolio_research import (
    PortfolioResearchContractError,
    _filter_static_input_window,
    _load_input_snapshot,
    _strategy_for_validated_spec,
    load_canonical_portfolio_inputs,
    load_research_spec,
    validate_research_spec,
)
from alphanexus.backtest.portfolio_strategy import (
    portfolio_config_hash,
    prepare_portfolio_market_inputs,
)
from alphanexus.backtest.static_allocation_batch import BatchInputs, batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import (
    allocation_from_cells,
    cells_from_formal_core_strategy,
    fingerprint,
)
from alphanexus.backtest.static_allocation_v9 import replay_record, scalar_parity
from alphanexus.backtest.static_allocation_v10 import (
    downside_capture_ratio,
    parameter_block_levels,
    severe_drawdown_mean,
)
from alphanexus.backtest.static_allocation_v10_research import _full_review
from alphanexus.backtest.static_allocation_v12_research import _neighbour_rate
from alphanexus.backtest.static_allocation_v13 import candidate_tier
from alphanexus.backtest.static_allocation_v13_research import (
    _allocation_identity,
    _cells_from_indices,
    _file_sha256,
)
from alphanexus.backtest.static_allocation_v14 import V14_PROTOCOL, monthly_3_30_policy
from alphanexus.config import PORTFOLIO_STRATEGIES_CONFIG_PATH, load_json_config

_VOLATILE_INPUT_COLUMNS = frozenset({"source_timestamp", "updated_at"})
_DATE_COLUMNS = ("trade_date", "observation_date", "release_date")
_KEY_COLUMNS = ("market", "symbol", "series_key", *_DATE_COLUMNS)
_IMPACT_EQUIVALENCE_THRESHOLDS = {
    "annualized_return": 0.0001,
    "max_drawdown": 0.0001,
    "sharpe_ratio": 0.002,
    "annualized_turnover_subsequent": 0.0001,
}


def _atomic_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _semantic_frame_records(frame: pd.DataFrame, *, end_date: str) -> list[dict[str, object]]:
    """Return values that can affect a replay, excluding fetch bookkeeping.

    The frozen JSON snapshot round-trips IEEE floats through text.  Rounding
    to ten decimals removes representation noise while remaining far below
    any price precision used by the execution engine.
    """
    normalized = frame.copy()
    cutoff = pd.Timestamp(end_date)
    effective_date = next(
        (name for name in ("release_date", "trade_date", "observation_date") if name in normalized), None
    )
    if effective_date is not None:
        normalized = normalized[pd.to_datetime(normalized[effective_date], errors="coerce") <= cutoff]
    normalized = normalized.drop(
        columns=[name for name in _VOLATILE_INPUT_COLUMNS if name in normalized], errors="ignore"
    )
    for name in normalized.columns:
        if name in _DATE_COLUMNS:
            normalized[name] = pd.to_datetime(normalized[name], errors="coerce").dt.strftime("%Y-%m-%d")
        elif pd.api.types.is_float_dtype(normalized[name]):
            normalized[name] = normalized[name].round(10)
    keys = [name for name in _KEY_COLUMNS if name in normalized]
    if keys:
        normalized = normalized.sort_values(keys)
    normalized = normalized.reset_index(drop=True).astype(object)
    normalized = normalized.where(pd.notna(normalized), None)
    return normalized.to_dict("records")


def semantic_input_hash(inputs: Mapping[str, object], *, end_date: str) -> str:
    payload = {
        "bars": _semantic_frame_records(inputs["bars"], end_date=end_date),
        "macro": _semantic_frame_records(inputs["macro"], end_date=end_date),
        "calendars": {
            str(market): _semantic_frame_records(frame, end_date=end_date)
            for market, frame in sorted(dict(inputs["calendars"]).items())
        },
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _through_cutoff(inputs: Mapping[str, object], *, end_date: str) -> dict[str, object]:
    cutoff = pd.Timestamp(end_date)
    result = dict(inputs)
    for name in ("bars", "macro"):
        frame = inputs[name].copy()
        effective_date = next(
            column for column in ("release_date", "trade_date", "observation_date") if column in frame
        )
        result[name] = frame[pd.to_datetime(frame[effective_date], errors="coerce") <= cutoff].copy()
    result["calendars"] = {
        market: frame[pd.to_datetime(frame["trade_date"], errors="coerce") <= cutoff].copy()
        for market, frame in dict(inputs["calendars"]).items()
    }
    return result


def _semantic_change_summary(
    frozen: Mapping[str, object], current: Mapping[str, object], *, end_date: str
) -> dict[str, object]:
    def compare(left: pd.DataFrame, right: pd.DataFrame) -> dict[str, object]:
        left_records = _semantic_frame_records(left, end_date=end_date)
        right_records = _semantic_frame_records(right, end_date=end_date)

        def keyed(records: list[dict[str, object]]) -> dict[str, str]:
            payload: dict[str, str] = {}
            for record in records:
                key = tuple(record.get(column) for column in _KEY_COLUMNS if column in record)
                payload[json.dumps(key, ensure_ascii=False)] = json.dumps(
                    record, ensure_ascii=False, sort_keys=True, allow_nan=False
                )
            return payload

        left_map, right_map = keyed(left_records), keyed(right_records)
        common = left_map.keys() & right_map.keys()
        changed = sorted(key for key in common if left_map[key] != right_map[key])
        added = sorted(right_map.keys() - left_map.keys())
        removed = sorted(left_map.keys() - right_map.keys())
        return {
            "frozen_rows": len(left_records),
            "current_rows": len(right_records),
            "added_rows": len(added),
            "removed_rows": len(removed),
            "changed_rows": len(changed),
            "changed_key_examples": [json.loads(key) for key in [*added, *removed, *changed][:10]],
        }

    calendars = {
        market: compare(dict(frozen["calendars"])[market], dict(current["calendars"])[market])
        for market in sorted(dict(frozen["calendars"]))
    }
    return {
        "bars": compare(frozen["bars"], current["bars"]),
        "macro": compare(frozen["macro"], current["macro"]),
        "calendars": calendars,
    }


def _stage_audit(directory: Path, result: Mapping[str, object]) -> dict[str, object]:
    search = dict(result["search"])
    representatives = list(result.get("representatives", []))
    representative_identities = {
        _allocation_identity(item["allocation"]): str(item["style"]) for item in representatives
    }
    historical_identities = {
        _allocation_identity(item["allocation"])
        for item in representatives
        if item.get("historical_source")
    }
    origins: dict[str, str | None] = {
        identity: "historical" if identity in historical_identities else None
        for identity in representative_identities
    }
    stages = ["pilot", "coarse", "global"] + [
        f"refine-{index + 1}" for index, _ in enumerate(search.get("refinement_statistics", []))
    ]
    cumulative = {"annualized_return": -math.inf, "max_drawdown": -math.inf, "sharpe_ratio": -math.inf}
    snapshots: list[dict[str, object]] = []
    errors: list[str] = []
    for stage in stages:
        stage_dir = directory / f"screening-{stage}"
        manifest_path = stage_dir / "stage-manifest.json"
        if not manifest_path.exists():
            errors.append(f"{stage} 缺少 stage-manifest.json")
            continue
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("status") != "complete":
            errors.append(f"{stage} 未完成")
            continue
        stage_best = {key: -math.inf for key in cumulative}
        rows = 0
        for entry in dict(manifest.get("shards", {})).values():
            path = stage_dir / str(entry.get("path", ""))
            if not path.exists() or _file_sha256(path) != entry.get("sha256"):
                errors.append(f"{stage} 分片缺失或哈希不一致：{path.name}")
                break
            with np.load(path, allow_pickle=False) as shard:
                if result.get("research_version") == "V16":
                    required = {
                        "robust_full_return_delta",
                        "robust_rolling_return_delta",
                        "robust_full_drawdown_delta",
                        "robust_rolling_drawdown_delta",
                        "robust_full_sharpe_delta",
                        "robust_rolling_sharpe_delta",
                        "fx_stress_passed",
                    }
                    missing = sorted(required.difference(shard.files))
                    if missing:
                        errors.append(f"{stage} 分片缺少 V16 字段：{', '.join(missing)}")
                identities = [value.decode("ascii") for value in shard["identity"]]
                rows += len(identities)
                for identity in representative_identities:
                    if origins[identity] is None and identity in identities:
                        origins[identity] = stage
                stage_best["annualized_return"] = max(
                    stage_best["annualized_return"], float(np.max(shard["annualized_return"]))
                )
                stage_best["max_drawdown"] = max(stage_best["max_drawdown"], float(np.max(shard["max_drawdown"])))
                stage_best["sharpe_ratio"] = max(stage_best["sharpe_ratio"], float(np.nanmax(shard["sharpe_ratio"])))
        recorded_rows = int(manifest.get("unique_replays", -1))
        if rows != recorded_rows:
            errors.append(f"{stage} 分片实际 {rows} 行，与台账 {recorded_rows} 行不一致")
        resume_rows = dict(manifest.get("resume_summary", {})).get("rows")
        if resume_rows is not None and int(resume_rows) != rows:
            errors.append(f"{stage} 恢复摘要 {int(resume_rows)} 行，与分片实际 {rows} 行不一致")
        admitted = dict(manifest.get("admitted_by_support", {}))
        if admitted and sum(int(value) for value in admitted.values()) != rows:
            errors.append(f"{stage} 结构配额合计与分片实际行数不一致")
        for key in cumulative:
            cumulative[key] = max(cumulative[key], stage_best[key])
        snapshots.append({"stage": stage, "rows": rows, "stage_best": stage_best, "cumulative_best": dict(cumulative)})

    refinements = [item for item in snapshots if str(item["stage"]).startswith("refine-")]
    if len(refinements) >= 2:
        prior, final = refinements[-2]["cumulative_best"], refinements[-1]["cumulative_best"]
        improvements = {key: max(0.0, float(final[key]) - float(prior[key])) for key in cumulative}
    else:
        improvements = {key: math.inf for key in cumulative}
    last_stage = stages[-1] if stages else None
    representative_stability = bool(origins) and all(
        origin is not None and origin != last_stage for origin in origins.values()
    )
    balanced_origins = [
        origins[identity]
        for identity, style in representative_identities.items()
        if "全局均衡型" in style
    ]
    balanced_stability = bool(balanced_origins) and all(
        origin is not None and origin != last_stage for origin in balanced_origins
    )
    thresholds = {
        "annualized_return": 0.0002,
        "max_drawdown": 0.0005,
        "sharpe_ratio": 0.002,
    }
    metric_stability = all(improvements[key] <= thresholds[key] + 1e-12 for key in thresholds)
    quota_complete = bool(dict(search.get("stage_statistics", {})).get("global_stratified", {}).get("quota_complete"))
    version_stability = balanced_stability if result.get("research_version") == "V16" else representative_stability
    return {
        "passed": not errors and quota_complete and version_stability and metric_stability,
        "stage_artifacts_complete": not errors,
        "errors": errors,
        "global_structure_quota_complete": quota_complete,
        "representative_origins": {representative_identities[identity]: origin for identity, origin in origins.items()},
        "final_representatives_predate_last_refinement": representative_stability,
        "balanced_representatives_predate_last_refinement": balanced_stability,
        "final_round_cumulative_improvements": improvements,
        "convergence_thresholds": thresholds,
        "metric_convergence_passed": metric_stability,
        "stage_snapshots": snapshots,
    }


def _pbo_from_block_scores(scores: np.ndarray) -> dict[str, object]:
    if scores.ndim != 2 or scores.shape[0] < 2 or scores.shape[1] < 4 or scores.shape[1] % 2:
        return {"status": "not_identifiable", "reason": "候选或时间分块不足"}
    blocks = scores.shape[1]
    half = blocks // 2
    percentiles: list[float] = []
    logits: list[float] = []
    all_blocks = set(range(blocks))
    # Each direction selects its own training winner. Complementary directions
    # are not equivalent, even though they use the same two sets of blocks.
    for selected in itertools.combinations(range(blocks), half):
        other = sorted(all_blocks.difference(selected))
        in_sample = scores[:, selected].mean(axis=1)
        winner = int(np.argmax(in_sample))
        out_sample = scores[:, other].mean(axis=1)
        percentile = float(np.count_nonzero(out_sample <= out_sample[winner])) / float(len(out_sample))
        percentile = min(max(percentile, 1e-12), 1 - 1e-12)
        percentiles.append(percentile)
        logits.append(math.log(percentile / (1 - percentile)))
    return {
        "status": "diagnostic_only",
        "method": "CSCV mean log-return rank",
        "method_version": 2,
        "scope": "pilot_candidates_mean_log_return_not_full_selection_pipeline",
        "candidate_count": int(scores.shape[0]),
        "time_blocks": blocks,
        "split_count": len(percentiles),
        "pbo": float(np.mean(np.asarray(logits) <= 0.0)),
        "median_out_of_sample_percentile": float(np.median(percentiles)),
        "hard_gate": False,
        "future_probability": False,
    }


def _pilot_pbo(
    *,
    directory: Path,
    inputs: BatchInputs,
    baseline_cells: dict[str, float],
    core_weight: float,
    fixed_satellite_gold: float,
    protocol: Mapping[str, Any] = V14_PROTOCOL,
) -> dict[str, object]:
    cache_path = directory / "audit-pbo-block-scores.npz"
    manifest_path = directory / "screening-pilot" / "stage-manifest.json"
    cache_key = fingerprint(
        {
            "pilot_manifest_sha256": _file_sha256(manifest_path),
            "policy": monthly_3_30_policy(core_weight).as_dict(),
            "method": "cscv-12-block-mean-log-return-v1",
        }
    )
    if cache_path.exists():
        with np.load(cache_path, allow_pickle=False) as cached:
            if str(cached["cache_key"].item()) == cache_key:
                result = _pbo_from_block_scores(cached["scores"])
                return {**result, "cache": str(cache_path), "cache_sha256": _file_sha256(cache_path)}

    gold_max = math.floor((protocol["max_total_gold_weight"] - fixed_satellite_gold) / core_weight * 100 + 1e-12)
    levels = parameter_block_levels(
        baseline_cells,
        cash_min=30,
        cash_max=55,
        gold_min=0,
        gold_max=gold_max,
        internal_step_pp=protocol["fine_internal_step_pp"],
    )
    policy = monthly_3_30_policy(core_weight)
    block_scores: list[np.ndarray] = []
    for path in sorted((directory / "screening-pilot").glob("[0-9]*.npz")):
        with np.load(path, allow_pickle=False) as shard:
            indices = [tuple(int(value) for value in row) for row in shard["indices"]]
        allocations = [allocation_from_cells(_cells_from_indices(baseline_cells, levels, index)) for index in indices]
        replay = replay_batch(inputs, allocations, policy)
        log_returns = np.diff(np.log(replay["navs"]), axis=1)
        pieces = np.array_split(np.arange(log_returns.shape[1]), 12)
        block_scores.append(np.column_stack([log_returns[:, piece].mean(axis=1) for piece in pieces]))
    scores = np.vstack(block_scores).astype(np.float32)
    temporary = cache_path.with_suffix(".npz.tmp")
    with temporary.open("wb") as handle:
        np.savez_compressed(handle, scores=scores, cache_key=np.asarray(cache_key))
    temporary.replace(cache_path)
    result = _pbo_from_block_scores(scores)
    return {**result, "cache": str(cache_path), "cache_sha256": _file_sha256(cache_path)}


def _review_payload(
    inputs: BatchInputs,
    cells: dict[str, float],
    baseline: dict[str, object],
    baseline_cells: dict[str, float],
    *,
    policy: object,
    core_weight: float,
    fixed_satellite_gold_weight: float,
    protocol: Mapping[str, Any] = V14_PROTOCOL,
    classifier: Any = candidate_tier,
    review_enricher: Any | None = None,
) -> dict[str, object]:
    """Re-run every published V14 gate and retain the individual outcomes."""
    row, replay = replay_record(inputs, cells, policy)
    reviewed = _full_review(
        inputs,
        row,
        baseline_cells,
        protocol=protocol,
        include_policy_comparison=False,
        bootstrap_draws=0,
        policy_override=policy,
        baseline_policy=policy,
    )
    reviewed = _neighbour_rate(reviewed, core_weight=core_weight, protocol=protocol)
    if review_enricher is not None:
        reviewed = review_enricher(
            reviewed=reviewed,
            inputs=inputs,
            baseline=baseline,
            baseline_cells=baseline_cells,
            policy=policy,
            protocol=protocol,
        )
    classification = classifier(
        reviewed,
        baseline,
        core_weight=core_weight,
        fixed_satellite_gold_weight=fixed_satellite_gold_weight,
        protocol=protocol,
    )
    review = reviewed["review"]
    stress = [
        {
            "pressure": item["pressure"],
            "rate_cut": item["rate_cut"],
            "passed": item["passed"],
            "risk_checks": item["checks"]["checks"],
            "not_both_worse": item["not_both_worse"],
        }
        for item in review["stress"]
    ]
    baseline_replay = replay_record(inputs, baseline_cells, policy)[1]
    return {
        "parameters": cells,
        "summary": reviewed["summary"],
        "severe_drawdown_mean": float(severe_drawdown_mean(replay["navs"])[0]),
        "downside_capture_ratio": float(
            downside_capture_ratio(replay["navs"], baseline_replay["navs"][0], inputs.dates)[0]
        ),
        "configuration_checks": classification["configuration_checks"],
        **({"diversified": classification["diversified"]} if "diversified" in classification else {}),
        **({"concentration": classification["concentration"]} if "concentration" in classification else {}),
        **({"robust_selection": reviewed["robust_selection"]} if "robust_selection" in reviewed else {}),
        **({"fx_stress_passed": classification["fx_stress_passed"]} if "fx_stress_passed" in classification else {}),
        "risk_checks": review["risk"]["checks"],
        "bad_years": review["risk"]["bad_years"],
        "real_common_passed": review["real_common_passed"],
        "stress_checks": stress,
        "drawdown_safety": classification["drawdown_safety"],
        "valid_neighbour_count": review["valid_neighbour_count"],
        "neighbour_pass_rate": review["neighbour_pass_rate"],
        "hard_robustness_passed": classification["hard_robustness_passed"],
        "strong_recommendation_passed": classification["strong_recommendation_passed"],
        "tier": classification["tier"],
    }


def _additional_candidate_diagnostics(
    inputs: BatchInputs,
    result: Mapping[str, object],
    strategy: Mapping[str, object],
    *,
    core_weight: float,
    fixed_satellite_gold_weight: float,
    protocol: Mapping[str, Any] = V14_PROTOCOL,
    classifier: Any = candidate_tier,
    review_enricher: Any | None = None,
    concentration_parameters: list[tuple[str, dict[str, float]]] | None = None,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    baseline_cells = cells_from_formal_core_strategy(strategy)
    policy = monthly_3_30_policy(core_weight)
    baseline, baseline_replay = replay_record(inputs, baseline_cells, policy)
    baseline["allocation"] = allocation_from_cells(baseline_cells)
    baseline["severe_drawdown_mean"] = float(severe_drawdown_mean(baseline_replay["navs"])[0])
    baseline["downside_capture_ratio"] = 100.0

    history = []
    for item in dict(result["historical_compatibility"])["anchors"]:
        checked = _review_payload(
            inputs,
            dict(item["parameters"]),
            baseline,
            baseline_cells,
            policy=policy,
            core_weight=core_weight,
            fixed_satellite_gold_weight=fixed_satellite_gold_weight,
            protocol=protocol,
            classifier=classifier,
            review_enricher=review_enricher,
        )
        history.append({"label": item["label"], **checked})

    concentration = []
    if concentration_parameters is None:
        primary = next(item for item in result["representatives"] if "全局均衡型" in str(item["style"]))
        concentration_parameters = []
        for label, weights in (
            ("当前均衡型：VOO／QQQ／BRK-B 15%／70%／15%", (0.15, 0.70, 0.15)),
            ("进一步集中：15%／85%／0%", (0.15, 0.85, 0.0)),
            ("全部集中到 QQQ：0%／100%／0%", (0.0, 1.0, 0.0)),
        ):
            cells = dict(primary["parameters"])
            cells.update(dict(zip(("O2", "O4", "O6"), weights, strict=True)))
            concentration_parameters.append((label, cells))
    for label, cells in concentration_parameters:
        checked = _review_payload(
            inputs,
            cells,
            baseline,
            baseline_cells,
            policy=policy,
            core_weight=core_weight,
            fixed_satellite_gold_weight=fixed_satellite_gold_weight,
            protocol=protocol,
            classifier=classifier,
            review_enricher=review_enricher,
        )
        concentration.append({"label": label, **checked})
    return history, concentration


def _a500_bucket_screening_rows(
    *,
    directory: Path,
    result: Mapping[str, object],
    baseline_cells: dict[str, float],
    policy: object,
    core_weight: float,
    fixed_satellite_gold_weight: float,
    protocol: Mapping[str, Any],
    bucket_shares: tuple[float, ...],
    limit_per_bucket: int = 16,
) -> dict[float, list[dict[str, Any]]]:
    """Rank complete frozen-search rows inside each requested A500 bucket."""
    from alphanexus.backtest.static_allocation_v13_research import _load_npz
    from alphanexus.backtest.static_allocation_v16 import (
        ROBUST_KEYS,
        _materializer,
        _pareto_indices,
    )

    gold_max = math.floor(
        (float(protocol["max_total_gold_weight"]) - fixed_satellite_gold_weight) / core_weight * 100 + 1e-12
    )
    coarse_levels = parameter_block_levels(
        baseline_cells,
        cash_min=30,
        cash_max=55,
        gold_min=0,
        gold_max=gold_max,
        internal_step_pp=int(protocol["coarse_internal_step_pp"]),
    )
    fine_levels = parameter_block_levels(
        baseline_cells,
        cash_min=30,
        cash_max=55,
        gold_min=0,
        gold_max=gold_max,
        internal_step_pp=int(protocol["fine_internal_step_pp"]),
    )
    stages = [
        ("pilot", fine_levels),
        ("coarse", coarse_levels),
        ("global", fine_levels),
        *[
            (f"refine-{index + 1}", fine_levels)
            for index, _ in enumerate(dict(result["search"]).get("refinement_statistics", []))
        ],
    ]
    shards: list[tuple[Path, list[list[dict[str, float]]], int]] = []
    arrays: dict[str, list[np.ndarray]] = {
        key: [] for key in (*ROBUST_KEYS, "turnover", "identity", "eligible", "usd", "a500")
    }
    total = 0
    for stage, levels in stages:
        usd_by_level = np.asarray([float(choice["D52"]) for choice in levels[2]], dtype=float)
        a500_by_level = np.asarray([float(choice["O10"]) for choice in levels[4]], dtype=float)
        manifest_path = directory / f"screening-{stage}" / "stage-manifest.json"
        if not manifest_path.exists():
            raise ValueError(f"A500诊断缺少冻结搜索台账：{manifest_path}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("status") != "complete":
            raise ValueError(f"A500诊断发现未完成的冻结搜索阶段：{stage}")
        for entry in dict(manifest.get("shards", {})).values():
            path = manifest_path.parent / str(entry.get("path", ""))
            if not path.exists() or _file_sha256(path) != entry.get("sha256"):
                raise ValueError(f"A500诊断发现冻结搜索分片缺失或哈希不一致：{path}")
            payload = _load_npz(path)
            required = {*(f"robust_{key}" for key in ROBUST_KEYS), "fx_stress_passed", "risk_passed"}
            missing = sorted(required.difference(payload))
            if missing:
                raise ValueError(f"A500诊断分片缺少字段：{path.name}：{', '.join(missing)}")
            count = len(payload["identity"])
            if not count:
                continue
            shards.append((path, levels, total))
            total += count
            for key in ROBUST_KEYS:
                arrays[key].append(payload[f"robust_{key}"].astype(float))
            arrays["turnover"].append(payload["turnover"].astype(float))
            arrays["identity"].append(payload["identity"])
            arrays["eligible"].append(payload["risk_passed"] & payload["fx_stress_passed"])
            arrays["usd"].append(usd_by_level[payload["indices"][:, 2].astype(int)])
            arrays["a500"].append(a500_by_level[payload["indices"][:, 4].astype(int)])
    if not total:
        raise ValueError("A500诊断没有可读取的冻结搜索候选")

    metrics = np.column_stack([np.concatenate(arrays[key]) for key in ROBUST_KEYS])
    turnover = np.concatenate(arrays["turnover"])
    identities = np.concatenate(arrays["identity"])
    usd = np.concatenate(arrays["usd"])
    a500 = np.concatenate(arrays["a500"])
    eligible = np.concatenate(arrays["eligible"]).astype(bool)
    eligible &= metrics[:, 0] >= float(protocol["minimum_balanced_return_improvement"]) - 1e-12
    eligible &= metrics[:, 2] >= float(protocol["minimum_balanced_drawdown_improvement"]) - 1e-12
    eligible &= metrics[:, 4] >= float(protocol["minimum_balanced_sharpe_improvement"]) - 1e-12
    eligible_indices = np.flatnonzero(eligible)
    if not len(eligible_indices):
        raise ValueError("A500诊断没有通过全局均衡入口的冻结搜索候选")
    ideal = metrics[eligible_indices].max(axis=0)
    scales = np.asarray(
        [
            float(protocol["regret_scales"]["return"]),
            float(protocol["regret_scales"]["return"]),
            float(protocol["regret_scales"]["drawdown"]),
            float(protocol["regret_scales"]["drawdown"]),
            float(protocol["regret_scales"]["sharpe"]),
            float(protocol["regret_scales"]["sharpe"]),
        ]
    )
    materialize = _materializer(
        shards=shards,
        boundaries=np.asarray([item[2] for item in shards] + [total]),
        baseline_cells=baseline_cells,
        policy=policy,
    )
    ranked: dict[float, list[dict[str, Any]]] = {}
    for share in bucket_shares:
        bucket = eligible_indices[np.isclose(a500[eligible_indices], share, atol=1e-12)]
        if not len(bucket):
            ranked[share] = []
            continue
        frontier = bucket[_pareto_indices(metrics[bucket])]
        regrets = (ideal[None, :] - metrics[frontier]) / scales[None, :]
        maximum = regrets.max(axis=1)
        mean = regrets.mean(axis=1)
        order = np.lexsort((identities[frontier], usd[frontier], turnover[frontier], mean, maximum))
        rows = []
        for local in order[:limit_per_bucket]:
            global_index = int(frontier[int(local)])
            row = materialize(global_index)
            row["a500_share"] = float(share)
            row["robust_selection"].update(
                {
                    "maximum_regret": float(maximum[int(local)]),
                    "mean_regret": float(mean[int(local)]),
                    "bucket_pareto_count": int(len(frontier)),
                    "global_ideal_point": {
                        key: float(value) for key, value in zip(ROBUST_KEYS, ideal, strict=True)
                    },
                }
            )
            rows.append(row)
        ranked[share] = rows
    return ranked


def _failed_review_items(reviewed: Mapping[str, object]) -> list[str]:
    failures: list[str] = []
    labels = {
        "valid_parameters": "权重格式或合计",
        "no_leverage": "非负权重",
        "cash_floor": "短债现金下限",
        "usd_cash_share": "美元现金占比",
        "usd_exposure": "美元总敞口",
        "total_gold_cap": "黄金上限",
    }
    for key, passed in dict(reviewed["configuration_checks"]).items():
        if not passed:
            failures.append(labels.get(str(key), str(key)))
    for key, passed in dict(reviewed["risk_checks"]).items():
        if not passed:
            failures.append(f"回撤或年度检查：{key}")
    if not reviewed["real_common_passed"]:
        failures.append("真实ETF共同期")
    for stress in reviewed["stress_checks"]:
        if not stress["passed"]:
            failures.append(f"成本或利率压力：{stress['pressure']}／{stress['rate_cut']}")
    safety = dict(reviewed["drawdown_safety"])
    if not safety["hard_gate_passed"]:
        failures.append("最大回撤硬门槛")
    if not reviewed.get("fx_stress_passed", True):
        failures.append("人民币升值硬压力")
    if reviewed["neighbour_pass_rate"] is None or float(reviewed["neighbour_pass_rate"]) < 0.70 - 1e-12:
        failures.append("邻近参数70%硬门槛")
    if reviewed["tier"] == "边界候选":
        if not safety["recommendation_buffer_passed"]:
            failures.append("最大回撤优质候选缓冲")
        if reviewed["neighbour_pass_rate"] is None or float(reviewed["neighbour_pass_rate"]) < 0.80 - 1e-12:
            failures.append("邻近参数80%优质门槛")
    return list(dict.fromkeys(failures))


def _build_human_correction_audit(
    *,
    result_path: Path,
    result: Mapping[str, object],
    inputs: BatchInputs,
    strategy: Mapping[str, object],
    core_weight: float,
    fixed_satellite_gold_weight: float,
    protocol: Mapping[str, Any],
    classifier: Any,
    review_enricher: Any,
) -> Path:
    """Create the deterministic V16 A500 and two-way FX diagnostic artifact."""
    from alphanexus.backtest.static_allocation_v16 import (
        ROBUST_KEYS,
        _fx_stressed_inputs,
        _pareto_indices,
    )

    directory = result_path.parent
    snapshot_path = directory / "input-snapshot.json.gz"
    if not snapshot_path.exists():
        raise ValueError("人工校正诊断缺少冻结输入快照")
    baseline_cells = cells_from_formal_core_strategy(strategy)
    policy = monthly_3_30_policy(core_weight)
    baseline = dict(result["baseline"])
    balanced = [item for item in result["representatives"] if "全局均衡型" in str(item["style"])]
    if len(balanced) < 1:
        raise ValueError("人工校正诊断缺少全局均衡领跑者")
    bucket_shares = (0.0, 0.10, 0.20, 0.30, 0.40)
    screening = _a500_bucket_screening_rows(
        directory=directory,
        result=result,
        baseline_cells=baseline_cells,
        policy=policy,
        core_weight=core_weight,
        fixed_satellite_gold_weight=fixed_satellite_gold_weight,
        protocol=protocol,
        bucket_shares=bucket_shares,
    )

    review_cache: dict[str, dict[str, object]] = {}

    def review_cells(cells: dict[str, float]) -> dict[str, object]:
        key = fingerprint(cells)
        if key not in review_cache:
            review_cache[key] = _review_payload(
                inputs,
                cells,
                baseline,
                baseline_cells,
                policy=policy,
                core_weight=core_weight,
                fixed_satellite_gold_weight=fixed_satellite_gold_weight,
                protocol=protocol,
                classifier=classifier,
                review_enricher=review_enricher,
            )
        return review_cache[key]

    def compact_review(cells: dict[str, float]) -> dict[str, object]:
        checked = review_cells(cells)
        return {
            "candidate_id": fingerprint(
                {"allocation": allocation_from_cells(cells), "policy": policy.as_dict()}
            ),
            "parameters": cells,
            "summary": checked["summary"],
            "severe_drawdown_mean": checked["severe_drawdown_mean"],
            "downside_capture_ratio": checked["downside_capture_ratio"],
            "robust_selection": checked["robust_selection"],
            "tier": checked["tier"],
            "hard_robustness_passed": checked["hard_robustness_passed"],
            "strong_recommendation_passed": checked["strong_recommendation_passed"],
            "neighbour_pass_rate": checked["neighbour_pass_rate"],
            "failure_items": _failed_review_items(checked),
        }

    def with_a500_share(source: Mapping[str, object], share: float) -> dict[str, float]:
        cells = {key: float(value) for key, value in dict(source["parameters"]).items()}
        factor_total = float(cells["O8"]) + float(cells["O9"])
        lowvol_ratio = float(cells["O8"]) / factor_total if factor_total > 1e-12 else 0.5
        cells["O8"] = round((1.0 - share) * lowvol_ratio, 12)
        cells["O9"] = round(1.0 - share - cells["O8"], 12)
        cells["O10"] = float(share)
        return cells

    algorithm_leaders = [
        {
            "style": str(item["style"]),
            "candidate_id": str(item["candidate_id"]),
            "parameters": dict(item["parameters"]),
            "summary": dict(item["summary"]),
            "tier": dict(item["classification"])["tier"],
        }
        for item in balanced
    ]
    primary = next(
        (item for item in balanced if str(item["style"]) == "全局均衡型"),
        min(balanced, key=lambda item: float(item["robust_selection"]["maximum_regret"])),
    )
    matched_variants = []
    for item in balanced:
        for share in bucket_shares:
            checked = compact_review(with_a500_share(item, share))
            matched_variants.append(
                {
                    "source_style": str(item["style"]),
                    "source_candidate_id": str(item["candidate_id"]),
                    "a500_share": share,
                    "red_dividend_split_method": "preserve_source_lowvol_quality_ratio",
                    **checked,
                }
            )

    primary_variants = [
        item for item in matched_variants if item["source_candidate_id"] == str(primary["candidate_id"])
    ]
    metrics = np.asarray(
        [
            [float(item["robust_selection"][key]) for key in ROBUST_KEYS]
            for item in primary_variants
        ],
        dtype=float,
    )
    selection_summary = dict(primary["robust_selection"])["screening_selection_summary"]
    ideal = np.asarray(
        [float(selection_summary["ideal_point"][key]) for key in ROBUST_KEYS],
        dtype=float,
    )
    frontier_indices = set(int(value) for value in _pareto_indices(metrics))
    central_scales = dict(protocol["regret_scales"])

    def regret_values(scales: Mapping[str, float]) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        scale_array = np.asarray(
            [
                float(scales["return"]),
                float(scales["return"]),
                float(scales["drawdown"]),
                float(scales["drawdown"]),
                float(scales["sharpe"]),
                float(scales["sharpe"]),
            ],
            dtype=float,
        )
        regrets = (ideal[None, :] - metrics) / scale_array[None, :]
        growth = np.maximum(regrets[:, 0], regrets[:, 1])
        defense = np.maximum(regrets[:, 2], regrets[:, 3])
        efficiency = np.maximum(regrets[:, 4], regrets[:, 5])
        maximum = np.maximum.reduce((growth, defense, efficiency))
        return regrets, growth, defense, efficiency, maximum

    regrets, growth, defense, efficiency, maximum = regret_values(central_scales)
    mean = regrets.mean(axis=1)
    wins = np.zeros(len(primary_variants), dtype=int)
    top3 = np.zeros(len(primary_variants), dtype=int)
    sensitivity_rows: list[dict[str, object]] = []
    active = np.asarray(sorted(frontier_indices), dtype=int)
    for return_scale, drawdown_scale, sharpe_scale in itertools.product(
        protocol["regret_scale_sensitivity"]["return"],
        protocol["regret_scale_sensitivity"]["drawdown"],
        protocol["regret_scale_sensitivity"]["sharpe"],
    ):
        scales = {
            "return": float(return_scale),
            "drawdown": float(drawdown_scale),
            "sharpe": float(sharpe_scale),
        }
        scenario_regrets, _, _, _, scenario_maximum = regret_values(scales)
        scenario_mean = scenario_regrets.mean(axis=1)
        order = active[
            np.lexsort(
                (
                    np.asarray([str(item["candidate_id"]) for item in primary_variants])[active],
                    np.asarray(
                        [float(item["summary"]["annualized_turnover_subsequent"]) for item in primary_variants]
                    )[active],
                    scenario_mean[active],
                    scenario_maximum[active],
                )
            )
        ]
        wins[int(order[0])] += 1
        top3[order[:3]] += 1
        sensitivity_rows.append(
            {
                "scales": scales,
                "winner_a500_share": float(primary_variants[int(order[0])]["a500_share"]),
                "top3_a500_shares": [float(primary_variants[int(index)]["a500_share"]) for index in order[:3]],
            }
        )

    source_metric = np.asarray(
        [float(primary["robust_selection"][key]) for key in ROBUST_KEYS],
        dtype=float,
    )
    zero_index = next(index for index, item in enumerate(primary_variants) if abs(float(item["a500_share"])) < 1e-12)
    source_maximum_regret = float(primary["robust_selection"]["maximum_regret"])
    reproduction_error = max(
        float(np.max(np.abs(metrics[zero_index] - source_metric))),
        abs(float(maximum[zero_index]) - source_maximum_regret),
    )
    if reproduction_error > 1e-6:
        raise ValueError("A500 0%定向复核未能复现全局均衡型当前首选")

    zero_summary = dict(primary_variants[zero_index]["summary"])
    for index, item in enumerate(primary_variants):
        item["wooden_bucket_selection"] = {
            "six_metric_deltas": {key: float(metrics[index, offset]) for offset, key in enumerate(ROBUST_KEYS)},
            "pareto_retained": index in frontier_indices,
            "growth_regret": float(growth[index]),
            "defense_regret": float(defense[index]),
            "efficiency_regret": float(efficiency[index]),
            "maximum_regret": float(maximum[index]),
            "mean_regret": float(mean[index]),
            "sensitivity_wins": int(wins[index]),
            "sensitivity_top3": int(top3[index]),
            "delta_vs_zero_a500": {
                key: float(item["summary"][key]) - float(zero_summary[key])
                for key in ("annualized_return", "max_drawdown", "sharpe_ratio")
            },
        }

    targeted_variants = []
    for item in balanced:
        cells = {key: float(value) for key, value in dict(item["parameters"]).items()}
        cells.update({"O8": 0.40, "O9": 0.40, "O10": 0.20})
        targeted_variants.append(
            {
                "source_style": str(item["style"]),
                "source_candidate_id": str(item["candidate_id"]),
                "a_share_mix": "40%红利低波／40%红利质量／20%A500",
                **compact_review(cells),
            }
        )

    bucket_best = []
    for share in bucket_shares:
        winner = None
        reviewed_count = 0
        attempts = []
        for row in screening[share]:
            reviewed_count += 1
            checked = compact_review(dict(row["parameters"]))
            attempts.append(
                {
                    "screening_rank": reviewed_count,
                    "candidate_id": checked["candidate_id"],
                    "tier": checked["tier"],
                    "strong_recommendation_passed": checked["strong_recommendation_passed"],
                    "failure_items": checked["failure_items"],
                }
            )
            if checked["strong_recommendation_passed"]:
                winner = {
                    **checked,
                    "screening_rank": reviewed_count,
                    "screening_maximum_regret": row["robust_selection"]["maximum_regret"],
                    "screening_mean_regret": row["robust_selection"]["mean_regret"],
                }
                break
        bucket_best.append(
            {
                "a500_share": share,
                "screening_candidates_considered": len(screening[share]),
                "full_reviews_run": reviewed_count,
                "reviewed_attempts": attempts,
                "status": "strong_candidate_found" if winner is not None else "no_strong_candidate_in_review_queue",
                "best_strong_candidate": winner,
            }
        )

    allocations = [dict(item["allocation"]) for item in result["representatives"]]
    identities = [
        {"style": str(item["style"]), "candidate_id": str(item["candidate_id"])}
        for item in result["representatives"]
    ]
    baseline_allocation = dict(result["baseline"])["allocation"]

    def fx_case(*, annual_appreciation: float, rate_cut: tuple[str, ...]) -> dict[str, object]:
        stressed = _fx_stressed_inputs(inputs, annual_appreciation)
        summaries = batch_summaries(
            stressed,
            replay_batch(stressed, allocations, policy, rate_cut=rate_cut),
        )
        baseline_summary = batch_summaries(
            stressed,
            replay_batch(stressed, [baseline_allocation], policy, rate_cut=rate_cut),
        )[0]
        rows = []
        for identity, summary in zip(identities, summaries, strict=True):
            return_delta = float(summary["annualized_return"]) - float(baseline_summary["annualized_return"])
            sharpe_delta = float(summary["sharpe_ratio"] or -999.0) - float(
                baseline_summary["sharpe_ratio"] or -999.0
            )
            rows.append(
                {
                    **identity,
                    "candidate": summary,
                    "baseline": baseline_summary,
                    "annualized_return_delta": return_delta,
                    "sharpe_delta": sharpe_delta,
                    "advantage_reversed": return_delta < -1e-12 or sharpe_delta < -1e-12,
                }
            )
        return {
            "annual_rmb_appreciation": annual_appreciation,
            "direction": "appreciation" if annual_appreciation > 0 else "depreciation",
            "usd_cash_rate_cut_percentage_points": 1.0 if rate_cut else 0.0,
            "diagnostic_only": True,
            "candidates": rows,
        }

    fx_diagnostics = {
        "depreciation": [
            fx_case(annual_appreciation=-rate, rate_cut=()) for rate in (0.02, 0.04, 0.06)
        ],
        "appreciation_with_usd_cash_rate_cut": [
            fx_case(annual_appreciation=rate, rate_cut=("USD",)) for rate in (0.02, 0.04)
        ],
        "interpretation": "新场景只检查候选相对同场景正式基准的收益和夏普优势是否反转，不改变V16候选等级。",
    }
    payload: dict[str, object] = {
        "schema_version": "static-allocation-human-correction-v2",
        "research_id": result["research_id"],
        "source_result_sha256": _file_sha256(result_path),
        "input_snapshot": str(snapshot_path),
        "input_snapshot_sha256": _file_sha256(snapshot_path),
        "frozen_input_identity": dict(result["source_snapshot"]),
        "diagnostic_only": True,
        "changes_candidate_classification": False,
        "a_share_core_representation": {
            "a500_bucket_shares": list(bucket_shares),
            "allocation_rule": "keep_asset_classes_us_equity_cash_and_gold_fixed_then_fund_a500_pro_rata_from_cn_dividend_factors",
            "algorithm_leaders": algorithm_leaders,
            "matched_leader_variants": matched_variants,
            "primary_balanced_candidate_id": str(primary["candidate_id"]),
            "primary_balanced_allocation_identity": str(primary["robust_selection"]["allocation_identity"]),
            "primary_controlled_variants": primary_variants,
            "comparison_ideal_point": {
                key: float(value) for key, value in zip(ROBUST_KEYS, ideal, strict=True)
            },
            "central_regret_scales": central_scales,
            "sensitivity": sensitivity_rows,
            "quantitative_preferred_a500_share": 0.0,
            "human_corrected_a500_share": 0.10,
            "human_corrected_mix": {
                "dividend_low_volatility": with_a500_share(primary, 0.10)["O8"],
                "dividend_quality": with_a500_share(primary, 0.10)["O9"],
                "a500": with_a500_share(primary, 0.10)["O10"],
            },
            "source_reproduction_max_absolute_error": reproduction_error,
            "targeted_40_40_20_variants": targeted_variants,
            "best_strong_candidate_by_bucket": bucket_best,
            "uses_a500_hard_floor": False,
            "automatic_override": False,
        },
        "fx_direction_dependency": fx_diagnostics,
    }
    payload["content_sha256"] = fingerprint(payload)
    output = directory / "human-correction-audit.json"
    _atomic_json(output, payload)
    return output


def _gate_outcomes(
    item: Mapping[str, object], *, protocol: Mapping[str, Any] = V14_PROTOCOL
) -> dict[str, object]:
    safety = dict(item["drawdown_safety"])
    return {
        "configuration_checks": dict(item["configuration_checks"]),
        **({"diversified": bool(item["diversified"])} if "diversified" in item else {}),
        "risk_checks": dict(item["risk_checks"]),
        "real_common_passed": bool(item["real_common_passed"]),
        "stress_checks": [
            {
                "pressure": entry["pressure"],
                "rate_cut": entry["rate_cut"],
                "passed": entry["passed"],
                "risk_checks": entry["risk_checks"],
                "not_both_worse": entry["not_both_worse"],
            }
            for entry in item["stress_checks"]
        ],
        "hard_drawdown_passed": bool(safety["hard_gate_passed"]),
        "recommendation_drawdown_passed": bool(safety["recommendation_buffer_passed"]),
        "neighbour_hard_passed": item["neighbour_pass_rate"] is not None
        and float(item["neighbour_pass_rate"]) >= float(protocol["neighbour_minimum_pass_rate"]) - 1e-12,
        "neighbour_recommendation_passed": item["neighbour_pass_rate"] is not None
        and float(item["neighbour_pass_rate"]) >= float(protocol["recommendation_neighbour_pass_rate"]) - 1e-12,
        "hard_robustness_passed": bool(item["hard_robustness_passed"]),
        "strong_recommendation_passed": bool(item["strong_recommendation_passed"]),
        "tier": item["tier"],
        **({"fx_stress_passed": bool(item["fx_stress_passed"])} if "fx_stress_passed" in item else {}),
    }


def _stored_representative_outcomes(
    item: Mapping[str, object], *, protocol: Mapping[str, Any] = V14_PROTOCOL
) -> dict[str, object]:
    classification, review = dict(item["classification"]), dict(item["review"])
    payload = {
        "configuration_checks": classification["configuration_checks"],
        **({"diversified": classification["diversified"]} if "diversified" in classification else {}),
        "risk_checks": dict(review["risk"])["checks"],
        "real_common_passed": review["real_common_passed"],
        "stress_checks": [
            {
                "pressure": entry["pressure"],
                "rate_cut": entry["rate_cut"],
                "passed": entry["passed"],
                "risk_checks": dict(entry["checks"])["checks"],
                "not_both_worse": entry["not_both_worse"],
            }
            for entry in review["stress"]
        ],
        "drawdown_safety": classification["drawdown_safety"],
        "neighbour_pass_rate": review["neighbour_pass_rate"],
        "hard_robustness_passed": classification["hard_robustness_passed"],
        "strong_recommendation_passed": classification["strong_recommendation_passed"],
        "tier": classification["tier"],
        **(
            {"fx_stress_passed": bool(classification["fx_stress_passed"])}
            if "fx_stress_passed" in classification
            else {}
        ),
    }
    return _gate_outcomes(payload, protocol=protocol)


def _impact_equivalence_review(
    current_inputs: Mapping[str, object],
    result: Mapping[str, object],
    strategy: Mapping[str, object],
    frozen_history: list[dict[str, object]],
    frozen_concentration: list[dict[str, object]],
    *,
    config: Mapping[str, object],
    fixed_satellite_gold_weight: float,
    end_date: str,
    protocol: Mapping[str, Any] = V14_PROTOCOL,
    classifier: Any = candidate_tier,
    review_enricher: Any | None = None,
) -> dict[str, object]:
    current_cutoff = _through_cutoff(current_inputs, end_date=end_date)
    prepared = prepare_portfolio_market_inputs(
        strategy=strategy,
        config=config,
        bars=current_cutoff["bars"],
        calendars=current_cutoff["calendars"],
        macro_frame=current_cutoff["macro"],
        use_historical_proxies=True,
    )
    inputs = BatchInputs(prepared)
    core_weight = float(config["portfolio_layer"]["core_weight"])
    baseline_cells = cells_from_formal_core_strategy(strategy)
    policy = monthly_3_30_policy(core_weight)
    baseline, baseline_replay = replay_record(inputs, baseline_cells, policy)
    baseline["allocation"] = allocation_from_cells(baseline_cells)
    baseline["severe_drawdown_mean"] = float(severe_drawdown_mean(baseline_replay["navs"])[0])
    baseline["downside_capture_ratio"] = 100.0

    metric_pairs = [("正式基准", dict(result["baseline"])["summary"], baseline["summary"])]
    representative_gate_changes = []
    for stored in result["representatives"]:
        current = _review_payload(
            inputs,
            dict(stored["parameters"]),
            baseline,
            baseline_cells,
            policy=policy,
            core_weight=core_weight,
            fixed_satellite_gold_weight=fixed_satellite_gold_weight,
            protocol=protocol,
            classifier=classifier,
            review_enricher=review_enricher,
        )
        metric_pairs.append((str(stored["style"]), stored["summary"], current["summary"]))
        if _stored_representative_outcomes(stored, protocol=protocol) != _gate_outcomes(
            current, protocol=protocol
        ):
            representative_gate_changes.append(str(stored["style"]))

    concentration_parameters = [
        (str(item["label"]), dict(item["parameters"])) for item in frozen_concentration
    ]
    current_history, current_concentration = _additional_candidate_diagnostics(
        inputs,
        result,
        strategy,
        core_weight=core_weight,
        fixed_satellite_gold_weight=fixed_satellite_gold_weight,
        protocol=protocol,
        classifier=classifier,
        review_enricher=review_enricher,
        concentration_parameters=concentration_parameters,
    )
    frozen_history_by_label = {str(item["label"]): item for item in frozen_history}
    frozen_concentration_by_label = {str(item["label"]): item for item in frozen_concentration}
    historical_gate_changes = [
        str(item["label"])
        for item in current_history
        if _gate_outcomes(item, protocol=protocol)
        != _gate_outcomes(frozen_history_by_label[str(item["label"])], protocol=protocol)
    ]
    concentration_gate_changes = [
        str(item["label"])
        for item in current_concentration
        if _gate_outcomes(item, protocol=protocol)
        != _gate_outcomes(frozen_concentration_by_label[str(item["label"])], protocol=protocol)
    ]

    metric_deltas = []
    for label, frozen_summary, current_summary in metric_pairs:
        deltas = {
            metric: float(current_summary[metric]) - float(frozen_summary[metric])
            for metric in _IMPACT_EQUIVALENCE_THRESHOLDS
        }
        metric_deltas.append(
            {
                "label": label,
                "deltas": deltas,
                "strategy_rebalance_count_delta": int(current_summary["strategy_rebalance_count"])
                - int(frozen_summary["strategy_rebalance_count"]),
            }
        )
    maxima = {
        metric: max(abs(item["deltas"][metric]) for item in metric_deltas) for metric in _IMPACT_EQUIVALENCE_THRESHOLDS
    }
    metrics_passed = all(
        maxima[metric] <= threshold + 1e-12 for metric, threshold in _IMPACT_EQUIVALENCE_THRESHOLDS.items()
    ) and all(item["strategy_rebalance_count_delta"] == 0 for item in metric_deltas)
    gates_passed = not (representative_gate_changes or historical_gate_changes or concentration_gate_changes)
    return {
        "status": "passed" if metrics_passed and gates_passed else "failed",
        "passed": metrics_passed and gates_passed,
        "diagnostic_only": False,
        "sample_start": str(inputs.dates[0]),
        "sample_end": str(inputs.dates[-1]),
        "valuation_days": len(inputs.dates),
        "thresholds": {**_IMPACT_EQUIVALENCE_THRESHOLDS, "strategy_rebalance_count": 0},
        "maximum_absolute_deltas": maxima,
        "metric_deltas": metric_deltas,
        "representative_gate_changes": representative_gate_changes,
        "historical_gate_changes": historical_gate_changes,
        "concentration_gate_changes": concentration_gate_changes,
    }


def _input_certification_status(*, frozen_hash: str, current_hash: str, same_revision: bool) -> str:
    """Input reuse proves reproducibility, never equivalence to current data."""
    if frozen_hash != current_hash:
        return "changed_requires_rerun"
    return "exact_revision" if same_revision else "semantic_equivalent"


def audit_portfolio_research(result_path: Path, *, db_path: Path) -> dict[str, object]:
    """Certify a V14/V15/V16 artifact without modifying its frozen result."""
    result = json.loads(result_path.read_text(encoding="utf-8"))
    version = result.get("research_version")
    review_enricher = None
    if version == "V16":
        from alphanexus.backtest.static_allocation_v16 import (
            V16_PROTOCOL,
            candidate_tier_v16,
            enrich_review_v16,
        )
        from alphanexus.reporting.static_allocation_v16 import render_v16_local_report

        protocol = V16_PROTOCOL
        classifier = candidate_tier_v16
        review_enricher = enrich_review_v16
        render_report = render_v16_local_report
        concentration_parameters = [
            (str(item["style"]), dict(item["parameters"])) for item in result.get("representatives", [])
        ]
        implementation_paths = [
            Path(__file__),
            Path(__file__).with_name("static_allocation_v16.py"),
            Path(__file__).parents[1] / "reporting" / "static_allocation_v16.py",
            Path(__file__).parents[1] / "reporting" / "static_allocation_reader.py",
            Path(__file__).with_name("portfolio_research_reassessment.py"),
        ]
    elif version == "V15":
        from alphanexus.backtest.static_allocation_v15 import V15_PROTOCOL, candidate_tier_v15
        from alphanexus.reporting.static_allocation_v15 import render_v15_local_report

        protocol = V15_PROTOCOL
        classifier = candidate_tier_v15
        render_report = render_v15_local_report
        concentration_parameters = [
            (str(item["style"]), dict(item["parameters"])) for item in result.get("representatives", [])
        ]
        implementation_paths = [
            Path(__file__),
            Path(__file__).with_name("static_allocation_v15.py"),
            Path(__file__).parents[1] / "reporting" / "static_allocation_v15.py",
        ]
    elif version == "V14":
        from alphanexus.reporting.static_allocation_v14 import render_v14_local_report

        protocol = V14_PROTOCOL
        classifier = candidate_tier
        render_report = render_v14_local_report
        concentration_parameters = None
        implementation_paths = [
            Path(__file__),
            Path(__file__).with_name("static_allocation_v14.py"),
            Path(__file__).parents[1] / "reporting" / "static_allocation_v14.py",
        ]
    else:
        raise PortfolioResearchContractError("当前研究认证器只支持 V14、V15 或 V16")
    directory = result_path.parent
    spec = load_research_spec(directory / "spec.json")
    config = load_json_config(PORTFOLIO_STRATEGIES_CONFIG_PATH)
    validated = validate_research_spec(spec, config=config)
    strategy = _strategy_for_validated_spec(validated, config=config)
    frozen = _load_input_snapshot(directory / "input-snapshot.json.gz", expected_spec_hash=validated.spec_hash)
    current = load_canonical_portfolio_inputs(db_path=db_path, config=config, strategy=strategy, require_scores=False)
    end_date = str(dict(result["sample"])["end"])
    # Compare the declared window on both sides. Loading more ancient history
    # outside that window must not invalidate an otherwise identical snapshot.
    frozen_comparison = _filter_static_input_window(frozen, spec)
    current_comparison = _filter_static_input_window(current, spec)
    frozen_hash = semantic_input_hash(frozen_comparison, end_date=end_date)
    current_hash = semantic_input_hash(current_comparison, end_date=end_date)
    reuse = spec.get("frozen_input_reuse") if version == "V16" else None
    reuse_path = Path(str(reuse.get("path"))) if isinstance(reuse, Mapping) else None
    reuse_verified = bool(
        reuse_path
        and reuse_path.exists()
        and _file_sha256(reuse_path) == str(reuse.get("sha256"))
        and result.get("search", {}).get("frozen_input_reuse") == reuse
    )
    data_status = _input_certification_status(
        frozen_hash=frozen_hash,
        current_hash=current_hash,
        same_revision=dict(result["source_snapshot"])["market_data_revision_id"] == current["market_data_revision_id"],
    )

    prepared = prepare_portfolio_market_inputs(
        strategy=strategy,
        config=config,
        bars=frozen["bars"],
        calendars=frozen["calendars"],
        macro_frame=frozen["macro"],
        use_historical_proxies=True,
    )
    batch = BatchInputs(prepared)
    allocations = [result["baseline"]["allocation"], *[item["allocation"] for item in result["representatives"]]]
    parity = scalar_parity(
        batch, allocations, policies=[monthly_3_30_policy(float(config["portfolio_layer"]["core_weight"]))]
    )
    search = _stage_audit(directory, result)
    historical_regression_passed = bool(result.get("search", {}).get("historical_regression", {}).get("passed"))
    robustness = {
        "passed": bool(result.get("representatives"))
        and all(
            item.get("classification", {}).get("strong_recommendation_passed") for item in result["representatives"]
        )
        and bool(result.get("historical_compatibility", {}).get("complete"))
        and (version == "V16" or historical_regression_passed),
        "representative_count": len(result.get("representatives", [])),
        "historical_compatibility_complete": bool(result.get("historical_compatibility", {}).get("complete")),
        "historical_regression_passed": historical_regression_passed if version != "V16" else None,
        "historical_candidate_role": "post_selection_audit_only" if version == "V16" else "regression_gate",
    }
    if version == "V16":
        balanced = dict(result.get("search", {}).get("balanced_selection", {}))
        sensitivity = list(balanced.get("sensitivity", []))
        v16_selection_passed = bool(
            balanced
            and len(sensitivity) == 27
            and result.get("search", {}).get("invalid_candidates_sent_to_replay") == 0
            and all(
                item.get("classification", {}).get("fx_stress_passed") is True
                for item in result.get("representatives", [])
            )
        )
        robustness["balanced_selection_complete"] = bool(balanced)
        robustness["sensitivity_scenario_count"] = len(sensitivity)
        robustness["invalid_candidates_sent_to_replay"] = result.get("search", {}).get(
            "invalid_candidates_sent_to_replay"
        )
        robustness["fx_hard_scenarios_passed"] = all(
            item.get("classification", {}).get("fx_stress_passed") is True
            for item in result.get("representatives", [])
        )
        robustness["passed"] = bool(robustness["passed"] and v16_selection_passed)
    pbo = _pilot_pbo(
        directory=directory,
        inputs=batch,
        baseline_cells=cells_from_formal_core_strategy(strategy),
        core_weight=float(config["portfolio_layer"]["core_weight"]),
        fixed_satellite_gold=float(spec["constraints"].get("fixed_satellite_gold_weight", 0.0)),
        protocol=protocol,
    )
    historical_checks, concentration_sensitivity = _additional_candidate_diagnostics(
        batch,
        result,
        strategy,
        core_weight=float(config["portfolio_layer"]["core_weight"]),
        fixed_satellite_gold_weight=float(spec["constraints"].get("fixed_satellite_gold_weight", 0.0)),
        protocol=protocol,
        classifier=classifier,
        review_enricher=review_enricher,
        concentration_parameters=concentration_parameters,
    )
    input_changes = _semantic_change_summary(frozen_comparison, current_comparison, end_date=end_date)
    impact_review: dict[str, object] = {"status": "not_required", "passed": None}
    if data_status == "changed_requires_rerun":
        impact_review = _impact_equivalence_review(
            current,
            result,
            strategy,
            historical_checks,
            concentration_sensitivity,
            config=config,
            fixed_satellite_gold_weight=float(spec["constraints"].get("fixed_satellite_gold_weight", 0.0)),
            end_date=end_date,
            protocol=protocol,
            classifier=classifier,
            review_enricher=review_enricher,
        )
        if impact_review["passed"] and version != "V16":
            data_status = "impact_equivalent"
    implementation = {
        str(path.relative_to(Path(__file__).parents[3])): _file_sha256(path) for path in implementation_paths
    }
    core_passed = bool(
        portfolio_config_hash(config) == result.get("config_hash")
        and data_status in {"exact_revision", "semantic_equivalent", "impact_equivalent"}
        and parity.get("passed")
        and search.get("passed")
        and robustness.get("passed")
        and pbo.get("status") in {"diagnostic_only", "not_identifiable"}
    )
    human_correction_path: Path | None = None
    if version == "V16" and core_passed:
        human_correction_path = _build_human_correction_audit(
            result_path=result_path,
            result=result,
            inputs=batch,
            strategy=strategy,
            core_weight=float(config["portfolio_layer"]["core_weight"]),
            fixed_satellite_gold_weight=float(spec["constraints"].get("fixed_satellite_gold_weight", 0.0)),
            protocol=protocol,
            classifier=classifier,
            review_enricher=review_enricher,
        )
    certification: dict[str, object] = {
        "schema_version": 3,
        "research_id": result["research_id"],
        "certified_at": datetime.now(UTC).isoformat(),
        "calculation_status": "passed" if parity.get("passed") else "failed",
        "data_status": data_status,
        "search_status": "passed" if search.get("passed") else "failed",
        "robustness_status": "passed" if robustness.get("passed") else "failed",
        "publication_status": "pending",
        "certification_status": "pending_publication" if core_passed else "failed",
        "formal_config_hash_matches": portfolio_config_hash(config) == result.get("config_hash"),
        "recorded_market_data_revision_id": dict(result["source_snapshot"])["market_data_revision_id"],
        "current_market_data_revision_id": current["market_data_revision_id"],
        "frozen_semantic_input_hash": frozen_hash,
        "current_semantic_input_hash_through_cutoff": current_hash,
        "frozen_input_reuse_verified": reuse_verified,
        "semantic_input_changes": input_changes,
        "impact_equivalence_review": impact_review,
        "sample_end": end_date,
        "engine_parity": parity,
        "search_convergence": search,
        "robustness": robustness,
        "selection_bias_diagnostic": pbo,
        "historical_candidate_checks": historical_checks,
        "concentration_sensitivity": {
            "diagnostic_only": True,
            "used_for_candidate_selection": False,
            "fixed_other_parameters": True,
            "cases": concentration_sensitivity,
        },
        **(
            {
                "human_correction_audit": {
                    "path": str(human_correction_path),
                    "sha256": _file_sha256(human_correction_path),
                    "schema_version": "static-allocation-human-correction-v2",
                    "diagnostic_only": True,
                }
            }
            if human_correction_path is not None
            else {}
        ),
        "certification_implementation_hashes": implementation,
        "result_sha256": _file_sha256(result_path),
    }
    path = directory / "certification.json"
    _atomic_json(path, certification)
    if core_passed:
        rendered = render_report(result_path)
        report_path, chart_path = Path(rendered["report"]), Path(rendered["chart"])
        echarts_path = Path(rendered["echarts"])
        appendix_path = Path(rendered["technical_appendix"]) if version == "V16" else None
        rendered_human_correction = (
            Path(rendered["human_correction_audit"]) if version == "V16" else None
        )
        publication_passed = bool(
            report_path.exists()
            and chart_path.exists()
            and echarts_path.exists()
            and (appendix_path is None or appendix_path.exists())
            and (rendered_human_correction is None or rendered_human_correction.exists())
            and "equity-curves.svg" in report_path.read_text(encoding="utf-8")
            and (appendix_path is None or "technical-appendix.md" in report_path.read_text(encoding="utf-8"))
            and isinstance(json.loads(echarts_path.read_text(encoding="utf-8")).get("series"), list)
        )
        reader_artifacts = {
            name: Path(rendered[name])
            for name in ("share_image", "reader_model", "reader_diagnostics")
            if name in rendered
        }
        if version == "V16":
            publication_passed = publication_passed and len(reader_artifacts) == 3 and all(
                item.exists() for item in reader_artifacts.values()
            )
        certification["report_schema_version"] = "static-allocation-reader-v5" if version == "V16" else None
        certification["publication_status"] = "passed" if publication_passed else "failed"
        certification["publication_artifacts"] = {
            "report": str(report_path),
            "report_sha256": _file_sha256(report_path) if report_path.exists() else None,
            "chart": str(chart_path),
            "chart_sha256": _file_sha256(chart_path) if chart_path.exists() else None,
            "echarts": str(echarts_path),
            "echarts_sha256": _file_sha256(echarts_path) if echarts_path.exists() else None,
            **(
                {
                    "technical_appendix": str(appendix_path),
                    "technical_appendix_sha256": _file_sha256(appendix_path) if appendix_path.exists() else None,
                }
                if appendix_path is not None
                else {}
            ),
            **(
                {
                    "human_correction_audit": str(rendered_human_correction),
                    "human_correction_audit_sha256": _file_sha256(rendered_human_correction)
                    if rendered_human_correction.exists()
                    else None,
                }
                if rendered_human_correction is not None
                else {}
            ),
        }
        for name, artifact in reader_artifacts.items():
            certification["publication_artifacts"][name] = str(artifact)
            certification["publication_artifacts"][name + "_sha256"] = _file_sha256(artifact)
        certification["certification_status"] = "certified" if publication_passed else "failed"
        _atomic_json(path, certification)
        if publication_passed:
            rendered = render_report(result_path)
            certification["publication_artifacts"]["report_sha256"] = _file_sha256(report_path)
            if version == "V16":
                appendix_path = Path(rendered["technical_appendix"])
                certification["publication_artifacts"]["technical_appendix_sha256"] = _file_sha256(appendix_path)
                rendered_human_correction = Path(rendered["human_correction_audit"])
                certification["publication_artifacts"]["human_correction_audit_sha256"] = _file_sha256(
                    rendered_human_correction
                )
            for name, artifact in reader_artifacts.items():
                certification["publication_artifacts"][name + "_sha256"] = _file_sha256(artifact)
            _atomic_json(path, certification)
    return certification


__all__ = ["audit_portfolio_research", "semantic_input_hash", "_pbo_from_block_scores"]
