"""V11 core static-allocation research with explicit replacement evidence."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from alphanexus.backtest.portfolio_strategy import portfolio_config_hash, prepare_portfolio_inputs
from alphanexus.backtest.static_allocation_batch import BatchInputs
from alphanexus.backtest.static_allocation_parameters import (
    allocation_from_cells,
    cells_from_formal_core_strategy,
    fingerprint,
    has_whole_percentage_parameters,
    normalize_inactive,
    usd_asset_weight,
)
from alphanexus.backtest.static_allocation_research import static_rebalance_policy_from_strategy
from alphanexus.backtest.static_allocation_v9 import replay_record, scalar_parity, window_specs
from alphanexus.backtest.static_allocation_v10 import (
    build_pairwise_search_manifest,
    parameter_block_levels,
    severe_drawdown_mean,
)
from alphanexus.backtest.static_allocation_v10_research import (
    POLICIES,
    _atomic_json,
    _file_sha256,
    _final_policy_rows,
    _finalist_allocations,
    _full_review,
    _load_snapshot,
    _refinement_entries,
    _run_screening,
    _save_npz,
    _seed_allocation_indices,
)
from alphanexus.backtest.static_allocation_v11 import (
    V11_PROTOCOL,
    candidate_tier,
    diversified_equity_sleeves,
    total_gold_weight,
)
from alphanexus.backtest.strategy_evaluation import selection_decay
from alphanexus.config import PORTFOLIO_STRATEGIES_CONFIG_PATH, load_json_config


def _validate_v11_contract(spec: dict[str, Any]) -> None:
    """Keep every decision-changing V11 boundary in the frozen contract."""

    constraints = spec["constraints"]
    expected = {
        "min_cash_weight": V11_PROTOCOL["cash_floor"],
        "max_usd_exposure": V11_PROTOCOL["usd_asset_max_weight"],
        "max_total_gold_weight": V11_PROTOCOL["max_total_gold_weight"],
        "max_drawdown_delta": V11_PROTOCOL["drawdown_allowance"],
        "recommendation_drawdown_delta": V11_PROTOCOL["recommendation_drawdown_allowance"],
        "min_neighbour_pass_rate": V11_PROTOCOL["neighbour_minimum_pass_rate"],
        "recommendation_neighbour_pass_rate": V11_PROTOCOL[
            "recommendation_neighbour_pass_rate"
        ],
        "maximum_subclass_weight": V11_PROTOCOL["maximum_subclass_weight"],
        "minimum_active_assets_per_equity_sleeve": V11_PROTOCOL[
            "minimum_active_assets_per_equity_sleeve"
        ],
    }
    mismatches = [
        key
        for key, value in expected.items()
        if key not in constraints or abs(float(constraints[key]) - float(value)) > 1e-12
    ]
    if mismatches:
        raise ValueError("V11 合同与执行协议不一致：" + "、".join(mismatches))
    selection = spec["selection"]
    if selection.get("method") != "pareto_then_lexicographic":
        raise ValueError("V11 必须先做 Pareto 筛选，再按公开字典序选择")
    if selection.get("rebalance_count_hard_limit") is not None:
        raise ValueError("V11 不设置再平衡次数硬上限")


def _run_contract(spec: dict[str, Any], directory: Path) -> dict[str, Any]:
    implementation_files = (
        Path(__file__),
        Path(__file__).with_name("static_allocation_v11.py"),
        Path(__file__).with_name("static_allocation_v10_research.py"),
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
        "protocol_hash": fingerprint(V11_PROTOCOL),
        "snapshot_sha256": spec["input_snapshot"]["sha256"],
        "compatibility_hashes": {
            item["version"]: item["sha256"] for item in spec["compatibility_inputs"]
        },
        "implementation_hashes": {
            str(path.relative_to(Path(__file__).parents[3])): _file_sha256(path)
            for path in implementation_files
        },
    }
    path = directory / "run-contract.json"
    if path.exists():
        if json.loads(path.read_text(encoding="utf-8")) != contract:
            raise ValueError("V11 恢复运行的合同、输入或计算代码已经变化；请使用新的 research_id")
    else:
        _atomic_json(path, contract)
    return contract


def _verified_json(path: Path, sha256: str) -> Any:
    if _file_sha256(path) != sha256:
        raise ValueError(f"历史候选文件 SHA-256 不一致：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _historical_anchors(spec: dict[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for source in spec.get("compatibility_inputs", []):
        path = Path(str(source["path"]))
        payload = _verified_json(path, str(source["sha256"]))
        version = str(source["version"])
        if version == "V9.3":
            rows = [
                {
                    "label": f"V9.3 {item['style']}",
                    "parameters": item["reviewed"]["parameters"],
                    "original_policy_id": item["reviewed"]["policy"]["policy_id"],
                }
                for item in payload
            ]
        elif version == "V10":
            rows = [
                {
                    "label": f"V10 {item['style']}",
                    "parameters": item["parameters"],
                    "original_policy_id": item["policy"]["policy_id"],
                }
                for item in payload["representatives"]
            ]
        else:
            raise ValueError(f"不支持的历史候选版本：{version}")
        for row in rows:
            result.append({**row, "version": version, "source_path": str(path)})
    return result


def _inject_anchors(
    entries: list[dict[str, Any]], anchors: list[dict[str, Any]], baseline_cells: dict[str, float]
) -> list[dict[str, Any]]:
    by_id = {item["allocation_id"]: index for index, item in enumerate(entries)}
    result = []
    for anchor in anchors:
        cells = normalize_inactive(anchor["parameters"], baseline_cells)
        allocation = allocation_from_cells(cells)
        allocation_id = fingerprint({key: round(value, 12) for key, value in allocation.items()})
        if allocation_id not in by_id:
            by_id[allocation_id] = len(entries)
            entries.append(
                {
                    "allocation_id": allocation_id,
                    "parameters": cells,
                    "allocation": allocation,
                    "families": ["historical_anchor"],
                }
            )
        else:
            families = entries[by_id[allocation_id]]["families"]
            if "historical_anchor" not in families:
                families.append("historical_anchor")
        result.append({**anchor, "parameters": cells, "allocation_index": by_id[allocation_id]})
    return result


def _v11_neighbour_rate(reviewed: dict[str, Any], *, core_weight: float) -> dict[str, Any]:
    valid = []
    for item in reviewed["review"]["neighbours"]:
        cells = item["parameters"]
        if cells["B52"] < V11_PROTOCOL["cash_floor"] - 1e-12:
            continue
        if usd_asset_weight(cells) > V11_PROTOCOL["usd_asset_max_weight"] + 1e-12:
            continue
        if total_gold_weight(cells, core_weight=core_weight) > V11_PROTOCOL["max_total_gold_weight"] + 1e-12:
            continue
        valid.append(item)
    rate = sum(item["risk_review"]["passed"] for item in valid) / len(valid) if valid else 1.0
    reviewed["review"]["valid_neighbour_count"] = len(valid)
    reviewed["review"]["neighbour_pass_rate"] = rate
    reviewed["review"]["complete_passed"] = bool(
        reviewed["review"]["passed"]
        and not reviewed["review"]["rolling_summary"]["severe_instability"]
        and rate >= V11_PROTOCOL["neighbour_minimum_pass_rate"] - 1e-12
    )
    return reviewed


def _preeligible(
    row: dict[str, Any], baseline: dict[str, Any], *, core_weight: float, diversified: bool | None
) -> bool:
    cells = row["parameters"]
    if not row["risk_review"]["passed"] or not has_whole_percentage_parameters(cells):
        return False
    if cells["B52"] < V11_PROTOCOL["cash_floor"] - 1e-12:
        return False
    if usd_asset_weight(cells) > V11_PROTOCOL["usd_asset_max_weight"] + 1e-12:
        return False
    if total_gold_weight(cells, core_weight=core_weight) > V11_PROTOCOL["max_total_gold_weight"] + 1e-12:
        return False
    is_diversified = diversified_equity_sleeves(cells)
    if diversified is not None and is_diversified != diversified:
        return False
    b = baseline["summary"]
    return bool(
        row["summary"]["annualized_return"] > b["annualized_return"] + 1e-10
        or (row["summary"]["sharpe_ratio"] or -999) > (b["sharpe_ratio"] or -999) + 1e-10
    )


def _style_rankings(
    rows: list[dict[str, Any]], baseline: dict[str, Any], *, core_weight: float
) -> dict[str, list[dict[str, Any]]]:
    b = baseline["summary"]
    diversified = [row for row in rows if _preeligible(row, baseline, core_weight=core_weight, diversified=True)]
    concentrated = [row for row in rows if _preeligible(row, baseline, core_weight=core_weight, diversified=False)]
    defensive = [
        row
        for row in diversified
        if row["severe_drawdown_mean"] <= baseline["severe_drawdown_mean"] + 1e-12
        and row["downside_capture_ratio"] <= 100 + 1e-12
    ]
    balanced = [
        row
        for row in diversified
        if row["summary"]["annualized_return"]
        >= b["annualized_return"] + V11_PROTOCOL["minimum_balanced_return_improvement"] - 1e-12
        and (row["summary"]["sharpe_ratio"] or -999) >= (b["sharpe_ratio"] or -999) - 1e-12
    ]
    growth = [
        row
        for row in diversified
        if row["summary"]["annualized_return"]
        >= b["annualized_return"] + V11_PROTOCOL["minimum_balanced_return_improvement"] - 1e-12
    ]
    pools = {
        "少改动型": _pareto_rows(
            diversified,
            ("distance_min", "return_max", "drawdown_max", "sharpe_max", "turnover_min"),
        ),
        "防守型": _pareto_rows(
            defensive,
            ("severe_min", "capture_min", "return_max", "drawdown_max", "turnover_min"),
        ),
        "全局均衡型": _pareto_rows(
            balanced,
            ("return_max", "drawdown_max", "sharpe_max", "severe_min", "capture_min", "turnover_min"),
        ),
        "收益增强型": _pareto_rows(
            growth,
            ("return_max", "drawdown_max", "sharpe_max", "turnover_min"),
        ),
        "集中观察型": _pareto_rows(
            concentrated,
            ("return_max", "drawdown_max", "sharpe_max", "severe_min", "capture_min", "turnover_min"),
        ),
    }
    return {
        "少改动型": sorted(
            pools["少改动型"],
            key=lambda row: (
                row["distance_from_baseline"],
                row["summary"]["turnover_subsequent"],
                -row["summary"]["annualized_return"],
                row["candidate_id"],
            ),
        ),
        "防守型": sorted(
            pools["防守型"],
            key=lambda row: (
                row["severe_drawdown_mean"],
                row["downside_capture_ratio"],
                -row["summary"]["annualized_return"],
                row["summary"]["turnover_subsequent"],
                row["candidate_id"],
            ),
        ),
        "全局均衡型": sorted(
            pools["全局均衡型"],
            key=lambda row: (
                -row["summary"]["max_drawdown"],
                -(row["summary"]["sharpe_ratio"] or -999),
                -row["summary"]["annualized_return"],
                row["summary"]["turnover_subsequent"],
                row["candidate_id"],
            ),
        ),
        "收益增强型": sorted(
            pools["收益增强型"],
            key=lambda row: (
                -row["summary"]["annualized_return"],
                -(row["summary"]["sharpe_ratio"] or -999),
                row["summary"]["turnover_subsequent"],
                row["candidate_id"],
            ),
        ),
        "集中观察型": sorted(
            pools["集中观察型"],
            key=lambda row: (
                -row["summary"]["annualized_return"],
                -(row["summary"]["sharpe_ratio"] or -999),
                row["summary"]["turnover_subsequent"],
                row["candidate_id"],
            ),
        ),
    }


def _pareto_rows(rows: list[dict[str, Any]], dimensions: tuple[str, ...]) -> list[dict[str, Any]]:
    """Return the non-dominated rows for public, style-specific objectives."""

    def values(row: dict[str, Any]) -> tuple[float, ...]:
        summary = row["summary"]
        lookup = {
            "distance_min": -float(row["distance_from_baseline"]),
            "return_max": float(summary["annualized_return"]),
            "drawdown_max": float(summary["max_drawdown"]),
            "sharpe_max": float(summary["sharpe_ratio"] or -999),
            "turnover_min": -float(summary["turnover_subsequent"]),
            "severe_min": -float(row["severe_drawdown_mean"]),
            "capture_min": -float(row["downside_capture_ratio"]),
        }
        return tuple(lookup[name] for name in dimensions)

    frontier: list[tuple[dict[str, Any], tuple[float, ...]]] = []
    for row in sorted(rows, key=lambda item: item["candidate_id"]):
        current = values(row)
        if any(
            all(left >= right - 1e-12 for left, right in zip(other, current, strict=True))
            and any(left > right + 1e-12 for left, right in zip(other, current, strict=True))
            for _, other in frontier
        ):
            continue
        frontier = [
            (existing, other)
            for existing, other in frontier
            if not (
                all(left >= right - 1e-12 for left, right in zip(current, other, strict=True))
                and any(left > right + 1e-12 for left, right in zip(current, other, strict=True))
            )
        ]
        frontier.append((row, current))
    return [row for row, _ in frontier]


def _select_representatives(
    rankings: dict[str, list[dict[str, Any]]],
    inputs: BatchInputs,
    baseline: dict[str, Any],
    baseline_cells: dict[str, float],
    *,
    core_weight: float,
    progress: Any,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    cache: dict[str, dict[str, Any]] = {}
    selected: list[dict[str, Any]] = []
    used: set[str] = set()
    for style, ranked in rankings.items():
        for row in ranked[: V11_PROTOCOL["maximum_full_reviews_per_style"]]:
            candidate_id = row["candidate_id"]
            if candidate_id not in cache:
                progress(f"V11 完整稳健性复核：{style} 候选")
                reviewed = _full_review(
                    inputs,
                    row,
                    baseline_cells,
                    protocol=V11_PROTOCOL,
                    include_policy_comparison=False,
                    bootstrap_draws=0,
                )
                cache[candidate_id] = _v11_neighbour_rate(reviewed, core_weight=core_weight)
            reviewed = cache[candidate_id]
            tier = candidate_tier(reviewed, baseline, core_weight=core_weight)
            required_tier = "集中观察" if style == "集中观察型" else "默认推荐"
            if tier["tier"] == required_tier and candidate_id not in used:
                selected.append({**reviewed, "style": style, "classification": tier})
                used.add(candidate_id)
                break
    return selected, cache


def run_static_allocation_v11(
    spec: dict[str, Any], *, artifact_root: Path, batch_size: int = 512, progress: Any = print
) -> dict[str, Any]:
    """Run V11 on an immutable clean snapshot without touching the live database."""

    research_id = str(spec["research_id"])
    directory = artifact_root / research_id
    directory.mkdir(parents=True, exist_ok=True)
    _validate_v11_contract(spec)
    contract = _run_contract(spec, directory)
    snapshot = spec["input_snapshot"]
    snapshot_path = Path(str(snapshot["path"]))
    snapshot_sha = str(snapshot["sha256"])
    raw = _load_snapshot(snapshot_path, expected_sha256=snapshot_sha)
    current_config = load_json_config(PORTFOLIO_STRATEGIES_CONFIG_PATH)
    if portfolio_config_hash(current_config) != portfolio_config_hash(raw["config"]):
        raise ValueError("正式配置与 V11 冻结快照中的基准配置不一致")
    core_weight = float(raw["config"]["portfolio_layer"]["core_weight"])
    fixed_satellite_gold = float(spec["constraints"].get("fixed_satellite_gold_weight", 0.0))
    if fixed_satellite_gold > V11_PROTOCOL["max_total_gold_weight"] + 1e-12:
        raise ValueError("卫星黄金本身已超过总资产黄金上限")
    maximum_core_gold_pp = math.floor(
        (V11_PROTOCOL["max_total_gold_weight"] - fixed_satellite_gold) / core_weight * 100 + 1e-12
    )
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
    parity = scalar_parity(inputs, [baseline["allocation"]], policies=[formal_policy, POLICIES["drift_3pct"]])

    manifest = build_pairwise_search_manifest(
        baseline_cells,
        maximum_allocations=V11_PROTOCOL["maximum_pairwise_allocations"],
        gold_max=maximum_core_gold_pp,
        internal_step_pp=V11_PROTOCOL["internal_step_pp"],
        usd_asset_max_weight=V11_PROTOCOL["usd_asset_max_weight"],
        protocol=V11_PROTOCOL,
    )
    entries = manifest.pop("allocations")
    anchors = _inject_anchors(entries, _historical_anchors(spec), baseline_cells)
    baseline_index = next(index for index, item in enumerate(entries) if "baseline" in item["families"])
    search_indices = [
        index
        for index, item in enumerate(entries)
        if total_gold_weight(item["parameters"], core_weight=core_weight)
        <= V11_PROTOCOL["max_total_gold_weight"] + 1e-12
    ]
    initial_matrix = _run_screening(
        inputs,
        entries,
        search_indices,
        directory / "screening-initial",
        baseline,
        baseline_nav,
        batch_size=batch_size,
        progress=progress,
        protocol=V11_PROTOCOL,
        version_label="V11",
    )
    seed_indices = _seed_allocation_indices(initial_matrix)
    levels = parameter_block_levels(
        baseline_cells,
        gold_max=maximum_core_gold_pp,
        internal_step_pp=V11_PROTOCOL["internal_step_pp"],
    )
    refinements = _refinement_entries(
        entries,
        baseline_cells,
        seed_indices,
        levels=levels,
        protocol=V11_PROTOCOL,
    )
    refinement_start = len(entries)
    entries.extend(refinements)
    if refinements:
        refinement_matrix = _run_screening(
            inputs,
            entries,
            list(range(refinement_start, len(entries))),
            directory / "screening-refinement",
            baseline,
            baseline_nav,
            batch_size=batch_size,
            progress=progress,
            protocol=V11_PROTOCOL,
            version_label="V11",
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
        {"entries": entries, "anchors": anchors, "seed_indices": seed_indices, "refinement_start": refinement_start},
        compress=True,
    )
    forced = list(dict.fromkeys(anchor["allocation_index"] for anchor in anchors))
    finalists = _finalist_allocations(
        matrix,
        entries,
        baseline_index,
        protocol=V11_PROTOCOL,
        forced_indices=forced,
    )
    policy_rows = _final_policy_rows(
        inputs,
        entries,
        finalists,
        baseline,
        baseline_nav,
        batch_size=batch_size,
        progress=progress,
        version_label="V11",
    )
    rankings = _style_rankings(policy_rows, baseline, core_weight=core_weight)
    representatives, review_cache = _select_representatives(
        rankings,
        inputs,
        baseline,
        baseline_cells,
        core_weight=core_weight,
        progress=progress,
    )
    compatibility = []
    for anchor in anchors:
        row = next(
            item
            for item in policy_rows
            if item["allocation_index"] == anchor["allocation_index"]
            and item["policy"]["policy_id"] == anchor["original_policy_id"]
        )
        if row["candidate_id"] not in review_cache:
            progress(f"V11 历史兼容复核：{anchor['label']}")
            reviewed = _full_review(
                inputs,
                row,
                baseline_cells,
                protocol=V11_PROTOCOL,
                include_policy_comparison=False,
                bootstrap_draws=0,
            )
            review_cache[row["candidate_id"]] = _v11_neighbour_rate(reviewed, core_weight=core_weight)
        reviewed = review_cache[row["candidate_id"]]
        compatibility.append(
            {
                **reviewed,
                "label": anchor["label"],
                "source_version": anchor["version"],
                "classification": candidate_tier(reviewed, baseline, core_weight=core_weight),
            }
        )
    block_sizes = np.asarray(
        [part.shape[0] for part in np.array_split(np.arange(len(inputs.dates) - 1), 12)]
    )
    decay = selection_decay(matrix["block_sums"], block_sizes, complete=True)
    result = {
        "research_version": "V11",
        "research_id": research_id,
        "generated_at": datetime.now(UTC).isoformat(),
        "protocol": V11_PROTOCOL,
        "protocol_hash": fingerprint(V11_PROTOCOL),
        "run_contract": contract,
        "source_snapshot": {
            "path": str(snapshot_path),
            "sha256": snapshot_sha,
            "market_data_revision_id": raw["market_data_revision_id"],
            "input_status": raw["input_status"],
        },
        "config_hash": portfolio_config_hash(raw["config"]),
        "portfolio_layer": {
            "core_weight": core_weight,
            "fixed_satellite_gold_weight": fixed_satellite_gold,
            "maximum_core_gold_percentage_points": maximum_core_gold_pp,
        },
        "sample": {
            "start": inputs.dates[0].isoformat(),
            "end": inputs.dates[-1].isoformat(),
            "valuation_days": len(inputs.dates),
        },
        "baseline": baseline,
        "search": {
            **manifest,
            "seed_count": len(seed_indices),
            "refinement_allocation_count": len(refinements),
            "total_unique_allocations": len(entries),
            "screening_replays": len(matrix["allocation_index"]),
            "finalist_allocations": len(finalists),
            "final_policy_replays": len(policy_rows),
            "historical_anchor_count": len(anchors),
            "selection_decay": {
                key: value for key, value in decay.items() if key != "test_rank_percentiles"
            },
        },
        "representatives": representatives,
        "compatibility_reviews": compatibility,
        "style_candidate_counts": {style: len(rows) for style, rows in rankings.items()},
        "final_policy_rows": policy_rows,
        "engine_parity": parity,
        "proxy_identifiability": {
            "early_proxy_limitation": "563020 与 159209 在部分早期历史共用 515180，代理期不能识别两只真实产品的相对优劣。",
            "all_real_common_start": next(
                item["start"].isoformat() for item in window_specs(inputs) if item["id"] == "real_etf_common"
            ),
        },
        "writes_database": False,
        "writes_configuration": False,
        "writes_external_system": False,
    }
    _atomic_json(directory / "result.json", result)
    _atomic_json(directory / "spec.json", spec)
    return result
