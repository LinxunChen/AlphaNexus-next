"""Portfolio-level strategy replay for the V2.0b real portfolio layer.

This module deliberately sits beside (rather than inside) the historical
template strategy replay.  It consumes only successful temperature scores and
adjusted prices, keeps cash and foreign exchange as portfolio-only inputs, and
never writes score/configuration/runtime state.
"""

from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, timedelta

import pandas as pd

from alphanexus.backtest.core import (
    EPSILON,
    Position,
    execute_target,
    instrument_for_date,
    map_logical_target_weights,
    next_local_open,
    portfolio_nav,
    portfolio_weights,
    project_adjusted_ohlc,
    rebalance_cash_currencies,
    summarize_nav_curve,
    target_weights_with_held_exits,
)

_VALID_CURRENCIES = frozenset({"CNY", "USD"})
DEFAULT_MAXIMUM_STALENESS_SOURCE_SESSIONS = 5


class PortfolioStrategyConfigurationError(ValueError):
    """Raised when a portfolio strategy configuration violates its contract."""


class PortfolioStrategyDataUnavailable(ValueError):
    """Raised internally when an input is absent, stale, or semantically unsafe."""


def portfolio_config_hash(config: Mapping[str, object]) -> str:
    """Return a stable, short identifier included in every report."""

    encoded = json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def validate_portfolio_strategies_config(config: Mapping[str, object]) -> None:
    """Validate non-negative, fully funded portfolio hierarchy and candidates."""

    layer = _mapping(config.get("portfolio_layer"), "portfolio_layer")
    core_weight = _number(layer.get("core_weight"), "portfolio_layer.core_weight")
    satellite_weight = _number(layer.get("satellite_weight"), "portfolio_layer.satellite_weight")
    _validate_unit_interval(core_weight, "portfolio_layer.core_weight")
    _validate_unit_interval(satellite_weight, "portfolio_layer.satellite_weight")
    _assert_close(core_weight + satellite_weight, 1.0, "portfolio_layer weights must sum to 100%")
    _validate_cost_model(_mapping(config.get("cost_model"), "cost_model"))

    strategies = _mapping(config.get("strategies"), "strategies")
    if not strategies:
        raise PortfolioStrategyConfigurationError("strategies must not be empty")
    for strategy_id, raw_strategy in strategies.items():
        strategy = _mapping(raw_strategy, f"strategies.{strategy_id}")
        kind = str(strategy.get("kind") or "")
        if kind not in {"core", "satellite"}:
            raise PortfolioStrategyConfigurationError(f"strategies.{strategy_id}.kind must be core or satellite")
        components = _sequence(strategy.get("components"), f"strategies.{strategy_id}.components")
        if not components:
            raise PortfolioStrategyConfigurationError(f"strategies.{strategy_id}.components must not be empty")
        symbols: set[str] = set()
        strategic_total = 0.0
        for index, raw_component in enumerate(components):
            component = _mapping(raw_component, f"strategies.{strategy_id}.components[{index}]")
            symbol = str(component.get("symbol") or "").strip()
            if not symbol or symbol in symbols:
                raise PortfolioStrategyConfigurationError(
                    f"strategies.{strategy_id}.components must have unique non-empty symbols"
                )
            symbols.add(symbol)
            currency = str(component.get("currency") or "")
            if currency not in _VALID_CURRENCIES:
                raise PortfolioStrategyConfigurationError(
                    f"strategies.{strategy_id}.{symbol}.currency must be CNY or USD"
                )
            if kind == "core":
                weight = _number(
                    component.get("strategic_weight"),
                    f"strategies.{strategy_id}.{symbol}.strategic_weight",
                )
                _validate_unit_interval(weight, f"strategies.{strategy_id}.{symbol}.strategic_weight")
                strategic_total += weight
            if component.get("historical_proxy") is not None:
                if kind != "core":
                    raise PortfolioStrategyConfigurationError(
                        f"strategies.{strategy_id}.{symbol}.historical_proxy is only supported for core positions"
                    )
                proxy = _mapping(
                    component["historical_proxy"],
                    f"strategies.{strategy_id}.{symbol}.historical_proxy",
                )
                proxy_symbol = str(proxy.get("symbol") or "").strip()
                if not proxy_symbol or proxy_symbol == symbol:
                    raise PortfolioStrategyConfigurationError(
                        f"strategies.{strategy_id}.{symbol}.historical_proxy.symbol must be a different symbol"
                    )
                if str(proxy.get("market") or "") not in {"CN", "US"}:
                    raise PortfolioStrategyConfigurationError(
                        f"strategies.{strategy_id}.{symbol}.historical_proxy.market must be CN or US"
                    )
                if str(proxy.get("currency") or "") not in _VALID_CURRENCIES:
                    raise PortfolioStrategyConfigurationError(
                        f"strategies.{strategy_id}.{symbol}.historical_proxy.currency must be CNY or USD"
                    )
                if not str(proxy.get("template_id") or "").strip():
                    raise PortfolioStrategyConfigurationError(
                        f"strategies.{strategy_id}.{symbol}.historical_proxy.template_id is required"
                    )
                try:
                    date.fromisoformat(str(proxy.get("effective_through") or ""))
                except ValueError as exc:
                    raise PortfolioStrategyConfigurationError(
                        f"strategies.{strategy_id}.{symbol}.historical_proxy.effective_through must be YYYY-MM-DD"
                    ) from exc
        if kind == "core":
            cash_weights = _mapping(strategy.get("cash_weights"), f"strategies.{strategy_id}.cash_weights")
            cny_cash = _number(cash_weights.get("CNY"), f"strategies.{strategy_id}.cash_weights.CNY")
            usd_cash = _number(cash_weights.get("USD"), f"strategies.{strategy_id}.cash_weights.USD")
            _validate_unit_interval(cny_cash, f"strategies.{strategy_id}.cash_weights.CNY")
            _validate_unit_interval(usd_cash, f"strategies.{strategy_id}.cash_weights.USD")
            _assert_close(
                strategic_total + cny_cash + usd_cash,
                1.0,
                f"strategies.{strategy_id} component and cash weights must sum to 100%",
            )
            for comparison_id, raw_comparison in _mapping(
                strategy.get("comparisons"), f"strategies.{strategy_id}.comparisons"
            ).items():
                comparison = _mapping(raw_comparison, f"strategies.{strategy_id}.comparisons.{comparison_id}")
                if comparison.get("candidate_id") is not None:
                    if str(comparison["candidate_id"]) not in _mapping(strategy.get("candidates"), "candidates"):
                        raise PortfolioStrategyConfigurationError(
                            f"comparison {comparison_id} refers to an unknown candidate"
                        )
                    continue
                weights = _mapping(
                    comparison.get("weights"), f"strategies.{strategy_id}.comparisons.{comparison_id}.weights"
                )
                unknown_symbols = sorted(set(weights) - symbols)
                if unknown_symbols:
                    raise PortfolioStrategyConfigurationError(
                        f"comparison {comparison_id} has unknown symbols: {', '.join(unknown_symbols)}"
                    )
                fixed_total = sum(
                    _number(value, f"comparison {comparison_id}.{symbol}") for symbol, value in weights.items()
                )
                cash_weight = _number(comparison.get("cash_weight"), f"comparison {comparison_id}.cash_weight")
                _validate_unit_interval(cash_weight, f"comparison {comparison_id}.cash_weight")
                _assert_close(fixed_total + cash_weight, 1.0, f"comparison {comparison_id} weights must sum to 100%")
                if comparison.get("cash_currency_ratio") is not None:
                    cash_ratio = _mapping(
                        comparison["cash_currency_ratio"], f"comparison {comparison_id}.cash_currency_ratio"
                    )
                    _assert_close(
                        _number(cash_ratio.get("CNY"), "cash_currency_ratio.CNY")
                        + _number(cash_ratio.get("USD"), "cash_currency_ratio.USD"),
                        1.0,
                        f"comparison {comparison_id} cash currency ratio must sum to 100%",
                    )
        candidates = _mapping(strategy.get("candidates"), f"strategies.{strategy_id}.candidates")
        if not candidates:
            raise PortfolioStrategyConfigurationError(f"strategies.{strategy_id}.candidates must not be empty")
        _validate_rebalance_definition(strategy, strategy_id)
        if kind == "core":
            _validate_static_rebalance_definition(strategy, strategy_id)


def apply_portfolio_scenario_override(
    config: Mapping[str, object],
    *,
    strategy_id: str,
    override: Mapping[str, object] | None,
) -> dict[str, object]:
    """Apply the intentionally narrow, memory-only scenario override contract.

    No caller receives a reference to the source configuration, which prevents
    a dashboard request from accidentally mutating production configuration.
    """

    copied = json.loads(json.dumps(config))
    if override is None:
        return copied
    policy = _mapping(copied.get("scenario_override_policy"), "scenario_override_policy")
    allowed_ids = {str(item) for item in _sequence(policy.get("allowed_strategy_ids"), "allowed_strategy_ids")}
    if strategy_id not in allowed_ids:
        raise PortfolioStrategyConfigurationError("temporary scenario is not allowed for this strategy")
    if not isinstance(override, Mapping):
        raise PortfolioStrategyConfigurationError("scenario override must be a JSON object")
    allowed_fields = {str(item) for item in _sequence(policy.get("allowed_fields"), "allowed_fields")}
    unexpected = sorted(set(override) - allowed_fields)
    if unexpected:
        raise PortfolioStrategyConfigurationError(f"unsupported temporary scenario fields: {', '.join(unexpected)}")
    strategy = _mapping(_mapping(copied["strategies"], "strategies").get(strategy_id), strategy_id)
    components = _sequence(strategy.get("components"), f"strategies.{strategy_id}.components")
    if "component_weights" in override:
        weights = _mapping(override["component_weights"], "component_weights")
        symbols = {str(_mapping(item, "component").get("symbol")) for item in components}
        if set(weights) != symbols:
            raise PortfolioStrategyConfigurationError(
                "component_weights must contain every configured core component exactly once"
            )
        for item in components:
            component = _mapping(item, "component")
            component["strategic_weight"] = _scenario_weight(weights[str(component["symbol"])], "component_weights")
    if "component_weights" in override or "cash_currency_ratio" in override:
        existing_cash = _mapping(strategy.get("cash_weights"), "cash_weights")
        ratio = (
            _mapping(override["cash_currency_ratio"], "cash_currency_ratio")
            if "cash_currency_ratio" in override
            else {
                "CNY": float(existing_cash["CNY"]) / (float(existing_cash["CNY"]) + float(existing_cash["USD"])),
                "USD": float(existing_cash["USD"]) / (float(existing_cash["CNY"]) + float(existing_cash["USD"])),
            }
        )
        if set(ratio) != {"CNY", "USD"}:
            raise PortfolioStrategyConfigurationError("cash_currency_ratio must contain CNY and USD")
        cny_ratio = _scenario_weight(ratio["CNY"], "cash_currency_ratio.CNY")
        usd_ratio = _scenario_weight(ratio["USD"], "cash_currency_ratio.USD")
        _assert_close(cny_ratio + usd_ratio, 1.0, "cash_currency_ratio must sum to 100%")
        component_total = sum(float(_mapping(item, "component")["strategic_weight"]) for item in components)
        if component_total > 1.0 + EPSILON:
            raise PortfolioStrategyConfigurationError("component_weights cannot exceed 100%")
        cash_total = 1.0 - component_total
        strategy["cash_weights"] = {"CNY": cash_total * cny_ratio, "USD": cash_total * usd_ratio}
    validate_portfolio_strategies_config(copied)
    return copied


