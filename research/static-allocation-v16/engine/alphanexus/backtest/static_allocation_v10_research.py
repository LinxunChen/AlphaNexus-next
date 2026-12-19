"""V10 static-allocation orchestration on an immutable canonical snapshot."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from alphanexus.backtest.portfolio_strategy import portfolio_config_hash, prepare_portfolio_inputs
from alphanexus.backtest.static_allocation_batch import BatchInputs, batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import (
    allocation_from_cells,
    cells_from_formal_core_strategy,
    fingerprint,
    has_whole_percentage_parameters,
    normalize_inactive,
    usd_asset_weight,
)
from alphanexus.backtest.static_allocation_research import (
    REBALANCE_POLICY_GRID,
    static_rebalance_policy_from_strategy,
)
from alphanexus.backtest.static_allocation_v9 import (
    array_window_metrics,
    replay_record,
    review_representative,
    risk_checks,
    scalar_parity,
    window_specs,
)
from alphanexus.backtest.static_allocation_v10 import (
    V10_PROTOCOL,
    build_pairwise_search_manifest,
    downside_capture_ratio,
    parameter_block_levels,
    rolling_stability_summary,
    severe_drawdown_mean,
    support_pattern,
)
from alphanexus.backtest.strategy_evaluation import selection_decay
from alphanexus.config import PORTFOLIO_STRATEGIES_CONFIG_PATH, load_json_config

POLICIES = {policy.policy_id: policy for policy in REBALANCE_POLICY_GRID}
METRIC_COLUMNS = (
    "annualized_return",
    "cumulative_return",
    "max_drawdown",
    "sharpe_ratio",
    "turnover_subsequent",
    "total_transaction_cost",
    "trade_count_subsequent",
    "strategy_rebalance_count",
    "severe_drawdown_mean",
    "downside_capture_ratio",
    "risk_passed",
    "allocation_index",
    "policy_index",
    "distance_from_baseline",
    "us_support",
    "cn_support",
)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _atomic_json(path: Path, value: object, *, compress: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    opener = gzip.open if compress else open
    with opener(temporary, "wt", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
        handle.write("\n")
    temporary.replace(path)


def _load_snapshot(path: Path, *, expected_sha256: str) -> dict[str, Any]:
    if _file_sha256(path) != expected_sha256:
        raise ValueError("V10 冻结输入 SHA-256 不一致")
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        payload = json.load(handle)
    status = payload.get("input_status") or {}
    if not status.get("ready") or status.get("blocking_reasons"):
        raise ValueError("V10 冻结快照的数据门禁未通过")
    states = status.get("states") or []
    if not states or any(item.get("status") != "clean" or not item.get("revision_id") for item in states):
        raise ValueError("V10 冻结快照没有完整的前复权 clean 证据")
    frames = {
        name: pd.read_json(io.StringIO(payload["frames"][name]), orient="table")
        for name in ("scores", "bars", "macro")
    }
    frames["calendars"] = {
        market: pd.read_json(io.StringIO(value), orient="table")
        for market, value in payload["calendars"].items()
    }
    return {**payload, **frames}


def _save_npz(path: Path, values: dict[str, np.ndarray]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("wb") as handle:
        np.savez_compressed(handle, **values)
    temporary.replace(path)


def _load_npz(path: Path) -> dict[str, np.ndarray]:
    try:
        with np.load(path, allow_pickle=False) as stored:
            return {key: stored[key] for key in stored.files}
    except (OSError, ValueError) as exc:
        raise ValueError(f"V10 搜索分片损坏：{path}") from exc


def _screen_chunk(
    inputs: BatchInputs,
    entries: list[dict[str, Any]],
    allocation_indices: list[int],
    policy_id: str,
    policy_index: int,
    baseline: dict[str, Any],
    baseline_nav: np.ndarray,
    policies: dict[str, Any] = POLICIES,
) -> dict[str, np.ndarray]:
    policy = policies[policy_id]
    allocations = [entries[index]["allocation"] for index in allocation_indices]
    replay = replay_batch(inputs, allocations, policy)
    summaries = batch_summaries(inputs, replay)
    specs = window_specs(inputs)
    windows = array_window_metrics(inputs, replay["navs"], specs)
    baseline_windows = baseline["windows"]
    severe = severe_drawdown_mean(replay["navs"])
    capture = downside_capture_ratio(replay["navs"], baseline_nav, inputs.dates)
    blocks = np.stack(
        [part.sum(axis=1) for part in np.array_split(np.diff(np.log(replay["navs"]), axis=1), 12, axis=1)],
        axis=1,
    )
    data = {name: np.empty(len(entries) if False else len(allocation_indices), dtype=float) for name in METRIC_COLUMNS}
    for row_index, (allocation_index, summary) in enumerate(zip(allocation_indices, summaries, strict=True)):
        row_windows = {
            key: {metric: float(values[row_index]) for metric, values in value.items()}
            for key, value in windows.items()
        }
        risk = risk_checks(summary, row_windows, baseline["summary"], baseline_windows, specs)
        cells = entries[allocation_index]["parameters"]
        us_count, cn_count = support_pattern(cells)
        data["annualized_return"][row_index] = summary["annualized_return"]
        data["cumulative_return"][row_index] = summary["cumulative_return"]
        data["max_drawdown"][row_index] = summary["max_drawdown"]
        data["sharpe_ratio"][row_index] = summary["sharpe_ratio"] if summary["sharpe_ratio"] is not None else np.nan
        data["turnover_subsequent"][row_index] = summary["turnover_subsequent"]
        data["total_transaction_cost"][row_index] = summary["total_transaction_cost"]
        data["trade_count_subsequent"][row_index] = summary["trade_count_subsequent"]
        data["strategy_rebalance_count"][row_index] = summary["strategy_rebalance_count"]
        data["severe_drawdown_mean"][row_index] = severe[row_index]
        data["downside_capture_ratio"][row_index] = capture[row_index]
        data["risk_passed"][row_index] = risk["passed"]
        data["allocation_index"][row_index] = allocation_index
        data["policy_index"][row_index] = policy_index
        data["distance_from_baseline"][row_index] = sum(
            abs(float(entries[allocation_index]["allocation"][key]) - float(baseline["allocation"][key]))
            for key in baseline["allocation"]
        )
        data["us_support"][row_index] = us_count
        data["cn_support"][row_index] = cn_count
    data["block_sums"] = blocks
    return data


def _run_screening(
    inputs: BatchInputs,
    entries: list[dict[str, Any]],
    allocation_indices: list[int],
    directory: Path,
    baseline: dict[str, Any],
    baseline_nav: np.ndarray,
    *,
    batch_size: int,
    progress: Any,
    protocol: dict[str, Any] = V10_PROTOCOL,
    version_label: str = "V10",
    policies: dict[str, Any] = POLICIES,
) -> dict[str, np.ndarray]:
    pieces: dict[str, list[np.ndarray]] = {name: [] for name in (*METRIC_COLUMNS, "block_sums")}
    total = len(allocation_indices) * len(protocol["screening_policy_ids"])
    completed = 0
    for policy_index, policy_id in enumerate(protocol["screening_policy_ids"]):
        for offset in range(0, len(allocation_indices), batch_size):
            chosen = allocation_indices[offset : offset + batch_size]
            checkpoint = directory / f"{policy_id}-{chosen[0]:06d}-{chosen[-1]:06d}.npz"
            if checkpoint.exists():
                chunk = _load_npz(checkpoint)
            else:
                chunk = _screen_chunk(
                    inputs, entries, chosen, policy_id, policy_index, baseline, baseline_nav, policies
                )
                _save_npz(checkpoint, chunk)
            if len(chunk["allocation_index"]) != len(chosen):
                raise ValueError(f"{version_label} 搜索分片记录数量不一致")
            for name in pieces:
                pieces[name].append(chunk[name])
            completed += len(chosen)
            if completed == total or completed % max(batch_size * 20, 1) == 0:
                progress(f"{version_label} 配置筛选 {completed:,}/{total:,}")
    return {name: np.concatenate(values, axis=0) for name, values in pieces.items()}


def _seed_allocation_indices(matrix: dict[str, np.ndarray]) -> list[int]:
    result: list[int] = []
    valid = matrix["risk_passed"] > 0.5
    for us_count in (1, 2, 3):
        for cn_count in (1, 2, 3):
            mask = valid & (matrix["us_support"] == us_count) & (matrix["cn_support"] == cn_count)
            indices = np.flatnonzero(mask)
            if not len(indices):
                continue
            for metric in ("annualized_return", "sharpe_ratio"):
                values = matrix[metric][indices]
                if np.isfinite(values).any():
                    chosen = indices[int(np.nanargmax(values))]
                    result.append(int(matrix["allocation_index"][chosen]))
    return list(dict.fromkeys(result))


def _refinement_entries(
    entries: list[dict[str, Any]],
    baseline_cells: dict[str, float],
    seed_indices: list[int],
    *,
    levels: list[list[dict[str, float]]] | None = None,
    protocol: dict[str, Any] = V10_PROTOCOL,
) -> list[dict[str, Any]]:
    levels = levels or parameter_block_levels(baseline_cells)
    existing = {item["allocation_id"] for item in entries}
    result: list[dict[str, Any]] = []
    for seed_index in seed_indices:
        seed = entries[seed_index]["parameters"]
        for choices in levels:
            for choice in choices:
                cells = normalize_inactive({**seed, **choice}, baseline_cells)
                if usd_asset_weight(cells) > protocol["usd_asset_max_weight"] + 1e-12:
                    continue
                allocation = allocation_from_cells(cells)
                identity = fingerprint({key: round(value, 12) for key, value in allocation.items()})
                if identity in existing:
                    continue
                existing.add(identity)
                result.append(
                    {
                        "allocation_id": identity,
                        "parameters": cells,
                        "allocation": allocation,
                        "families": ["block_refinement"],
                    }
                )
                if len(result) >= protocol["maximum_refinement_allocations"]:
                    return result
    return result


def _two_metric_frontier(indices: np.ndarray, first: np.ndarray, second: np.ndarray) -> list[int]:
    finite = indices[np.isfinite(first[indices]) & np.isfinite(second[indices])]
    ordered = sorted(finite.tolist(), key=lambda index: (-first[index], -second[index], index))
    result: list[int] = []
    best_second = -np.inf
    for index in ordered:
        if second[index] > best_second + 1e-12:
            result.append(index)
            best_second = second[index]
    return result


def _finalist_allocations(
    matrix: dict[str, np.ndarray],
    entries: list[dict[str, Any]],
    baseline_index: int,
    *,
    protocol: dict[str, Any] = V10_PROTOCOL,
    forced_indices: list[int] | None = None,
) -> list[int]:
    valid = matrix["risk_passed"] > 0.5
    buckets: list[list[int]] = []
    for policy_index in range(len(protocol["screening_policy_ids"])):
        for us_count in (1, 2, 3):
            for cn_count in (1, 2, 3):
                indices = np.flatnonzero(
                    valid
                    & (matrix["policy_index"] == policy_index)
                    & (matrix["us_support"] == us_count)
                    & (matrix["cn_support"] == cn_count)
                )
                if not len(indices):
                    continue
                bucket: list[int] = []
                for first, second in (
                    (matrix["annualized_return"], matrix["max_drawdown"]),
                    (matrix["annualized_return"], matrix["sharpe_ratio"]),
                    (-matrix["severe_drawdown_mean"], -matrix["downside_capture_ratio"]),
                    (matrix["annualized_return"], -matrix["turnover_subsequent"]),
                ):
                    bucket.extend(_two_metric_frontier(indices, first, second))
                bucket = list(dict.fromkeys(bucket))
                if bucket:
                    buckets.append(bucket)
    # Round-robin through every policy × support-pattern frontier.  A simple
    # append-and-truncate sequence would quietly favour the first patterns and
    # defeat the point of explicitly testing concentrated and diversified
    # subclasses side by side.
    allocations = list(dict.fromkeys([baseline_index, *(forced_indices or [])]))
    target_count = int(protocol["maximum_finalist_allocations"]) + len(
        [index for index in (forced_indices or []) if index != baseline_index]
    )
    positions = [0] * len(buckets)
    while len(allocations) < target_count:
        changed = False
        for bucket_index, bucket in enumerate(buckets):
            while positions[bucket_index] < len(bucket):
                row_index = bucket[positions[bucket_index]]
                positions[bucket_index] += 1
                allocation_index = int(matrix["allocation_index"][row_index])
                if allocation_index not in allocations:
                    allocations.append(allocation_index)
                    changed = True
                    break
            if len(allocations) >= target_count:
                break
        if not changed:
            break
    return allocations


def _final_policy_rows(
    inputs: BatchInputs,
    entries: list[dict[str, Any]],
    finalist_indices: list[int],
    baseline: dict[str, Any],
    baseline_nav: np.ndarray,
    *,
    batch_size: int,
    progress: Any,
    version_label: str = "V10",
    policies: tuple[Any, ...] = REBALANCE_POLICY_GRID,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    specs = window_specs(inputs)
    for policy_number, policy in enumerate(policies, start=1):
        for offset in range(0, len(finalist_indices), batch_size):
            chosen = finalist_indices[offset : offset + batch_size]
            replay = replay_batch(inputs, [entries[index]["allocation"] for index in chosen], policy)
            summaries = batch_summaries(inputs, replay)
            windows = array_window_metrics(inputs, replay["navs"], specs)
            severe = severe_drawdown_mean(replay["navs"])
            capture = downside_capture_ratio(replay["navs"], baseline_nav, inputs.dates)
            for local, allocation_index in enumerate(chosen):
                row_windows = {
                    key: {metric: float(values[local]) for metric, values in value.items()}
                    for key, value in windows.items()
                }
                risk = risk_checks(summaries[local], row_windows, baseline["summary"], baseline["windows"], specs)
                rows.append(
                    {
                        "candidate_id": fingerprint(
                            {"allocation": entries[allocation_index]["allocation"], "policy": policy.as_dict()}
                        ),
                        "allocation_index": allocation_index,
                        "parameters": entries[allocation_index]["parameters"],
                        "allocation": entries[allocation_index]["allocation"],
                        "policy": policy.as_dict(),
                        "summary": summaries[local],
                        "windows": row_windows,
                        "risk_review": risk,
                        "severe_drawdown_mean": float(severe[local]),
                        "downside_capture_ratio": float(capture[local]),
                        "distance_from_baseline": sum(
                            abs(entries[allocation_index]["allocation"][key] - baseline["allocation"][key])
                            for key in baseline["allocation"]
                        ),
                    }
                )
        progress(f"{version_label} 完整规则复核 {policy_number}/{len(policies)}：{policy.label}")
    return rows


def _style_rankings(rows: list[dict[str, Any]], baseline: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    b = baseline["summary"]
    base_severe = baseline["severe_drawdown_mean"]
    eligible = [
        row
        for row in rows
        if row["risk_review"]["passed"]
        and has_whole_percentage_parameters(row["parameters"])
        and usd_asset_weight(row["parameters"]) <= V10_PROTOCOL["usd_asset_max_weight"] + 1e-12
        and (
            row["summary"]["annualized_return"] > b["annualized_return"] + 1e-10
            or (row["summary"]["sharpe_ratio"] or -999) > (b["sharpe_ratio"] or -999) + 1e-10
        )
    ]
    defensive = [
        row for row in eligible
        if row["severe_drawdown_mean"] <= base_severe + 1e-10 and row["downside_capture_ratio"] <= 100 + 1e-10
    ]
    balanced = [
        row for row in defensive
        if row["summary"]["annualized_return"] >= b["annualized_return"] - 1e-10
        and (row["summary"]["sharpe_ratio"] or -999) >= (b["sharpe_ratio"] or -999) - 1e-10
    ]
    growth = [
        row for row in eligible
        if row["summary"]["annualized_return"] >= b["annualized_return"] + 0.005 - 1e-10
    ]
    return {
        "少改动型": sorted(eligible, key=lambda row: (row["distance_from_baseline"], -row["summary"]["annualized_return"], row["candidate_id"])),
        "防守型": sorted(defensive, key=lambda row: (row["severe_drawdown_mean"], row["downside_capture_ratio"], -row["summary"]["annualized_return"], row["candidate_id"])),
        "均衡型": sorted(balanced, key=lambda row: (-row["summary"]["annualized_return"], -row["summary"]["sharpe_ratio"], row["distance_from_baseline"], row["candidate_id"])),
        "增长型": sorted(growth, key=lambda row: (-row["summary"]["annualized_return"], -row["summary"]["sharpe_ratio"], row["severe_drawdown_mean"], row["candidate_id"])),
    }


def _full_review(
    inputs: BatchInputs,
    row: dict[str, Any],
    baseline_cells: dict[str, float],
    *,
    protocol: dict[str, Any] = V10_PROTOCOL,
    include_policy_comparison: bool = True,
    bootstrap_draws: int = 1_000,
    policy_override: Any = None,
    baseline_policy: Any = None,
) -> dict[str, Any]:
    reviewed = review_representative(
        inputs,
        row,
        baseline_cells,
        bootstrap_draws=bootstrap_draws,
        include_policy_comparison=include_policy_comparison,
        policy_override=policy_override,
        baseline_policy=baseline_policy,
    )
    review = reviewed["review"]
    rolling = rolling_stability_summary(review["rolling"], drawdown_allowance=protocol["drawdown_allowance"])
    valid_neighbours = [
        item
        for item in review["neighbours"]
        if usd_asset_weight(item["parameters"]) <= protocol["usd_asset_max_weight"] + 1e-12
    ]
    neighbour_pass_rate = (
        sum(item["risk_review"]["passed"] for item in valid_neighbours) / len(valid_neighbours)
        if valid_neighbours else 1.0
    )
    complete_pass = bool(
        review["passed"]
        and not rolling["severe_instability"]
        and neighbour_pass_rate >= protocol["neighbour_minimum_pass_rate"] - 1e-12
    )
    return {
        **reviewed,
        "review": {
            **review,
            "rolling_summary": rolling,
            "valid_neighbour_count": len(valid_neighbours),
            "neighbour_pass_rate": neighbour_pass_rate,
            "complete_passed": complete_pass,
        },
    }


def run_static_allocation_v10(
    spec: dict[str, Any], *, artifact_root: Path, batch_size: int = 512, progress: Any = print
) -> dict[str, Any]:
    """Execute the V10 study without reading or writing the live database."""

    research_id = str(spec["research_id"])
    directory = artifact_root / research_id
    directory.mkdir(parents=True, exist_ok=True)
    source = spec.get("input_snapshot") or {}
    snapshot_path = Path(str(source.get("path") or ""))
    expected_sha = str(source.get("sha256") or "")
    implementation_files = (
        Path(__file__),
        Path(__file__).with_name("static_allocation_v10.py"),
        Path(__file__).with_name("static_allocation_v9.py"),
        Path(__file__).with_name("static_allocation_batch.py"),
        Path(__file__).with_name("static_allocation_parameters.py"),
        Path(__file__).with_name("static_allocation_research.py"),
        Path(__file__).with_name("portfolio_strategy.py"),
        Path(__file__).parent / "core" / "execution.py",
    )
    contract = {
        "spec_hash": fingerprint(spec),
        "protocol_hash": fingerprint(V10_PROTOCOL),
        "snapshot_sha256": expected_sha,
        "implementation_hashes": {str(path.relative_to(Path(__file__).parents[3])): _file_sha256(path) for path in implementation_files},
    }
    contract_path = directory / "run-contract.json"
    if contract_path.exists():
        if json.loads(contract_path.read_text(encoding="utf-8")) != contract:
            raise ValueError("V10 恢复运行的合同、协议、输入或计算代码已经变化；请使用新的 research_id")
    else:
        _atomic_json(contract_path, contract)
    raw = _load_snapshot(snapshot_path, expected_sha256=expected_sha)
    current_config = load_json_config(PORTFOLIO_STRATEGIES_CONFIG_PATH)
    if portfolio_config_hash(current_config) != portfolio_config_hash(raw["config"]):
        raise ValueError("正式配置与 V10 冻结快照中的基准配置不一致")
    strategy = raw["config"]["strategies"]["core_cny_multi_asset"]
    baseline_cells = cells_from_formal_core_strategy(strategy)
    prepared = prepare_portfolio_inputs(
        strategy=strategy,
        config=raw["config"],
        score_frame=raw["scores"],
        bars=raw["bars"],
        calendars=raw["calendars"],
        macro_frame=raw["macro"],
        use_historical_proxies=True,
    )
    inputs = BatchInputs(prepared)
    formal_policy = static_rebalance_policy_from_strategy(strategy)
    baseline_row, baseline_replay = replay_record(inputs, baseline_cells, formal_policy)
    baseline_nav = baseline_replay["navs"][0]
    baseline_row["allocation"] = allocation_from_cells(baseline_cells)
    baseline_row["severe_drawdown_mean"] = float(severe_drawdown_mean(baseline_nav)[0])
    baseline_row["downside_capture_ratio"] = 100.0
    parity = scalar_parity(inputs, [baseline_row["allocation"]], policies=[formal_policy, POLICIES["drift_3pct"]])

    manifest = build_pairwise_search_manifest(baseline_cells)
    entries = manifest["allocations"]
    baseline_index = next(index for index, item in enumerate(entries) if "baseline" in item["families"])
    _atomic_json(directory / "pairwise-search-manifest.json.gz", manifest, compress=True)
    initial_matrix = _run_screening(
        inputs,
        entries,
        list(range(len(entries))),
        directory / "screening-initial",
        baseline_row,
        baseline_nav,
        batch_size=batch_size,
        progress=progress,
    )
    seed_indices = _seed_allocation_indices(initial_matrix)
    refinements = _refinement_entries(entries, baseline_cells, seed_indices)
    refinement_start = len(entries)
    entries.extend(refinements)
    if refinements:
        refinement_matrix = _run_screening(
            inputs,
            entries,
            list(range(refinement_start, len(entries))),
            directory / "screening-refinement",
            baseline_row,
            baseline_nav,
            batch_size=batch_size,
            progress=progress,
        )
        matrix = {
            name: np.concatenate([initial_matrix[name], refinement_matrix[name]], axis=0)
            for name in initial_matrix
        }
    else:
        matrix = initial_matrix
    _save_npz(directory / "screening-matrix.npz", matrix)
    _atomic_json(
        directory / "allocation-ledger.json.gz",
        {"entries": entries, "seed_indices": seed_indices, "refinement_start": refinement_start},
        compress=True,
    )
    finalists = _finalist_allocations(matrix, entries, baseline_index)
    policy_rows = _final_policy_rows(
        inputs,
        entries,
        finalists,
        baseline_row,
        baseline_nav,
        batch_size=batch_size,
        progress=progress,
    )
    rankings = _style_rankings(policy_rows, baseline_row)
    review_cache: dict[str, dict[str, Any]] = {}
    representatives: list[dict[str, Any]] = []
    for style, ranked in rankings.items():
        for row in ranked[:12]:
            candidate_id = row["candidate_id"]
            if candidate_id not in review_cache:
                progress(f"V10 完整稳健性复核：{style} 候选")
                review_cache[candidate_id] = _full_review(inputs, row, baseline_cells)
            if review_cache[candidate_id]["review"]["complete_passed"]:
                representatives.append({**review_cache[candidate_id], "style": style})
                break
    decay = selection_decay(matrix["block_sums"], np.asarray([part.shape[0] for part in np.array_split(np.arange(len(inputs.dates) - 1), 12)]), complete=True)
    result = {
        "research_version": "V10",
        "research_id": research_id,
        "generated_at": datetime.now(UTC).isoformat(),
        "protocol": V10_PROTOCOL,
        "protocol_hash": fingerprint(V10_PROTOCOL),
        "source_snapshot": {
            "path": str(snapshot_path),
            "sha256": expected_sha,
            "market_data_revision_id": raw["market_data_revision_id"],
            "input_status": raw["input_status"],
        },
        "config_hash": portfolio_config_hash(raw["config"]),
        "sample": {"start": inputs.dates[0].isoformat(), "end": inputs.dates[-1].isoformat(), "valuation_days": len(inputs.dates)},
        "baseline": baseline_row,
        "search": {
            **{key: value for key, value in manifest.items() if key != "allocations"},
            "seed_count": len(seed_indices),
            "refinement_allocation_count": len(refinements),
            "total_unique_allocations": len(entries),
            "screening_replays": len(matrix["allocation_index"]),
            "finalist_allocations": len(finalists),
            "final_policy_replays": len(policy_rows),
            "selection_decay": {key: value for key, value in decay.items() if key != "test_rank_percentiles"},
        },
        "representatives": representatives,
        "style_candidate_counts": {style: len(rows) for style, rows in rankings.items()},
        "final_policy_rows": policy_rows,
        "engine_parity": parity,
        "proxy_identifiability": {
            "early_proxy_limitation": "563020 与 159209 在部分早期历史共用 515180，代理期不能识别两只真实产品的相对优劣。",
            "all_real_common_start": next(item["start"].isoformat() for item in window_specs(inputs) if item["id"] == "real_etf_common"),
        },
        "writes_database": False,
        "writes_configuration": False,
        "writes_external_system": False,
    }
    _atomic_json(directory / "result.json", result)
    _atomic_json(directory / "spec.json", spec)
    return result


def rebuild_v10_final_review(
    source_directory: Path, *, target_directory: Path, batch_size: int = 512, progress: Any = print
) -> dict[str, Any]:
    """Reuse frozen screening evidence after a selection-layer correction.

    This intentionally does not reuse a partially selected final table.  The
    complete screening matrix and allocation ledger are immutable inputs; the
    target receives a new report id, contract provenance, all-rule replay and
    full robustness reviews.
    """

    source_result = json.loads((source_directory / "result.json").read_text(encoding="utf-8"))
    with gzip.open(source_directory / "allocation-ledger.json.gz", "rt", encoding="utf-8") as handle:
        ledger = json.load(handle)
    matrix = _load_npz(source_directory / "screening-matrix.npz")
    entries = ledger["entries"]
    snapshot = source_result["source_snapshot"]
    raw = _load_snapshot(Path(snapshot["path"]), expected_sha256=str(snapshot["sha256"]))
    strategy = raw["config"]["strategies"]["core_cny_multi_asset"]
    baseline_cells = cells_from_formal_core_strategy(strategy)
    prepared = prepare_portfolio_inputs(
        strategy=strategy,
        config=raw["config"],
        score_frame=raw["scores"],
        bars=raw["bars"],
        calendars=raw["calendars"],
        macro_frame=raw["macro"],
        use_historical_proxies=True,
    )
    inputs = BatchInputs(prepared)
    formal_policy = static_rebalance_policy_from_strategy(strategy)
    baseline, baseline_replay = replay_record(inputs, baseline_cells, formal_policy)
    baseline["allocation"] = allocation_from_cells(baseline_cells)
    baseline_nav = baseline_replay["navs"][0]
    baseline["severe_drawdown_mean"] = float(severe_drawdown_mean(baseline_nav)[0])
    baseline["downside_capture_ratio"] = 100.0
    baseline_index = next(index for index, item in enumerate(entries) if "baseline" in item["families"])
    finalists = _finalist_allocations(matrix, entries, baseline_index)
    policy_rows = _final_policy_rows(
        inputs, entries, finalists, baseline, baseline_nav, batch_size=batch_size, progress=progress
    )
    rankings = _style_rankings(policy_rows, baseline)
    cache: dict[str, dict[str, Any]] = {}
    representatives = []
    for style, ranked in rankings.items():
        for row in ranked[:12]:
            if row["candidate_id"] not in cache:
                progress(f"V10 修订版完整稳健性复核：{style} 候选")
                cache[row["candidate_id"]] = _full_review(inputs, row, baseline_cells)
            if cache[row["candidate_id"]]["review"]["complete_passed"]:
                representatives.append({**cache[row["candidate_id"]], "style": style})
                break
    target_directory.mkdir(parents=True, exist_ok=True)
    result = {
        **source_result,
        "research_id": target_directory.name,
        "generated_at": datetime.now(UTC).isoformat(),
        "baseline": baseline,
        "representatives": representatives,
        "style_candidate_counts": {style: len(rows) for style, rows in rankings.items()},
        "final_policy_rows": policy_rows,
        "search": {
            **source_result["search"],
            "finalist_allocations": len(finalists),
            "final_policy_replays": len(policy_rows),
            "selection_layer_revision": "round_robin_support_pattern_v1",
            "screening_source_directory": str(source_directory),
            "screening_source_result_sha256": _file_sha256(source_directory / "result.json"),
        },
    }
    _atomic_json(target_directory / "result.json", result)
    _atomic_json(
        target_directory / "rebuild-contract.json",
        {
            "source_result_sha256": _file_sha256(source_directory / "result.json"),
            "source_matrix_sha256": _file_sha256(source_directory / "screening-matrix.npz"),
            "source_ledger_sha256": _file_sha256(source_directory / "allocation-ledger.json.gz"),
            "selection_layer_revision": "round_robin_support_pattern_v1",
        },
    )
    return result
