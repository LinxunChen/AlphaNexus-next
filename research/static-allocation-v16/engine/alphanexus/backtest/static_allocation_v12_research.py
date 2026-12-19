"""V12 static-allocation search: common market inputs and compact evidence."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from alphanexus.backtest.portfolio_strategy import portfolio_config_hash, prepare_portfolio_market_inputs
from alphanexus.backtest.static_allocation_batch import BatchInputs
from alphanexus.backtest.static_allocation_parameters import (
    allocation_from_cells,
    cells_from_formal_core_strategy,
    fingerprint,
    has_whole_percentage_parameters,
    usd_asset_weight,
)
from alphanexus.backtest.static_allocation_research import (
    REBALANCE_POLICY_GRID,
    RebalancePolicy,
    static_rebalance_policy_from_strategy,
)
from alphanexus.backtest.static_allocation_v9 import replay_record, scalar_parity, window_specs
from alphanexus.backtest.static_allocation_v10 import build_pairwise_search_manifest, severe_drawdown_mean
from alphanexus.backtest.static_allocation_v10_research import (
    _atomic_json,
    _file_sha256,
    _final_policy_rows,
    _finalist_allocations,
    _full_review,
    _refinement_entries,
    _run_screening,
    _save_npz,
    _seed_allocation_indices,
)
from alphanexus.backtest.static_allocation_v11_research import _pareto_rows
from alphanexus.backtest.static_allocation_v12 import (
    V12_PROTOCOL,
    active_equity_subclasses,
    candidate_tier,
    diversified_equity_sleeves,
    total_gold_weight,
)
from alphanexus.backtest.strategy_evaluation import selection_decay
from alphanexus.config import PORTFOLIO_STRATEGIES_CONFIG_PATH, load_json_config

if TYPE_CHECKING:
    from collections.abc import Mapping


def _validate_v12_contract(spec: Mapping[str, object]) -> None:
    constraints = dict(spec["constraints"])
    expected = {
        "min_cash_weight": V12_PROTOCOL["cash_floor"], "max_usd_exposure": V12_PROTOCOL["usd_asset_max_weight"],
        "max_total_gold_weight": V12_PROTOCOL["max_total_gold_weight"], "max_drawdown_delta": V12_PROTOCOL["drawdown_allowance"],
        "recommendation_drawdown_delta": V12_PROTOCOL["recommendation_drawdown_allowance"],
        "min_neighbour_pass_rate": V12_PROTOCOL["neighbour_minimum_pass_rate"],
        "recommendation_neighbour_pass_rate": V12_PROTOCOL["recommendation_neighbour_pass_rate"],
        "maximum_subclass_weight": V12_PROTOCOL["maximum_subclass_weight"],
        "minimum_active_assets_per_equity_sleeve": V12_PROTOCOL["minimum_active_assets_per_equity_sleeve"],
    }
    bad = [key for key, value in expected.items() if abs(float(constraints.get(key, float("nan"))) - float(value)) > 1e-12]
    if bad:
        raise ValueError("V12 合同与执行协议不一致：" + "、".join(bad))
    grid = dict(spec["parameter_grid"])
    if grid.get("search_strategy") != V12_PROTOCOL["search_strategy"]:
        raise ValueError("V12 必须使用成对覆盖后局部精炼搜索")
    rule = dict(spec["rule_grid"])
    if rule.get("drift_basis") != "whole_investable_assets" or rule.get("drift_scaling") != "fixed_core_weight":
        raise ValueError("V12 再平衡必须使用 Excel 的全资产偏离口径")
    if dict(spec["selection"]).get("method") != "pareto_then_lexicographic":
        raise ValueError("V12 必须先做 Pareto 筛选，再按公开字典序选择")


def _run_contract(spec: Mapping[str, object], inputs: Mapping[str, object], directory: Path) -> dict[str, object]:
    implementation_files = [Path(__file__), Path(__file__).with_name("static_allocation_v12.py"), Path(__file__).with_name("static_allocation_batch.py"), Path(__file__).with_name("static_allocation_research.py"), Path(__file__).with_name("static_allocation_v10_research.py"), Path(__file__).with_name("portfolio_strategy.py")]
    contract = {
        "spec_hash": fingerprint(spec), "protocol_hash": fingerprint(V12_PROTOCOL),
        "market_data_revision_id": inputs["market_data_revision_id"],
        "input_content_hash": fingerprint({"bars": inputs["bars"].to_json(orient="table"), "macro": inputs["macro"].to_json(orient="table")}),
        "implementation_hashes": {str(path.relative_to(Path(__file__).parents[3])): _file_sha256(path) for path in implementation_files},
    }
    path = directory / "run-contract.json"
    if path.exists() and json.loads(path.read_text(encoding="utf-8")) != contract:
        raise ValueError("V12 恢复运行的合同、行情或计算代码已经变化；请使用新的 research_id")
    if not path.exists():
        _atomic_json(path, contract)
    return contract


def _whole_asset_policies(core_weight: float) -> tuple[RebalancePolicy, ...]:
    # V9 kept a few historical ids (``drift_1pct`` and
    # ``quarterly_or_drift_1pct``).  V12 names the full Cartesian grid
    # consistently by inspection frequency, so normalize only those aliases
    # before looking policies up by id.
    normalized_ids = {
        "drift_1pct": "daily_drift_1pct",
        "drift_3pct": "daily_drift_3pct",
        "quarterly_or_drift_1pct": "quarterly_or_daily_1pct",
        "quarterly_or_drift_3pct": "quarterly_or_daily_3pct",
    }
    return tuple(
        replace(
            policy,
            policy_id=normalized_ids.get(policy.policy_id, policy.policy_id),
            drift_basis="whole_investable_assets",
            drift_scaling="fixed_core_weight",
            fixed_core_weight=core_weight,
        )
        for policy in REBALANCE_POLICY_GRID
    )


def _neighbour_rate(
    reviewed: dict[str, Any], *, core_weight: float, protocol: Mapping[str, Any] = V12_PROTOCOL
) -> dict[str, Any]:
    valid = []
    for neighbour in reviewed["review"]["neighbours"]:
        cells = neighbour["parameters"]
        if cells["B52"] < protocol["cash_floor"] - 1e-12 or usd_asset_weight(cells) > protocol["usd_asset_max_weight"] + 1e-12:
            continue
        if total_gold_weight(cells, core_weight=core_weight) > protocol["max_total_gold_weight"] + 1e-12:
            continue
        valid.append(neighbour)
    rate = sum(item["risk_review"]["passed"] for item in valid) / len(valid) if valid else None
    reviewed["review"] = {**reviewed["review"], "valid_neighbour_count": len(valid), "neighbour_pass_rate": rate,
        "complete_passed": bool(
            reviewed["review"]["passed"]
            and rate is not None
            and rate >= protocol["neighbour_minimum_pass_rate"] - 1e-12
        )}
    return reviewed


def _eligible(
    row: dict[str, Any],
    baseline: dict[str, Any],
    *,
    core_weight: float,
    diversified: bool | None,
    protocol: Mapping[str, Any] = V12_PROTOCOL,
) -> bool:
    cells = row["parameters"]
    if not row["risk_review"]["passed"] or not has_whole_percentage_parameters(cells):
        return False
    if cells["B52"] < protocol["cash_floor"] - 1e-12 or usd_asset_weight(cells) > protocol["usd_asset_max_weight"] + 1e-12:
        return False
    if total_gold_weight(cells, core_weight=core_weight) > protocol["max_total_gold_weight"] + 1e-12:
        return False
    if diversified is not None and diversified_equity_sleeves(cells) != diversified:
        return False
    return bool(row["summary"]["annualized_return"] > baseline["summary"]["annualized_return"] + 1e-10 or (row["summary"]["sharpe_ratio"] or -999) > (baseline["summary"]["sharpe_ratio"] or -999) + 1e-10)


def _style_rankings(
    rows: list[dict[str, Any]],
    baseline: dict[str, Any],
    *,
    core_weight: float,
    protocol: Mapping[str, Any] = V12_PROTOCOL,
) -> dict[str, list[dict[str, Any]]]:
    diversified = [
        item
        for item in rows
        if _eligible(item, baseline, core_weight=core_weight, diversified=True, protocol=protocol)
    ]
    concentrated = [
        item
        for item in rows
        if _eligible(item, baseline, core_weight=core_weight, diversified=False, protocol=protocol)
    ]
    base = baseline["summary"]
    defensive = [item for item in diversified if item["severe_drawdown_mean"] <= baseline["severe_drawdown_mean"] + 1e-12 and item["downside_capture_ratio"] <= 100 + 1e-12]
    balanced = [item for item in diversified if item["summary"]["annualized_return"] >= base["annualized_return"] + protocol["minimum_balanced_return_improvement"] - 1e-12 and (item["summary"]["sharpe_ratio"] or -999) >= (base["sharpe_ratio"] or -999) - 1e-12]
    growth = [item for item in diversified if item["summary"]["annualized_return"] >= base["annualized_return"] + protocol["minimum_balanced_return_improvement"] - 1e-12]
    compact = sorted(diversified, key=lambda item: (active_equity_subclasses(item["parameters"]), -item["summary"]["annualized_return"], -(item["summary"]["sharpe_ratio"] or -999), item["summary"]["turnover_subsequent"], item["candidate_id"]))
    pools = {
        "少改动型": _pareto_rows(diversified, ("distance_min", "return_max", "drawdown_max", "sharpe_max", "turnover_min")),
        "稳健防守型": _pareto_rows(defensive, ("severe_min", "capture_min", "return_max", "drawdown_max", "turnover_min")),
        "全局均衡型": _pareto_rows(balanced, ("return_max", "drawdown_max", "sharpe_max", "severe_min", "capture_min", "turnover_min")),
        "收益增强型": _pareto_rows(growth, ("return_max", "drawdown_max", "sharpe_max", "turnover_min")),
        "结构精简型": compact,
        "集中对照": _pareto_rows(concentrated, ("return_max", "drawdown_max", "sharpe_max", "severe_min", "capture_min", "turnover_min")),
    }
    orders = {
        "少改动型": lambda r: (r["distance_from_baseline"], r["summary"]["turnover_subsequent"], -r["summary"]["annualized_return"], r["candidate_id"]),
        "稳健防守型": lambda r: (r["severe_drawdown_mean"], r["downside_capture_ratio"], -r["summary"]["annualized_return"], r["summary"]["turnover_subsequent"], r["candidate_id"]),
        "全局均衡型": lambda r: (-r["summary"]["max_drawdown"], -(r["summary"]["sharpe_ratio"] or -999), -r["summary"]["annualized_return"], r["summary"]["turnover_subsequent"], r["candidate_id"]),
        "收益增强型": lambda r: (-r["summary"]["annualized_return"], -(r["summary"]["sharpe_ratio"] or -999), r["summary"]["turnover_subsequent"], r["candidate_id"]),
        "结构精简型": lambda r: (active_equity_subclasses(r["parameters"]), -r["summary"]["annualized_return"], -(r["summary"]["sharpe_ratio"] or -999), r["summary"]["turnover_subsequent"], r["candidate_id"]),
        "集中对照": lambda r: (-r["summary"]["annualized_return"], -(r["summary"]["sharpe_ratio"] or -999), r["candidate_id"]),
    }
    return {style: sorted(items, key=orders[style]) for style, items in pools.items()}


def _select_representatives(rankings: dict[str, list[dict[str, Any]]], inputs: BatchInputs, baseline: dict[str, Any], baseline_cells: dict[str, float], *, core_weight: float, formal_policy: RebalancePolicy, progress: Any) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    cache: dict[str, dict[str, Any]] = {}
    selected, used = [], set()
    for style, ranked in rankings.items():
        for row in ranked[:V12_PROTOCOL["maximum_full_reviews_per_style"]]:
            candidate_id = row["candidate_id"]
            if candidate_id not in cache:
                progress(f"V12 完整稳健性复核：{style}")
                policy = RebalancePolicy(**row["policy"])
                cache[candidate_id] = _neighbour_rate(_full_review(inputs, row, baseline_cells, protocol=V12_PROTOCOL, include_policy_comparison=False, bootstrap_draws=0, policy_override=policy, baseline_policy=formal_policy), core_weight=core_weight)
            tier = candidate_tier(cache[candidate_id], baseline, core_weight=core_weight)
            required = "集中对照" if style == "集中对照" else "默认推荐"
            if tier["tier"] == required and candidate_id not in used:
                selected.append({**cache[candidate_id], "style": style, "classification": tier})
                used.add(candidate_id)
                break
    # Bootstrap belongs to final representatives only; it is evidence, not a selector.
    for index, item in enumerate(selected):
        progress(f"V12 配对重抽样复核：{item['style']}")
        policy = RebalancePolicy(**item["policy"])
        replayed = _neighbour_rate(_full_review(inputs, item, baseline_cells, protocol=V12_PROTOCOL, include_policy_comparison=False, bootstrap_draws=V12_PROTOCOL["bootstrap_draws"], policy_override=policy, baseline_policy=formal_policy), core_weight=core_weight)
        selected[index] = {**replayed, "style": item["style"], "classification": candidate_tier(replayed, baseline, core_weight=core_weight)}
    return selected, cache


def _zero_cost_prepared(prepared: Mapping[str, object]) -> dict[str, object]:
    model = dict(prepared["cost_model"])
    return {**prepared, "cost_model": {**model, "CN": {**dict(model["CN"]), "commission_rate": 0.0, "minimum_commission": 0.0}, "US": {**dict(model["US"]), "commission_rate": 0.0, "minimum_commission": 0.0}, "fx_conversion_cost": 0.0}}


def run_static_allocation_v12(spec: dict[str, Any], *, inputs: Mapping[str, object], config: Mapping[str, object], artifact_root: Path, batch_size: int = 512, progress: Any = print) -> dict[str, Any]:
    """Run a V12 study from the newest frozen canonical inputs, read-only."""
    _validate_v12_contract(spec)
    directory = artifact_root / str(spec["research_id"])
    directory.mkdir(parents=True, exist_ok=True)
    contract = _run_contract(spec, inputs, directory)
    current = load_json_config(PORTFOLIO_STRATEGIES_CONFIG_PATH)
    if portfolio_config_hash(current) != portfolio_config_hash(config):
        raise ValueError("正式配置在读取行情后已变化；请重新开始研究")
    strategy = config["strategies"]["core_cny_multi_asset"]
    core_weight = float(config["portfolio_layer"]["core_weight"])
    prepared = prepare_portfolio_market_inputs(strategy=strategy, config=config, bars=inputs["bars"], calendars=inputs["calendars"], macro_frame=inputs["macro"], use_historical_proxies=True)
    batch_inputs = BatchInputs(prepared)
    policies = _whole_asset_policies(core_weight)
    policy_by_id = {policy.policy_id: policy for policy in policies}
    formal = static_rebalance_policy_from_strategy(strategy)
    formal = replace(formal, fixed_core_weight=core_weight)
    baseline_cells = cells_from_formal_core_strategy(strategy)
    baseline, baseline_replay = replay_record(batch_inputs, baseline_cells, formal)
    baseline["allocation"] = allocation_from_cells(baseline_cells)
    baseline_nav = baseline_replay["navs"][0]
    baseline["severe_drawdown_mean"] = float(severe_drawdown_mean(baseline_nav)[0])
    baseline["downside_capture_ratio"] = 100.0
    parity = scalar_parity(batch_inputs, [baseline["allocation"]], policies=[formal, policy_by_id["daily_drift_3pct"]])
    fixed_satellite_gold = float(spec["constraints"].get("fixed_satellite_gold_weight", 0.0))
    maximum_core_gold_pp = math.floor((V12_PROTOCOL["max_total_gold_weight"] - fixed_satellite_gold) / core_weight * 100 + 1e-12)
    manifest = build_pairwise_search_manifest(baseline_cells, maximum_allocations=V12_PROTOCOL["maximum_pairwise_allocations"], gold_max=maximum_core_gold_pp, internal_step_pp=V12_PROTOCOL["internal_step_pp"], usd_asset_max_weight=V12_PROTOCOL["usd_asset_max_weight"], protocol=V12_PROTOCOL)
    entries = manifest.pop("allocations")
    baseline_index = next(index for index, item in enumerate(entries) if "baseline" in item["families"])
    indices = [index for index, item in enumerate(entries) if total_gold_weight(item["parameters"], core_weight=core_weight) <= V12_PROTOCOL["max_total_gold_weight"] + 1e-12]
    initial = _run_screening(batch_inputs, entries, indices, directory / "screening-initial", baseline, baseline_nav, batch_size=batch_size, progress=progress, protocol=V12_PROTOCOL, version_label="V12", policies=policy_by_id)
    seeds = _seed_allocation_indices(initial)
    refinements = _refinement_entries(entries, baseline_cells, seeds, protocol=V12_PROTOCOL)
    refinement_start = len(entries)
    entries.extend(refinements)
    if refinements:
        refined = _run_screening(batch_inputs, entries, list(range(refinement_start, len(entries))), directory / "screening-refinement", baseline, baseline_nav, batch_size=batch_size, progress=progress, protocol=V12_PROTOCOL, version_label="V12", policies=policy_by_id)
        matrix = {name: np.concatenate([initial[name], refined[name]], axis=0) for name in initial}
    else:
        matrix = initial
    _save_npz(directory / "screening-matrix.npz", matrix)
    _atomic_json(directory / "allocation-ledger.json.gz", {"entries": entries, "seed_indices": seeds, "refinement_start": refinement_start}, compress=True)
    finalists = _finalist_allocations(matrix, entries, baseline_index, protocol=V12_PROTOCOL)
    main_policies = tuple(policy_by_id[key] for key in V12_PROTOCOL["screening_policy_ids"])
    policy_rows = _final_policy_rows(batch_inputs, entries, finalists, baseline, baseline_nav, batch_size=batch_size, progress=progress, version_label="V12", policies=main_policies)
    rankings = _style_rankings(policy_rows, baseline, core_weight=core_weight)
    representatives, review_cache = _select_representatives(rankings, batch_inputs, baseline, baseline_cells, core_weight=core_weight, formal_policy=formal, progress=progress)
    from alphanexus.backtest.static_allocation_research import _run_static_replay
    for item in representatives:
        no_cost = _run_static_replay(prepared=_zero_cost_prepared(prepared), allocation=item["allocation"], policy=RebalancePolicy(**item["policy"]), start=batch_inputs.dates[0], end=batch_inputs.dates[-1], initial_capital=1_000_000.0, initial_build_at_start=True, decision_nav_budget=True)
        item["annualized_cost_drag"] = max(0.0, float(no_cost["summary"]["annualized_return"]) - float(item["summary"]["annualized_return"]))
    blocks = np.asarray([part.shape[0] for part in np.array_split(np.arange(len(batch_inputs.dates) - 1), 12)])
    decay = selection_decay(initial["block_sums"], blocks, complete=True)
    result = {
        "research_version": "V12", "research_id": spec["research_id"], "generated_at": datetime.now(UTC).isoformat(), "protocol": V12_PROTOCOL, "protocol_hash": fingerprint(V12_PROTOCOL), "run_contract": contract,
        "source_snapshot": {"market_data_revision_id": inputs["market_data_revision_id"], "input_content_hash": contract["input_content_hash"], "frozen": True}, "config_hash": portfolio_config_hash(config),
        "sample": {"start": batch_inputs.dates[0].isoformat(), "end": batch_inputs.dates[-1].isoformat(), "valuation_days": len(batch_inputs.dates)}, "baseline": baseline,
        "baseline_curve": [{"trade_date": day.isoformat(), "nav": float(nav)} for day, nav in zip(batch_inputs.dates, baseline_nav, strict=True)],
        "search": {**manifest, "seed_count": len(seeds), "refinement_allocation_count": len(refinements), "total_unique_allocations": len(entries), "screening_replays": len(matrix["allocation_index"]), "finalist_allocations": len(finalists), "final_policy_replays": len(policy_rows), "selection_decay": {key: value for key, value in decay.items() if key != "test_rank_percentiles"}, "main_rule_count": len(main_policies), "search_complete": len(entries) <= V12_PROTOCOL["maximum_pairwise_allocations"] + V12_PROTOCOL["maximum_refinement_allocations"]},
        "representatives": representatives, "style_candidate_counts": {style: len(rows) for style, rows in rankings.items()}, "final_policy_rows": policy_rows, "review_cache": review_cache, "engine_parity": parity,
        "proxy_identifiability": {"early_proxy_limitation": "563020 与 159209 在部分早期历史共用 515180；该段只能判断红利合计方向，不能识别两只产品的精确内部比例。", "all_real_common_start": next(item["start"].isoformat() for item in window_specs(batch_inputs) if item["id"] == "real_etf_common")},
        "writes_database": False, "writes_configuration": False, "writes_external_system": False,
    }
    _atomic_json(directory / "result.json", result)
    _atomic_json(directory / "spec.json", spec)
    return result