def build_portfolio_strategy_report(
    *,
    strategy_id: str,
    config: Mapping[str, object],
    score_frame: pd.DataFrame,
    bars: pd.DataFrame,
    calendars: Mapping[str, pd.DataFrame],
    macro_frame: pd.DataFrame,
    market_data_revision_id: str | None = None,
    initial_capital: float = 1_000_000.0,
) -> dict[str, object]:
    """Replay one configured portfolio strategy without persisting any result."""

    validate_portfolio_strategies_config(config)
    strategies = _mapping(config.get("strategies"), "strategies")
    if strategy_id not in strategies:
        raise PortfolioStrategyConfigurationError(f"unknown portfolio strategy: {strategy_id}")
    strategy = _mapping(strategies[strategy_id], f"strategies.{strategy_id}")
    config_hash = portfolio_config_hash(config)
    common_metadata = {
        "strategy_id": strategy_id,
        "display_name": strategy.get("display_name"),
        "kind": strategy.get("kind"),
        "reporting_currency": strategy.get("reporting_currency"),
        "config_hash": config_hash,
        "market_data_revision_id": market_data_revision_id,
        "cost_assumptions": _mapping(config.get("cost_model"), "cost_model"),
        "data_inputs": _mapping(config.get("data_inputs"), "data_inputs"),
        "writes_database": False,
        "writes_configuration": False,
        "configured_components": [
            {
                "symbol": str(_mapping(item, "component").get("symbol")),
                "market": str(_mapping(item, "component").get("market")),
                "currency": str(_mapping(item, "component").get("currency")),
                "strategic_weight": _mapping(item, "component").get("strategic_weight"),
            }
            for item in _sequence(strategy.get("components"), "components")
        ],
        "strategic_allocation": _allocation_items(
            components=_sequence(strategy.get("components"), "components"),
            asset_weights={
                str(_mapping(item, "component").get("symbol")): _mapping(item, "component").get("strategic_weight", 0.0)
                for item in _sequence(strategy.get("components"), "components")
            },
            cash_weights=_mapping(strategy.get("cash_weights"), "cash_weights")
            if str(strategy.get("kind")) == "core"
            else {},
        ),
    }
    try:
        if str(strategy.get("kind")) == "core" and _strategy_has_historical_proxies(strategy):
            return _build_core_proxy_report(
                strategy=strategy,
                config=config,
                score_frame=score_frame,
                bars=bars,
                calendars=calendars,
                macro_frame=macro_frame,
                common_metadata=common_metadata,
                initial_capital=initial_capital,
            )
        prepared = _prepare_inputs(
            strategy=strategy,
            config=config,
            score_frame=score_frame,
            bars=bars,
            calendars=calendars,
            macro_frame=macro_frame,
        )
        candidates: dict[str, dict[str, object]] = {}
        for candidate_id, raw_candidate in _mapping(strategy.get("candidates"), "candidates").items():
            candidates[str(candidate_id)] = _run_candidate(
                prepared=prepared,
                candidate_id=str(candidate_id),
                candidate=_mapping(raw_candidate, f"candidate.{candidate_id}"),
                fixed_weights=None,
                cash_ratio=None,
                initial_capital=initial_capital,
            )
        comparisons: dict[str, dict[str, object]] = {}
        if str(strategy.get("kind")) == "core":
            for comparison_id, raw_comparison in _mapping(strategy.get("comparisons"), "comparisons").items():
                comparison = _mapping(raw_comparison, f"comparison.{comparison_id}")
                if comparison.get("candidate_id"):
                    source = candidates[str(comparison["candidate_id"])]
                    comparisons[str(comparison_id)] = {
                        **_public_candidate_report(source),
                        "composition": common_metadata["strategic_allocation"],
                    }
                    continue
                cash_weight = _number(comparison.get("cash_weight"), f"comparison.{comparison_id}.cash_weight")
                cash_ratio = (
                    _mapping(comparison["cash_currency_ratio"], "cash_currency_ratio")
                    if comparison.get("cash_currency_ratio") is not None
                    else _cash_ratio(strategy, None)
                )
                comparisons[str(comparison_id)] = {
                    **_run_candidate(
                        prepared=prepared,
                        candidate_id=str(comparison_id),
                        candidate={"label": "固定权重对照", "rule": "fixed_weights"},
                        fixed_weights=_mapping(comparison.get("weights"), f"comparison.{comparison_id}.weights"),
                        cash_ratio=cash_ratio,
                        initial_capital=initial_capital,
                    ),
                    "composition": _allocation_items(
                        components=_sequence(strategy.get("components"), "components"),
                        asset_weights=_mapping(comparison.get("weights"), f"comparison.{comparison_id}.weights"),
                        cash_weights={currency: cash_weight * float(ratio) for currency, ratio in cash_ratio.items()},
                    ),
                }
        decision_dates = prepared["decision_dates"]
        holdout = _evaluate_holdout(
            candidates=candidates,
            decision_dates=decision_dates,
            requirement=_mapping(strategy.get("holdout"), "holdout"),
        )
        return {
            **common_metadata,
            "status": "ok",
            "conclusion": "观察中" if holdout["evidence_status"] != "sufficient" else "仅供策略研究，不构成交易建议",
            "sample": {
                "common_score_start": prepared["complete_score_dates"][0].isoformat(),
                "common_score_end": prepared["complete_score_dates"][-1].isoformat(),
                "common_score_days": len(prepared["complete_score_dates"]),
                "rebalance_decision_days": len(decision_dates),
                "valuation_start": prepared["valuation_dates"][0].isoformat(),
                "valuation_end": prepared["valuation_dates"][-1].isoformat(),
            },
            "data_coverage": prepared["data_coverage"],
            "candidates": {key: _public_candidate_report(value) for key, value in candidates.items()},
            "comparisons": comparisons,
            "holdout": holdout,
            "proxy_policy": {
                "a500_symbol": "159361",
                "extended_history_proxy": "510300",
                "used_in_this_common_sample": False,
                "note": "510300 只允许用于早于 A500 的扩展价格基准历史；动态候选和公平比较一律使用 159361 的共同样本。",
            },
            "known_cost_omissions": list(_mapping(config.get("cost_model"), "cost_model").get("omissions") or []),
            "no_automatic_trading_advice": True,
        }
    except PortfolioStrategyDataUnavailable as exc:
        return {
            **common_metadata,
            "status": "unavailable",
            "conclusion": "暂不判断",
            "reason": str(exc),
            "candidates": {},
            "comparisons": {},
            "holdout": {"evidence_status": "unavailable", "recommended_candidate": None},
            "no_automatic_trading_advice": True,
        }


def _build_report_variant(
    *,
    strategy: Mapping[str, object],
    prepared: Mapping[str, object],
    common_metadata: Mapping[str, object],
    initial_capital: float,
) -> dict[str, object]:
    """Build one internally consistent replay variant (real or historical proxy)."""

    candidates: dict[str, dict[str, object]] = {}
    for candidate_id, raw_candidate in _mapping(strategy.get("candidates"), "candidates").items():
        candidates[str(candidate_id)] = _run_candidate(
            prepared=prepared,
            candidate_id=str(candidate_id),
            candidate=_mapping(raw_candidate, f"candidate.{candidate_id}"),
            fixed_weights=None,
            cash_ratio=None,
            initial_capital=initial_capital,
        )
    comparisons: dict[str, dict[str, object]] = {}
    if str(strategy.get("kind")) == "core":
        for comparison_id, raw_comparison in _mapping(strategy.get("comparisons"), "comparisons").items():
            comparison = _mapping(raw_comparison, f"comparison.{comparison_id}")
            if comparison.get("candidate_id"):
                source = candidates[str(comparison["candidate_id"])]
                comparisons[str(comparison_id)] = {
                    **_public_candidate_report(source),
                    "label": comparison.get("label") or source.get("label"),
                    "composition": common_metadata["strategic_allocation"],
                }
                continue
            cash_weight = _number(comparison.get("cash_weight"), f"comparison {comparison_id}.cash_weight")
            cash_ratio = (
                _mapping(comparison["cash_currency_ratio"], "cash_currency_ratio")
                if comparison.get("cash_currency_ratio") is not None
                else _cash_ratio(strategy, None)
            )
            comparisons[str(comparison_id)] = {
                **_run_candidate(
                    prepared=prepared,
                    candidate_id=str(comparison_id),
                    candidate={
                        "label": comparison.get("label") or "固定权重对照",
                        "rule": "fixed_weights",
                    },
                    fixed_weights=_mapping(comparison.get("weights"), f"comparison {comparison_id}.weights"),
                    cash_ratio=cash_ratio,
                    initial_capital=initial_capital,
                ),
                "composition": _allocation_items(
                    components=_sequence(strategy.get("components"), "components"),
                    asset_weights=_mapping(comparison.get("weights"), f"comparison {comparison_id}.weights"),
                    cash_weights={currency: cash_weight * float(ratio) for currency, ratio in cash_ratio.items()},
                ),
            }
    decision_dates = _sequence(prepared["regular_decision_dates"], "regular_decision_dates")
    holdout = _evaluate_holdout(
        candidates=candidates,
        decision_dates=[item for item in decision_dates if isinstance(item, date)],
        requirement=_mapping(strategy.get("holdout"), "holdout"),
    )
    return {
        "sample": {
            "start": _sequence(prepared["valuation_dates"], "valuation_dates")[0].isoformat(),
            "end": _sequence(prepared["valuation_dates"], "valuation_dates")[-1].isoformat(),
            "common_score_start": _sequence(prepared["complete_score_dates"], "complete_score_dates")[0].isoformat(),
            "common_score_end": _sequence(prepared["complete_score_dates"], "complete_score_dates")[-1].isoformat(),
            "common_score_days": len(_sequence(prepared["complete_score_dates"], "complete_score_dates")),
            "rebalance_decision_days": len(decision_dates),
            "proxy_switch_decision_days": len(_sequence(prepared.get("transition_decision_dates", []), "transition_decision_dates")),
            "valuation_start": _sequence(prepared["valuation_dates"], "valuation_dates")[0].isoformat(),
            "valuation_end": _sequence(prepared["valuation_dates"], "valuation_dates")[-1].isoformat(),
        },
        "data_coverage": prepared["data_coverage"],
        "candidates": {key: _public_candidate_report(value) for key, value in candidates.items()},
        "comparisons": comparisons,
        "holdout": holdout,
    }


