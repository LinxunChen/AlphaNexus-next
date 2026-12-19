"""Pure legacy contract functions; canonical input is injected explicitly."""
from __future__ import annotations
import gzip, hashlib, io, itertools, json, os, sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
import pandas as pd
from alphanexus.backtest.portfolio_strategy import portfolio_config_hash
CONTRACT_VERSION = "portfolio-research-v1"
_MODES = frozenset({"static", "rule_dynamic"})
_CASH_KEYS = frozenset({"cash_cny", "cash_usd"})
class PortfolioResearchContractError(ValueError):
    """A research specification is incomplete, inconsistent, or unsafe."""

@dataclass(frozen=True, slots=True)
class ValidatedResearchSpec:
    data: dict[str, Any]
    spec_hash: str
    formal_config_hash: str
    estimated_replays: int
    baseline_kind: str

def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)

def sha256_json(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()

def load_research_spec(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PortfolioResearchContractError(f"研究合同不是有效 JSON：{exc}") from exc
    if not isinstance(value, dict):
        raise PortfolioResearchContractError("研究合同顶层必须是对象")
    return value

def validate_research_spec(spec: Mapping[str, object], *, config: Mapping[str, object]) -> ValidatedResearchSpec:
    """Validate a frozen V1 contract without touching the database.

    The validation deliberately does not silently fill missing weights.  A
    complete target allocation is needed before a backtest can be interpreted.
    """

    data = json.loads(canonical_json(spec))
    if data.get("contract_version") != CONTRACT_VERSION:
        raise PortfolioResearchContractError(f"contract_version 必须是 {CONTRACT_VERSION}")
    research_id = data.get("research_id")
    if not isinstance(research_id, str) or not research_id or Path(research_id).name != research_id:
        raise PortfolioResearchContractError("research_id 必须是无路径分隔符的非空名称")
    mode = data.get("mode")
    if mode not in _MODES:
        raise PortfolioResearchContractError("mode 必须是 static 或 rule_dynamic")
    baseline = _mapping(data.get("baseline"), "baseline")
    baseline_kind = str(
        baseline.get("kind") or ("formal_strategy" if baseline.get("strategy_id") else "explicit_research")
    )
    if baseline_kind not in {"formal_strategy", "explicit_research"}:
        raise PortfolioResearchContractError("baseline.kind 必须是 formal_strategy 或 explicit_research")
    strategies = _mapping(config.get("strategies"), "config.strategies")
    universe = _mapping(data.get("universe"), "universe")
    requested = universe.get("assets")
    if not isinstance(requested, list) or not requested:
        raise PortfolioResearchContractError("universe.assets 必须是非空数组")
    if baseline_kind == "formal_strategy":
        strategy_id = baseline.get("strategy_id")
        if not isinstance(strategy_id, str) or strategy_id not in strategies:
            raise PortfolioResearchContractError("baseline.strategy_id 必须引用已登记的正式策略")
        strategy = _mapping(strategies[strategy_id], f"strategies.{strategy_id}")
        if mode == "static" and strategy.get("kind") != "core":
            raise PortfolioResearchContractError("static V1 只接受已登记的 core 基准策略")
        if baseline.get("config_hash") not in {None, portfolio_config_hash(config)}:
            raise PortfolioResearchContractError("基准配置哈希与当前正式配置不一致；请重新冻结研究合同")
        assets = _resolve_universe_assets(requested, strategy=strategy, formal=True)
    else:
        if bool(baseline.get("formal", False)):
            raise PortfolioResearchContractError("explicit_research 基准必须标记 formal=false")
        if not isinstance(baseline.get("allocation"), Mapping):
            raise PortfolioResearchContractError("非正式研究基准必须显式给出 baseline.allocation")
        assets = _resolve_universe_assets(requested, strategy=None, formal=False)
        strategy = _research_strategy_from_assets(assets)
        _complete_allocation(
            _mapping(baseline["allocation"], "baseline.allocation"), _allocation_keys_for_assets(assets)
        )
    data["universe"]["assets"] = assets
    if mode == "static":
        leaves = _validate_allocation_tree(_mapping(data.get("allocation_tree"), "allocation_tree"))
        expected_leaves = {str(item["symbol"]) for item in assets} | {"cash_cny", "cash_usd"}
        if leaves != expected_leaves:
            raise PortfolioResearchContractError(
                "allocation_tree 叶子必须恰好覆盖全部资产和两种短债现金；缺少="
                + ", ".join(sorted(expected_leaves - leaves))
                + "，未知="
                + ", ".join(sorted(leaves - expected_leaves))
            )
        _validate_static_grid(_mapping(data.get("parameter_grid"), "parameter_grid"), strategy)
        _validate_rule_grid(_mapping(data.get("rule_grid"), "rule_grid"), static=True)
        covering_strategy = _mapping(data.get("parameter_grid"), "parameter_grid").get("search_strategy")
        if covering_strategy in {
            "hierarchical_factorial_stratified_refine_v3",
            "hierarchical_factorial_stratified_refine_v4",
        }:
            constraints = _mapping(data.get("constraints"), "constraints")
            selection = _mapping(data.get("selection"), "selection")
            removed = {
                "maximum_subclass_weight",
                "minimum_active_assets_per_equity_sleeve",
            } & constraints.keys()
            if "default_candidate_requires_diversification" in selection:
                removed.add("default_candidate_requires_diversification")
            if removed:
                raise PortfolioResearchContractError("V15 已删除分散限制接口：" + "、".join(sorted(removed)))
            if selection.get("concentration_handling") != "report_only":
                raise PortfolioResearchContractError("V15 必须声明 concentration_handling=report_only")
            if covering_strategy == "hierarchical_factorial_stratified_refine_v4":
                if not 0 <= _percentage(
                    constraints.get("max_usd_cash_share"),
                    "constraints.max_usd_cash_share",
                ) <= 1:
                    raise PortfolioResearchContractError("V16 美元现金占全部现金比例上限必须在0%到100%")
                reuse = _mapping(data.get("frozen_input_reuse"), "frozen_input_reuse")
                reuse_path = reuse.get("path")
                reuse_sha = reuse.get("sha256")
                if not isinstance(reuse_path, str) or not reuse_path.startswith("data/local-artifacts/"):
                    raise PortfolioResearchContractError("V16 复用冻结输入必须位于 data/local-artifacts/")
                if not isinstance(reuse_sha, str) or len(reuse_sha) != 64:
                    raise PortfolioResearchContractError("V16 复用冻结输入必须声明完整 SHA-256")
        if covering_strategy in {"pairwise_cover_then_refine_v1", "pairwise_cover_then_refine_v2"}:
            snapshot = _mapping(data.get("input_snapshot"), "input_snapshot")
            snapshot_path = snapshot.get("path")
            snapshot_sha = snapshot.get("sha256")
            if not isinstance(snapshot_path, str) or not snapshot_path.startswith("data/local-artifacts/"):
                raise PortfolioResearchContractError("覆盖搜索冻结快照必须位于 data/local-artifacts/")
            if not isinstance(snapshot_sha, str) or len(snapshot_sha) != 64:
                raise PortfolioResearchContractError("覆盖搜索冻结快照必须声明完整 SHA-256")
            if covering_strategy == "pairwise_cover_then_refine_v2":
                compatibility = data.get("compatibility_inputs")
                if not isinstance(compatibility, list) or not compatibility:
                    raise PortfolioResearchContractError("V11 必须声明 compatibility_inputs")
                for item in compatibility:
                    source = _mapping(item, "compatibility_inputs")
                    if source.get("version") not in {"V9.3", "V10"}:
                        raise PortfolioResearchContractError("V11 历史候选版本只支持 V9.3 或 V10")
                    path = source.get("path")
                    sha256 = source.get("sha256")
                    if not isinstance(path, str) or not path.startswith("data/local-artifacts/"):
                        raise PortfolioResearchContractError("V11 历史候选必须位于 data/local-artifacts/")
                    if not isinstance(sha256, str) or len(sha256) != 64:
                        raise PortfolioResearchContractError("V11 历史候选必须声明完整 SHA-256")
        if (
            covering_strategy
            in {
                "pairwise_cover_then_refine_v3",
                "coarse_factorial_stratified_refine_v1",
                "hierarchical_factorial_stratified_refine_v2",
                "hierarchical_factorial_stratified_refine_v3",
                "hierarchical_factorial_stratified_refine_v4",
            }
            and data.get("input_snapshot") is not None
        ):
            # V12 freezes canonical inputs on its first read.  Requiring a
            # hand-authored old snapshot would prevent the latest-data default.
            raise PortfolioResearchContractError(
                "最新数据研究不接受预填历史行情快照；请让首次运行冻结最新 canonical 输入"
            )
    else:
        _validate_rule_grid(_mapping(data.get("rule_grid"), "rule_grid"), static=False)
        unknown_candidates = sorted(
            set(_mapping(data["rule_grid"], "rule_grid")["candidate_ids"])
            - set(_mapping(strategy.get("candidates"), "strategy.candidates"))
        )
        if unknown_candidates:
            raise PortfolioResearchContractError("规则动态候选未在正式策略中登记：" + ", ".join(unknown_candidates))
        if "parameter_grid" in data:
            _validate_parameter_budget(_mapping(data["parameter_grid"], "parameter_grid"))
    _validate_constraints(_mapping(data.get("constraints"), "constraints"), strategy, mode=mode)
    _validate_execution(_mapping(data.get("execution"), "execution"))
    _validate_validation(_mapping(data.get("validation"), "validation"))
    _validate_selection(_mapping(data.get("selection"), "selection"))
    _mapping(data.get("outputs"), "outputs")
    estimated = estimate_replays(data)
    budget = int(_mapping(data.get("parameter_grid", {}), "parameter_grid").get("search_budget", estimated))
    if estimated > budget:
        raise PortfolioResearchContractError(f"预计 {estimated} 次回放，超过声明搜索预算 {budget}")
    return ValidatedResearchSpec(
        data=data,
        spec_hash=sha256_json(data),
        formal_config_hash=portfolio_config_hash(config),
        estimated_replays=estimated,
        baseline_kind=baseline_kind,
    )

def estimate_replays(spec: Mapping[str, object]) -> int:
    if spec.get("mode") == "rule_dynamic":
        candidates = _mapping(spec.get("rule_grid"), "rule_grid").get("candidate_ids", [])
        return max(1, len(candidates))
    grid = _mapping(spec.get("parameter_grid"), "parameter_grid")
    if grid.get("search_strategy") in {
        "pairwise_cover_then_refine_v1",
        "pairwise_cover_then_refine_v2",
        "pairwise_cover_then_refine_v3",
        "coarse_factorial_stratified_refine_v1",
    }:
        return int(grid.get("search_budget", 0))
    if grid.get("search_strategy") in {
        "hierarchical_factorial_stratified_refine_v2",
        "hierarchical_factorial_stratified_refine_v3",
        "hierarchical_factorial_stratified_refine_v4",
    }:
        # This is a cap on *actual unique replays*.  The separately reported
        # coarse_raw_combinations is an enumeration count, not a fake replay
        # estimate.
        if grid.get("profile", "thorough") == "standard":
            return int(grid.get("standard_maximum_unique_replays", 1_200_000))
        return int(grid.get("maximum_unique_replays", 0))
    allocations = grid.get("allocations")
    if isinstance(allocations, list):
        allocation_count = len(allocations)
    else:
        axes = _mapping(grid.get("axes", {}), "parameter_grid.axes")
        allocation_count = 1
        for values in axes.values():
            if not isinstance(values, list) or not values:
                raise PortfolioResearchContractError("parameter_grid.axes 的每个参数必须有至少一个候选值")
            allocation_count *= len(values)
    rules = _static_policies_from_grid(_mapping(spec.get("rule_grid"), "rule_grid"))
    return allocation_count * max(1, len(rules))

def _filter_static_input_window(
    inputs: Mapping[str, object], spec: Mapping[str, object]
) -> dict[str, object]:
    """Apply an explicitly frozen canonical research window before snapshotting."""
    universe = _mapping(spec["universe"], "universe")
    raw_start, raw_end = universe.get("start_date"), universe.get("end_date")
    if raw_start is None and raw_end is None:
        return dict(inputs)
    try:
        start = pd.Timestamp(str(raw_start)) if raw_start is not None else None
        end = pd.Timestamp(str(raw_end)) if raw_end is not None else None
    except ValueError as exc:
        raise PortfolioResearchContractError("universe.start_date/end_date 必须是 YYYY-MM-DD") from exc
    if start is not None and end is not None and start > end:
        raise PortfolioResearchContractError("universe.start_date 不能晚于 end_date")

    def clipped(frame: pd.DataFrame) -> pd.DataFrame:
        date_column = next(
            (name for name in ("release_date", "trade_date", "observation_date") if name in frame),
            None,
        )
        if date_column is None:
            return frame.copy()
        dates = pd.to_datetime(frame[date_column], errors="coerce")
        keep = dates.notna()
        if start is not None:
            keep &= dates >= start
        if end is not None:
            keep &= dates <= end
        return frame.loc[keep].copy()

    return {
        **inputs,
        "bars": clipped(inputs["bars"]),
        "macro": clipped(inputs["macro"]),
        "calendars": {
            market: clipped(frame) for market, frame in _mapping(inputs["calendars"], "calendars").items()
        },
    }

def _write_input_snapshot(path: Path, *, spec_hash: str, inputs: Mapping[str, object]) -> None:
    payload = {
        "spec_hash": spec_hash,
        "market_data_revision_id": inputs["market_data_revision_id"],
        "external_snapshot": inputs.get("external_snapshot"),
        "frames": {
            name: frame.to_json(orient="table", date_format="iso", double_precision=15)
            for name, frame in (("bars", inputs["bars"]), ("macro", inputs["macro"]))
        },
        "calendars": {
            market: frame.to_json(orient="table", date_format="iso", double_precision=15)
            for market, frame in _mapping(inputs["calendars"], "calendars").items()
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, sort_keys=True, allow_nan=False)
    temporary.replace(path)

def _load_input_snapshot(path: Path, *, expected_spec_hash: str | None) -> dict[str, object]:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
        if expected_spec_hash is not None and payload.get("spec_hash") != expected_spec_hash:
            raise PortfolioResearchContractError("冻结输入与研究合同不一致；请使用新的 research_id")
        frames = _mapping(payload.get("frames"), "input snapshot.frames")
        calendars = _mapping(payload.get("calendars"), "input snapshot.calendars")
        return {
            "bars": pd.read_json(io.StringIO(str(frames["bars"])), orient="table"),
            "scores": pd.DataFrame(),
            "macro": pd.read_json(io.StringIO(str(frames["macro"])), orient="table"),
            "calendars": {
                market: pd.read_json(io.StringIO(str(value)), orient="table") for market, value in calendars.items()
            },
            "market_data_revision_id": payload["market_data_revision_id"],
            "external_snapshot": payload.get("external_snapshot"),
        }
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        raise PortfolioResearchContractError(f"冻结输入快照损坏，拒绝继续使用：{path}") from exc

def _validate_allocation_tree(tree: Mapping[str, object]) -> set[str]:
    children = tree.get("children")
    if not isinstance(children, list) or not children:
        raise PortfolioResearchContractError("allocation_tree 必须至少有一个 children")
    seen: set[str] = set()
    leaves: set[str] = set()

    def walk(item: Mapping[str, object]) -> None:
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id or item_id in seen:
            raise PortfolioResearchContractError("allocation_tree 每个 id 必须唯一且非空")
        seen.add(item_id)
        nested = item.get("children")
        if nested is not None:
            if not isinstance(nested, list) or not nested:
                raise PortfolioResearchContractError(f"allocation_tree.{item_id}.children 必须非空")
            for child in nested:
                walk(_mapping(child, f"allocation_tree.{item_id}"))
        elif isinstance(item.get("asset"), str):
            key = str(item["asset"])
            if key in leaves:
                raise PortfolioResearchContractError("allocation_tree 不得重复引用同一资产叶子")
            leaves.add(key)
        elif isinstance(item.get("cash_currency"), str) and str(item["cash_currency"]) in {"CNY", "USD"}:
            key = "cash_cny" if str(item["cash_currency"]) == "CNY" else "cash_usd"
            if key in leaves:
                raise PortfolioResearchContractError("allocation_tree 不得重复引用同一现金叶子")
            leaves.add(key)
        else:
            raise PortfolioResearchContractError(f"allocation_tree.{item_id} 必须是资产叶子或现金叶子")

    for child in children:
        walk(_mapping(child, "allocation_tree.children"))
    return leaves

def _validate_static_grid(grid: Mapping[str, object], strategy: Mapping[str, object]) -> None:
    if grid.get("search_strategy") in {
        "pairwise_cover_then_refine_v1",
        "pairwise_cover_then_refine_v2",
        "pairwise_cover_then_refine_v3",
        "coarse_factorial_stratified_refine_v1",
        "hierarchical_factorial_stratified_refine_v2",
        "hierarchical_factorial_stratified_refine_v3",
        "hierarchical_factorial_stratified_refine_v4",
    }:
        _validate_parameter_budget(grid)
        batch_size = grid.get("batch_size", 512)
        if not isinstance(batch_size, int) or batch_size <= 0:
            raise PortfolioResearchContractError("parameter_grid.batch_size 必须为正整数")
        if grid.get("search_strategy") in {
            "hierarchical_factorial_stratified_refine_v2",
            "hierarchical_factorial_stratified_refine_v3",
            "hierarchical_factorial_stratified_refine_v4",
        }:
            profile = grid.get("profile", "thorough")
            if profile not in {"standard", "thorough"}:
                raise PortfolioResearchContractError("parameter_grid.profile 只能是 standard 或 thorough")
        return
    if "allocations" not in grid and "axes" not in grid:
        raise PortfolioResearchContractError("static parameter_grid 必须给 allocations 或 axes")
    _validate_parameter_budget(grid)
    if bool(grid.get("integer_percentages", False)) and grid.get("step_percentage_points") not in {None, 1}:
        raise PortfolioResearchContractError("整数百分点研究的步长必须是 1 个百分点")
    if "allocations" in grid and not isinstance(grid["allocations"], list):
        raise PortfolioResearchContractError("parameter_grid.allocations 必须是数组")

def _validate_parameter_budget(grid: Mapping[str, object]) -> None:
    budget = grid.get("search_budget")
    if not isinstance(budget, int) or budget <= 0:
        raise PortfolioResearchContractError("parameter_grid.search_budget 必须为正整数")

def _validate_rule_grid(grid: Mapping[str, object], *, static: bool) -> None:
    if static:
        if grid.get("policy_set") in {
            "all_static_v1",
            "v12_main_22",
            "v13_fixed_then_sensitivity_27",
            "v14_fixed_monthly_3_30",
            "v15_fixed_monthly_3_30",
            "v16_fixed_monthly_3_30",
        }:
            return
        policies = _static_policies_from_grid(grid)
        if not policies:
            raise PortfolioResearchContractError("rule_grid 至少包含一条再平衡规则")
    elif not isinstance(grid.get("candidate_ids"), list) or not grid["candidate_ids"]:
        raise PortfolioResearchContractError("rule_dynamic.rule_grid.candidate_ids 必须非空")

def _validate_constraints(constraints: Mapping[str, object], strategy: Mapping[str, object], *, mode: str) -> None:
    for key in ("min_cash_weight", "max_drawdown_delta"):
        if key not in constraints:
            raise PortfolioResearchContractError(f"constraints.{key} 为必填项")
    if not 0 <= _percentage(constraints["min_cash_weight"], "constraints.min_cash_weight") <= 1:
        raise PortfolioResearchContractError("现金下限必须在 0% 到 100%")
    if _percentage(constraints["max_drawdown_delta"], "constraints.max_drawdown_delta") < 0:
        raise PortfolioResearchContractError("最大回撤允许差必须非负")
    if mode == "static" and "max_usd_exposure" not in constraints:
        raise PortfolioResearchContractError("static constraints.max_usd_exposure 为必填项")
    for key in ("max_total_gold_weight", "fixed_satellite_gold_weight"):
        if key in constraints and not 0 <= _percentage(constraints[key], f"constraints.{key}") <= 1:
            raise PortfolioResearchContractError(f"constraints.{key} 必须在 0% 到 100%")
    if "recommendation_drawdown_delta" in constraints:
        recommendation = _percentage(
            constraints["recommendation_drawdown_delta"],
            "constraints.recommendation_drawdown_delta",
        )
        hard = _percentage(constraints["max_drawdown_delta"], "constraints.max_drawdown_delta")
        if recommendation < 0 or recommendation > hard:
            raise PortfolioResearchContractError("推荐回撤缓冲必须非负且不能宽于硬门槛")
    for key in ("min_neighbour_pass_rate", "recommendation_neighbour_pass_rate"):
        if key in constraints and not 0 <= _percentage(constraints[key], f"constraints.{key}") <= 1:
            raise PortfolioResearchContractError(f"constraints.{key} 必须在 0% 到 100%")

def _validate_execution(execution: Mapping[str, object]) -> None:
    if execution.get("reporting_currency") != "CNY":
        raise PortfolioResearchContractError("V1 当前只支持 CNY 报告币种")
    if execution.get("decision_and_execution") != "decision_close_next_local_open":
        raise PortfolioResearchContractError("V1 必须使用收盘决策、下一当地开盘成交")

def _validate_validation(validation: Mapping[str, object]) -> None:
    required = ("structural_segments", "calendar_years", "neighbour_check", "cost_pressure")
    missing = [name for name in required if name not in validation]
    if missing:
        raise PortfolioResearchContractError("validation 缺少：" + ", ".join(missing))

def _validate_selection(selection: Mapping[str, object]) -> None:
    if selection.get("method") not in {
        "pareto_then_lexicographic",
        "pareto_then_robust_minimax_regret_v1",
    }:
        raise PortfolioResearchContractError("selection.method 必须是公开的 Pareto 选择方法")
    styles = selection.get("representative_styles")
    if not isinstance(styles, list) or not styles:
        raise PortfolioResearchContractError("selection.representative_styles 必须非空")

def _resolve_universe_assets(
    requested: Sequence[object], *, strategy: Mapping[str, object] | None, formal: bool
) -> list[dict[str, object]]:
    """Normalize the portable asset contract without guessing new assets.

    Existing core templates may retain their short ``{"symbol": ...}`` form;
    their market/currency metadata are resolved only from the referenced formal
    strategy.  A new explicit basket must state every material input.
    """
    formal_components: dict[str, dict[str, object]] = {}
    if strategy is not None:
        formal_components = {str(item["symbol"]): item for item in _physical_components(strategy, include_proxies=True)}
    assets: list[dict[str, object]] = []
    seen: set[str] = set()
    for raw in requested:
        item = dict(_mapping(raw, "universe asset"))
        symbol = str(item.get("symbol") or "").strip()
        if not symbol or symbol in {"cash_cny", "cash_usd"} or symbol in seen:
            raise PortfolioResearchContractError("universe.assets 的 symbol 必须唯一且不能是现金键")
        seen.add(symbol)
        known = formal_components.get(symbol)
        if known:
            item.setdefault("market", known["market"])
            item.setdefault("currency", known["currency"])
            item.setdefault("asset_type", "stock" if symbol == "BRK-B" else "etf")
            item.setdefault("source_mode", "canonical")
            item.setdefault("source_id", "canonical")
            item.setdefault("provider_symbol", symbol)
            item.setdefault("template_id", known.get("template_id", "portfolio_research"))
        required = ("market", "currency", "asset_type", "source_mode", "source_id", "provider_symbol")
        missing = [key for key in required if not isinstance(item.get(key), str) or not str(item[key]).strip()]
        if missing:
            raise PortfolioResearchContractError(f"新研究资产 {symbol} 缺少元数据：" + ", ".join(missing))
        if item["market"] not in {"CN", "US"} or item["currency"] not in {"CNY", "USD"}:
            raise PortfolioResearchContractError(f"{symbol} 仅支持 CN/US 市场及 CNY/USD 币种")
        if item["asset_type"] not in {"stock", "etf"}:
            raise PortfolioResearchContractError(f"{symbol} asset_type 必须是 stock 或 etf")
        if item["source_mode"] not in {"canonical", "external_research"}:
            raise PortfolioResearchContractError(f"{symbol} source_mode 必须是 canonical 或 external_research")
        if formal and item["source_mode"] != "canonical":
            raise PortfolioResearchContractError("正式策略引用的已登记资产不得改用外部研究行情")
        item["symbol"] = symbol
        item.setdefault("template_id", "portfolio_research")
        assets.append(item)
    return assets

def _research_strategy_from_assets(assets: Sequence[Mapping[str, object]]) -> dict[str, object]:
    return {
        "kind": "core",
        "reporting_currency": "CNY",
        "cash_weights": {"CNY": 0.0, "USD": 0.0},
        "components": [
            {
                "symbol": str(item["symbol"]),
                "market": str(item["market"]),
                "currency": str(item["currency"]),
                "template_id": str(item["template_id"]),
                "strategic_weight": 0.0,
            }
            for item in assets
        ],
    }

def _strategy_for_validated_spec(
    validated: ValidatedResearchSpec, *, config: Mapping[str, object]
) -> dict[str, object]:
    if validated.baseline_kind == "formal_strategy":
        strategy_id = str(_mapping(validated.data["baseline"], "baseline")["strategy_id"])
        return dict(_mapping(_mapping(config["strategies"], "strategies")[strategy_id], "strategy"))
    return _research_strategy_from_assets(
        _sequence(_mapping(validated.data["universe"], "universe")["assets"], "universe.assets")
    )

def _allocation_keys_for_assets(assets: Sequence[object]) -> dict[str, float]:
    return {
        **{str(_mapping(item, "universe asset")["symbol"]): 0.0 for item in assets},
        "cash_cny": 0.0,
        "cash_usd": 0.0,
    }

def _physical_components(strategy: Mapping[str, object], *, include_proxies: bool) -> list[dict[str, object]]:
    result = [dict(_mapping(item, "component")) for item in _sequence(strategy.get("components"), "components")]
    if include_proxies:
        result.extend(
            dict(_mapping(item["historical_proxy"], "historical_proxy"))
            for item in result[:]
            if item.get("historical_proxy")
        )
    return result

def _complete_allocation(row: Mapping[str, object], baseline: Mapping[str, float]) -> dict[str, float]:
    if set(row) != set(baseline):
        missing, unknown = sorted(set(baseline) - set(row)), sorted(set(row) - set(baseline))
        raise PortfolioResearchContractError(f"候选必须恰好覆盖全部资产和现金；缺少={missing}，未知={unknown}")
    result = {str(key): _percentage(value, f"allocation.{key}") for key, value in row.items()}
    if abs(sum(result.values()) - 1.0) > 1e-9:
        raise PortfolioResearchContractError("候选权重必须合计 100%")
    return result

def _static_policies_from_grid(grid: Mapping[str, object]) -> list[RebalancePolicy]:
    raw = grid.get("policies")
    if not isinstance(raw, list):
        return []
    result = []
    for item in raw:
        policy = _mapping(item, "rule_grid.policies")
        mode = str(policy.get("trigger_mode", "calendar"))
        schedule = str(policy.get("schedule", "monthly"))
        frequency = policy.get("calendar_frequency")
        drift_frequency = policy.get("drift_check_frequency")
        tolerance = policy.get("tolerance")
        absolute_tolerance = policy.get("absolute_tolerance")
        relative_tolerance = policy.get("relative_tolerance")
        if schedule not in {"monthly", "quarterly", "drift", "buy_and_hold"} or mode not in {"calendar", "drift", "or"}:
            raise PortfolioResearchContractError("再平衡规则包含不支持的频率或组合关系")
        if mode in {"drift", "or"} and tolerance is None and absolute_tolerance is None and relative_tolerance is None:
            raise PortfolioResearchContractError("偏离触发或组合触发必须声明绝对或相对阈值")
        result.append(
            RebalancePolicy(
                policy_id=str(policy.get("policy_id") or sha256_json(policy)[:12]),
                label=str(policy.get("label") or "未命名规则"),
                schedule=schedule,
                tolerance=_percentage(tolerance, "rule_grid.policies.tolerance") if tolerance is not None else None,
                absolute_tolerance=_percentage(absolute_tolerance, "rule_grid.policies.absolute_tolerance")
                if absolute_tolerance is not None
                else None,
                relative_tolerance=_percentage(relative_tolerance, "rule_grid.policies.relative_tolerance")
                if relative_tolerance is not None
                else None,
                calendar_frequency=str(frequency) if frequency else None,
                drift_check_frequency=str(drift_frequency) if drift_frequency else None,
                trigger_mode=mode,
            )
        )
    return result

def _require_clean_adjustments(connection: sqlite3.Connection, components: Iterable[Mapping[str, object]]) -> None:
    blocked = []
    for component in components:
        rows = connection.execute(
            "SELECT status, revision_id FROM market_adjustment_reconciliation_state WHERE market=? AND symbol=? AND enforcement_enabled=1",
            (component["market"], component["symbol"]),
        ).fetchall()
        if not rows or any(row["status"] != "clean" or not row["revision_id"] for row in rows):
            blocked.append(str(component["symbol"]))
    if blocked:
        raise PortfolioResearchContractError("以下资产前复权门禁未通过：" + ", ".join(sorted(set(blocked))))

def _mapping(value: object, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise PortfolioResearchContractError(f"{name} 必须是对象")
    return value

def _sequence(value: object, name: str) -> Sequence[Any]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise PortfolioResearchContractError(f"{name} 必须是数组")
    return value

def _percentage(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= float(value) <= 1:
        raise PortfolioResearchContractError(f"{name} 必须是 0 到 1 的小数比例")
    return float(value)

def load_canonical_portfolio_inputs(*, db_path, config, strategy, require_scores):
    if require_scores:
        raise ValueError("Static research does not accept scores")
    from investment_assistant.static_snapshot import load_snapshot_input
    return load_snapshot_input(Path(db_path), config)