def _build_core_proxy_report(
    *,
    strategy: Mapping[str, object],
    config: Mapping[str, object],
    score_frame: pd.DataFrame,
    bars: pd.DataFrame,
    calendars: Mapping[str, pd.DataFrame],
    macro_frame: pd.DataFrame,
    common_metadata: Mapping[str, object],
    initial_capital: float,
) -> dict[str, object]:
    actual_prepared = _prepare_inputs(
        strategy=strategy,
        config=config,
        score_frame=score_frame,
        bars=bars,
        calendars=calendars,
        macro_frame=macro_frame,
        use_historical_proxies=False,
    )
    proxy_prepared = _prepare_inputs(
        strategy=strategy,
        config=config,
        score_frame=score_frame,
        bars=bars,
        calendars=calendars,
        macro_frame=macro_frame,
        use_historical_proxies=True,
    )
    actual_variant = _build_report_variant(
        strategy=strategy,
        prepared=actual_prepared,
        common_metadata=common_metadata,
        initial_capital=initial_capital,
    )
    proxy_variant = _build_report_variant(
        strategy=strategy,
        prepared=proxy_prepared,
        common_metadata=common_metadata,
        initial_capital=initial_capital,
    )
    evidence = _build_core_proxy_evidence(
        strategy=strategy,
        actual_variant=actual_variant,
        proxy_variant=proxy_variant,
        score_frame=score_frame,
    )
    return {
        **common_metadata,
        "status": "ok",
        "conclusion": evidence["conclusion"],
        # Compatibility: top-level always refers to the exact real validation.
        **actual_variant,
        "static_asset_strategy": {
            "title": "静态资产配置策略",
            "evidence_label": "历史同类组合（含明确代理）",
            "sample": proxy_variant["sample"],
            "comparisons": proxy_variant["comparisons"],
            "real_common_sample_check": {
                "sample": actual_variant["sample"],
                "comparisons": actual_variant["comparisons"],
            },
            "proxy_segments": proxy_prepared["proxy_segments"],
            "proxy_timeline": proxy_prepared["proxy_timeline"],
            "data_coverage": proxy_prepared["data_coverage"],
        },
        "dynamic_rebalance_strategy": {
            "title": "温度计分数动态调仓策略",
            "real_portfolio_validation": actual_variant,
            "historical_proxy_validation": {
                **proxy_variant,
                "proxy_segments": proxy_prepared["proxy_segments"],
                "proxy_timeline": proxy_prepared["proxy_timeline"],
            },
            "evidence": evidence,
        },
        "proxy_policy": {
            "used_in_this_common_sample": True,
            "note": "代理期交易代理 ETF，并使用该 ETF 自身正式 success 温度计分数；真实 ETF 出现正式分数后，交易标的与分数来源在下一本地开盘一并切换。代理结果不得称为真实组合验证。",
            "segments": proxy_prepared["proxy_segments"],
        },
        "known_cost_omissions": list(_mapping(config.get("cost_model"), "cost_model").get("omissions") or []),
        "no_automatic_trading_advice": True,
    }


def _build_core_proxy_evidence(
    *,
    strategy: Mapping[str, object],
    actual_variant: Mapping[str, object],
    proxy_variant: Mapping[str, object],
    score_frame: pd.DataFrame,
) -> dict[str, object]:
    requirement = _mapping(strategy.get("holdout"), "holdout")
    proxy_holdout = _mapping(proxy_variant["holdout"], "proxy_holdout")
    actual_holdout = _mapping(actual_variant["holdout"], "actual_holdout")
    proxy_sample = _mapping(proxy_variant["sample"], "proxy_sample")
    start = date.fromisoformat(str(proxy_sample["valuation_start"]))
    end = date.fromisoformat(str(proxy_sample["valuation_end"]))
    years = (end - start).days / 365.0
    provisional_candidate = proxy_holdout.get("recommended_candidate")
    proxy_is_eligible = (
        years >= 5.0
        and proxy_holdout.get("evidence_status") == "sufficient"
        and provisional_candidate is not None
    )
    actual_minimum = int(requirement.get("minimum_rebalances", 0))
    actual_rebalances = int(actual_holdout.get("holdout_rebalances", 0) or 0)
    actual_static_dominates = False
    if provisional_candidate is not None and actual_holdout.get("evidence_status") == "sufficient":
        actual_static_dominates = _is_dominated_by_static(
            candidate_id=str(provisional_candidate),
            holdout=actual_holdout,
        )
    if not proxy_is_eligible:
        conclusion = "观察中"
        evidence_status = "observation"
        real_status = "真实组合验证进行中" if actual_rebalances < actual_minimum else "暂不判断"
    elif actual_rebalances < actual_minimum:
        conclusion = "暂定优选规则；真实组合验证进行中"
        evidence_status = "provisional_preferred"
        real_status = "真实组合验证进行中"
    elif actual_static_dominates:
        conclusion = "暂不判断"
        evidence_status = "withdrawn"
        real_status = "真实静态基准已在收益/回撤上帕累托支配该暂定规则"
    else:
        conclusion = "真实组合验证充分"
        evidence_status = "real_validation_sufficient"
        real_status = "真实组合验证充分"
    return {
        "evidence_status": evidence_status,
        "conclusion": conclusion,
        "provisional_candidate": provisional_candidate,
        "historical_proxy_years": years,
        "proxy_holdout": proxy_holdout,
        "real_holdout": actual_holdout,
        "real_validation_status": real_status,
        "actual_static_dominates": actual_static_dominates,
        "score_overlap_alignment": _proxy_score_overlap_alignment(strategy=strategy, score_frame=score_frame),
        "explanation": "代理长历史可用于暂定优选；真实组合结果始终单独展示，达到保留段门槛后才会升级或撤销。",
    }


def _is_dominated_by_static(*, candidate_id: str, holdout: Mapping[str, object]) -> bool:
    candidates = _mapping(holdout.get("candidates"), "holdout.candidates")
    candidate = _mapping(candidates.get(candidate_id), f"holdout.{candidate_id}")
    static = _mapping(candidates.get("static"), "holdout.static")
    target = _mapping(candidate.get("summary"), "candidate.summary")
    benchmark = _mapping(static.get("summary"), "static.summary")
    target_return = _sortable_number(target.get("annualized_return"))
    target_drawdown = _sortable_number(target.get("max_drawdown"))
    benchmark_return = _sortable_number(benchmark.get("annualized_return"))
    benchmark_drawdown = _sortable_number(benchmark.get("max_drawdown"))
    return (
        benchmark_return >= target_return - EPSILON
        and benchmark_drawdown >= target_drawdown - EPSILON
        and (benchmark_return > target_return + EPSILON or benchmark_drawdown > target_drawdown + EPSILON)
    )


def _proxy_score_overlap_alignment(
    *, strategy: Mapping[str, object], score_frame: pd.DataFrame
) -> list[dict[str, object]]:
    if score_frame.empty:
        return []
    working = score_frame.copy()
    if "status" in working.columns:
        working = working[working["status"].astype(str) == "success"].copy()
    working["score_date"] = pd.to_datetime(working["score_date"], errors="coerce").dt.date
    working["total_score"] = pd.to_numeric(working["total_score"], errors="coerce")
    results: list[dict[str, object]] = []
    configured_candidate = _mapping(strategy.get("candidates"), "candidates").get("conservative_bands")
    candidate = (
        _mapping(configured_candidate, "conservative_bands")
        if isinstance(configured_candidate, Mapping)
        else {"rule": "strategic_weight"}
    )
    for raw_component in _sequence(strategy.get("components"), "components"):
        component = _mapping(raw_component, "component")
        proxy = component.get("historical_proxy")
        if proxy is None:
            continue
        logical_symbol = str(component["symbol"])
        proxy_symbol = str(_mapping(proxy, "historical_proxy")["symbol"])
        pair = working[working["symbol"].astype(str).isin({logical_symbol, proxy_symbol})]
        pivot = pair.pivot_table(index="score_date", columns="symbol", values="total_score", aggfunc="last").dropna()
        actions_match: float | None = None
        correlation: float | None = None
        if not pivot.empty:
            actions_match = float(
                sum(
                    _candidate_multiplier(candidate, float(row[logical_symbol]), 0.0)
                    == _candidate_multiplier(candidate, float(row[proxy_symbol]), 0.0)
                    for _, row in pivot.iterrows()
                )
                / len(pivot)
            )
            correlation = float(pivot[logical_symbol].corr(pivot[proxy_symbol])) if len(pivot) >= 2 else None
        risk = "显著风险" if actions_match is not None and actions_match < 0.7 else "可接受"
        results.append(
            {
                "symbol": logical_symbol,
                "proxy_symbol": proxy_symbol,
                "overlap_days": len(pivot),
                "conservative_action_agreement": actions_match,
                "score_correlation": correlation,
                "risk": risk,
                "note": "159209 与 515180 的动作一致性偏低，代理长历史结论必须带此显著风险阅读。"
                if logical_symbol == "159209"
                else "重叠期只用于衡量代理分数与真实分数的一致性，不会把两者混为同一序列。",
            }
        )
    return results


def _prepare_inputs(
    *,
    strategy: Mapping[str, object],
    config: Mapping[str, object],
    score_frame: pd.DataFrame,
    bars: pd.DataFrame,
    calendars: Mapping[str, pd.DataFrame],
    macro_frame: pd.DataFrame,
    use_historical_proxies: bool = False,
) -> dict[str, object]:
    prepared = prepare_portfolio_market_inputs(
        strategy=strategy,
        config=config,
        bars=bars,
        calendars=calendars,
        macro_frame=macro_frame,
        use_historical_proxies=use_historical_proxies,
    )
    components = _sequence(prepared["components"], "components")
    logical_symbols = [str(item["symbol"]) for item in components]
    instrument_timeline = _mapping(prepared["instrument_timeline"], "instrument_timeline")
    score_lookup, regular_decision_dates, complete_score_dates, transition_decision_dates = _prepare_timeline_score_lookup(
        score_frame=score_frame,
        logical_symbols=logical_symbols,
        instrument_timeline=instrument_timeline,
        frequency=str(_mapping(strategy.get("rebalance"), "rebalance").get("frequency")),
    )
    start = complete_score_dates[0]
    end = min(max(_mapping(prices, "close_prices")) for prices in _mapping(prepared["close_prices"], "close_prices").values())
    valuation_dates = sorted(
        {
            item
            for dates in _mapping(prepared["calendars_by_market"], "calendars_by_market").values()
            for item in _sequence(dates, "calendar")
            if start <= item <= end
        }
    )
    if not valuation_dates:
        raise PortfolioStrategyDataUnavailable("缺少可用于组合估值的本地交易日历")
    _assert_timeline_price_coverage(
        close_prices=_mapping(prepared["close_prices"], "close_prices"),
        valuation_dates=valuation_dates,
        instrument_timeline=instrument_timeline,
    )
    prepared.update(
        {
            "score_lookup": score_lookup,
            "decision_dates": sorted(set(regular_decision_dates) | set(transition_decision_dates)),
            "regular_decision_dates": regular_decision_dates,
            "transition_decision_dates": transition_decision_dates,
            "complete_score_dates": complete_score_dates,
            "valuation_dates": valuation_dates,
            "proxy_timeline": _proxy_timeline(
                instrument_timeline=instrument_timeline,
                components=components,
                valuation_dates=valuation_dates,
            ),
        }
    )
    return prepared


def prepare_portfolio_market_inputs(
    *,
    strategy: Mapping[str, object],
    config: Mapping[str, object],
    bars: pd.DataFrame,
    calendars: Mapping[str, pd.DataFrame],
    macro_frame: pd.DataFrame,
    use_historical_proxies: bool = False,
) -> dict[str, object]:
    """Prepare canonical market inputs without requiring temperature scores.

    Static allocation research only needs prices, calendars, FX and short-end
    rates.  Keeping this layer independent prevents a missing score snapshot
    from silently shortening a static allocation sample.  Rule-based dynamic
    replay layers score eligibility on top through :func:`prepare_portfolio_inputs`.
    """
    components = [_mapping(item, "component") for item in _sequence(strategy.get("components"), "components")]
    logical_symbols = [str(item["symbol"]) for item in components]
    instrument_timeline = _build_instrument_timeline(
        components=components,
        use_historical_proxies=use_historical_proxies,
    )
    physical_components = _physical_components(instrument_timeline)
    physical_symbols = [str(item["symbol"]) for item in physical_components]
    market_by_symbol = {str(item["symbol"]): str(item["market"]) for item in physical_components}
    currency_by_symbol = {str(item["symbol"]): str(item["currency"]) for item in physical_components}
    close_prices, open_prices = _prepare_adjusted_prices(bars=bars, symbols=physical_symbols)
    calendars_by_market = _prepare_calendars(calendars=calendars, markets=set(market_by_symbol.values()))
    # Do not require every physical symbol to exist on the first date here.
    # A declared proxy may be the valid instrument during that period; the
    # timeline-aware coverage check below decides whether the selected
    # instrument has a price on each valuation date.
    start = min(min(close_prices[symbol]) for symbol in physical_symbols)
    # Expired proxies must not cap the native-instrument sample.
    end = min(max(close_prices[str(entries[-1]["symbol"])]) for entries in instrument_timeline.values())
    valuation_dates = sorted(
        {item for dates in calendars_by_market.values() for item in dates if start <= item <= end}
    )
    if not valuation_dates:
        raise PortfolioStrategyDataUnavailable("缺少可用于组合估值的本地交易日历")
    _assert_timeline_price_coverage(
        close_prices=close_prices,
        valuation_dates=valuation_dates,
        instrument_timeline=instrument_timeline,
    )
    data_inputs = _mapping(config.get("data_inputs"), "data_inputs")
    reporting_currency = str(strategy.get("reporting_currency"))
    rate_curves: dict[str, dict[date, float]] = {}
    data_coverage: dict[str, object] = {}
    requires_fx = reporting_currency == "CNY" and (
        "USD" in currency_by_symbol.values()
        or (
            str(strategy.get("kind")) == "core"
            and float(_mapping(strategy.get("cash_weights"), "cash_weights")["USD"]) > EPSILON
        )
    )
    if requires_fx:
        fx_definition = _mapping(data_inputs.get("usd_cny_spot"), "data_inputs.usd_cny_spot")
    else:
        fx_definition = None
    currencies = set(currency_by_symbol.values())
    if str(strategy.get("kind")) == "core":
        currencies.update({"CNY", "USD"})
    else:
        currencies.add(str(strategy.get("cash_currency")))
    required_definitions = [
        _mapping(data_inputs.get("cny_cash_rate" if currency == "CNY" else "usd_cash_rate"), "data_inputs.cash_rate")
        for currency in sorted(currencies)
    ]
    if fx_definition is not None:
        required_definitions.append(fx_definition)
    # Long price proxies may predate FX/rate history.  They are not a valid
    # portfolio sample until every cash and currency input has a published
    # observation; crop the common valuation calendar rather than failing at
    # the first old proxy row.  This remains price-only and does not depend on
    # temperature-score availability.
    macro_start = _macro_available_start(macro_frame, required_definitions)
    # Macro values become usable strictly after their release date.  The
    # effective-curve builder below enforces the same rule, so the common
    # sample must start on the next available valuation date rather than on
    # the first release date itself.
    valuation_dates = [item for item in valuation_dates if item > macro_start]
    if not valuation_dates:
        raise PortfolioStrategyDataUnavailable("组合没有同时具备价格、汇率和短端利率的估值日")
    valuation_dates = _crop_to_initially_tradeable_date(
        valuation_dates=valuation_dates,
        instrument_timeline=instrument_timeline,
        market_by_symbol=market_by_symbol,
        calendars_by_market=calendars_by_market,
        open_prices=open_prices,
    )
    if requires_fx:
        fx_curve, fx_meta = _effective_macro_curve(
            macro_frame=macro_frame,
            market=str(fx_definition["market"]),
            series_key=str(fx_definition["series_key"]),
            valuation_dates=valuation_dates,
            source_session_dates=calendars_by_market[str(fx_definition["market"])],
            maximum_staleness_source_sessions=_maximum_staleness_source_sessions(
                fx_definition, "data_inputs.usd_cny_spot"
            ),
            require_positive=True,
        )
        data_coverage["usd_cny_spot"] = fx_meta
    else:
        fx_curve = {item: 1.0 for item in valuation_dates}
    for currency in sorted(currencies):
        rate_input_name = "cny_cash_rate" if currency == "CNY" else "usd_cash_rate"
        rate_definition = _mapping(data_inputs.get(rate_input_name), f"data_inputs.{rate_input_name}")
        curve, metadata = _effective_macro_curve(
            macro_frame=macro_frame,
            market=str(rate_definition["market"]),
            series_key=str(rate_definition["series_key"]),
            valuation_dates=valuation_dates,
            source_session_dates=calendars_by_market[str(rate_definition["market"])],
            maximum_staleness_source_sessions=_maximum_staleness_source_sessions(
                rate_definition, f"data_inputs.{rate_input_name}"
            ),
            require_positive=False,
        )
        rate_curves[currency] = curve
        data_coverage[rate_input_name] = metadata
    return {
        "strategy": strategy,
        "cost_model": _mapping(config.get("cost_model"), "cost_model"),
        "components": components,
        "symbols": logical_symbols,
        "physical_symbols": physical_symbols,
        "market_by_symbol": market_by_symbol,
        "currency_by_symbol": currency_by_symbol,
        "instrument_timeline": instrument_timeline,
        "proxy_segments": _proxy_segments(
            instrument_timeline=instrument_timeline,
            components=components,
        ),
        "proxy_timeline": _proxy_timeline(
            instrument_timeline=instrument_timeline,
            components=components,
            valuation_dates=valuation_dates,
        ),
        "close_prices": close_prices,
        "open_prices": open_prices,
        "calendars_by_market": calendars_by_market,
        "valuation_dates": valuation_dates,
        "fx_curve": fx_curve,
        "rate_curves": rate_curves,
        "data_coverage": data_coverage,
    }


def _macro_available_start(macro_frame: pd.DataFrame, definitions: Sequence[Mapping[str, object]]) -> date:
    required = {"market", "series_key", "observation_date", "release_date"}
    if not required.issubset(macro_frame.columns):
        raise PortfolioStrategyDataUnavailable("汇率或短端利率输入缺少可用日期字段")
    starts: list[date] = []
    for definition in definitions:
        rows = macro_frame[
            (macro_frame["market"].astype(str) == str(definition["market"]))
            & (macro_frame["series_key"].astype(str) == str(definition["series_key"]))
        ].copy()
        dates = pd.to_datetime(rows["release_date"], errors="coerce").dropna().dt.date
        if dates.empty:
            raise PortfolioStrategyDataUnavailable(
                f"{definition['series_key']} 没有已发布的汇率或短端利率观测"
            )
        starts.append(min(dates))
    return max(starts)


def prepare_portfolio_inputs(
    *,
    strategy: Mapping[str, object],
    config: Mapping[str, object],
    score_frame: pd.DataFrame,
    bars: pd.DataFrame,
    calendars: Mapping[str, pd.DataFrame],
    macro_frame: pd.DataFrame,
    use_historical_proxies: bool = False,
) -> dict[str, object]:
    """Prepare canonical portfolio replay inputs for a read-only consumer.

    Static-allocation research owns its allocation policy, but must use the
    production portfolio path for adjusted prices, calendars, FX, short rates,
    proxy timelines, and T+1 input eligibility.
    """

    return _prepare_inputs(
        strategy=strategy,
        config=config,
        score_frame=score_frame,
        bars=bars,
        calendars=calendars,
        macro_frame=macro_frame,
        use_historical_proxies=use_historical_proxies,
    )


def _strategy_has_historical_proxies(strategy: Mapping[str, object]) -> bool:
    return any(
        _mapping(component, "component").get("historical_proxy") is not None
        for component in _sequence(strategy.get("components"), "components")
    )


def _build_instrument_timeline(
    *, components: Sequence[Mapping[str, object]], use_historical_proxies: bool
) -> dict[str, list[dict[str, object]]]:
    """Map a logical allocation to the ETF and score it may use on each date.

    The mapping is deliberately shared by price and score lookup.  That is the
    guardrail which prevents an old proxy score from driving a different ETF.
    """

    result: dict[str, list[dict[str, object]]] = {}
    for component in components:
        logical_symbol = str(component["symbol"])
        actual = {
            "symbol": logical_symbol,
            "market": str(component["market"]),
            "currency": str(component["currency"]),
            "template_id": str(component["template_id"]),
            "starts_on": date.min,
            "is_proxy": False,
        }
        proxy = component.get("historical_proxy")
        if not use_historical_proxies or proxy is None:
            result[logical_symbol] = [actual]
            continue
        proxy_definition = _mapping(proxy, f"{logical_symbol}.historical_proxy")
        effective_through = date.fromisoformat(str(proxy_definition["effective_through"]))
        result[logical_symbol] = [
            {
                "symbol": str(proxy_definition["symbol"]),
                "market": str(proxy_definition["market"]),
                "currency": str(proxy_definition["currency"]),
                "template_id": str(proxy_definition["template_id"]),
                "starts_on": date.min,
                "ends_on": effective_through,
                "is_proxy": True,
                "reason": str(proxy_definition.get("reason") or "历史代理"),
            },
            {**actual, "starts_on": effective_through + timedelta(days=1)},
        ]
    return result


def _physical_components(instrument_timeline: Mapping[str, Sequence[Mapping[str, object]]]) -> list[dict[str, object]]:
    unique: dict[str, dict[str, object]] = {}
    for entries in instrument_timeline.values():
        for entry in entries:
            symbol = str(entry["symbol"])
            existing = unique.get(symbol)
            if existing is not None and (
                existing["market"] != entry["market"] or existing["currency"] != entry["currency"]
            ):
                raise PortfolioStrategyConfigurationError(f"physical symbol {symbol} has inconsistent market/currency")
            unique[symbol] = dict(entry)
    return list(unique.values())


def _instrument_for_date(entries: Sequence[Mapping[str, object]], item: date) -> Mapping[str, object] | None:
    return instrument_for_date(entries, item)


def _prepare_timeline_score_lookup(
    *,
    score_frame: pd.DataFrame,
    logical_symbols: Sequence[str],
    instrument_timeline: Mapping[str, Sequence[Mapping[str, object]]],
    frequency: str,
) -> tuple[dict[date, dict[str, float]], list[date], list[date], list[date]]:
    required = {"symbol", "score_date", "total_score"}
    missing = required - set(score_frame.columns)
    if missing:
        raise PortfolioStrategyDataUnavailable(f"温度计分数缺少字段：{', '.join(sorted(missing))}")
    source_symbols = {
        str(entry["symbol"])
        for entries in instrument_timeline.values()
        for entry in entries
    }
    working = score_frame.copy()
    if "status" in working.columns:
        working = working[working["status"].astype(str) == "success"].copy()
    working = working[working["symbol"].astype(str).isin(source_symbols)].copy()
    working["score_date"] = pd.to_datetime(working["score_date"], errors="coerce").dt.date
    working["total_score"] = pd.to_numeric(working["total_score"], errors="coerce")
    working = working.dropna(subset=["score_date", "total_score"])
    if working.empty:
        raise PortfolioStrategyDataUnavailable("没有正式 success 温度计分数")
    by_date_symbol = {
        (row.score_date, str(row.symbol)): float(row.total_score)
        for row in working.sort_values("score_date").itertuples(index=False)
    }
    all_dates = sorted({item[0] for item in by_date_symbol})
    complete: list[date] = []
    all_scores: dict[date, dict[str, float]] = {}
    for item in all_dates:
        scores: dict[str, float] = {}
        for logical_symbol in logical_symbols:
            instrument = _instrument_for_date(instrument_timeline[logical_symbol], item)
            if instrument is None:
                break
            value = by_date_symbol.get((item, str(instrument["symbol"])))
            if value is None:
                break
            scores[logical_symbol] = value
        if len(scores) == len(logical_symbols):
            complete.append(item)
            all_scores[item] = scores
    if not complete:
        raise PortfolioStrategyDataUnavailable("没有按标的自身正式分数覆盖全部成分的共同分数日")
    grouped: dict[tuple[int, int] | tuple[int, int, int], date] = {}
    for item in complete:
        if frequency == "monthly":
            key: tuple[int, int] | tuple[int, int, int] = (item.year, item.month)
        elif frequency == "weekly":
            iso = item.isocalendar()
            key = (iso.year, iso.week, 0)
        else:
            raise PortfolioStrategyConfigurationError(f"unsupported rebalance frequency: {frequency}")
        grouped[key] = item
    regular_decisions = list(grouped.values())
    transition_decisions: list[date] = []
    for entries in instrument_timeline.values():
        for entry in entries:
            starts_on = entry.get("starts_on")
            if entry.get("is_proxy") or not isinstance(starts_on, date) or starts_on == date.min:
                continue
            first_real_score = next((item for item in complete if item >= starts_on), None)
            if first_real_score is not None:
                transition_decisions.append(first_real_score)
    decisions = sorted(set(regular_decisions) | set(transition_decisions))
    if not decisions:
        raise PortfolioStrategyDataUnavailable("没有可用的组合调仓决策日")
    return (
        {item: all_scores[item] for item in decisions},
        regular_decisions,
        complete,
        sorted(set(transition_decisions)),
    )


def _assert_timeline_price_coverage(
    *,
    close_prices: Mapping[str, Mapping[date, float]],
    valuation_dates: Sequence[date],
    instrument_timeline: Mapping[str, Sequence[Mapping[str, object]]],
) -> None:
    for logical_symbol, entries in instrument_timeline.items():
        last_symbol: str | None = None
        last_price_seen = False
        for item in valuation_dates:
            instrument = _instrument_for_date(entries, item)
            if instrument is None:
                continue
            symbol = str(instrument["symbol"])
            if symbol != last_symbol:
                last_symbol = symbol
                last_price_seen = False
            if item in close_prices[symbol]:
                last_price_seen = True
            if item >= min(close_prices[symbol]) and not last_price_seen:
                raise PortfolioStrategyDataUnavailable(f"{logical_symbol} 的有效交易标的 {symbol} 在共同样本内缺少前复权收盘价")


def _crop_to_initially_tradeable_date(
    *,
    valuation_dates: Sequence[date],
    instrument_timeline: Mapping[str, Sequence[Mapping[str, object]]],
    market_by_symbol: Mapping[str, str],
    calendars_by_market: Mapping[str, Sequence[date]],
    open_prices: Mapping[str, Mapping[date, float]],
) -> list[date]:
    """Drop an untradeable prefix instead of treating a valuation as a fill.

    A portfolio can be valued as soon as an adjusted close exists, while its
    first order must wait for the next local opening price of *every* active
    physical instrument.  Starting on the former date can create a fictitious
    initial fill for an early historical proxy.  The common sample therefore
    begins at the first decision date whose next local open is available for
    every active instrument.  Later missing opens remain a hard data error in
    the execution ledger; this helper only resolves the initial sample edge.
    """

    for offset, decision_date in enumerate(valuation_dates):
        tradeable = True
        for entries in instrument_timeline.values():
            instrument = _instrument_for_date(entries, decision_date)
            if instrument is None:
                tradeable = False
                break
            symbol = str(instrument["symbol"])
            market = market_by_symbol[symbol]
            execution_date = next_local_open(dates=calendars_by_market[market], after=decision_date)
            price = None if execution_date is None else open_prices[symbol].get(execution_date)
            if price is None or not math.isfinite(float(price)) or float(price) <= 0:
                tradeable = False
                break
        if tradeable:
            return list(valuation_dates[offset:])
    raise PortfolioStrategyDataUnavailable("没有所有有效标的均可在下一当地开盘完成首笔成交的共同样本日")


def _proxy_segments(
    *,
    instrument_timeline: Mapping[str, Sequence[Mapping[str, object]]],
    components: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    strategic_weights = {
        str(component["symbol"]): float(component.get("strategic_weight") or 0.0)
        for component in components
    }
    segments: list[dict[str, object]] = []
    for logical_symbol, entries in instrument_timeline.items():
        for entry in entries:
            if not entry.get("is_proxy"):
                continue
            segments.append(
                {
                    "logical_symbol": logical_symbol,
                    "proxy_symbol": entry["symbol"],
                    "effective_through": entry["ends_on"].isoformat(),
                    "switches_to": next(
                        (str(next_entry["symbol"]) for next_entry in entries if not next_entry.get("is_proxy")),
                        logical_symbol,
                    ),
                    "strategic_weight": strategic_weights.get(logical_symbol),
                    "reason": entry.get("reason"),
                }
            )
    return segments


def _proxy_timeline(
    *,
    instrument_timeline: Mapping[str, Sequence[Mapping[str, object]]],
    components: Sequence[Mapping[str, object]],
    valuation_dates: Sequence[date],
) -> list[dict[str, object]]:
    """Describe the physical ETF and score source for every historical proxy period.

    This is report metadata only.  It lets the page show the otherwise hidden
    transition from a logical allocation to the ETF actually traded, including
    the interval where two logical allocations were merged into 515180.
    """

    if not valuation_dates or not any(
        entry.get("is_proxy")
        for entries in instrument_timeline.values()
        for entry in entries
    ):
        return []
    sample_start = min(valuation_dates)
    sample_end = max(valuation_dates)
    weights_by_symbol = {
        str(component["symbol"]): float(component.get("strategic_weight") or 0.0)
        for component in components
    }
    boundaries = {sample_start, sample_end + timedelta(days=1)}
    for entries in instrument_timeline.values():
        for entry in entries:
            starts_on = entry.get("starts_on")
            ends_on = entry.get("ends_on")
            if isinstance(starts_on, date) and sample_start <= starts_on <= sample_end:
                boundaries.add(starts_on)
            if isinstance(ends_on, date):
                next_day = ends_on + timedelta(days=1)
                if sample_start <= next_day <= sample_end:
                    boundaries.add(next_day)

    ordered = sorted(boundaries)
    periods: list[dict[str, object]] = []
    proxy_logical_symbols = {
        logical_symbol
        for logical_symbol, entries in instrument_timeline.items()
        if any(entry.get("is_proxy") for entry in entries)
    }
    for start, next_start in zip(ordered, ordered[1:], strict=False):
        end = min(sample_end, next_start - timedelta(days=1))
        mappings: list[dict[str, object]] = []
        physical: dict[str, dict[str, object]] = {}
        for logical_symbol in sorted(proxy_logical_symbols):
            instrument = _instrument_for_date(instrument_timeline[logical_symbol], start)
            if instrument is None:
                continue
            symbol = str(instrument["symbol"])
            strategic_weight = weights_by_symbol[logical_symbol]
            mappings.append(
                {
                    "logical_symbol": logical_symbol,
                    "physical_symbol": symbol,
                    "strategic_weight": strategic_weight,
                    "uses_proxy": bool(instrument.get("is_proxy")),
                    "reason": instrument.get("reason"),
                }
            )
            holding = physical.setdefault(
                symbol,
                {"symbol": symbol, "logical_symbols": [], "strategic_weight": 0.0},
            )
            holding["logical_symbols"].append(logical_symbol)
            holding["strategic_weight"] = float(holding["strategic_weight"]) + strategic_weight
        periods.append(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "mappings": mappings,
                "physical_holdings": list(physical.values()),
                "uses_any_proxy": any(item["uses_proxy"] for item in mappings),
            }
        )
    return periods


def _prepare_complete_score_lookup(
    *, score_frame: pd.DataFrame, symbols: Sequence[str], frequency: str
) -> tuple[dict[date, dict[str, float]], list[date], list[date]]:
    required = {"symbol", "score_date", "total_score"}
    missing = required - set(score_frame.columns)
    if missing:
        raise PortfolioStrategyDataUnavailable(f"温度计分数缺少字段：{', '.join(sorted(missing))}")
    working = score_frame.copy()
    if "status" in working.columns:
        working = working[working["status"].astype(str) == "success"].copy()
    working = working[working["symbol"].astype(str).isin(symbols)].copy()
    working["score_date"] = pd.to_datetime(working["score_date"], errors="coerce").dt.date
    working["total_score"] = pd.to_numeric(working["total_score"], errors="coerce")
    working = working.dropna(subset=["score_date", "total_score"])
    if working.empty:
        raise PortfolioStrategyDataUnavailable("没有完整的正式 success 温度计分数")
    pivot = working.pivot_table(index="score_date", columns="symbol", values="total_score", aggfunc="last")
    pivot = pivot.reindex(columns=list(symbols)).dropna(how="any")
    if pivot.empty:
        raise PortfolioStrategyDataUnavailable("没有覆盖全部成分的共同 success 分数日")
    available_dates = sorted(pivot.index.tolist())
    grouped: dict[tuple[int, int] | tuple[int, int, int], date] = {}
    for item in available_dates:
        key: tuple[int, int] | tuple[int, int, int]
        if frequency == "monthly":
            key = (item.year, item.month)
        elif frequency == "weekly":
            iso = item.isocalendar()
            key = (iso.year, iso.week, 0)
        else:
            raise PortfolioStrategyConfigurationError(f"unsupported rebalance frequency: {frequency}")
        grouped[key] = item
    decisions = list(grouped.values())
    lookup = {item: {symbol: float(pivot.loc[item, symbol]) for symbol in symbols} for item in decisions}
    if not decisions:
        raise PortfolioStrategyDataUnavailable("没有可用的组合调仓决策日")
    return lookup, decisions, available_dates


def _prepare_adjusted_prices(
    *, bars: pd.DataFrame, symbols: Sequence[str]
) -> tuple[dict[str, dict[date, float]], dict[str, dict[date, float]]]:
    try:
        working = project_adjusted_ohlc(bars, symbols=symbols)
    except ValueError as exc:
        raise PortfolioStrategyDataUnavailable(str(exc)) from exc
    close_prices: dict[str, dict[date, float]] = {}
    open_prices: dict[str, dict[date, float]] = {}
    for symbol in symbols:
        frame = working[working["symbol"].astype(str) == symbol].copy()
        if frame.empty:
            raise PortfolioStrategyDataUnavailable(f"{symbol} 没有完整前复权行情")
        close_prices[symbol] = {row.trade_date: float(row.close) for row in frame.itertuples(index=False)}
        open_prices[symbol] = {row.trade_date: float(row.open) for row in frame.itertuples(index=False)}
    return close_prices, open_prices


def _prepare_calendars(*, calendars: Mapping[str, pd.DataFrame], markets: set[str]) -> dict[str, list[date]]:
    result: dict[str, list[date]] = {}
    for market in markets:
        frame = calendars.get(market)
        if frame is None or frame.empty or "trade_date" not in frame.columns:
            raise PortfolioStrategyDataUnavailable(f"{market} 缺少本地交易日历")
        dates = sorted(pd.to_datetime(frame["trade_date"], errors="coerce").dropna().dt.date.unique().tolist())
        if not dates:
            raise PortfolioStrategyDataUnavailable(f"{market} 缺少可用本地交易日")
        result[market] = dates
    return result


def _assert_price_coverage(
    close_prices: Mapping[str, Mapping[date, float]],
    symbols: Sequence[str],
    valuation_dates: Sequence[date],
    market_by_symbol: Mapping[str, str],
) -> None:
    for symbol in symbols:
        latest = None
        for item in valuation_dates:
            if item in close_prices[symbol]:
                latest = item
            if latest is None and item >= min(close_prices[symbol]):
                raise PortfolioStrategyDataUnavailable(f"{symbol} 在共同样本内缺少前复权收盘价")
        if latest is None:
            raise PortfolioStrategyDataUnavailable(f"{symbol} 没有用于估值的收盘价")
        if market_by_symbol[symbol] not in {"CN", "US"}:
            raise PortfolioStrategyConfigurationError(f"unsupported component market for {symbol}")


def _effective_macro_curve(
    *,
    macro_frame: pd.DataFrame,
    market: str,
    series_key: str,
    valuation_dates: Sequence[date],
    source_session_dates: Sequence[date],
    maximum_staleness_source_sessions: int,
    require_positive: bool,
) -> tuple[dict[date, float], dict[str, object]]:
    required = {"market", "series_key", "observation_date", "release_date", "observation_value"}
    missing = required - set(macro_frame.columns)
    if missing:
        raise PortfolioStrategyDataUnavailable(f"组合宏观数据缺少字段：{', '.join(sorted(missing))}")
    working = macro_frame[
        (macro_frame["market"].astype(str) == market) & (macro_frame["series_key"].astype(str) == series_key)
    ].copy()
    working["release_date"] = pd.to_datetime(working["release_date"], errors="coerce").dt.date
    working["observation_date"] = pd.to_datetime(working["observation_date"], errors="coerce").dt.date
    working["observation_value"] = pd.to_numeric(working["observation_value"], errors="coerce")
    working = working.dropna(subset=["release_date", "observation_value"])
    if require_positive:
        working = working[working["observation_value"] > 0]
    if working.empty:
        raise PortfolioStrategyDataUnavailable(f"{series_key} 没有可用正式序列，组合结果暂不判断")
    working = working.sort_values(["release_date", "observation_date"]).drop_duplicates(
        subset=["release_date"], keep="last"
    )
    source_sessions = sorted(set(source_session_dates))
    if not source_sessions:
        raise PortfolioStrategyDataUnavailable(f"{series_key} 缺少所属市场的交易日历")
    values = list(working[["release_date", "observation_value"]].itertuples(index=False, name=None))
    curve: dict[date, float] = {}
    pointer = 0
    current_value: float | None = None
    current_release: date | None = None
    for item in valuation_dates:
        # "从下一可用日期生效": release date itself cannot be used in hindsight.
        while pointer < len(values) and values[pointer][0] < item:
            current_release = values[pointer][0]
            current_value = float(values[pointer][1])
            pointer += 1
        if current_value is None or current_release is None:
            raise PortfolioStrategyDataUnavailable(f"{series_key} 在 {item.isoformat()} 前没有已发布数据")
        sessions_since_release = bisect_right(source_sessions, item) - bisect_right(source_sessions, current_release)
        if sessions_since_release > maximum_staleness_source_sessions:
            raise PortfolioStrategyDataUnavailable(
                f"{series_key} 在 {item.isoformat()} 已过期（最近发布日 {current_release.isoformat()}，"
                f"已过 {sessions_since_release} 个{market}开市日）"
            )
        curve[item] = current_value
    return curve, {
        "series_key": series_key,
        "market": market,
        "source_names": sorted(
            {str(item) for item in working.get("source_name", pd.Series(dtype=str)).dropna().tolist()}
        ),
        "observation_start": min(working["observation_date"]).isoformat(),
        "observation_end": max(working["observation_date"]).isoformat(),
        "effective_start": valuation_dates[0].isoformat(),
        "effective_end": valuation_dates[-1].isoformat(),
        "maximum_staleness_source_sessions": maximum_staleness_source_sessions,
    }


def _run_candidate(
    *,
    prepared: Mapping[str, object],
    candidate_id: str,
    candidate: Mapping[str, object],
    fixed_weights: Mapping[str, object] | None,
    cash_ratio: Mapping[str, object] | None,
    initial_capital: float,
) -> dict[str, object]:
    strategy = _mapping(prepared["strategy"], "strategy")
    components = [_mapping(item, "component") for item in _sequence(prepared["components"], "components")]
    symbols = [str(item["symbol"]) for item in components]
    physical_symbols = [str(item) for item in _sequence(prepared.get("physical_symbols", symbols), "physical_symbols")]
    reporting_currency = str(strategy["reporting_currency"])
    market_by_symbol = _mapping(prepared["market_by_symbol"], "market_by_symbol")
    currency_by_symbol = _mapping(prepared["currency_by_symbol"], "currency_by_symbol")
    decision_dates = list(prepared["decision_dates"])
    transition_decision_dates = set(
        _sequence(prepared.get("transition_decision_dates", []), "transition_decision_dates")
    )
    valuation_dates = list(prepared["valuation_dates"])
    close_prices = prepared["close_prices"]
    open_prices = prepared["open_prices"]
    calendars_by_market = _mapping(prepared["calendars_by_market"], "calendars")
    score_lookup = _mapping(prepared["score_lookup"], "score_lookup")
    fx_curve = _mapping(prepared["fx_curve"], "fx_curve")
    rate_curves = _mapping(prepared["rate_curves"], "rate_curves")
    cost_model = _mapping(prepared["cost_model"], "cost_model")

    positions = {symbol: Position() for symbol in physical_symbols}
    cash = {
        "CNY": initial_capital if reporting_currency == "CNY" else 0.0,
        "USD": initial_capital if reporting_currency == "USD" else 0.0,
    }
    pending: dict[date, list[dict[str, object]]] = defaultdict(list)
    cash_resets: dict[date, Mapping[str, float]] = {}
    last_target_multiplier = {symbol: 0.0 for symbol in symbols}
    buy_and_hold_initialized = False
    last_close: dict[str, float] = {}
    equity_curve: list[dict[str, object]] = []
    monthly_weights: list[dict[str, object]] = []
    trade_ledger: list[dict[str, object]] = []
    decisions: list[dict[str, object]] = []
    total_cost_reporting = 0.0
    total_notional_reporting = 0.0
    previous_date: date | None = None

    for current_date in valuation_dates:
        if previous_date is not None:
            elapsed_days = (current_date - previous_date).days
            for currency, curve in rate_curves.items():
                value = cash[currency]
                rate = float(_mapping(curve, "rate_curve")[current_date]) / 100.0
                cash[currency] = value * (1.0 + rate * elapsed_days / 365.0)
        for symbol in physical_symbols:
            value = _mapping(close_prices[symbol], "close_prices").get(current_date)
            if value is not None:
                last_close[symbol] = float(value)

        for instruction in pending.pop(current_date, []):
            symbol = str(instruction["symbol"])
            price = _mapping(open_prices[symbol], "open_prices").get(current_date)
            if price is None or float(price) <= 0:
                raise PortfolioStrategyDataUnavailable(f"{symbol} 在 {current_date.isoformat()} 缺少前复权开盘成交价")
            fx = (
                float(fx_curve[current_date])
                if str(currency_by_symbol[symbol]) == "USD" and reporting_currency == "CNY"
                else 1.0
            )
            nav_before = portfolio_nav(
                cash=cash,
                positions=positions,
                last_close=last_close,
                currency_by_symbol=currency_by_symbol,
                fx=fx_curve,
                current_date=current_date,
                reporting_currency=reporting_currency,
            )
            trade = execute_target(
                symbol=symbol,
                target_weight=float(instruction["target_weight"]),
                nav_before=nav_before,
                price=float(price),
                fx=fx,
                current_date=current_date,
                market=str(market_by_symbol[symbol]),
                currency=str(currency_by_symbol[symbol]),
                positions=positions,
                cash=cash,
                cost_model=cost_model,
            )
            trade_ledger.append(trade)
            total_cost_reporting += float(trade["cost_reporting_currency"])
            total_notional_reporting += float(trade["notional_reporting_currency"])
        if current_date in cash_resets:
            rebalance_cash_currencies(
                cash=cash,
                ratio=cash_resets[current_date],
                fx=float(fx_curve[current_date]) if reporting_currency == "CNY" else 1.0,
                reporting_currency=reporting_currency,
            )

        nav = portfolio_nav(
            cash=cash,
            positions=positions,
            last_close=last_close,
            currency_by_symbol=currency_by_symbol,
            fx=fx_curve,
            current_date=current_date,
            reporting_currency=reporting_currency,
        )
        weights = portfolio_weights(
            cash=cash,
            positions=positions,
            last_close=last_close,
            currency_by_symbol=currency_by_symbol,
            fx=fx_curve,
            current_date=current_date,
            reporting_currency=reporting_currency,
            nav=nav,
        )
        equity_curve.append({"trade_date": current_date.isoformat(), "nav": nav, "weights": weights})
        if current_date.month != (previous_date.month if previous_date else None):
            monthly_weights.append({"trade_date": current_date.isoformat(), "weights": weights})

        if current_date in decision_dates:
            scores = _mapping(score_lookup[current_date], "scores")
            logical_target_weights, target_cash_ratio, multipliers = _build_target_weights(
                strategy=strategy,
                components=components,
                candidate=candidate,
                fixed_weights=fixed_weights,
                cash_ratio=cash_ratio,
                scores=scores,
                last_multipliers=last_target_multiplier,
                buy_and_hold_initialized=buy_and_hold_initialized,
            )
            last_target_multiplier = multipliers
            if logical_target_weights is not None:
                target_weights = physical_target_weights(
                    logical_target_weights=logical_target_weights,
                    instrument_timeline=_mapping(prepared.get("instrument_timeline"), "instrument_timeline"),
                    decision_date=current_date,
                )
                execution_target_weights = target_weights_with_held_exits(
                    target_weights=target_weights,
                    positions=positions,
                )
                execution_dates: list[date] = []
                for symbol, target_weight in execution_target_weights.items():
                    execution_date = next_local_open(
                        dates=_sequence(calendars_by_market[str(market_by_symbol[symbol])], "calendar"),
                        after=current_date,
                    )
                    if execution_date is None:
                        continue
                    pending[execution_date].append({"symbol": symbol, "target_weight": target_weight})
                    execution_dates.append(execution_date)
                if execution_dates:
                    cash_resets[max(execution_dates)] = target_cash_ratio
                    decisions.append(
                        {
                            "decision_date": current_date.isoformat(),
                            "decision_kind": "proxy_switch" if current_date in transition_decision_dates else "scheduled_rebalance",
                            "execution_dates": sorted({item.isoformat() for item in execution_dates}),
                            "target_weights": logical_target_weights,
                            "effective_target_weights": target_weights,
                            "execution_target_weights": execution_target_weights,
                            "cash_currency_ratio": target_cash_ratio,
                            "scores": scores,
                        }
                    )
                if str(candidate.get("rule")) == "equal_weight":
                    buy_and_hold_initialized = True
        previous_date = current_date

    summary = _strategy_summary(
        equity_curve=equity_curve,
        initial_capital=initial_capital,
        total_cost=total_cost_reporting,
        total_notional=total_notional_reporting,
        trade_ledger=trade_ledger,
        risk_free_curve=_mapping(rate_curves.get(reporting_currency), "reporting_currency_rate_curve"),
    )
    return {
        "candidate_id": candidate_id,
        "label": candidate.get("label") or candidate_id,
        "rule": candidate.get("rule"),
        "rule_definition": dict(candidate),
        "summary": summary,
        "equity_curve": equity_curve,
        "monthly_weights": monthly_weights,
        "trade_ledger": trade_ledger,
        "decisions": decisions,
        "rebalance_count": len(decisions),
        "reporting_currency": reporting_currency,
    }


def run_portfolio_candidate(
    *,
    prepared: Mapping[str, object],
    candidate_id: str,
    candidate: Mapping[str, object],
    fixed_weights: Mapping[str, object] | None,
    cash_ratio: Mapping[str, object] | None,
    initial_capital: float,
) -> dict[str, object]:
    """Replay one portfolio candidate from canonical prepared inputs.

    This is the public replay seam for read-only research.  Policy modules may
    choose target weights, but execution, prices, currencies and NAV stay in
    the shared core/portfolio implementation.
    """

    return _run_candidate(
        prepared=prepared,
        candidate_id=candidate_id,
        candidate=candidate,
        fixed_weights=fixed_weights,
        cash_ratio=cash_ratio,
        initial_capital=initial_capital,
    )


def _allocation_items(
    *,
    components: Sequence[object],
    asset_weights: Mapping[str, object],
    cash_weights: Mapping[str, object],
) -> list[dict[str, object]]:
    """Describe a fixed target allocation without exposing internal comparison IDs."""

    items: list[dict[str, object]] = []
    for raw_component in components:
        component = _mapping(raw_component, "component")
        symbol = str(component.get("symbol") or "").strip()
        weight = float(asset_weights.get(symbol, 0.0) or 0.0)
        if symbol and weight > EPSILON:
            items.append({"kind": "asset", "symbol": symbol, "weight": weight})
    for currency in ("CNY", "USD"):
        weight = float(cash_weights.get(currency, 0.0) or 0.0)
        if weight > EPSILON:
            items.append(
                {
                    "kind": "cash",
                    "symbol": "人民币短债现金" if currency == "CNY" else "美元短债现金",
                    "currency": currency,
                    "weight": weight,
                }
            )
    return items


def _physical_target_weights(
    *,
    logical_target_weights: Mapping[str, float],
    instrument_timeline: Mapping[str, object],
    decision_date: date,
) -> dict[str, float]:
    """Merge logical allocations that share the same currently tradable ETF.

    In particular, 563020 and 159209 both map to 515180 for part of the
    historical replay.  One physical target here means one order and one
    commission, while the decision record retains both logical weights.
    """

    normalized = {
        str(logical_symbol): [
            _mapping(item, f"timeline.{logical_symbol}")
            for item in _sequence(entries, f"timeline.{logical_symbol}")
        ]
        for logical_symbol, entries in instrument_timeline.items()
    }
    try:
        return map_logical_target_weights(
            logical_target_weights=logical_target_weights,
            instrument_timeline=normalized,
            decision_date=decision_date,
        )
    except ValueError as exc:
        raise PortfolioStrategyDataUnavailable(str(exc)) from exc


def physical_target_weights(
    *,
    logical_target_weights: Mapping[str, float],
    instrument_timeline: Mapping[str, object],
    decision_date: date,
) -> dict[str, float]:
    """Resolve and merge the actual ETF orders for a logical allocation."""

    return _physical_target_weights(
        logical_target_weights=logical_target_weights,
        instrument_timeline=instrument_timeline,
        decision_date=decision_date,
    )


def _build_target_weights(
    *,
    strategy: Mapping[str, object],
    components: Sequence[Mapping[str, object]],
    candidate: Mapping[str, object],
    fixed_weights: Mapping[str, object] | None,
    cash_ratio: Mapping[str, object] | None,
    scores: Mapping[str, object],
    last_multipliers: Mapping[str, float],
    buy_and_hold_initialized: bool,
) -> tuple[dict[str, float] | None, dict[str, float], dict[str, float]]:
    kind = str(strategy["kind"])
    rule = str(candidate.get("rule"))
    symbols = [str(component["symbol"]) for component in components]
    if rule == "equal_weight" and buy_and_hold_initialized:
        return None, _cash_ratio(strategy, cash_ratio), dict(last_multipliers)
    if fixed_weights is not None:
        weights = {symbol: float(fixed_weights.get(symbol, 0.0)) for symbol in symbols}
        _validate_total_weight(weights, "comparison weights")
        return weights, _cash_ratio(strategy, cash_ratio), {symbol: 1.0 for symbol in symbols}
    if kind == "core":
        multipliers = {
            symbol: _candidate_multiplier(candidate, float(scores[symbol]), float(last_multipliers.get(symbol, 0.0)))
            for symbol in symbols
        }
        weights = {
            str(component["symbol"]): float(component["strategic_weight"]) * multipliers[str(component["symbol"])]
            for component in components
        }
        _validate_total_weight(weights, "core dynamic target weights")
        return weights, _cash_ratio(strategy, cash_ratio), multipliers
    base_weight = 1.0 / len(symbols)
    multipliers = {
        symbol: _candidate_multiplier(candidate, float(scores[symbol]), float(last_multipliers.get(symbol, 0.0)))
        for symbol in symbols
    }
    weights = {symbol: base_weight * multipliers[symbol] for symbol in symbols}
    _validate_total_weight(weights, "satellite target weights")
    return weights, _cash_ratio(strategy, cash_ratio), multipliers


def _candidate_multiplier(candidate: Mapping[str, object], score: float, previous: float) -> float:
    rule = str(candidate.get("rule"))
    if rule in {"strategic_weight", "fixed_weights", "equal_weight"}:
        return 1.0
    if rule == "score_bands":
        for raw_band in _sequence(candidate.get("bands"), "bands"):
            band = _sequence(raw_band, "band")
            lower = None if band[0] is None else float(band[0])
            upper = None if band[1] is None else float(band[1])
            if (lower is None or score >= lower) and (upper is None or score < upper):
                return float(band[2])
        raise PortfolioStrategyConfigurationError("score bands do not cover score")
    if rule == "linear":
        value = 1.0 + float(candidate["slope"]) * (score - float(candidate["center"]))
        return min(float(candidate["maximum"]), max(float(candidate["minimum"]), value))
    if rule == "hysteresis":
        if score >= float(candidate["buy_at"]):
            return 1.0
        if score >= float(candidate["reduce_at"]):
            return float(candidate["reduced_weight"])
        if score < float(candidate["exit_at"]):
            return 0.0
        return previous
    raise PortfolioStrategyConfigurationError(f"unsupported candidate rule: {rule}")


def _maximum_staleness_source_sessions(definition: Mapping[str, object], name: str) -> int:
    value = definition.get(
        "maximum_staleness_source_sessions",
        DEFAULT_MAXIMUM_STALENESS_SOURCE_SESSIONS,
    )
    parsed = _number(value, f"{name}.maximum_staleness_source_sessions")
    if parsed < 0 or not parsed.is_integer():
        raise PortfolioStrategyConfigurationError(
            f"{name}.maximum_staleness_source_sessions must be a non-negative integer"
        )
    return int(parsed)


def _cash_ratio(strategy: Mapping[str, object], override: Mapping[str, object] | None) -> dict[str, float]:
    if override is not None:
        return {"CNY": float(override["CNY"]), "USD": float(override["USD"])}
    if str(strategy["kind"]) == "satellite":
        currency = str(strategy["cash_currency"])
        return {"CNY": 1.0 if currency == "CNY" else 0.0, "USD": 1.0 if currency == "USD" else 0.0}
    cash_weights = _mapping(strategy.get("cash_weights"), "cash_weights")
    total = float(cash_weights["CNY"]) + float(cash_weights["USD"])
    return {"CNY": float(cash_weights["CNY"]) / total, "USD": float(cash_weights["USD"]) / total}


def _strategy_summary(
    *,
    equity_curve: Sequence[Mapping[str, object]],
    initial_capital: float,
    total_cost: float,
    total_notional: float,
    trade_ledger: Sequence[Mapping[str, object]],
    risk_free_curve: Mapping[object, object] | None = None,
) -> dict[str, float | int | None]:
    if not equity_curve:
        return {}
    metrics = summarize_nav_curve(
        equity_curve=equity_curve,
        initial_capital=initial_capital,
        annualization="calendar_days",
        risk_free_curve=risk_free_curve,
        sharpe_ddof=1,
    )

    cash_weights = [
        float(_mapping(item.get("weights"), "weights").get("cash_cny", 0.0))
        + float(_mapping(item.get("weights"), "weights").get("cash_usd", 0.0))
        for item in equity_curve
    ]
    return {
        "cumulative_return": metrics.cumulative_return,
        "annualized_return": metrics.annualized_return,
        "max_drawdown": metrics.max_drawdown,
        "max_drawdown_peak_date": metrics.peak_date,
        "max_drawdown_trough_date": metrics.trough_date,
        # Kept for old JSON clients only.  The product surface calls this the
        # plain-language return/drawdown ratio and never treats it as a main metric.
        "calmar": metrics.return_drawdown_ratio,
        "return_drawdown_ratio": metrics.return_drawdown_ratio,
        "sharpe_ratio": metrics.sharpe_ratio,
        "turnover": total_notional / initial_capital,
        "total_transaction_cost": total_cost,
        "cost_to_initial_capital": total_cost / initial_capital,
        "trade_count": len([item for item in trade_ledger if item.get("side") != "hold"]),
        "average_cash_weight": sum(cash_weights) / len(cash_weights) if cash_weights else None,
        "ending_nav": float(equity_curve[-1]["nav"]),
}


def _annualized_sharpe(
    *, equity_curve: Sequence[Mapping[str, object]], risk_free_curve: Mapping[object, object] | None
) -> float | None:
    """Backward-compatible adapter around the shared NAV metrics core."""

    if not equity_curve:
        return None
    return summarize_nav_curve(
        equity_curve=equity_curve,
        initial_capital=float(equity_curve[0]["nav"]),
        annualization="calendar_days",
        risk_free_curve=risk_free_curve,
        sharpe_ddof=1,
    ).sharpe_ratio


def _evaluate_holdout(
    *,
    candidates: Mapping[str, Mapping[str, object]],
    decision_dates: Sequence[date],
    requirement: Mapping[str, object],
) -> dict[str, object]:
    fraction = float(requirement.get("analysis_fraction", 0.6))
    split_index = min(len(decision_dates) - 1, max(1, math.floor(len(decision_dates) * fraction)))
    holdout_start = decision_dates[split_index]
    min_rebalances = int(requirement.get("minimum_rebalances", 0))
    holdout_decision_days = sum(item >= holdout_start for item in decision_dates)
    evaluated: dict[str, dict[str, object]] = {}
    for candidate_id, report in candidates.items():
        curve = [
            item
            for item in _sequence(report.get("equity_curve"), "equity_curve")
            if pd.to_datetime(item["trade_date"]).date() >= holdout_start
        ]
        decisions = [
            item
            for item in _sequence(report.get("decisions"), "decisions")
            if pd.to_datetime(item["decision_date"]).date() >= holdout_start
        ]
        summary = (
            _strategy_summary(
                equity_curve=curve,
                initial_capital=float(curve[0]["nav"]) if curve else 1.0,
                total_cost=0.0,
                total_notional=0.0,
                trade_ledger=[],
            )
            if curve
            else {}
        )
        evaluated[candidate_id] = {
            "summary": summary,
            "holdout_rebalances": holdout_decision_days,
            "holdout_executed_rebalances": len(decisions),
        }
    enough = bool(evaluated) and holdout_decision_days >= min_rebalances
    if not enough:
        return {
            "analysis_fraction": fraction,
            "holdout_start": holdout_start.isoformat(),
            "minimum_rebalances": min_rebalances,
            "evidence_status": "observation",
            "reason": f"保留段不足 {min_rebalances} 个调仓决策日，只能观察，不能推荐默认策略",
            "candidates": evaluated,
            "pareto_front": [],
            "recommended_candidate": None,
        }
    pareto = _pareto_front(evaluated)
    ranked = sorted(
        pareto,
        key=lambda item: (
            -_sortable_number(_mapping(evaluated[item]["summary"], "summary").get("return_drawdown_ratio")),
            _sortable_number(_mapping(candidates[item]["summary"], "summary").get("turnover")),
            item,
        ),
    )
    recommended = ranked[0] if len(ranked) == 1 else None
    return {
        "analysis_fraction": fraction,
        "holdout_start": holdout_start.isoformat(),
        "minimum_rebalances": min_rebalances,
        "evidence_status": "sufficient",
        "candidates": evaluated,
        "pareto_front": ranked,
        "recommended_candidate": recommended,
        "reason": (
            "存在收益与回撤取舍，只展示帕累托前沿，不宣称胜出"
            if recommended is None
            else "唯一帕累托合格候选；收益/回撤比与较低换手仅用于次级排序"
        ),
    }


def _pareto_front(evaluated: Mapping[str, Mapping[str, object]]) -> list[str]:
    result: list[str] = []
    for candidate_id, item in evaluated.items():
        summary = _mapping(item.get("summary"), "summary")
        candidate_return = _sortable_number(summary.get("annualized_return"))
        candidate_drawdown = _sortable_number(summary.get("max_drawdown"))
        dominated = False
        for other_id, other_item in evaluated.items():
            if other_id == candidate_id:
                continue
            other = _mapping(other_item.get("summary"), "summary")
            other_return = _sortable_number(other.get("annualized_return"))
            other_drawdown = _sortable_number(other.get("max_drawdown"))
            if (
                other_return >= candidate_return - EPSILON
                and other_drawdown >= candidate_drawdown - EPSILON
                and (other_return > candidate_return + EPSILON or other_drawdown > candidate_drawdown + EPSILON)
            ):
                dominated = True
                break
        if not dominated:
            result.append(candidate_id)
    return result


def _public_candidate_report(report: Mapping[str, object]) -> dict[str, object]:
    return {
        "candidate_id": report.get("candidate_id"),
        "label": report.get("label"),
        "rule": report.get("rule"),
        "rule_definition": report.get("rule_definition"),
        "summary": report.get("summary"),
        "equity_curve": report.get("equity_curve"),
        "monthly_weights": report.get("monthly_weights"),
        "trade_ledger": report.get("trade_ledger"),
        "decisions": report.get("decisions"),
        "rebalance_count": report.get("rebalance_count"),
        "reporting_currency": report.get("reporting_currency"),
    }


def _validate_rebalance_definition(strategy: Mapping[str, object], strategy_id: object) -> None:
    rebalance = _mapping(strategy.get("rebalance"), f"strategies.{strategy_id}.rebalance")
    if rebalance.get("frequency") not in {"monthly", "weekly"}:
        raise PortfolioStrategyConfigurationError(
            f"strategies.{strategy_id}.rebalance.frequency must be monthly or weekly"
        )
    if rebalance.get("decision") != "last_complete_score_day" or rebalance.get("execution") != "next_local_open":
        raise PortfolioStrategyConfigurationError(
            f"strategies.{strategy_id} must use last_complete_score_day and next_local_open"
        )


def _validate_static_rebalance_definition(strategy: Mapping[str, object], strategy_id: object) -> None:
    """Validate the separately declared real static-allocation rule.

    ``rebalance`` predates the static research view and still drives the
    compatibility replay for score-based candidates.  A core strategy may
    therefore add ``static_rebalance`` without changing that legacy contract.
    The supported formal static rule is deliberately explicit: monthly
    checks with a whole-portfolio absolute / relative drift trigger.
    """

    raw = strategy.get("static_rebalance")
    if raw is None:
        return
    definition = _mapping(raw, f"strategies.{strategy_id}.static_rebalance")
    legacy_drift_semantics = "drift_basis" not in definition and "drift_scaling" not in definition
    is_current_rule = definition.get("policy_id") == "monthly_drift_3pp_or_30pct"
    expected = (
        {
            "policy_id": "monthly_drift_3pp_or_30pct",
            "drift_check_frequency": "monthly",
            "trigger_mode": "drift",
            "absolute_tolerance": 0.03,
            "relative_tolerance": 0.30,
            "decision": "last_complete_score_day",
            "execution": "next_local_open",
            "drift_basis": "whole_investable_assets",
            "drift_scaling": "fixed_core_weight",
        }
        if is_current_rule
        else {
            "policy_id": "quarterly_or_drift_1pct",
            "calendar_frequency": "quarterly",
            "drift_check_frequency": "daily",
            "trigger_mode": "or",
            "tolerance": 0.01,
            "decision": "last_complete_score_day",
            "execution": "next_local_open",
            **({} if legacy_drift_semantics else {"drift_basis": "whole_investable_assets", "drift_scaling": "fixed_core_weight"}),
        }
    )
    for key, value in expected.items():
        actual = definition.get(key)
        if key in {"tolerance", "absolute_tolerance", "relative_tolerance"}:
            try:
                matches = abs(float(actual) - float(value)) <= EPSILON
            except (TypeError, ValueError):
                matches = False
        else:
            matches = actual == value
        if not matches:
            raise PortfolioStrategyConfigurationError(
                f"strategies.{strategy_id}.static_rebalance.{key} must be {value!r}"
            )


def _validate_total_weight(weights: Mapping[str, float], name: str) -> None:
    for symbol, value in weights.items():
        _validate_unit_interval(float(value), f"{name}.{symbol}")
    if sum(weights.values()) > 1.0 + EPSILON:
        raise PortfolioStrategyConfigurationError(f"{name} exceeds 100%; leverage and shorting are not allowed")


def _validate_cost_model(cost_model: Mapping[str, object]) -> None:
    for market in ("CN", "US"):
        terms = _mapping(cost_model.get(market), f"cost_model.{market}")
        rate = _number(terms.get("commission_rate"), f"cost_model.{market}.commission_rate")
        minimum = _number(terms.get("minimum_commission"), f"cost_model.{market}.minimum_commission")
        if rate < 0 or minimum < 0:
            raise PortfolioStrategyConfigurationError(f"cost_model.{market} commission terms must be non-negative")
    fx_cost = _number(cost_model.get("fx_conversion_cost", 0.0), "cost_model.fx_conversion_cost")
    if fx_cost < 0:
        raise PortfolioStrategyConfigurationError("cost_model.fx_conversion_cost must be non-negative")


def _mapping(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise PortfolioStrategyConfigurationError(f"{name} must be an object")
    return value


def _sequence(value: object, name: str) -> Sequence[object]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise PortfolioStrategyConfigurationError(f"{name} must be an array")
    return value


def _number(value: object, name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise PortfolioStrategyConfigurationError(f"{name} must be a number") from exc
    if not math.isfinite(result):
        raise PortfolioStrategyConfigurationError(f"{name} must be finite")
    return result


def _scenario_weight(value: object, name: str) -> float:
    result = _number(value, name)
    _validate_unit_interval(result, name)
    return result


def _validate_unit_interval(value: float, name: str) -> None:
    if value < -EPSILON or value > 1.0 + EPSILON:
        raise PortfolioStrategyConfigurationError(
            f"{name} must be between 0 and 1; leverage and shorting are not allowed"
        )


def _assert_close(value: float, expected: float, message: str) -> None:
    if abs(value - expected) > 1e-6:
        raise PortfolioStrategyConfigurationError(message)


def _sortable_number(value: object) -> float:
    if value is None:
        return float("-inf")
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return float("-inf")
    return parsed if math.isfinite(parsed) else float("-inf")
