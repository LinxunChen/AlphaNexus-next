"""Read-only, reproducible search for the core static asset allocation.

The production portfolio configuration remains the source of truth.  This
module deliberately accepts an in-memory configuration and market frames, and
never writes to SQLite or to a configuration file.  It shares the portfolio
replay's adjusted-price, FX, short-rate, proxy, local-calendar, and T+1 rules.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import combinations
from statistics import NormalDist
from typing import TYPE_CHECKING

import numpy as np

from alphanexus.backtest.core import (
    EPSILON,
    Position,
    execute_target,
    instrument_for_date,
    next_local_open,
    portfolio_nav,
    portfolio_weights,
    rebalance_cash_currencies,
    summarize_nav_curve,
    target_weights_with_held_exits,
)
from alphanexus.backtest.portfolio_strategy import (
    PortfolioStrategyConfigurationError,
    PortfolioStrategyDataUnavailable,
    physical_target_weights,
    prepare_portfolio_inputs,
    run_portfolio_candidate,
    validate_portfolio_strategies_config,
)

if TYPE_CHECKING:
    import pandas as pd

RESEARCH_SEED = 20260802
COARSE_GRID_WEIGHT = 0.05
FINE_GRID_WEIGHT = 0.025
COARSE_RANDOM_CANDIDATES = 12_000
TOP_ALLOCATIONS = 150
TOP_POLICY_PAIRS = 20
LOCKED_CANDIDATE_COUNT = 40
MAX_CANDIDATES_PER_POLICY = 8
MAX_REFINEMENT_ROUNDS = 3
MINIMUM_SHARPE_IMPROVEMENT = 0.01
REQUIRED_CURRENCY_WEIGHT = 0.20
MINIMUM_RISK_WEIGHT = 0.40
MAXIMUM_RISK_WEIGHT = 0.70
RETURN_TOLERANCE = 0.005
MAX_DRAWDOWN_TOLERANCE = 0.02
PBO_BLOCK_COUNT = 8
BOOTSTRAP_RESAMPLES = 10_000
BOOTSTRAP_MEAN_BLOCK_LENGTH = 20
DEFAULT_WALK_FORWARD_YEARS = (2023, 2024, 2025)

# V4 deliberately uses a small, fully enumerable neighbourhood around the
# configured allocation instead of a random global search.  The constants are
# kept here (rather than in production configuration) because this module is a
# read-only research tool and must not turn an unapproved candidate into a
# strategy setting.
V4_NEIGHBOUR_DEPTH = 2
V4_FRONTIER_LIMIT = 20
V4_NEAR_BASELINE_LIMIT = 20
V4_FULL_SHARPE_IMPROVEMENT = 0.05
V4_SEGMENT_DRAWDOWN_TOLERANCE = 0.03


def _mapping(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise PortfolioStrategyConfigurationError(f"{name} must be an object")
    return value


def _research_cost_model_description(config: Mapping[str, object]) -> str:
    """Render the executed baseline-cost contract for research readers."""

    cost_model = _mapping(config.get("cost_model"), "cost_model")
    cn = _mapping(cost_model.get("CN"), "cost_model.CN")
    us = _mapping(cost_model.get("US"), "cost_model.US")
    cn_rate = float(cn.get("commission_rate") or 0.0) * 100.0
    cn_minimum = float(cn.get("minimum_commission") or 0.0)
    us_rate = float(us.get("commission_rate") or 0.0) * 100.0
    fx_cost = float(cost_model.get("fx_conversion_cost") or 0.0) * 10_000.0
    return (
        f"基础回放：中国市场每边 max(成交额 × {cn_rate:.3f}%, {cn_minimum:.2f} 元)，"
        f"美股每边 {us_rate:.3f}%；换汇成本 {fx_cost:.1f}bp。"
        "压力复核另加每边 5bp 滑点与换汇 10bp。"
    )


def _sequence(value: object, name: str) -> Sequence[object]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise PortfolioStrategyConfigurationError(f"{name} must be an array")
    return value


@dataclass(frozen=True, slots=True)
class RebalancePolicy:
    """Static allocation rebalancing policy used only by this research runner."""

    policy_id: str
    label: str
    schedule: str
    tolerance: float | None = None
    calendar_frequency: str | None = None
    drift_check_frequency: str | None = None
    trigger_mode: str | None = None
    # ``core_sleeve`` is the historical research convention.  The formal
    # workbook rule measures each leaf's gap against all investable assets;
    # a fixed core share converts that visible gap back to the simulated core
    # sleeve.  Keeping both fields on the policy prevents a report from
    # silently comparing rules with different denominators.
    drift_basis: str = "core_sleeve"
    drift_scaling: str = "none"
    fixed_core_weight: float | None = None
    # ``tolerance`` is the legacy single absolute threshold.  These two
    # fields come last so older positional constructors keep their exact
    # meaning while new studies can combine absolute and relative gaps.
    absolute_tolerance: float | None = None
    relative_tolerance: float | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "policy_id": self.policy_id,
            "label": self.label,
            "schedule": self.schedule,
            "tolerance": self.tolerance,
            "absolute_tolerance": self.absolute_tolerance,
            "relative_tolerance": self.relative_tolerance,
            "calendar_frequency": self.calendar_frequency,
            "drift_check_frequency": self.drift_check_frequency,
            "trigger_mode": self.trigger_mode,
            "drift_basis": self.drift_basis,
            "drift_scaling": self.drift_scaling,
            "fixed_core_weight": self.fixed_core_weight,
        }


BASELINE_MONTHLY_POLICY = RebalancePolicy("monthly", "按月再平衡", "monthly")
REBALANCE_POLICIES: tuple[RebalancePolicy, ...] = (
    RebalancePolicy("buy_and_hold", "买入持有（代理切换除外）", "buy_and_hold"),
    BASELINE_MONTHLY_POLICY,
    RebalancePolicy("quarterly", "按季度再平衡", "quarterly"),
    RebalancePolicy("drift_1pct", "每日检查，偏离 1% 触发", "drift", 0.01),
    RebalancePolicy("drift_3pct", "每日检查，偏离 3% 触发", "drift", 0.03),
    RebalancePolicy("drift_5pct", "每日检查，偏离 5% 触发", "drift", 0.05),
    RebalancePolicy("quarterly_or_drift_1pct", "季度或偏离 1% 触发", "quarterly_or_drift", 0.01),
    RebalancePolicy("quarterly_or_drift_3pct", "季度或偏离 3% 触发", "quarterly_or_drift", 0.03),
    RebalancePolicy("quarterly_or_drift_5pct", "季度或偏离 5% 触发", "quarterly_or_drift", 0.05),
)


def _grid_policy(
    policy_id: str, label: str, *, calendar: str | None = None, drift: str | None = None,
    tolerance: float | None = None, mode: str = "calendar"
) -> RebalancePolicy:
    return RebalancePolicy(policy_id, label, "grid", tolerance, calendar, drift, mode)


# V7 keeps the established nine policies intact, then expands the decision grid.
# "日检" means a daily inspection only; it never implies daily trading.
def build_rebalance_policy_grid() -> tuple[RebalancePolicy, ...]:
    policies: list[RebalancePolicy] = [
        REBALANCE_POLICIES[0],
        _grid_policy("daily_calendar_control", "每日无条件再平衡（压力对照）", calendar="daily"),
        BASELINE_MONTHLY_POLICY,
        REBALANCE_POLICIES[2],
    ]
    for frequency, display in (("daily", "每日"), ("monthly", "每月"), ("quarterly", "每季度")):
        for pct in range(1, 6):
            policy_id = f"{frequency}_drift_{pct}pct"
            legacy = next((p for p in REBALANCE_POLICIES if p.policy_id == f"drift_{pct}pct"), None)
            policies.append(legacy if frequency == "daily" and legacy else _grid_policy(
                policy_id, f"{display}检查，偏离 {pct}% 触发", drift=frequency, tolerance=pct / 100, mode="drift"
            ))
    for calendar, drift, prefix, label in (
        ("monthly", "daily", "monthly_or_daily", "月末或每日偏离"),
        ("quarterly", "daily", "quarterly_or_daily", "季末或每日偏离"),
        ("quarterly", "monthly", "quarterly_or_monthly", "季末或每月偏离"),
    ):
        for pct in range(1, 6):
            legacy = next((p for p in REBALANCE_POLICIES if p.policy_id == f"quarterly_or_drift_{pct}pct"), None)
            policies.append(legacy if prefix == "quarterly_or_daily" and legacy else _grid_policy(
                f"{prefix}_{pct}pct", f"{label} {pct}% 触发", calendar=calendar, drift=drift,
                tolerance=pct / 100, mode="or"
            ))
    return tuple(policies)


REBALANCE_POLICY_GRID = build_rebalance_policy_grid()


def static_rebalance_policy_from_strategy(strategy: Mapping[str, object]) -> RebalancePolicy:
    """Return the configured core static rule without touching dynamic replay.

    Older configurations did not have a static rule and are read as the old
    monthly baseline for compatibility.  The formal core configuration now
    records every part of the Excel rule, so a malformed or partial rule must
    fail rather than silently becoming a different backtest policy.
    """

    raw = strategy.get("static_rebalance")
    if raw is None:
        return BASELINE_MONTHLY_POLICY
    definition = _mapping(raw, "static_rebalance")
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
            raise PortfolioStrategyConfigurationError(f"static_rebalance.{key} must be {value!r}")
    if legacy_drift_semantics:
        return next(policy for policy in REBALANCE_POLICY_GRID if policy.policy_id == expected["policy_id"])
    core_weight = 0.8
    # The portfolio layer lives on the top-level config in current strategies;
    # callers that only pass the strategy use the explicit formal default.
    # V12 passes the actual fixed core share when it builds policy grids.
    return RebalancePolicy(
        policy_id=expected["policy_id"],
        label="每月检查，绝对 3% 或相对 30% 触发（全资产口径）" if is_current_rule else "季末或每日偏离 1% 触发（全资产口径）",
        schedule="drift" if is_current_rule else "grid",
        tolerance=None if is_current_rule else 0.01,
        calendar_frequency=None if is_current_rule else "quarterly",
        drift_check_frequency="monthly" if is_current_rule else "daily",
        trigger_mode="drift" if is_current_rule else "or",
        absolute_tolerance=0.03 if is_current_rule else None,
        relative_tolerance=0.30 if is_current_rule else None,
        drift_basis="whole_investable_assets",
        drift_scaling="fixed_core_weight",
        fixed_core_weight=core_weight,
    )

DIVIDEND_STRUCTURE_POLICIES: tuple[RebalancePolicy, ...] = (
    BASELINE_MONTHLY_POLICY,
    RebalancePolicy("quarterly", "按季度再平衡", "quarterly"),
    RebalancePolicy("drift_3pct", "每日检查，偏离 3% 触发", "drift", 0.03),
)
DIVIDEND_LOW_VOL_SYMBOL = "563020"
DIVIDEND_QUALITY_SYMBOL = "159209"


def build_dividend_structure_hypothesis_report(
    *,
    config: Mapping[str, object],
    score_frame: pd.DataFrame,
    bars: pd.DataFrame,
    calendars: Mapping[str, pd.DataFrame],
    macro_frame: pd.DataFrame,
    market_data_revision_id: str | None,
    initial_capital: float = 1_000_000.0,
) -> dict[str, object]:
    """Compare a small, human-readable set of dividend-structure hypotheses.

    This is deliberately not another global search.  It holds every other
    baseline weight fixed, exposes the exact funding source for each change,
    and reports the proxy history separately from the periods in which one or
    both real dividend ETFs were tradable.
    """

    validate_portfolio_strategies_config(config)
    strategy = _mapping(_mapping(config.get("strategies"), "strategies").get("core_cny_multi_asset"), "core")
    prepared = prepare_portfolio_inputs(
        strategy=strategy,
        config=config,
        score_frame=score_frame,
        bars=bars,
        calendars=calendars,
        macro_frame=macro_frame,
        use_historical_proxies=True,
    )
    universe = _research_universe(prepared)
    baseline = _baseline_allocation(prepared)
    scenarios = _dividend_structure_scenarios(baseline=baseline, universe=universe)
    dates = _dates(prepared)
    sample_windows = _dividend_structure_sample_windows(prepared=prepared, dates=dates)
    rows: list[dict[str, object]] = []
    for sample in sample_windows:
        start = _date_value(sample["start"])
        end = _date_value(sample["end"])
        for policy in DIVIDEND_STRUCTURE_POLICIES:
            baseline_primary = _run_static_replay(
                prepared=prepared,
                allocation=baseline,
                policy=policy,
                start=start,
                end=end,
                initial_capital=initial_capital,
            )
            baseline_pressure = _run_static_replay(
                prepared=prepared,
                allocation=baseline,
                policy=policy,
                start=start,
                end=end,
                initial_capital=initial_capital,
                cost_pressure=True,
            )
            baseline_primary_summary = _mapping(baseline_primary["summary"], "baseline_primary_summary")
            for scenario in scenarios:
                allocation = _mapping(scenario["allocation"], "scenario_allocation")
                if str(scenario["scenario_id"]) == "baseline":
                    primary, pressure = baseline_primary, baseline_pressure
                else:
                    primary = _run_static_replay(
                        prepared=prepared,
                        allocation=allocation,
                        policy=policy,
                        start=start,
                        end=end,
                        initial_capital=initial_capital,
                    )
                    pressure = _run_static_replay(
                        prepared=prepared,
                        allocation=allocation,
                        policy=policy,
                        start=start,
                        end=end,
                        initial_capital=initial_capital,
                        cost_pressure=True,
                    )
                primary_summary = _mapping(primary["summary"], "primary_summary")
                rows.append(
                    {
                        "sample_id": sample["sample_id"],
                        "sample_label": sample["label"],
                        "sample_start": start.isoformat(),
                        "sample_end": end.isoformat(),
                        "scenario_id": scenario["scenario_id"],
                        "scenario_label": scenario["label"],
                        "change_description": scenario["description"],
                        "allocation": dict(allocation),
                        "policy": policy.as_dict(),
                        "primary": _hypothesis_replay_summary(primary),
                        "pressure": _hypothesis_replay_summary(pressure),
                        "vs_baseline": _hypothesis_summary_delta(
                            candidate=primary_summary,
                            baseline=baseline_primary_summary,
                        ),
                    }
                )
    return {
        "status": "ok",
        "methodology_version": "static_allocation_dividend_structure_v1",
        "research_only": True,
        "writes_database": False,
        "writes_configuration": False,
        "no_automatic_trading_advice": True,
        "market_data_revision_id": market_data_revision_id,
        "config_hash": _config_hash(config),
        "protocol": {
            "scope": "固定其他基准权重，仅比较红利低波、红利质量和明确的人民币固收资金去向。",
            "policies": [policy.as_dict() for policy in DIVIDEND_STRUCTURE_POLICIES],
            "costs": "主情景沿用现有佣金；压力情景增加每边 5bp 滑点和换汇 10bp。",
            "segment_entry": "每个样本段首日以独立初始资金建仓，不携带前段仓位或现金。",
            "scores_are_not_strategy_inputs": True,
        },
        "sample": {
            "proxy_history": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
            "windows": sample_windows,
            "proxy_timeline": prepared["proxy_timeline"],
        },
        "scenarios": scenarios,
        "results": rows,
        "interpretation_boundary": (
            "含代理长历史用于描述同类资产路径；两只真实红利 ETF 的直接比较只从"
            f"{_date_value(sample_windows[-1]['start']).isoformat()} 开始，不能用较长代理样本替代。"
        ),
    }


def _dividend_structure_scenarios(
    *, baseline: Mapping[str, float], universe: Mapping[str, object]
) -> list[dict[str, object]]:
    required = {DIVIDEND_LOW_VOL_SYMBOL, DIVIDEND_QUALITY_SYMBOL, "cash_cny"}
    missing = required - set(baseline)
    if missing:
        raise PortfolioStrategyConfigurationError(
            f"红利结构研究需要当前组合包含 {', '.join(sorted(missing))}"
        )
    total_dividend_weight = float(baseline[DIVIDEND_LOW_VOL_SYMBOL]) + float(baseline[DIVIDEND_QUALITY_SYMBOL])
    candidates = [
        ("baseline", "当前基准", "保持红利低波与红利质量的现有比例。", dict(baseline)),
        (
            "all_low_vol",
            "全部红利低波",
            "将红利质量的全部权重转入红利低波；其他配置不变。",
            {**baseline, DIVIDEND_LOW_VOL_SYMBOL: total_dividend_weight, DIVIDEND_QUALITY_SYMBOL: 0.0},
        ),
        (
            "all_quality",
            "全部红利质量",
            "将红利低波的全部权重转入红利质量；其他配置不变。",
            {**baseline, DIVIDEND_LOW_VOL_SYMBOL: 0.0, DIVIDEND_QUALITY_SYMBOL: total_dividend_weight},
        ),
        (
            "quality_to_cny_bond",
            "红利质量转人民币固收",
            "将红利质量的全部权重转入人民币固收；其他配置不变。",
            {
                **baseline,
                DIVIDEND_QUALITY_SYMBOL: 0.0,
                "cash_cny": float(baseline["cash_cny"]) + float(baseline[DIVIDEND_QUALITY_SYMBOL]),
            },
        ),
    ]
    scenarios = []
    for scenario_id, label, description, allocation in candidates:
        normalized = {key: float(value) for key, value in allocation.items()}
        if not _allocation_is_valid(normalized, universe):
            raise PortfolioStrategyConfigurationError(f"{label} 不满足静态资产配置约束")
        scenarios.append(
            {
                "scenario_id": scenario_id,
                "label": label,
                "description": description,
                "allocation": normalized,
            }
        )
    return scenarios


def _dividend_structure_sample_windows(
    *, prepared: Mapping[str, object], dates: Sequence[date]
) -> list[dict[str, object]]:
    low_vol_actual_start = _actual_start_for_logical_symbol(prepared, DIVIDEND_LOW_VOL_SYMBOL)
    quality_actual_start = _actual_start_for_logical_symbol(prepared, DIVIDEND_QUALITY_SYMBOL)
    return [
        {
            "sample_id": "proxy_history",
            "label": "含代理长历史",
            "start": dates[0],
            "end": dates[-1],
            "interpretation": "红利缺失期以 515180（红利）代理，适合描述组合长期路径，不等于两只真实 ETF 的长期比较。",
        },
        {
            "sample_id": "low_vol_actual",
            "label": "红利低波真实 ETF 可交易后",
            "start": _first_valuation_date_on_or_after(dates, low_vol_actual_start),
            "end": dates[-1],
            "interpretation": "红利低波为真实 ETF；红利质量在其真实 ETF 出现前仍为历史代理。",
        },
        {
            "sample_id": "real_dividend_common",
            "label": "两只真实红利 ETF 共同可交易后",
            "start": _first_valuation_date_on_or_after(dates, max(low_vol_actual_start, quality_actual_start)),
            "end": dates[-1],
            "interpretation": "两只红利 ETF 均使用真实价格；样本较短，只能作为现实性复核。",
        },
    ]


def _actual_start_for_logical_symbol(prepared: Mapping[str, object], symbol: str) -> date:
    timeline = _mapping(prepared["instrument_timeline"], "instrument_timeline")
    entries = _sequence(timeline.get(symbol), f"{symbol}.timeline")
    for raw_entry in entries:
        entry = _mapping(raw_entry, "instrument_entry")
        if not bool(entry.get("is_proxy", False)):
            return _date_value(entry["starts_on"])
    raise PortfolioStrategyConfigurationError(f"{symbol} 缺少真实 ETF 时间线")


def _first_valuation_date_on_or_after(dates: Sequence[date], start: date) -> date:
    for item in dates:
        if item >= start:
            return item
    raise PortfolioStrategyDataUnavailable(f"{start.isoformat()} 后没有共同估值日")


def _hypothesis_replay_summary(replay: Mapping[str, object]) -> dict[str, object]:
    return {
        "summary": dict(_mapping(replay["summary"], "replay_summary")),
        "rebalance_count": int(replay["rebalance_count"]),
        "pressure_cost_breakdown": dict(_mapping(replay["pressure_cost_breakdown"], "pressure_cost_breakdown")),
    }


def _hypothesis_summary_delta(
    *, candidate: Mapping[str, object], baseline: Mapping[str, object]
) -> dict[str, float]:
    return {
        "annualized_return": float(candidate["annualized_return"]) - float(baseline["annualized_return"]),
        "max_drawdown": float(candidate["max_drawdown"]) - float(baseline["max_drawdown"]),
        "sharpe_ratio": float(candidate["sharpe_ratio"]) - float(baseline["sharpe_ratio"]),
        "turnover_subsequent": float(candidate["turnover_subsequent"]) - float(baseline["turnover_subsequent"]),
        "total_transaction_cost": float(candidate["total_transaction_cost"]) - float(baseline["total_transaction_cost"]),
    }


def build_static_allocation_research_report(
    *,
    config: Mapping[str, object],
    score_frame: pd.DataFrame,
    bars: pd.DataFrame,
    calendars: Mapping[str, pd.DataFrame],
    macro_frame: pd.DataFrame,
    market_data_revision_id: str | None,
    initial_capital: float = 1_000_000.0,
    random_candidate_count: int = COARSE_RANDOM_CANDIDATES,
    research_windows: Sequence[Mapping[str, date]] | None = None,
) -> dict[str, object]:
    """Run V3's read-only, dual-track static-allocation research protocol.

    ``research_windows`` is a narrow test seam.  Normal runs leave it unset and
    therefore use the pre-registered 2023--2025 annual out-of-sample windows.
    """

    validate_portfolio_strategies_config(config)
    strategy = _mapping(_mapping(config.get("strategies"), "strategies").get("core_cny_multi_asset"), "core")
    prepared = prepare_portfolio_inputs(
        strategy=strategy,
        config=config,
        score_frame=score_frame,
        bars=bars,
        calendars=calendars,
        macro_frame=macro_frame,
        use_historical_proxies=True,
    )
    actual_prepared = prepare_portfolio_inputs(
        strategy=strategy,
        config=config,
        score_frame=score_frame,
        bars=bars,
        calendars=calendars,
        macro_frame=macro_frame,
        use_historical_proxies=False,
    )
    universe = _research_universe(prepared)
    baseline = _baseline_allocation(prepared)
    if not _allocation_is_valid(baseline, universe):
        raise PortfolioStrategyConfigurationError("current core allocation violates static research constraints")

    coarse_allocations, seed_metadata = _initial_allocations(
        config=config,
        prepared=prepared,
        baseline=baseline,
        universe=universe,
        random_candidate_count=random_candidate_count,
    )
    dates = _dates(prepared)
    folds = _walk_forward_folds(dates=dates, research_windows=research_windows)
    full_landscape, _ = _approximate_landscape(
        prepared=prepared,
        allocations=coarse_allocations,
        baseline=baseline,
        start=dates[0],
        end=dates[-1],
    )
    training_searches = [
        _search_training_window(
            prepared=prepared,
            allocations=coarse_allocations,
            baseline=baseline,
            universe=universe,
            start=_date_value(fold["train_start"]),
            end=_date_value(fold["train_end"]),
            initial_capital=initial_capital,
        )
        for fold in folds
    ]
    cohort_slate = _sequence(training_searches[0]["locked_candidate_slate"], "locked_candidate_slate")
    baseline_oos = {
        str(fold["fold_id"]): _run_static_replay(
            prepared=prepared,
            allocation=baseline,
            policy=BASELINE_MONTHLY_POLICY,
            start=_date_value(fold["test_start"]),
            end=_date_value(fold["test_end"]),
            initial_capital=initial_capital,
        )
        for fold in folds
    }
    baseline_combined = _combine_replays(
        replays=[baseline_oos[str(fold["fold_id"])] for fold in folds],
        prepared=prepared,
        initial_capital=initial_capital,
    )
    cohort_outcomes = [
        _cohort_outcome(
            prepared=prepared,
            candidate=_mapping(raw, "cohort_candidate"),
            folds=folds,
            baseline_oos=baseline_oos,
            baseline_combined=baseline_combined,
            initial_capital=initial_capital,
        )
        for raw in cohort_slate
    ]
    rolling_outcomes = _rolling_outcomes(
        prepared=prepared,
        folds=folds,
        searches=training_searches,
        baseline_oos=baseline_oos,
        initial_capital=initial_capital,
    )
    _attach_region_recurrence(cohort_outcomes=cohort_outcomes, rolling_outcomes=rolling_outcomes)
    statistical_gates = _statistical_gates(
        cohort_outcomes=cohort_outcomes,
        baseline_oos=baseline_oos,
        pbo=_mapping(training_searches[0]["pbo"], "pbo"),
    )
    preliminary = [
        item
        for item in cohort_outcomes
        if _base_oos_gates(item, baseline_combined=baseline_combined)["passed"]
        and bool(item["region_recurrence"]["passed"])
    ]
    baseline_stress = _replay_across_folds(
        prepared=prepared,
        allocation=baseline,
        policy=BASELINE_MONTHLY_POLICY,
        folds=folds,
        initial_capital=initial_capital,
        cost_pressure=True,
    )
    for outcome in preliminary:
        _attach_candidate_resilience(
            outcome=outcome,
            prepared=prepared,
            actual_prepared=actual_prepared,
            universe=universe,
            folds=folds,
            baseline_combined=baseline_combined,
            baseline_stress=baseline_stress,
            initial_capital=initial_capital,
        )
    for outcome in cohort_outcomes:
        base_gates = _base_oos_gates(outcome, baseline_combined=baseline_combined)
        if "resilience" not in outcome:
            outcome["resilience"] = {
                "not_run_reason": "未同时通过跨年收益/回撤、合并样本外和滚动配置区域门槛；按预设流程不进入成本与邻域复核。",
                "cost_pressure_passed": False,
                "weight_stability_passed": False,
                "rebalance_stability_passed": False,
                "real_etf_veto_passed": False,
            }
        resilience = _mapping(outcome["resilience"], "resilience")
        candidate_dsr = _mapping(
            _mapping(statistical_gates["deflated_sharpe"], "deflated_sharpe").get("by_candidate", {}), "dsr_by_candidate"
        ).get(str(outcome["candidate_id"]), {})
        outcome["gates"] = {
            **base_gates,
            "region_recurrence": bool(outcome["region_recurrence"]["passed"]),
            "cost_pressure": bool(resilience.get("cost_pressure_passed", False)),
            "weight_stability": bool(resilience.get("weight_stability_passed", False)),
            "rebalance_stability": bool(resilience.get("rebalance_stability_passed", False)),
            "real_etf_veto": bool(resilience.get("real_etf_veto_passed", False)),
            "statistical": bool(statistical_gates["passed"])
            and bool(_mapping(candidate_dsr, "candidate_dsr").get("passed", False)),
        }
        outcome["passed"] = all(bool(value) for key, value in outcome["gates"].items() if key != "annual_pass_count")
    observation_candidates = [item for item in cohort_outcomes if bool(item["passed"])]
    decision = "observation_candidate" if observation_candidates else "keep_baseline"
    ablations = _ablation_reports_for_folds(
        prepared=prepared,
        baseline=baseline,
        universe=universe,
        folds=folds,
        initial_capital=initial_capital,
    )
    rebalance_attribution = [
        {
            "policy": policy.as_dict(),
            "replay": _replay_across_folds(
                prepared=prepared,
                allocation=baseline,
                policy=policy,
                folds=folds,
                initial_capital=initial_capital,
            ),
        }
        for policy in REBALANCE_POLICIES
    ]
    full_baseline = _run_static_replay(
        prepared=prepared,
        allocation=baseline,
        policy=BASELINE_MONTHLY_POLICY,
        start=dates[0],
        end=dates[-1],
        initial_capital=initial_capital,
    )
    return {
        "status": "ok",
        "methodology_version": "static_allocation_v3",
        "decision": decision,
        "conclusion": (
            "未找到同时经跨年候选集、滚动寻优、成本、稳定性与统计门槛支持的替代方案；保持当前多元分散基准。"
            if decision == "keep_baseline"
            else "存在可进入观察期的候选；它不是正式替代方案，仍需一个完整年度的前瞻观察。"
        ),
        "recommended": False,
        "research_only": True,
        "writes_database": False,
        "writes_configuration": False,
        "no_automatic_trading_advice": True,
        "market_data_revision_id": market_data_revision_id,
        "config_hash": _config_hash(config),
        "protocol": {
            "seed": RESEARCH_SEED,
            "coarse_grid_weight": COARSE_GRID_WEIGHT,
            "fine_grid_weight": FINE_GRID_WEIGHT,
            "random_candidate_count": random_candidate_count,
            "top_allocations": TOP_ALLOCATIONS,
            "top_policy_pairs": TOP_POLICY_PAIRS,
            "locked_candidate_count": LOCKED_CANDIDATE_COUNT,
            "max_candidates_per_policy": MAX_CANDIDATES_PER_POLICY,
            "max_refinement_rounds": MAX_REFINEMENT_ROUNDS,
            "minimum_sharpe_improvement": MINIMUM_SHARPE_IMPROVEMENT,
            "currency_floor": REQUIRED_CURRENCY_WEIGHT,
            "risk_asset_range": [MINIMUM_RISK_WEIGHT, MAXIMUM_RISK_WEIGHT],
            "winner_return_tolerance": RETURN_TOLERANCE,
            "winner_drawdown_tolerance": MAX_DRAWDOWN_TOLERANCE,
            "pbo_block_count": PBO_BLOCK_COUNT,
            "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
            "bootstrap_mean_block_length": BOOTSTRAP_MEAN_BLOCK_LENGTH,
            "policies": [item.as_dict() for item in REBALANCE_POLICIES],
            "scores_are_not_strategy_inputs": True,
            "coarse_screening": "全配置×规则的月末前复权近似景观，只用于缩小精确回放范围；不计 T+1、最低佣金、每日阈值触发或代理换仓成本。",
        },
        "sample": {
            "proxy_history": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
            "walk_forward_folds": [_serialize_fold(fold) for fold in folds],
            "proxy_timeline": prepared["proxy_timeline"],
            "data_coverage": prepared["data_coverage"],
        },
        "baseline": {
            "allocation": baseline,
            "policy": BASELINE_MONTHLY_POLICY.as_dict(),
            "out_of_sample": baseline_oos,
            "combined_out_of_sample": baseline_combined,
            "full_proxy_history": full_baseline,
        },
        "full_sample_landscape": {
            "candidate_count": len(full_landscape),
            "approximation": "探索层；不能与逐日精确回放混作胜出证据。",
            "rows": full_landscape,
        },
        "walk_forward_folds": [
            {
                **_serialize_fold(fold),
                "training_search": _training_search_summary(search),
                "rolling_out_of_sample": rolling_outcomes[index],
            }
            for index, (fold, search) in enumerate(zip(folds, training_searches, strict=True))
        ],
        "locked_candidate_slate": cohort_slate,
        "cohort_out_of_sample": cohort_outcomes,
        "statistical_gates": statistical_gates,
        "stability_checks": [
            {"candidate_id": item["candidate_id"], "region_recurrence": item["region_recurrence"], "resilience": item.get("resilience")}
            for item in cohort_outcomes
        ],
        "single_asset_benchmarks": _single_asset_benchmarks(
            prepared=prepared,
            universe=universe,
            initial_capital=initial_capital,
        ),
        "asset_ablations": ablations,
        "rebalance_attribution": rebalance_attribution,
        "candidate_ledger": [
            {"fold_id": str(fold["fold_id"]), **dict(record)}
            for fold, search in zip(folds, training_searches, strict=True)
            for record in _sequence(search["exact_records"], "exact_records")
        ],
        "seed_metadata": seed_metadata,
    }


def _research_universe(prepared: Mapping[str, object]) -> dict[str, object]:
    components = [_mapping(item, "component") for item in _sequence(prepared["components"], "components")]
    currency_by_key = {str(item["symbol"]): str(item["currency"]) for item in components}
    currency_by_key.update({"cash_cny": "CNY", "cash_usd": "USD"})
    return {
        "assets": tuple(str(item["symbol"]) for item in components),
        "keys": tuple(str(item["symbol"]) for item in components) + ("cash_cny", "cash_usd"),
        "currency_by_key": currency_by_key,
    }


def _baseline_allocation(prepared: Mapping[str, object]) -> dict[str, float]:
    strategy = _mapping(prepared["strategy"], "strategy")
    allocation = {
        str(_mapping(item, "component")["symbol"]): float(_mapping(item, "component")["strategic_weight"])
        for item in _sequence(prepared["components"], "components")
    }
    cash = _mapping(strategy["cash_weights"], "cash_weights")
    allocation["cash_cny"] = float(cash["CNY"])
    allocation["cash_usd"] = float(cash["USD"])
    return allocation


def _allocation_is_valid(allocation: Mapping[str, object], universe: Mapping[str, object]) -> bool:
    keys = tuple(universe["keys"])
    if set(allocation) != set(keys):
        return False
    values = {key: float(allocation[key]) for key in keys}
    if any(value < -EPSILON or value > 1.0 + EPSILON for value in values.values()):
        return False
    if not math.isclose(sum(values.values()), 1.0, abs_tol=1e-8):
        return False
    currency_by_key = _mapping(universe["currency_by_key"], "currency_by_key")
    cny = sum(values[key] for key in keys if currency_by_key[key] == "CNY")
    usd = sum(values[key] for key in keys if currency_by_key[key] == "USD")
    risk = sum(values[key] for key in _sequence(universe["assets"], "assets"))
    return cny + EPSILON >= REQUIRED_CURRENCY_WEIGHT and usd + EPSILON >= REQUIRED_CURRENCY_WEIGHT and (
        MINIMUM_RISK_WEIGHT - EPSILON <= risk <= MAXIMUM_RISK_WEIGHT + EPSILON
    )


def _initial_allocations(
    *,
    config: Mapping[str, object],
    prepared: Mapping[str, object],
    baseline: Mapping[str, float],
    universe: Mapping[str, object],
    random_candidate_count: int,
) -> tuple[list[dict[str, float]], dict[str, object]]:
    candidates: dict[str, dict[str, float]] = {_allocation_key(baseline): dict(baseline)}
    components = _sequence(prepared["components"], "components")
    for raw_component in components:
        symbol = str(_mapping(raw_component, "component")["symbol"])
        if baseline[symbol] <= EPSILON:
            continue
        candidate = dict(baseline)
        candidate["cash_cny" if _mapping(raw_component, "component")["currency"] == "CNY" else "cash_usd"] += candidate[symbol]
        candidate[symbol] = 0.0
        if _allocation_is_valid(candidate, universe):
            candidates[_allocation_key(candidate)] = candidate
    strategy = _mapping(_mapping(config["strategies"], "strategies")["core_cny_multi_asset"], "core")
    for raw_comparison in _mapping(strategy["comparisons"], "comparisons").values():
        comparison = _mapping(raw_comparison, "comparison")
        if comparison.get("candidate_id") is not None:
            continue
        candidate = {key: 0.0 for key in _sequence(universe["keys"], "keys")}
        for symbol, weight in _mapping(comparison["weights"], "comparison.weights").items():
            candidate[str(symbol)] = float(weight)
        cash_weight = float(comparison["cash_weight"])
        ratio = _mapping(comparison.get("cash_currency_ratio") or {"CNY": 0.8, "USD": 0.2}, "cash_ratio")
        candidate["cash_cny"] = cash_weight * float(ratio["CNY"])
        candidate["cash_usd"] = cash_weight * float(ratio["USD"])
        if _allocation_is_valid(candidate, universe):
            candidates[_allocation_key(candidate)] = candidate
    rng = random.Random(RESEARCH_SEED)
    attempts = 0
    seed_candidate_count = len(candidates)
    generated_random_candidates = 0
    while generated_random_candidates < random_candidate_count:
        attempts += 1
        if attempts > random_candidate_count * 100:
            raise RuntimeError("could not generate enough valid coarse allocation candidates")
        candidate = _random_coarse_allocation(rng, universe)
        key = _allocation_key(candidate)
        if key not in candidates:
            candidates[key] = candidate
            generated_random_candidates += 1
    return list(candidates.values()), {
        "baseline_and_seed_candidates": seed_candidate_count,
        "random_candidate_count": random_candidate_count,
        "generated_random_candidates": generated_random_candidates,
        "generation_attempts": attempts,
    }


def _random_coarse_allocation(rng: random.Random, universe: Mapping[str, object]) -> dict[str, float]:
    assets = tuple(universe["assets"])
    currency_by_key = _mapping(universe["currency_by_key"], "currency_by_key")
    while True:
        risk_units = rng.randint(8, 14)
        active_count = rng.randint(1, min(len(assets), risk_units))
        active = tuple(rng.sample(assets, active_count))
        allocation_units = {key: 0 for key in _sequence(universe["keys"], "keys")}
        for _ in range(risk_units):
            allocation_units[rng.choice(active)] += 1
        usd_risk = sum(value for key, value in allocation_units.items() if currency_by_key[key] == "USD")
        cny_risk = risk_units - usd_risk
        usd_min = max(4, usd_risk)
        usd_max = min(16, 20 - cny_risk)
        if usd_min > usd_max:
            continue
        usd_total = rng.randint(usd_min, usd_max)
        allocation_units["cash_usd"] = usd_total - usd_risk
        allocation_units["cash_cny"] = 20 - usd_total - cny_risk
        result = {key: value * COARSE_GRID_WEIGHT for key, value in allocation_units.items()}
        if _allocation_is_valid(result, universe):
            return result


def _fine_neighbours(allocation: Mapping[str, object], universe: Mapping[str, object]) -> list[dict[str, float]]:
    result: list[dict[str, float]] = []
    keys = tuple(universe["keys"])
    for source in keys:
        if float(allocation[source]) + EPSILON < FINE_GRID_WEIGHT:
            continue
        for destination in keys:
            if source == destination:
                continue
            candidate = {key: float(allocation[key]) for key in keys}
            candidate[source] -= FINE_GRID_WEIGHT
            candidate[destination] += FINE_GRID_WEIGHT
            if _allocation_is_valid(candidate, universe):
                result.append(candidate)
    return result


def _split_segments(dates: Sequence[date]) -> dict[str, tuple[date, date]]:
    if len(dates) < 30:
        raise PortfolioStrategyDataUnavailable("静态资产配置研究样本不足 30 个估值日")
    development_end_index = max(1, math.floor(len(dates) * 0.60) - 1)
    validation_end_index = max(development_end_index + 1, math.floor(len(dates) * 0.80) - 1)
    validation_end_index = min(validation_end_index, len(dates) - 2)
    return {
        "development": (dates[0], dates[development_end_index]),
        "validation": (dates[development_end_index + 1], dates[validation_end_index]),
        "confirmation": (dates[validation_end_index + 1], dates[-1]),
    }


def _date_value(value: object) -> date:
    if not isinstance(value, date):
        raise PortfolioStrategyConfigurationError("研究窗口日期必须是 date")
    return value


def _serialize_fold(fold: Mapping[str, object]) -> dict[str, str]:
    return {
        "fold_id": str(fold["fold_id"]),
        "train_start": _date_value(fold["train_start"]).isoformat(),
        "train_end": _date_value(fold["train_end"]).isoformat(),
        "test_start": _date_value(fold["test_start"]).isoformat(),
        "test_end": _date_value(fold["test_end"]).isoformat(),
    }


def _walk_forward_folds(
    *, dates: Sequence[date], research_windows: Sequence[Mapping[str, date]] | None
) -> list[dict[str, object]]:
    if research_windows is not None:
        result = []
        for index, raw in enumerate(research_windows, start=1):
            train_start = _date_value(raw["train_start"])
            train_end = _date_value(raw["train_end"])
            test_start = _date_value(raw["test_start"])
            test_end = _date_value(raw["test_end"])
            if not (train_start <= train_end < test_start <= test_end):
                raise PortfolioStrategyConfigurationError("研究窗口必须先训练、后样本外检验")
            result.append(
                {
                    "fold_id": str(raw.get("fold_id") or f"fixture_fold_{index}"),
                    "train_start": train_start,
                    "train_end": train_end,
                    "test_start": test_start,
                    "test_end": test_end,
                }
            )
        if not result:
            raise PortfolioStrategyDataUnavailable("至少需要一个研究窗口")
        return result

    result = []
    for test_year in DEFAULT_WALK_FORWARD_YEARS:
        training_dates = [item for item in dates if item <= date(test_year - 1, 12, 31)]
        test_dates = [item for item in dates if date(test_year, 1, 1) <= item <= date(test_year, 12, 31)]
        if not training_dates or not test_dates:
            raise PortfolioStrategyDataUnavailable(
                f"V3 固定样本外窗口缺少截至 {test_year - 1} 年的训练数据或 {test_year} 年的完整测试数据"
            )
        result.append(
            {
                "fold_id": f"test_{test_year}",
                "train_start": training_dates[0],
                "train_end": training_dates[-1],
                "test_start": test_dates[0],
                "test_end": test_dates[-1],
            }
        )
    return result


def _approximate_landscape(
    *,
    prepared: Mapping[str, object],
    allocations: Sequence[Mapping[str, float]],
    baseline: Mapping[str, float],
    start: date,
    end: date,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Produce the clearly labelled monthly approximation layer for all policies."""

    universe = _research_universe(prepared)
    keys = tuple(universe["keys"])
    interval_returns, interval_days = _coarse_monthly_returns(prepared=prepared, keys=keys, start=start, end=end)
    if len(interval_returns) < 2:
        raise PortfolioStrategyDataUnavailable("研究窗口没有足够的月度区间用于近似全景")
    asset_returns = np.asarray(interval_returns, dtype=float)
    weight_matrix = np.asarray([[float(allocation[key]) for key in keys] for allocation in allocations], dtype=float)
    rows: list[dict[str, object]] = []
    return_blocks: list[np.ndarray] = []
    candidate_ids: list[str] = []
    for policy in REBALANCE_POLICIES:
        policy_returns, turnover = _approximate_policy_returns(
            asset_returns=asset_returns,
            weights=weight_matrix,
            policy=policy,
        )
        nav = np.cumprod(1.0 + policy_returns, axis=0)
        total_days = max(1, sum(interval_days))
        annualized = np.power(nav[-1], 365.0 / total_days) - 1.0
        drawdowns = nav / np.maximum.accumulate(nav, axis=0) - 1.0
        maximum_drawdown = np.min(drawdowns, axis=0)
        deviations = np.std(policy_returns, axis=0, ddof=1)
        sharpe = np.where(
            deviations > EPSILON,
            math.sqrt(12.0) * np.mean(policy_returns, axis=0) / deviations,
            -np.inf,
        )
        for index, allocation in enumerate(allocations):
            candidate_id = _allocation_id(allocation, policy)
            candidate_ids.append(candidate_id)
            rows.append(
                {
                    "candidate_id": candidate_id,
                    "allocation": dict(allocation),
                    "policy": policy.as_dict(),
                    "summary": {
                        "annualized_return": float(annualized[index]),
                        "max_drawdown": float(maximum_drawdown[index]),
                        "sharpe_ratio": float(sharpe[index]) if math.isfinite(float(sharpe[index])) else None,
                        "turnover_subsequent": float(turnover[index]),
                        "coarse_screening_only": True,
                    },
                    "distance_from_baseline": _allocation_distance(allocation, baseline),
                    "approximation": "月末估值、无最低佣金和 T+1；阈值仅月末检查。",
                }
            )
        return_blocks.append(policy_returns)
    return rows, {"period_returns": np.concatenate(return_blocks, axis=1), "candidate_ids": candidate_ids}


def _approximate_policy_returns(
    *, asset_returns: np.ndarray, weights: np.ndarray, policy: RebalancePolicy
) -> tuple[np.ndarray, np.ndarray]:
    """Vectorized monthly approximation; it is never used as final evidence."""

    values = weights.copy()
    previous_nav = np.ones(len(weights), dtype=float)
    rows: list[np.ndarray] = []
    turnover = np.zeros(len(weights), dtype=float)
    for index, asset_return in enumerate(asset_returns):
        values *= 1.0 + asset_return
        nav = np.sum(values, axis=1)
        rows.append(nav / previous_nav - 1.0)
        post_weights = values / nav[:, None]
        scheduled = policy.schedule == "monthly" or (
            policy.schedule in {"quarterly", "quarterly_or_drift"} and (index + 1) % 3 == 0
        )
        drift = np.max(np.abs(post_weights - weights), axis=1)
        threshold = policy.schedule in {"drift", "quarterly_or_drift"} and drift >= float(policy.tolerance or math.inf)
        if policy.schedule == "buy_and_hold":
            rebalance = np.zeros(len(weights), dtype=bool)
        else:
            rebalance = np.full(len(weights), scheduled, dtype=bool) | threshold
        turnover += np.where(rebalance, np.sum(np.abs(post_weights - weights), axis=1), 0.0)
        values[rebalance] = nav[rebalance, None] * weights[rebalance]
        previous_nav = nav
    return np.asarray(rows), turnover


def _search_training_window(
    *,
    prepared: Mapping[str, object],
    allocations: Sequence[Mapping[str, float]],
    baseline: Mapping[str, float],
    universe: Mapping[str, object],
    start: date,
    end: date,
    initial_capital: float,
) -> dict[str, object]:
    landscape, approximate_matrix = _approximate_landscape(
        prepared=prepared,
        allocations=allocations,
        baseline=baseline,
        start=start,
        end=end,
    )
    selected_allocations = _select_diverse_allocations_from_landscape(landscape, limit=TOP_ALLOCATIONS)
    exact_records: list[dict[str, object]] = []
    for allocation in selected_allocations:
        for policy in REBALANCE_POLICIES:
            replay = _run_static_replay(
                prepared=prepared,
                allocation=allocation,
                policy=policy,
                start=start,
                end=end,
                initial_capital=initial_capital,
            )
            exact_records.append(_candidate_record(allocation=allocation, policy=policy, replay=replay, baseline=baseline))

    refinement_rounds: list[dict[str, object]] = []
    refinement_seed = _select_candidate_slate(exact_records, size=TOP_POLICY_PAIRS, policy_cap=TOP_POLICY_PAIRS)
    best_sharpe = max((_sharpe(item) for item in refinement_seed), default=float("-inf"))
    seen = {(str(item["candidate_id"])) for item in exact_records}
    for round_index in range(1, MAX_REFINEMENT_ROUNDS + 1):
        new_records: list[dict[str, object]] = []
        for item in refinement_seed:
            policy = _policy_from_record(item)
            for allocation in _fine_neighbours(_mapping(item["allocation"], "allocation"), universe):
                candidate_id = _allocation_id(allocation, policy)
                if candidate_id in seen:
                    continue
                seen.add(candidate_id)
                replay = _run_static_replay(
                    prepared=prepared,
                    allocation=allocation,
                    policy=policy,
                    start=start,
                    end=end,
                    initial_capital=initial_capital,
                )
                new_records.append(_candidate_record(allocation=allocation, policy=policy, replay=replay, baseline=baseline))
        if not new_records:
            break
        exact_records.extend(new_records)
        refinement_seed = _select_candidate_slate(exact_records, size=TOP_POLICY_PAIRS, policy_cap=TOP_POLICY_PAIRS)
        round_best = max((_sharpe(item) for item in refinement_seed), default=float("-inf"))
        improvement = round_best - best_sharpe
        refinement_rounds.append(
            {
                "round": round_index,
                "neighbour_count": len(new_records),
                "best_training_sharpe": round_best,
                "improvement": improvement,
            }
        )
        if improvement < MINIMUM_SHARPE_IMPROVEMENT:
            break
        best_sharpe = round_best

    locked = _select_candidate_slate(exact_records, size=LOCKED_CANDIDATE_COUNT, policy_cap=MAX_CANDIDATES_PER_POLICY)
    return {
        "approximate_candidate_count": len(landscape),
        "exact_candidate_count": len(exact_records),
        "selected_allocation_count": len(selected_allocations),
        "refinement_rounds": refinement_rounds,
        "locked_candidate_slate": locked,
        "exact_records": exact_records,
        "pbo": _pbo_from_approximate_returns(
            returns=np.asarray(approximate_matrix["period_returns"], dtype=float),
            candidate_ids=_sequence(approximate_matrix["candidate_ids"], "candidate_ids"),
        ),
    }


def _pareto_front_indices(records: Sequence[Mapping[str, object]]) -> list[int]:
    """Return the three-dimensional return/drawdown/turnover Pareto front."""

    valid = []
    for index, record in enumerate(records):
        summary = _mapping(record["summary"], "summary")
        annualized = summary.get("annualized_return")
        drawdown = summary.get("max_drawdown")
        turnover = summary.get("turnover_subsequent", summary.get("turnover"))
        if annualized is None or drawdown is None or turnover is None:
            continue
        valid.append((index, float(annualized), float(drawdown), float(turnover)))
    if not valid:
        return []
    turnover_values = sorted({item[3] for item in valid})
    ranks = {value: index + 1 for index, value in enumerate(turnover_values)}
    tree = [float("-inf")] * (len(turnover_values) + 2)

    def query(rank: int) -> float:
        best = float("-inf")
        while rank:
            best = max(best, tree[rank])
            rank -= rank & -rank
        return best

    def update(rank: int, value: float) -> None:
        while rank < len(tree):
            tree[rank] = max(tree[rank], value)
            rank += rank & -rank

    result: list[int] = []
    for index, _, drawdown, turnover in sorted(valid, key=lambda item: (-item[1], -item[2], item[3], item[0])):
        rank = ranks[turnover]
        if query(rank) < drawdown - EPSILON:
            result.append(index)
        update(rank, drawdown)
    return result


def _pareto_layers(records: Sequence[Mapping[str, object]], *, enough: int) -> list[list[Mapping[str, object]]]:
    remaining = list(records)
    layers: list[list[Mapping[str, object]]] = []
    collected = 0
    while remaining and collected < enough:
        front_indices = set(_pareto_front_indices(remaining))
        if not front_indices:
            break
        layer = [item for index, item in enumerate(remaining) if index in front_indices]
        layers.append(layer)
        collected += len(layer)
        remaining = [item for index, item in enumerate(remaining) if index not in front_indices]
    if collected < enough and remaining:
        remaining.sort(key=_development_sort_key)
        layers.append(remaining)
    return layers


def _select_diverse_allocations_from_landscape(
    landscape: Sequence[Mapping[str, object]], *, limit: int
) -> list[dict[str, float]]:
    layers = _pareto_layers(landscape, enough=limit * 3)
    selected: list[dict[str, float]] = []
    selected_keys: set[str] = set()
    for layer in layers:
        by_policy: dict[str, list[Mapping[str, object]]] = defaultdict(list)
        for item in layer:
            by_policy[str(_mapping(item["policy"], "policy")["policy_id"])].append(item)
        while len(selected) < limit:
            progressed = False
            for policy_id in sorted(by_policy):
                options = [
                    item
                    for item in by_policy[policy_id]
                    if _allocation_key(_mapping(item["allocation"], "allocation")) not in selected_keys
                ]
                if not options:
                    continue
                chosen = _choose_most_distant(options, selected)
                allocation = {key: float(value) for key, value in _mapping(chosen["allocation"], "allocation").items()}
                selected.append(allocation)
                selected_keys.add(_allocation_key(allocation))
                progressed = True
                if len(selected) == limit:
                    break
            if not progressed:
                break
        if len(selected) == limit:
            break
    return selected


def _select_candidate_slate(
    records: Sequence[Mapping[str, object]], *, size: int, policy_cap: int
) -> list[dict[str, object]]:
    layers = _pareto_layers(records, enough=max(size * 3, size))
    selected: list[dict[str, object]] = []
    policy_counts: dict[str, int] = defaultdict(int)
    selected_ids: set[str] = set()
    for layer in layers:
        remaining = list(layer)
        while remaining and len(selected) < size:
            eligible = [
                item
                for item in remaining
                if str(_mapping(item["policy"], "policy")["policy_id"]) not in policy_counts
                or policy_counts[str(_mapping(item["policy"], "policy")["policy_id"])] < policy_cap
            ]
            if not eligible:
                break
            chosen = _choose_most_distant(eligible, [
                _mapping(item["allocation"], "allocation") for item in selected
            ])
            candidate_id = str(chosen["candidate_id"])
            remaining = [item for item in remaining if str(item["candidate_id"]) != candidate_id]
            if candidate_id in selected_ids:
                continue
            selected_ids.add(candidate_id)
            policy_id = str(_mapping(chosen["policy"], "policy")["policy_id"])
            policy_counts[policy_id] += 1
            selected.append(dict(chosen))
        if len(selected) == size:
            break
    return selected


def _choose_most_distant(
    options: Sequence[Mapping[str, object]], selected_allocations: Sequence[Mapping[str, object]]
) -> Mapping[str, object]:
    def key(item: Mapping[str, object]) -> tuple[float, tuple[float, float, float, float, float], str]:
        allocation = _mapping(item["allocation"], "allocation")
        distance = (
            min(_allocation_distance(allocation, _mapping(existing, "existing_allocation")) for existing in selected_allocations)
            if selected_allocations
            else float("inf")
        )
        return (-distance, _development_sort_key(item), str(item["candidate_id"]))

    return min(options, key=key)


def _pbo_from_approximate_returns(*, returns: np.ndarray, candidate_ids: Sequence[object]) -> dict[str, object]:
    if returns.ndim != 2 or returns.shape[0] < PBO_BLOCK_COUNT or returns.shape[1] < 2:
        return {"passed": False, "reason": "样本不足，无法计算 8 块 CSCV PBO。", "pbo": None}
    blocks = np.array_split(np.arange(returns.shape[0]), PBO_BLOCK_COUNT)
    probability_below_median: list[float] = []
    for train_block_indexes in combinations(range(PBO_BLOCK_COUNT), PBO_BLOCK_COUNT // 2):
        train_indexes = np.concatenate([blocks[index] for index in train_block_indexes])
        test_indexes = np.concatenate([blocks[index] for index in range(PBO_BLOCK_COUNT) if index not in train_block_indexes])
        train_sharpe = _matrix_sharpe(returns[train_indexes])
        winner = int(np.nanargmax(train_sharpe))
        test_sharpe = _matrix_sharpe(returns[test_indexes])
        rank = float(np.mean(test_sharpe <= test_sharpe[winner]))
        probability_below_median.append(rank)
    pbo = float(np.mean(np.asarray(probability_below_median) <= 0.5))
    return {
        "method": "CSCV，8 个连续时间块、70 个训练/测试组合；性能为近似月度夏普。",
        "candidate_count": len(candidate_ids),
        "combination_count": len(probability_below_median),
        "pbo": pbo,
        "threshold": 0.10,
        "passed": pbo <= 0.10,
    }


def _matrix_sharpe(returns: np.ndarray) -> np.ndarray:
    deviation = np.std(returns, axis=0, ddof=1)
    result = np.full(returns.shape[1], -np.inf, dtype=float)
    valid = deviation > EPSILON
    result[valid] = math.sqrt(12.0) * np.mean(returns[:, valid], axis=0) / deviation[valid]
    return result


def _training_search_summary(search: Mapping[str, object]) -> dict[str, object]:
    return {
        "approximate_candidate_count": search["approximate_candidate_count"],
        "exact_candidate_count": search["exact_candidate_count"],
        "selected_allocation_count": search["selected_allocation_count"],
        "refinement_rounds": search["refinement_rounds"],
        "pbo": search["pbo"],
        "locked_candidate_slate": search["locked_candidate_slate"],
    }


def _combine_replays(
    *, replays: Sequence[Mapping[str, object]], prepared: Mapping[str, object], initial_capital: float
) -> dict[str, object]:
    equity_curve: list[dict[str, object]] = []
    trade_ledger: list[dict[str, object]] = []
    decisions: list[dict[str, object]] = []
    total_cost = 0.0
    total_notional = 0.0
    initial_cost = 0.0
    initial_notional = 0.0
    for replay in replays:
        curve = _sequence(replay["equity_curve"], "equity_curve")
        if not curve:
            continue
        prior_nav = float(_mapping(curve[0], "equity_curve_row")["nav"])
        current_nav = initial_capital if not equity_curve else float(equity_curve[-1]["nav"])
        for index, raw in enumerate(curve):
            row = _mapping(raw, "equity_curve_row")
            if index == 0:
                if not equity_curve:
                    equity_curve.append({"trade_date": row["trade_date"], "nav": current_nav, "weights": row.get("weights", {})})
                continue
            current_nav *= float(row["nav"]) / prior_nav
            equity_curve.append({"trade_date": row["trade_date"], "nav": current_nav, "weights": row.get("weights", {})})
            prior_nav = float(row["nav"])
        trade_ledger.extend(_sequence(replay["trade_ledger"], "trade_ledger"))
        decisions.extend(_sequence(replay["decisions"], "decisions"))
        summary = _mapping(replay["summary"], "summary")
        total_cost += float(summary.get("total_transaction_cost") or 0.0)
        total_notional += float(summary.get("turnover") or 0.0) * initial_capital
        initial_cost += float(summary.get("transaction_cost_initial_build") or 0.0)
        initial_notional += float(summary.get("turnover_initial_build") or 0.0) * initial_capital
    return {
        "summary": _static_summary(
            equity_curve=equity_curve,
            initial_capital=initial_capital,
            total_cost=total_cost,
            total_notional=total_notional,
            trade_ledger=trade_ledger,
            risk_free_curve=_mapping(_mapping(prepared["rate_curves"], "rate_curves")["CNY"], "cny_rate_curve"),
            initial_notional=initial_notional,
            initial_cost=initial_cost,
        ),
        "equity_curve": equity_curve,
        "trade_ledger": trade_ledger,
        "decisions": decisions,
        "rebalance_count": sum(int(replay["rebalance_count"]) for replay in replays),
    }


def _replay_across_folds(
    *,
    prepared: Mapping[str, object],
    allocation: Mapping[str, object],
    policy: RebalancePolicy,
    folds: Sequence[Mapping[str, object]],
    initial_capital: float,
    cost_pressure: bool = False,
) -> dict[str, object]:
    by_fold = {
        str(fold["fold_id"]): _run_static_replay(
            prepared=prepared,
            allocation=allocation,
            policy=policy,
            start=_date_value(fold["test_start"]),
            end=_date_value(fold["test_end"]),
            initial_capital=initial_capital,
            cost_pressure=cost_pressure,
        )
        for fold in folds
    }
    return {
        "by_fold": by_fold,
        "combined": _combine_replays(replays=list(by_fold.values()), prepared=prepared, initial_capital=initial_capital),
        "cost_pressure": cost_pressure,
    }


def _cohort_outcome(
    *,
    prepared: Mapping[str, object],
    candidate: Mapping[str, object],
    folds: Sequence[Mapping[str, object]],
    baseline_oos: Mapping[str, Mapping[str, object]],
    baseline_combined: Mapping[str, object],
    initial_capital: float,
) -> dict[str, object]:
    policy = _policy_from_record(candidate)
    annual_replays = {
        str(fold["fold_id"]): _run_static_replay(
            prepared=prepared,
            allocation=_mapping(candidate["allocation"], "allocation"),
            policy=policy,
            start=_date_value(fold["test_start"]),
            end=_date_value(fold["test_end"]),
            initial_capital=initial_capital,
        )
        for fold in folds
    }
    combined = _combine_replays(replays=list(annual_replays.values()), prepared=prepared, initial_capital=initial_capital)
    annual = []
    for fold in folds:
        fold_id = str(fold["fold_id"])
        annual.append(
            {
                "fold_id": fold_id,
                "candidate": annual_replays[fold_id],
                "baseline": baseline_oos[fold_id],
            }
        )
    return {
        "candidate_id": candidate["candidate_id"],
        "allocation": dict(_mapping(candidate["allocation"], "allocation")),
        "policy": dict(_mapping(candidate["policy"], "policy")),
        "training_summary": dict(_mapping(candidate["summary"], "training_summary")),
        "distance_from_baseline": candidate["distance_from_baseline"],
        "annual_replays": annual_replays,
        "annual": annual,
        "combined": combined,
    }


def _rolling_outcomes(
    *,
    prepared: Mapping[str, object],
    folds: Sequence[Mapping[str, object]],
    searches: Sequence[Mapping[str, object]],
    baseline_oos: Mapping[str, Mapping[str, object]],
    initial_capital: float,
) -> list[dict[str, object]]:
    result = []
    for fold, search in zip(folds, searches, strict=True):
        fold_id = str(fold["fold_id"])
        candidates = []
        for raw in _sequence(search["locked_candidate_slate"], "locked_candidate_slate"):
            candidate = _mapping(raw, "rolling_candidate")
            replay = _run_static_replay(
                prepared=prepared,
                allocation=_mapping(candidate["allocation"], "allocation"),
                policy=_policy_from_record(candidate),
                start=_date_value(fold["test_start"]),
                end=_date_value(fold["test_end"]),
                initial_capital=initial_capital,
            )
            candidates.append(_with_segment_replay(candidate, replay, baseline=_baseline_allocation(prepared)))
        result.append(
            {
                "fold_id": fold_id,
                "baseline": baseline_oos[fold_id],
                "candidates": candidates,
            }
        )
    return result


def _attach_region_recurrence(
    *, cohort_outcomes: Sequence[dict[str, object]], rolling_outcomes: Sequence[Mapping[str, object]]
) -> None:
    for outcome in cohort_outcomes:
        matches: list[str] = []
        for rolling in rolling_outcomes:
            if any(_same_configuration_region(outcome, _mapping(raw, "rolling_candidate")) for raw in _sequence(rolling["candidates"], "candidates")):
                matches.append(str(rolling["fold_id"]))
        outcome["region_recurrence"] = {
            "matching_folds": matches,
            "match_count": len(matches),
            "threshold": 2,
            "passed": len(matches) >= 2,
            "definition": "逐项权重差不超过 5 个百分点，且再平衡规则相同。",
        }


def _same_configuration_region(left: Mapping[str, object], right: Mapping[str, object]) -> bool:
    left_policy = str(_mapping(left["policy"], "left_policy")["policy_id"])
    right_policy = str(_mapping(right["policy"], "right_policy")["policy_id"])
    if left_policy != right_policy:
        return False
    left_allocation = _mapping(left["allocation"], "left_allocation")
    right_allocation = _mapping(right["allocation"], "right_allocation")
    return all(abs(float(left_allocation[key]) - float(right_allocation.get(key, 0.0))) <= 0.05 + EPSILON for key in left_allocation)


def _base_oos_gates(outcome: Mapping[str, object], *, baseline_combined: Mapping[str, object]) -> dict[str, object]:
    annual = _sequence(outcome["annual"], "annual")
    annual_passes = []
    drawdown_passes = []
    for raw in annual:
        item = _mapping(raw, "annual_result")
        candidate = _mapping(_mapping(item["candidate"], "candidate_replay")["summary"], "candidate_summary")
        baseline = _mapping(_mapping(item["baseline"], "baseline_replay")["summary"], "baseline_summary")
        annual_passes.append(_meets_oos_return_drawdown_gate(candidate, baseline))
        drawdown_passes.append(float(candidate["max_drawdown"]) >= float(baseline["max_drawdown"]) - MAX_DRAWDOWN_TOLERANCE)
    combined = _mapping(_mapping(outcome["combined"], "combined_replay")["summary"], "combined_summary")
    baseline = _mapping(baseline_combined["summary"], "combined_baseline_summary")
    combined_pass = bool(
        float(combined["annualized_return"]) >= float(baseline["annualized_return"]) + RETURN_TOLERANCE
        and float(combined["sharpe_ratio"]) >= float(baseline["sharpe_ratio"])
    )
    return {
        "annual_pass_count": sum(annual_passes),
        "annual_return_drawdown": sum(annual_passes) >= 2,
        "annual_drawdown_guardrail": all(drawdown_passes),
        "combined_return_and_sharpe": combined_pass,
        "passed": sum(annual_passes) >= 2 and all(drawdown_passes) and combined_pass,
    }


def _meets_oos_return_drawdown_gate(candidate: Mapping[str, object], baseline: Mapping[str, object]) -> bool:
    return bool(
        float(candidate["annualized_return"]) >= float(baseline["annualized_return"]) + RETURN_TOLERANCE
        and float(candidate["max_drawdown"]) >= float(baseline["max_drawdown"]) - MAX_DRAWDOWN_TOLERANCE
    )


def _attach_candidate_resilience(
    *,
    outcome: dict[str, object],
    prepared: Mapping[str, object],
    actual_prepared: Mapping[str, object],
    universe: Mapping[str, object],
    folds: Sequence[Mapping[str, object]],
    baseline_combined: Mapping[str, object],
    baseline_stress: Mapping[str, object],
    initial_capital: float,
) -> None:
    allocation = _mapping(outcome["allocation"], "allocation")
    policy = _policy_from_record(outcome)
    stress = _replay_across_folds(
        prepared=prepared,
        allocation=allocation,
        policy=policy,
        folds=folds,
        initial_capital=initial_capital,
        cost_pressure=True,
    )
    stress_dominated = _is_pareto_dominated(
        _mapping(_mapping(stress["combined"], "stress_combined")["summary"], "stress_summary"),
        _mapping(_mapping(baseline_stress["combined"], "baseline_stress_combined")["summary"], "baseline_stress_summary"),
    )
    neighbours = _all_weight_neighbours(allocation=allocation, universe=universe)
    neighbour_results = []
    baseline_annual = {str(item["fold_id"]): _mapping(item["baseline"], "baseline") for item in _sequence(outcome["annual"], "annual")}
    for neighbour in neighbours:
        replay = _replay_across_folds(
            prepared=prepared,
            allocation=neighbour,
            policy=policy,
            folds=folds,
            initial_capital=initial_capital,
        )
        annual_drawdown = all(
            float(_mapping(replay["by_fold"], "neighbour_by_fold")[fold_id]["summary"]["max_drawdown"])
            >= float(_mapping(baseline_replay["summary"], "baseline_summary")["max_drawdown"]) - MAX_DRAWDOWN_TOLERANCE
            for fold_id, baseline_replay in baseline_annual.items()
        )
        neighbour_results.append(
            {
                "allocation": neighbour,
                "summary": _mapping(replay["combined"], "neighbour_combined")["summary"],
                "annual_drawdown_guardrail": annual_drawdown,
            }
        )
    passing_neighbours = [item for item in neighbour_results if bool(item["annual_drawdown_guardrail"])]
    median_neighbour_sharpe = (
        float(np.median([float(_mapping(item["summary"], "neighbour_summary")["sharpe_ratio"]) for item in neighbour_results]))
        if neighbour_results
        else float("-inf")
    )
    weight_stability = bool(
        neighbour_results
        and len(passing_neighbours) / len(neighbour_results) >= 0.75
        and median_neighbour_sharpe >= float(_mapping(baseline_combined["summary"], "baseline_combined_summary")["sharpe_ratio"])
    )
    adjacent_results = []
    for adjacent in _adjacent_policies(policy):
        adjacent_stress = _replay_across_folds(
            prepared=prepared,
            allocation=allocation,
            policy=adjacent,
            folds=folds,
            initial_capital=initial_capital,
            cost_pressure=True,
        )
        dominated = _is_pareto_dominated(
            _mapping(_mapping(adjacent_stress["combined"], "adjacent_stress_combined")["summary"], "adjacent_stress_summary"),
            _mapping(_mapping(baseline_stress["combined"], "baseline_stress_combined")["summary"], "baseline_stress_summary"),
        )
        adjacent_results.append({"policy": adjacent.as_dict(), "dominated_by_baseline": dominated})
    real_etf = _real_etf_veto_check(
        prepared=actual_prepared,
        allocation=allocation,
        policy=policy,
        initial_capital=initial_capital,
    )
    outcome["resilience"] = {
        "stress": stress,
        "cost_pressure_passed": not stress_dominated,
        "weight_neighbours": neighbour_results,
        "weight_neighbour_count": len(neighbour_results),
        "weight_neighbour_guardrail_share": len(passing_neighbours) / len(neighbour_results) if neighbour_results else 0.0,
        "weight_neighbour_median_sharpe": median_neighbour_sharpe if neighbour_results else None,
        "weight_stability_passed": weight_stability,
        "adjacent_policies": adjacent_results,
        "rebalance_stability_passed": any(not bool(item["dominated_by_baseline"]) for item in adjacent_results),
        "real_etf": real_etf,
        "real_etf_veto_passed": not bool(real_etf["vetoed"]),
    }


def _all_weight_neighbours(*, allocation: Mapping[str, object], universe: Mapping[str, object]) -> list[dict[str, float]]:
    keys = tuple(universe["keys"])
    result: dict[str, dict[str, float]] = {}
    for step in (FINE_GRID_WEIGHT, COARSE_GRID_WEIGHT):
        for source in keys:
            if float(allocation[source]) + EPSILON < step:
                continue
            for destination in keys:
                if source == destination:
                    continue
                candidate = {key: float(allocation[key]) for key in keys}
                candidate[source] -= step
                candidate[destination] += step
                if _allocation_is_valid(candidate, universe):
                    result[_allocation_key(candidate)] = candidate
    return list(result.values())


def _adjacent_policies(policy: RebalancePolicy) -> list[RebalancePolicy]:
    by_id = {item.policy_id: item for item in REBALANCE_POLICIES}
    adjacent_ids = {
        "buy_and_hold": ("quarterly",),
        "monthly": ("quarterly",),
        "quarterly": ("monthly", "buy_and_hold", "quarterly_or_drift_5pct"),
        "drift_1pct": ("drift_3pct",),
        "drift_3pct": ("drift_1pct", "drift_5pct"),
        "drift_5pct": ("drift_3pct", "quarterly_or_drift_5pct"),
        "quarterly_or_drift_1pct": ("quarterly_or_drift_3pct",),
        "quarterly_or_drift_3pct": ("quarterly_or_drift_1pct", "quarterly_or_drift_5pct"),
        "quarterly_or_drift_5pct": ("quarterly_or_drift_3pct", "quarterly"),
    }
    return [by_id[item] for item in adjacent_ids.get(policy.policy_id, ())]


def _real_etf_veto_check(
    *, prepared: Mapping[str, object], allocation: Mapping[str, object], policy: RebalancePolicy, initial_capital: float
) -> dict[str, object]:
    dates = _dates(prepared)
    regular_dates = _sequence(prepared["regular_decision_dates"], "regular_decision_dates")
    decision_count = sum(1 for item in regular_dates if dates[0] <= item <= dates[-1])
    if decision_count < 12:
        return {
            "status": "insufficient_sample",
            "decision_count": decision_count,
            "vetoed": False,
            "reason": "真实 ETF 共同样本不足 12 个共同月度决策日，只能保留为样本不足。",
        }
    baseline = _run_static_replay(
        prepared=prepared,
        allocation=_baseline_allocation(prepared),
        policy=BASELINE_MONTHLY_POLICY,
        start=dates[0],
        end=dates[-1],
        initial_capital=initial_capital,
    )
    candidate = _run_static_replay(
        prepared=prepared,
        allocation=allocation,
        policy=policy,
        start=dates[0],
        end=dates[-1],
        initial_capital=initial_capital,
    )
    candidate_summary = _mapping(candidate["summary"], "candidate_summary")
    baseline_summary = _mapping(baseline["summary"], "baseline_summary")
    vetoed = bool(
        float(candidate_summary["annualized_return"]) < float(baseline_summary["annualized_return"])
        and float(candidate_summary["max_drawdown"]) < float(baseline_summary["max_drawdown"])
    )
    return {
        "status": "checked",
        "decision_count": decision_count,
        "baseline": baseline,
        "candidate": candidate,
        "vetoed": vetoed,
    }


def _statistical_gates(
    *,
    cohort_outcomes: Sequence[Mapping[str, object]],
    baseline_oos: Mapping[str, Mapping[str, object]],
    pbo: Mapping[str, object],
) -> dict[str, object]:
    candidate_ids = [str(item["candidate_id"]) for item in cohort_outcomes]
    active_returns = [_active_returns_for_outcome(item, baseline_oos=baseline_oos) for item in cohort_outcomes]
    if not active_returns or any(values.size < 30 for values in active_returns):
        return {
            "pbo": dict(pbo),
            "spa": {"passed": False, "reason": "样本不足，无法进行日度 SPA/Reality Check。"},
            "deflated_sharpe": {"passed": False, "reason": "样本不足，无法计算 Deflated Sharpe。"},
            "passed": False,
        }
    length = min(values.size for values in active_returns)
    matrix = np.column_stack([values[-length:] for values in active_returns])
    bootstrap = _spa_reality_check(matrix)
    deflated = {
        candidate_id: _deflated_sharpe_confidence(matrix[:, index], trial_count=len(candidate_ids))
        for index, candidate_id in enumerate(candidate_ids)
    }
    return {
        "pbo": dict(pbo),
        "spa": bootstrap,
        "deflated_sharpe": {
            "candidate_count": len(candidate_ids),
            "threshold_confidence": 0.95,
            "by_candidate": deflated,
            "passed": any(bool(item["passed"]) for item in deflated.values()),
        },
        "passed": bool(pbo.get("passed")) and bool(bootstrap["passed"]),
    }


def _active_returns_for_outcome(
    outcome: Mapping[str, object], *, baseline_oos: Mapping[str, Mapping[str, object]]
) -> np.ndarray:
    values: list[float] = []
    for fold_id, replay in _mapping(outcome["annual_replays"], "annual_replays").items():
        candidate_curve = {
            str(_mapping(row, "candidate_row")["trade_date"]): float(_mapping(row, "candidate_row")["nav"])
            for row in _sequence(_mapping(replay, "candidate_replay")["equity_curve"], "candidate_curve")
        }
        baseline_curve = {
            str(_mapping(row, "baseline_row")["trade_date"]): float(_mapping(row, "baseline_row")["nav"])
            for row in _sequence(_mapping(baseline_oos[str(fold_id)], "baseline_replay")["equity_curve"], "baseline_curve")
        }
        shared_dates = sorted(set(candidate_curve) & set(baseline_curve))
        for previous, current in zip(shared_dates, shared_dates[1:], strict=False):
            candidate_return = candidate_curve[current] / candidate_curve[previous] - 1.0
            baseline_return = baseline_curve[current] / baseline_curve[previous] - 1.0
            values.append(candidate_return - baseline_return)
    return np.asarray(values, dtype=float)


def _spa_reality_check(active_returns: np.ndarray) -> dict[str, object]:
    if active_returns.ndim != 2 or active_returns.shape[0] < 30 or active_returns.shape[1] < 1:
        return {"passed": False, "reason": "主动收益矩阵样本不足。"}
    sample_count, candidate_count = active_returns.shape
    deviation = np.std(active_returns, axis=0, ddof=1)
    valid = deviation > EPSILON
    if not np.any(valid):
        return {"passed": False, "reason": "主动收益没有可估计的波动率。"}
    observed = np.full(candidate_count, float("-inf"), dtype=float)
    observed[valid] = math.sqrt(sample_count) * np.mean(active_returns[:, valid], axis=0) / deviation[valid]
    observed_reality = float(np.max(observed))
    observed_spa = float(np.max(np.maximum(observed, 0.0)))
    centered = active_returns - np.mean(active_returns, axis=0)
    rng = np.random.default_rng(RESEARCH_SEED)
    reality_exceedances = 0
    spa_exceedances = 0
    for _ in range(BOOTSTRAP_RESAMPLES):
        indexes = _stationary_bootstrap_indexes(sample_count=sample_count, rng=rng)
        bootstrap_mean = np.mean(centered[indexes], axis=0)
        bootstrap_stat = np.full(candidate_count, float("-inf"), dtype=float)
        bootstrap_stat[valid] = math.sqrt(sample_count) * bootstrap_mean[valid] / deviation[valid]
        reality_exceedances += int(float(np.max(bootstrap_stat)) >= observed_reality)
        spa_exceedances += int(float(np.max(np.maximum(bootstrap_stat, 0.0))) >= observed_spa)
    reality_p = (reality_exceedances + 1) / (BOOTSTRAP_RESAMPLES + 1)
    spa_p = (spa_exceedances + 1) / (BOOTSTRAP_RESAMPLES + 1)
    return {
        "method": "固定种子平稳区块自助法；日度主动收益；平均区块 20 个估值日。",
        "sample_count": sample_count,
        "candidate_count": candidate_count,
        "resamples": BOOTSTRAP_RESAMPLES,
        "mean_block_length": BOOTSTRAP_MEAN_BLOCK_LENGTH,
        "reality_check_p_value": reality_p,
        "spa_p_value": spa_p,
        "threshold": 0.10,
        "passed": reality_p <= 0.10 and spa_p <= 0.10,
    }


def _stationary_bootstrap_indexes(*, sample_count: int, rng: np.random.Generator) -> np.ndarray:
    indexes = np.empty(sample_count, dtype=int)
    current = int(rng.integers(sample_count))
    restart_probability = 1.0 / BOOTSTRAP_MEAN_BLOCK_LENGTH
    for index in range(sample_count):
        if index and float(rng.random()) >= restart_probability:
            current = (current + 1) % sample_count
        else:
            current = int(rng.integers(sample_count))
        indexes[index] = current
    return indexes


def _deflated_sharpe_confidence(active_returns: np.ndarray, *, trial_count: int) -> dict[str, object]:
    sample_count = int(active_returns.size)
    if sample_count < 30:
        return {"passed": False, "reason": "主动收益样本不足。"}
    deviation = float(np.std(active_returns, ddof=1))
    if deviation <= EPSILON:
        return {"passed": False, "reason": "主动收益波动率为零。"}
    sharpe = float(np.mean(active_returns) / deviation)
    standardized = (active_returns - np.mean(active_returns)) / deviation
    skewness = float(np.mean(standardized**3))
    kurtosis = float(np.mean(standardized**4))
    variance = (1.0 - skewness * sharpe + (kurtosis - 1.0) * sharpe**2 / 4.0) / (sample_count - 1)
    variance = max(variance, EPSILON)
    normal = NormalDist()
    trials = max(2, trial_count)
    expected_maximum = math.sqrt(variance) * (
        (1.0 - 0.5772156649) * normal.inv_cdf(1.0 - 1.0 / trials)
        + 0.5772156649 * normal.inv_cdf(1.0 - 1.0 / (trials * math.e))
    )
    confidence = normal.cdf((sharpe - expected_maximum) / math.sqrt(variance))
    return {
        "sample_count": sample_count,
        "trial_count": trials,
        "daily_active_sharpe": sharpe,
        "annualized_active_sharpe": sharpe * math.sqrt(252.0),
        "skewness": skewness,
        "kurtosis": kurtosis,
        "expected_maximum_sharpe": expected_maximum,
        "confidence": confidence,
        "threshold": 0.95,
        "passed": confidence >= 0.95,
    }


def _ablation_reports_for_folds(
    *,
    prepared: Mapping[str, object],
    baseline: Mapping[str, float],
    universe: Mapping[str, object],
    folds: Sequence[Mapping[str, object]],
    initial_capital: float,
) -> list[dict[str, object]]:
    result = []
    currency_by_key = _mapping(universe["currency_by_key"], "currency_by_key")
    for symbol in _sequence(universe["assets"], "assets"):
        candidate = dict(baseline)
        candidate[str(symbol)] = 0.0
        candidate["cash_cny" if currency_by_key[str(symbol)] == "CNY" else "cash_usd"] += baseline[str(symbol)]
        result.append(
            {
                "removed_asset": symbol,
                "allocation": candidate,
                "replay": _replay_across_folds(
                    prepared=prepared,
                    allocation=candidate,
                    policy=BASELINE_MONTHLY_POLICY,
                    folds=folds,
                    initial_capital=initial_capital,
                ),
            }
        )
    return result


def _single_asset_benchmarks(
    *, prepared: Mapping[str, object], universe: Mapping[str, object], initial_capital: float
) -> list[dict[str, object]]:
    dates = _dates(prepared)
    result = []
    for symbol in _sequence(universe["assets"], "assets"):
        allocation = {key: 0.0 for key in _sequence(universe["keys"], "keys")}
        allocation[str(symbol)] = 1.0
        result.append(
            {
                "symbol": symbol,
                "buy_and_hold": _run_static_replay(
                    prepared=prepared,
                    allocation=allocation,
                    policy=next(item for item in REBALANCE_POLICIES if item.policy_id == "buy_and_hold"),
                    start=dates[0],
                    end=dates[-1],
                    initial_capital=initial_capital,
                ),
                "monthly_diagnostic": _run_static_replay(
                    prepared=prepared,
                    allocation=allocation,
                    policy=BASELINE_MONTHLY_POLICY,
                    start=dates[0],
                    end=dates[-1],
                    initial_capital=initial_capital,
                ),
            }
        )
    return result


def _fast_monthly_screening(
    *,
    prepared: Mapping[str, object],
    allocations: Sequence[Mapping[str, float]],
    baseline: Mapping[str, float],
    start: date,
    end: date,
) -> list[dict[str, object]]:
    """Vectorized coarse filter used before every candidate gets an exact replay."""

    universe = _research_universe(prepared)
    keys = tuple(universe["keys"])
    interval_returns, interval_days = _coarse_monthly_returns(prepared=prepared, keys=keys, start=start, end=end)
    if not interval_returns:
        raise PortfolioStrategyDataUnavailable("开发段没有足够的月度区间用于静态配置粗筛")
    returns = np.asarray(interval_returns, dtype=float)
    weights = np.asarray([[float(allocation[key]) for key in keys] for allocation in allocations], dtype=float)
    period_returns = returns @ weights.T
    growth = np.maximum(1e-12, 1.0 + period_returns)
    navs = np.cumprod(growth, axis=0)
    total_days = max(1, sum(interval_days))
    annualized = np.power(navs[-1], 365.0 / total_days) - 1.0
    peaks = np.maximum.accumulate(navs, axis=0)
    drawdowns = navs / peaks - 1.0
    maximum_drawdown = np.min(drawdowns, axis=0)
    means = np.mean(period_returns, axis=0)
    deviations = np.std(period_returns, axis=0, ddof=1) if len(interval_returns) > 1 else np.zeros(len(allocations))
    sharpe = np.where(deviations > EPSILON, math.sqrt(12.0) * means / deviations, -np.inf)
    result: list[dict[str, object]] = []
    for index, allocation in enumerate(allocations):
        summary = {
            "annualized_return": float(annualized[index]),
            "max_drawdown": float(maximum_drawdown[index]),
            "sharpe_ratio": float(sharpe[index]) if math.isfinite(float(sharpe[index])) else None,
            "return_drawdown_ratio": (
                float(annualized[index] / abs(maximum_drawdown[index])) if maximum_drawdown[index] < -EPSILON else None
            ),
            "turnover": None,
            "total_transaction_cost": None,
            "coarse_screening_only": True,
        }
        result.append(
            {
                "candidate_id": _allocation_id(allocation, BASELINE_MONTHLY_POLICY),
                "allocation": dict(allocation),
                "policy": BASELINE_MONTHLY_POLICY.as_dict(),
                "summary": summary,
                "rebalance_count": len(interval_returns),
                "distance_from_baseline": _allocation_distance(allocation, baseline),
            }
        )
    return result


def _coarse_monthly_returns(
    *, prepared: Mapping[str, object], keys: Sequence[str], start: date, end: date
) -> tuple[list[list[float]], list[int]]:
    dates = [item for item in _dates(prepared) if start <= item <= end]
    boundaries = sorted({dates[0], *(_scheduled_decision_dates(prepared, dates, BASELINE_MONTHLY_POLICY)), dates[-1]})
    if len(boundaries) < 2:
        return [], []
    close_prices = _mapping(prepared["close_prices"], "close_prices")
    instrument_timeline = _mapping(prepared["instrument_timeline"], "instrument_timeline")
    currency_by_symbol = _mapping(prepared["currency_by_symbol"], "currency_by_symbol")
    fx_curve = _mapping(prepared["fx_curve"], "fx_curve")
    rate_curves = _mapping(prepared["rate_curves"], "rate_curves")
    price_dates = {symbol: sorted(_mapping(prices, "prices")) for symbol, prices in close_prices.items()}
    returns: list[list[float]] = []
    elapsed_days: list[int] = []
    for first, last in zip(boundaries, boundaries[1:], strict=False):
        if last <= first:
            continue
        row: list[float] = []
        days = max(1, (last - first).days)
        for key in keys:
            if key == "cash_cny":
                row.append(float(_mapping(rate_curves["CNY"], "cny_rates")[last]) / 100.0 * days / 365.0)
                continue
            if key == "cash_usd":
                usd_rate = float(_mapping(rate_curves["USD"], "usd_rates")[last]) / 100.0 * days / 365.0
                row.append((1.0 + usd_rate) * float(fx_curve[last]) / float(fx_curve[first]) - 1.0)
                continue
            before = instrument_for_date(_sequence(instrument_timeline[key], "timeline"), first)
            after = instrument_for_date(_sequence(instrument_timeline[key], "timeline"), last)
            if before is None or after is None or before["symbol"] != after["symbol"]:
                # The exact replay performs a T+1 sell/buy around a proxy
                # transition.  Screening omits this one interval rather than
                # inventing a return across two unrelated price levels.
                row.append(0.0)
                continue
            symbol = str(before["symbol"])
            first_price = _price_at_or_before(_mapping(close_prices[symbol], "prices"), price_dates[symbol], first)
            last_price = _price_at_or_before(_mapping(close_prices[symbol], "prices"), price_dates[symbol], last)
            fx_change = float(fx_curve[last]) / float(fx_curve[first]) if currency_by_symbol[symbol] == "USD" else 1.0
            row.append(last_price / first_price * fx_change - 1.0)
        returns.append(row)
        elapsed_days.append(days)
    return returns, elapsed_days


def _price_at_or_before(prices: Mapping[object, object], dates: Sequence[object], target: date) -> float:
    index = bisect_right(dates, target) - 1
    if index < 0:
        raise PortfolioStrategyDataUnavailable(f"{target.isoformat()} 前缺少前复权价格")
    return float(prices[dates[index]])


def _dates(prepared: Mapping[str, object]) -> list[date]:
    return [item for item in _sequence(prepared["valuation_dates"], "valuation_dates") if isinstance(item, date)]


def _scheduled_decision_dates(
    prepared: Mapping[str, object], dates: Sequence[date], policy: RebalancePolicy
) -> set[date]:
    if policy.schedule == "buy_and_hold":
        return set()
    frequency = policy.calendar_frequency
    if frequency is None:
        frequency = "monthly" if policy.schedule == "monthly" else "quarterly"
    if frequency == "daily":
        return set(dates)
    # The existing core baseline makes a monthly decision on the last complete
    # cross-market score day, rather than the last date in the union calendar.
    # Static research does not consume score values, but reuses that established
    # common-calendar cadence so its monthly baseline remains directly comparable.
    regular_dates = [
        item
        for item in _sequence(prepared["regular_decision_dates"], "regular_decision_dates")
        if isinstance(item, date) and dates[0] <= item <= dates[-1]
    ]
    groups: dict[tuple[int, int] | tuple[int, int, int], date] = {}
    for item in regular_dates:
        if frequency == "monthly":
            key: tuple[int, int] | tuple[int, int, int] = (item.year, item.month)
        else:
            key = (item.year, (item.month - 1) // 3 + 1, 0)
        groups[key] = item
    return set(groups.values())


def _period_end_dates(prepared: Mapping[str, object], dates: Sequence[date], frequency: str) -> set[date]:
    return _scheduled_decision_dates(
        prepared, dates, _grid_policy("period_end", "period_end", calendar=frequency)
    )


def _causal_period_end_dates(prepared: Mapping[str, object], frequency: str) -> set[date]:
    """Calendar-known common-market period ends, independent of score availability.

    The last calendar group is omitted unless a later period confirms its
    boundary; truncating a research sample must not manufacture a month-end.
    """
    calendars = [set(days) for days in prepared["calendars_by_market"].values()]
    common = sorted(set.intersection(*calendars))
    if frequency == "daily":
        return set(_dates(prepared))
    def key(d):
        return (d.year, d.month if frequency == "monthly" else (d.month - 1) // 3)

    return {a for a, b in zip(common, common[1:], strict=False) if key(a) != key(b)}


def _run_static_replay(
    *,
    prepared: Mapping[str, object],
    allocation: Mapping[str, object],
    policy: RebalancePolicy,
    start: date,
    end: date,
    initial_capital: float,
    cost_pressure: bool = False,
    initial_build_at_start: bool = False,
    decision_nav_budget: bool = False,
    pressure_multiplier: float = 1.0,
) -> dict[str, object]:
    """Replay one fixed allocation with price-only rebalancing decisions."""

    if not math.isfinite(pressure_multiplier) or pressure_multiplier < 0:
        raise ValueError("成本压力倍数必须为非负有限数")
    components = [_mapping(item, "component") for item in _sequence(prepared["components"], "components")]
    logical_weights = {str(item["symbol"]): float(allocation[str(item["symbol"])]) for item in components}
    cash_total = float(allocation["cash_cny"]) + float(allocation["cash_usd"])
    cash_ratio = (
        {"CNY": float(allocation["cash_cny"]) / cash_total, "USD": float(allocation["cash_usd"]) / cash_total}
        if cash_total > EPSILON
        else {"CNY": 1.0, "USD": 0.0}
    )
    physical_symbols = [str(item) for item in _sequence(prepared["physical_symbols"], "physical_symbols")]
    market_by_symbol = _mapping(prepared["market_by_symbol"], "market_by_symbol")
    currency_by_symbol = _mapping(prepared["currency_by_symbol"], "currency_by_symbol")
    close_prices = _mapping(prepared["close_prices"], "close_prices")
    open_prices = _mapping(prepared["open_prices"], "open_prices")
    calendars_by_market = _mapping(prepared["calendars_by_market"], "calendars")
    instrument_timeline = _mapping(prepared["instrument_timeline"], "instrument_timeline")
    fx_curve = _mapping(prepared["fx_curve"], "fx_curve")
    rate_curves = _mapping(prepared["rate_curves"], "rate_curves")
    cost_model = _mapping(prepared["cost_model"], "cost_model")
    dates = [item for item in _dates(prepared) if start <= item <= end]
    if not dates:
        raise PortfolioStrategyDataUnavailable("研究区间没有可用估值日")
    is_full_history_start = start == _dates(prepared)[0]
    if decision_nav_budget:
        frequency = policy.calendar_frequency or ("monthly" if policy.schedule == "monthly" else "quarterly")
        scheduled = set() if policy.schedule == "buy_and_hold" else _causal_period_end_dates(prepared, frequency)
    else:
        scheduled = _scheduled_decision_dates(prepared, dates, policy)
    drift_dates = {
        frequency: (_causal_period_end_dates(prepared, frequency) if decision_nav_budget
                    else _period_end_dates(prepared, dates, frequency))
        for frequency in ("monthly", "quarterly")
    }
    positions = {symbol: Position() for symbol in physical_symbols}
    cash = {"CNY": initial_capital, "USD": 0.0}
    pending: dict[date, list[dict[str, object]]] = defaultdict(list)
    cash_resets: dict[date, tuple[dict[str, float], bool]] = {}
    last_close: dict[str, float] = {}
    previous_date: date | None = None
    previous_target_symbols: tuple[str, ...] | None = None
    equity_curve: list[dict[str, object]] = []
    trade_ledger: list[dict[str, object]] = []
    decisions: list[dict[str, object]] = []
    total_notional = 0.0
    total_cost = 0.0
    total_slippage = 0.0
    total_fx_cost = 0.0
    initial_notional = 0.0
    initial_cost = 0.0
    initial_build_recorded = False

    for current_date in dates:
        if previous_date is not None:
            elapsed = (current_date - previous_date).days
            for currency, curve in rate_curves.items():
                cash[str(currency)] *= 1.0 + float(_mapping(curve, "rate_curve")[current_date]) / 100.0 * elapsed / 365.0
        for symbol in physical_symbols:
            value = _mapping(close_prices[symbol], "close_prices").get(current_date)
            if value is not None:
                last_close[symbol] = float(value)

        for instruction in pending.pop(current_date, []):
            symbol = str(instruction["symbol"])
            price = _mapping(open_prices[symbol], "open_prices").get(current_date)
            if price is None or float(price) <= 0:
                raise PortfolioStrategyDataUnavailable(f"{symbol} 在 {current_date.isoformat()} 缺少前复权开盘成交价")
            currency = str(currency_by_symbol[symbol])
            fx = float(fx_curve[current_date]) if currency == "USD" else 1.0
            before_cash = dict(cash)
            nav_before = portfolio_nav(
                cash=cash,
                positions=positions,
                last_close=last_close,
                currency_by_symbol=currency_by_symbol,
                fx=fx_curve,
                current_date=current_date,
                reporting_currency="CNY",
            )
            trade = execute_target(
                symbol=symbol,
                target_weight=float(instruction["target_weight"]),
                # V9 freezes the budget at the decision close. The legacy
                # execution-date valuation remains only for compatibility.
                nav_before=float(instruction["decision_nav"]) if decision_nav_budget else nav_before,
                price=float(price),
                fx=fx,
                current_date=current_date,
                market=str(market_by_symbol[symbol]),
                currency=currency,
                positions=positions,
                cash=cash,
                cost_model=cost_model,
                funding_fx=float(fx_curve[current_date]) if decision_nav_budget else None,
            )
            notional_local = float(trade["notional_local_currency"])
            base_cost = float(trade["cost_reporting_currency"])
            total_notional += float(trade["notional_reporting_currency"])
            total_cost += base_cost
            additional_cost = 0.0
            if cost_pressure and notional_local > EPSILON:
                slippage_local = notional_local * 0.0005 * pressure_multiplier
                cash[currency] -= slippage_local
                additional_cost += slippage_local * fx
                total_slippage += slippage_local * fx
                side = str(trade["side"])
                asset_cash_delta = -notional_local - float(trade["cost_local_currency"]) if side == "buy" else notional_local - float(trade["cost_local_currency"])
                transferred_local = abs((cash[currency] + slippage_local) - before_cash[currency] - asset_cash_delta)
                if transferred_local > EPSILON:
                    fx_cost = transferred_local * fx * 0.001 * pressure_multiplier
                    _deduct_reporting_cost(cash, fx_cost, float(fx_curve[current_date]))
                    additional_cost += fx_cost
                    total_fx_cost += fx_cost
            trade["additional_cost_reporting_currency"] = additional_cost
            trade["cost_reporting_currency"] = base_cost + additional_cost
            trade["initial_build"] = bool(instruction.get("initial_build", False))
            trade["decision_nav"] = float(instruction["decision_nav"])
            if bool(trade["initial_build"]):
                initial_notional += float(trade["notional_reporting_currency"])
                initial_cost += base_cost + additional_cost
            trade_ledger.append(trade)
            total_cost += additional_cost
        if current_date in cash_resets:
            cash_ratio_reset, initial_cash_reset = cash_resets[current_date]
            before_cny = cash["CNY"]
            rebalance_cash_currencies(
                cash=cash,
                ratio=cash_ratio_reset,
                fx=float(fx_curve[current_date]),
                reporting_currency="CNY",
            )
            if cost_pressure:
                fx_cost = abs(cash["CNY"] - before_cny) * 0.001 * pressure_multiplier
                _deduct_reporting_cost(cash, fx_cost, float(fx_curve[current_date]))
                total_cost += fx_cost
                total_fx_cost += fx_cost
                if initial_cash_reset:
                    initial_cost += fx_cost

        nav = portfolio_nav(
            cash=cash,
            positions=positions,
            last_close=last_close,
            currency_by_symbol=currency_by_symbol,
            fx=fx_curve,
            current_date=current_date,
            reporting_currency="CNY",
        )
        weights = portfolio_weights(
            cash=cash,
            positions=positions,
            last_close=last_close,
            currency_by_symbol=currency_by_symbol,
            fx=fx_curve,
            current_date=current_date,
            reporting_currency="CNY",
            nav=nav,
        )
        equity_curve.append({"trade_date": current_date.isoformat(), "nav": nav, "weights": weights})
        physical_targets = physical_target_weights(
            logical_target_weights=logical_weights,
            instrument_timeline=instrument_timeline,
            decision_date=current_date,
        )
        # Compare the active physical target set only.  In particular, a
        # zero-weight logical allocation must not turn an unrelated proxy
        # handover into a rebalance.  Held proxy exits are added separately
        # below when a genuine handover changes the active set.
        target_symbols = tuple(sorted(symbol for symbol, weight in physical_targets.items() if weight > EPSILON))
        proxy_switch = previous_target_symbols is not None and target_symbols != previous_target_symbols
        drift_score, drift, relative_drift = _drift_trigger_score(
            weights, physical_targets, allocation, policy=policy,
        )
        has_pending = bool(pending)
        scheduled_now = current_date in scheduled
        should_rebalance = proxy_switch
        mode = policy.trigger_mode
        if mode is None:
            mode = "calendar" if policy.schedule in {"monthly", "quarterly"} else ("drift" if policy.schedule == "drift" else "or")
        drift_frequency = policy.drift_check_frequency
        drift_due = drift_frequency is None or drift_frequency == "daily" or current_date in drift_dates[drift_frequency]
        drift_triggered = drift_due and drift_score >= 1.0
        if mode == "calendar":
            # Match the established monthly portfolio replay: wait for the
            # first period-end decision, then execute at the next local open.
            # Standalone validation/final segments have no inherited holdings,
            # so establish the selected static allocation on their first day.
            should_rebalance = should_rebalance or scheduled_now or (
                not is_full_history_start and current_date == dates[0]
            )
        elif policy.schedule == "buy_and_hold":
            should_rebalance = should_rebalance or current_date == dates[0]
        elif mode == "drift":
            should_rebalance = should_rebalance or (
                current_date == dates[0] or (not has_pending and drift_triggered)
            )
        elif mode == "or":
            should_rebalance = should_rebalance or scheduled_now or (not has_pending and drift_triggered)
        # V6 compares policies with the same first-day decision / T+1 build.
        # The default preserves all production-compatible V3/V4/V5 callers.
        should_rebalance = should_rebalance or (initial_build_at_start and current_date == dates[0])
        if should_rebalance:
            initial_build = not initial_build_recorded
            execution_dates: list[date] = []
            # The shared core interface puts an obsolete proxy's full exit
            # before active targets.  This keeps the static research replay
            # aligned with production while making proxy handovers fundable and
            # auditable.
            all_targets = target_weights_with_held_exits(
                target_weights=physical_targets,
                positions=positions,
            )
            for symbol, target_weight in all_targets.items():
                if target_weight <= EPSILON and positions[symbol].shares <= EPSILON:
                    continue
                execution_date = next_local_open(
                    dates=_sequence(calendars_by_market[str(market_by_symbol[symbol])], "calendar"), after=current_date
                )
                if execution_date is not None:
                    pending[execution_date].append(
                        {"symbol": symbol, "target_weight": target_weight, "initial_build": initial_build,
                         "decision_nav": nav, "decision_date": current_date.isoformat()}
                    )
                    execution_dates.append(execution_date)
            if initial_build_at_start and not execution_dates and not target_symbols:
                # An all-cash portfolio still needs to reset its currency mix.
                execution_date = next((day for day in dates if day > current_date), None)
                if execution_date is not None:
                    execution_dates.append(execution_date)
            if execution_dates:
                cash_resets[max(execution_dates)] = (cash_ratio, initial_build)
                decisions.append(
                    {
                        "decision_date": current_date.isoformat(),
                        "reason": "proxy_switch" if proxy_switch else ("drift" if drift_score >= 1.0 else "scheduled"),
                        "execution_dates": sorted({item.isoformat() for item in execution_dates}),
                        "maximum_weight_drift": drift,
                        "relative_weight_drift": relative_drift,
                        "initial_build": initial_build,
                    }
                )
                initial_build_recorded = initial_build_recorded or initial_build
        previous_target_symbols = target_symbols
        previous_date = current_date

    summary = _static_summary(
        equity_curve=equity_curve,
        initial_capital=initial_capital,
        total_cost=total_cost,
        total_notional=total_notional,
        trade_ledger=trade_ledger,
        risk_free_curve=_mapping(rate_curves["CNY"], "cny_rate_curve"),
        initial_notional=initial_notional,
        initial_cost=initial_cost,
    )
    return {
        "summary": summary,
        "rebalance_count": len(decisions),
        "trade_ledger": trade_ledger,
        "decisions": decisions,
        "equity_curve": equity_curve,
        "cost_pressure": cost_pressure,
        "execution_semantics": "decision_nav_budget_next_local_open_v1" if decision_nav_budget else "legacy_execution_day_close_nav",
        "pressure_multiplier": pressure_multiplier if cost_pressure else 0.0,
        "pressure_cost_breakdown": {"slippage_reporting_currency": total_slippage, "fx_reporting_currency": total_fx_cost},
    }


def _maximum_weight_drift(
    current_weights: Mapping[str, object],
    physical_targets: Mapping[str, float],
    allocation: Mapping[str, object],
    *,
    policy: RebalancePolicy | None = None,
) -> float:
    targets = {**physical_targets, "cash_cny": float(allocation["cash_cny"]), "cash_usd": float(allocation["cash_usd"])}
    core_drift = max(abs(float(current_weights.get(key, 0.0)) - target) for key, target in targets.items())
    if policy is None or policy.drift_basis == "core_sleeve":
        return core_drift
    if policy.drift_basis != "whole_investable_assets" or policy.drift_scaling != "fixed_core_weight":
        raise PortfolioStrategyConfigurationError("静态再平衡偏离口径无效")
    if policy.fixed_core_weight is None or not 0 < policy.fixed_core_weight <= 1:
        raise PortfolioStrategyConfigurationError("全资产偏离口径缺少有效的核心仓位比例")
    return core_drift * policy.fixed_core_weight


def _drift_trigger_score(
    current_weights: Mapping[str, object],
    physical_targets: Mapping[str, float],
    allocation: Mapping[str, object],
    *,
    policy: RebalancePolicy,
) -> tuple[float, float, float]:
    """Return trigger score, absolute gap and relative gap for one decision.

    The absolute component uses the Excel-visible whole-investable-assets
    denominator when requested.  The relative component is the leaf's gap as
    a share of its own target; multiplying both numerator and denominator by
    the fixed core share cancels out.  A trigger happens when the larger
    enabled score reaches one.  Historical policies only set ``tolerance``
    and therefore retain their old absolute-only behaviour.
    """

    targets = {
        **physical_targets,
        "cash_cny": float(allocation["cash_cny"]),
        "cash_usd": float(allocation["cash_usd"]),
    }
    core_gaps = [abs(float(current_weights.get(key, 0.0)) - target) for key, target in targets.items()]
    core_absolute = max(core_gaps, default=0.0)
    absolute = _maximum_weight_drift(current_weights, physical_targets, allocation, policy=policy)
    relative = max(
        (gap / target for gap, target in zip(core_gaps, targets.values(), strict=True) if target > EPSILON),
        default=0.0,
    )
    absolute_tolerance = policy.absolute_tolerance
    if absolute_tolerance is None:
        absolute_tolerance = policy.tolerance
    scores = []
    if absolute_tolerance is not None:
        scores.append(absolute / absolute_tolerance)
    if policy.relative_tolerance is not None:
        scores.append(relative / policy.relative_tolerance)
    return (max(scores, default=0.0), absolute, relative)


def _static_summary(
    *,
    equity_curve: Sequence[Mapping[str, object]],
    initial_capital: float,
    total_cost: float,
    total_notional: float,
    trade_ledger: Sequence[Mapping[str, object]],
    risk_free_curve: Mapping[object, object],
    initial_notional: float | None = None,
    initial_cost: float | None = None,
) -> dict[str, float | int | None]:
    """Summarize a static replay through the shared NAV metrics core."""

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
        float(_mapping(item["weights"], "weights").get("cash_cny", 0.0))
        + float(_mapping(item["weights"], "weights").get("cash_usd", 0.0))
        for item in equity_curve
    ]
    nonzero_trades = [
        item for item in trade_ledger if float(item.get("notional_reporting_currency") or 0.0) > EPSILON
    ]
    derived_initial_notional = sum(
        float(item.get("notional_reporting_currency") or 0.0) for item in nonzero_trades if bool(item.get("initial_build"))
    )
    derived_initial_cost = sum(
        float(item.get("cost_reporting_currency") or 0.0) for item in nonzero_trades if bool(item.get("initial_build"))
    )
    initial_notional_value = derived_initial_notional if initial_notional is None else initial_notional
    initial_cost_value = derived_initial_cost if initial_cost is None else initial_cost
    subsequent_notional = max(0.0, total_notional - initial_notional_value)
    subsequent_cost = max(0.0, total_cost - initial_cost_value)
    elapsed_years = max(
        (date.fromisoformat(str(equity_curve[-1]["trade_date"])) - date.fromisoformat(str(equity_curve[0]["trade_date"]))).days / 365.0,
        EPSILON,
    )
    turnover_at_decision_nav = sum(
        float(item.get("notional_reporting_currency") or 0.0) / float(item["decision_nav"])
        for item in nonzero_trades
        if not bool(item.get("initial_build")) and float(item.get("decision_nav") or 0.0) > EPSILON
    )
    return {
        "cumulative_return": metrics.cumulative_return,
        "annualized_return": metrics.annualized_return,
        "max_drawdown": metrics.max_drawdown,
        "max_drawdown_peak_date": metrics.peak_date,
        "max_drawdown_trough_date": metrics.trough_date,
        "calmar": metrics.return_drawdown_ratio,
        "return_drawdown_ratio": metrics.return_drawdown_ratio,
        "sharpe_ratio": metrics.sharpe_ratio,
        "turnover": total_notional / initial_capital,
        "turnover_initial_build": initial_notional_value / initial_capital,
        "turnover_subsequent": subsequent_notional / initial_capital,
        "annualized_turnover_subsequent": turnover_at_decision_nav / elapsed_years,
        "total_transaction_cost": total_cost,
        "transaction_cost_initial_build": initial_cost_value,
        "transaction_cost_subsequent": subsequent_cost,
        "cost_to_initial_capital": total_cost / initial_capital,
        "trade_count": len(nonzero_trades),
        "trade_count_initial_build": sum(1 for item in nonzero_trades if bool(item.get("initial_build"))),
        "trade_count_subsequent": sum(1 for item in nonzero_trades if not bool(item.get("initial_build"))),
        "average_cash_weight": sum(cash_weights) / len(cash_weights),
        "ending_nav": float(equity_curve[-1]["nav"]),
    }


def _deduct_reporting_cost(cash: dict[str, float], cost_cny: float, fx: float) -> None:
    if cash["CNY"] >= cost_cny:
        cash["CNY"] -= cost_cny
        return
    remainder = cost_cny - cash["CNY"]
    cash["CNY"] = 0.0
    cash["USD"] -= remainder / fx


def _candidate_record(
    *, allocation: Mapping[str, object], policy: RebalancePolicy, replay: Mapping[str, object], baseline: Mapping[str, float]
) -> dict[str, object]:
    return {
        "candidate_id": _allocation_id(allocation, policy),
        "allocation": {key: float(value) for key, value in allocation.items()},
        "policy": policy.as_dict(),
        "summary": replay["summary"],
        "rebalance_count": replay["rebalance_count"],
        "distance_from_baseline": _allocation_distance(allocation, baseline),
    }


def _with_segment_replay(
    record: Mapping[str, object], replay: Mapping[str, object], *, baseline: Mapping[str, float]
) -> dict[str, object]:
    return _candidate_record(
        allocation=_mapping(record["allocation"], "allocation"),
        policy=_policy_from_record(record),
        replay=replay,
        baseline=baseline,
    )


def _development_sort_key(record: Mapping[str, object]) -> tuple[float, float, float, float, float]:
    summary = _mapping(record["summary"], "summary")
    return (
        -_sharpe(record),
        -float(summary.get("annualized_return") or -math.inf),
        abs(float(summary.get("max_drawdown") or -math.inf)),
        float(summary.get("turnover") or math.inf),
        float(record["distance_from_baseline"]),
    )


def _winner_sort_key(record: Mapping[str, object], baseline: Mapping[str, object]) -> tuple[float, float, float]:
    summary = _mapping(record["summary"], "summary")
    return (-_sharpe(record), float(summary.get("turnover") or math.inf), float(record["distance_from_baseline"]))


def _sharpe(record: Mapping[str, object]) -> float:
    summary = _mapping(record.get("summary"), "summary")
    return float(summary.get("sharpe_ratio")) if summary.get("sharpe_ratio") is not None else float("-inf")


def _sharpe_from_replay(replay: Mapping[str, object]) -> float:
    return _sharpe({"summary": replay["summary"]})


def _meets_winner_constraints(candidate: Mapping[str, object], baseline: Mapping[str, object]) -> bool:
    candidate_return = candidate.get("annualized_return")
    baseline_return = baseline.get("annualized_return")
    candidate_drawdown = candidate.get("max_drawdown")
    baseline_drawdown = baseline.get("max_drawdown")
    if None in {candidate_return, baseline_return, candidate_drawdown, baseline_drawdown}:
        return False
    return bool(
        float(candidate_return) >= float(baseline_return) - RETURN_TOLERANCE
        and float(candidate_drawdown) >= float(baseline_drawdown) - MAX_DRAWDOWN_TOLERANCE
    )


def _is_pareto_dominated(candidate: Mapping[str, object], baseline: Mapping[str, object]) -> bool:
    candidate_return = candidate.get("annualized_return")
    baseline_return = baseline.get("annualized_return")
    candidate_drawdown = candidate.get("max_drawdown")
    baseline_drawdown = baseline.get("max_drawdown")
    if None in {candidate_return, baseline_return, candidate_drawdown, baseline_drawdown}:
        return True
    no_better_return = float(candidate_return) <= float(baseline_return) + EPSILON
    no_better_drawdown = float(candidate_drawdown) <= float(baseline_drawdown) + EPSILON
    strictly_worse = float(candidate_return) < float(baseline_return) - EPSILON or float(candidate_drawdown) < float(baseline_drawdown) - EPSILON
    return no_better_return and no_better_drawdown and strictly_worse


def _unique_allocations(records: Sequence[Mapping[str, object]], limit: int) -> list[dict[str, float]]:
    result: list[dict[str, float]] = []
    seen: set[str] = set()
    for record in records:
        allocation = _mapping(record["allocation"], "allocation")
        key = _allocation_key(allocation)
        if key in seen:
            continue
        seen.add(key)
        result.append({item: float(value) for item, value in allocation.items()})
        if len(result) == limit:
            break
    return result


def _policy_from_record(record: Mapping[str, object]) -> RebalancePolicy:
    policy = _mapping(record["policy"], "policy")
    return RebalancePolicy(
        policy_id=str(policy["policy_id"]),
        label=str(policy["label"]),
        schedule=str(policy["schedule"]),
        tolerance=float(policy["tolerance"]) if policy.get("tolerance") is not None else None,
        absolute_tolerance=(float(policy["absolute_tolerance"]) if policy.get("absolute_tolerance") is not None else None),
        relative_tolerance=(float(policy["relative_tolerance"]) if policy.get("relative_tolerance") is not None else None),
        calendar_frequency=str(policy["calendar_frequency"]) if policy.get("calendar_frequency") else None,
        drift_check_frequency=str(policy["drift_check_frequency"]) if policy.get("drift_check_frequency") else None,
        trigger_mode=str(policy["trigger_mode"]) if policy.get("trigger_mode") else None,
        drift_basis=str(policy.get("drift_basis", "core_sleeve")),
        drift_scaling=str(policy.get("drift_scaling", "none")),
        fixed_core_weight=float(policy["fixed_core_weight"]) if policy.get("fixed_core_weight") is not None else None,
    )


def _allocation_distance(allocation: Mapping[str, object], baseline: Mapping[str, float]) -> float:
    return sum(abs(float(allocation[key]) - baseline[key]) for key in baseline)


def _allocation_key(allocation: Mapping[str, object]) -> str:
    return "|".join(f"{key}={float(allocation[key]):.6f}" for key in sorted(allocation))


def _allocation_id(allocation: Mapping[str, object], policy: RebalancePolicy) -> str:
    payload = f"{policy.policy_id}|{_allocation_key(allocation)}"
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def _config_hash(config: Mapping[str, object]) -> str:
    encoded = json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def _ablation_reports(
    *,
    prepared: Mapping[str, object],
    baseline: Mapping[str, float],
    universe: Mapping[str, object],
    segment: tuple[date, date],
    initial_capital: float,
) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    currency_by_key = _mapping(universe["currency_by_key"], "currency_by_key")
    for symbol in _sequence(universe["assets"], "assets"):
        weight = baseline[str(symbol)]
        candidate = dict(baseline)
        candidate[str(symbol)] = 0.0
        candidate["cash_cny" if currency_by_key[str(symbol)] == "CNY" else "cash_usd"] += weight
        if not _allocation_is_valid(candidate, universe):
            continue
        result.append(
            {
                "removed_asset": symbol,
                "allocation": candidate,
                "replay": _run_static_replay(
                    prepared=prepared,
                    allocation=candidate,
                    policy=BASELINE_MONTHLY_POLICY,
                    start=segment[0],
                    end=segment[1],
                    initial_capital=initial_capital,
                ),
            }
        )
    return result


def build_static_allocation_v4_report(
    *,
    config: Mapping[str, object],
    score_frame: pd.DataFrame,
    bars: pd.DataFrame,
    calendars: Mapping[str, pd.DataFrame],
    macro_frame: pd.DataFrame,
    market_data_revision_id: str | None,
    initial_capital: float = 1_000_000.0,
    legacy_research: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Run V4's exhaustive two-step neighbourhood search.

    V4 is intentionally a historical comparison exercise.  It does not fit a
    model, select a production replacement, or write anything outside of the
    caller's report files.  Every allocation-policy pair is replayed through
    the same daily execution path; only the smaller, explicitly defined review
    set is replayed again by structural period and under stressed costs.
    """

    validate_portfolio_strategies_config(config)
    strategy = _mapping(_mapping(config.get("strategies"), "strategies").get("core_cny_multi_asset"), "core")
    prepared = prepare_portfolio_inputs(
        strategy=strategy,
        config=config,
        score_frame=score_frame,
        bars=bars,
        calendars=calendars,
        macro_frame=macro_frame,
        use_historical_proxies=True,
    )
    dates = _dates(prepared)
    if len(dates) < 2:
        raise PortfolioStrategyDataUnavailable("静态配置 V4 需要至少两个共同估值日")
    universe = _research_universe(prepared)
    baseline = _baseline_allocation(prepared)
    if not _allocation_is_valid(baseline, universe):
        raise PortfolioStrategyConfigurationError("current core allocation violates static research constraints")

    full_start, full_end = dates[0], dates[-1]
    variants = _v4_baseline_neighbourhood(baseline=baseline, universe=universe, depth=V4_NEIGHBOUR_DEPTH)
    full_records: list[dict[str, object]] = []
    for variant in variants:
        allocation = _mapping(variant["allocation"], "v4_variant.allocation")
        for policy in REBALANCE_POLICIES:
            replay = _run_static_replay(
                prepared=prepared,
                allocation=allocation,
                policy=policy,
                start=full_start,
                end=full_end,
                initial_capital=initial_capital,
            )
            record = _candidate_record(allocation=allocation, policy=policy, replay=replay, baseline=baseline)
            record.update(
                {
                    "source": "baseline_neighbourhood",
                    "variant_depth": int(variant["depth"]),
                    "variant_history": [dict(item) for item in _sequence(variant["history"], "v4_variant.history")],
                }
            )
            full_records.append(record)

    baseline_record = _v4_find_record(
        full_records,
        allocation=baseline,
        policy=BASELINE_MONTHLY_POLICY,
    )
    monthly_regression = _v4_monthly_public_regression(
        prepared=prepared,
        allocation=baseline,
        replay_record=baseline_record,
        start=full_start,
        end=full_end,
        initial_capital=initial_capital,
    )
    frontiers = _v4_frontiers(records=full_records, baseline=baseline_record)
    review_records = _v4_review_records(
        full_records=full_records,
        frontiers=frontiers,
        baseline=baseline_record,
    )
    named_references = _v4_named_references(
        prepared=prepared,
        baseline=baseline,
        universe=universe,
        full_records=full_records,
        start=full_start,
        end=full_end,
        initial_capital=initial_capital,
    )
    review_records = _v4_merge_review_records(
        records=review_records,
        named_references=named_references,
    )
    segments = _v4_structural_windows(dates=dates, prepared=prepared)
    calendar_years = _v4_complete_calendar_year_windows(dates=dates)
    baseline_segments = _v4_window_replays(
        prepared=prepared,
        allocation=baseline,
        policy=BASELINE_MONTHLY_POLICY,
        windows=segments,
        initial_capital=initial_capital,
    )
    baseline_years = _v4_window_replays(
        prepared=prepared,
        allocation=baseline,
        policy=BASELINE_MONTHLY_POLICY,
        windows=calendar_years,
        initial_capital=initial_capital,
    )
    baseline_pressure = _run_static_replay(
        prepared=prepared,
        allocation=baseline,
        policy=BASELINE_MONTHLY_POLICY,
        start=full_start,
        end=full_end,
        initial_capital=initial_capital,
        cost_pressure=True,
    )
    review = [
        _v4_review_outcome(
            prepared=prepared,
            record=record,
            official_baseline=baseline_record,
            baseline_segments=baseline_segments,
            baseline_years=baseline_years,
            baseline_pressure=baseline_pressure,
            segments=segments,
            calendar_years=calendar_years,
            initial_capital=initial_capital,
        )
        for record in review_records
    ]
    asset_ablations = _v4_asset_ablations(
        prepared=prepared,
        baseline=baseline,
        baseline_record=baseline_record,
        universe=universe,
        start=full_start,
        end=full_end,
        initial_capital=initial_capital,
    )
    rebalance_attribution = [
        _v4_compact_record(record)
        for record in full_records
        if _allocation_key(_mapping(record["allocation"], "allocation")) == _allocation_key(baseline)
    ]
    rebalance_attribution.sort(key=lambda item: str(_mapping(item["policy"], "policy")["policy_id"]))
    robust_candidates = [item for item in review if item["status"] == "robust_candidate"]

    return {
        "research_version": "V4",
        "config_hash": _config_hash(config),
        "decision": "observation_candidates" if robust_candidates else "keep_baseline",
        "conclusion": (
            "发现通过全样本、分段、年度、压力成本与真实 ETF 复核的观察候选；不自动替换正式组合。"
            if robust_candidates
            else "基准邻域中存在历史领先者，但没有候选同时通过预先设定的稳健性复核；当前基准仍是首选。"
        ),
        "writes_database": False,
        "writes_configuration": False,
        "sample": {
            "start": full_start,
            "end": full_end,
            "valuation_days": len(dates),
            "market_data_revision_id": market_data_revision_id,
            "proxy_timeline": prepared["proxy_timeline"],
        },
        "constraints": {
            "minimum_cny_weight": REQUIRED_CURRENCY_WEIGHT,
            "minimum_usd_weight": REQUIRED_CURRENCY_WEIGHT,
            "minimum_risk_weight": MINIMUM_RISK_WEIGHT,
            "maximum_risk_weight": MAXIMUM_RISK_WEIGHT,
            "long_only": True,
            "leverage": False,
        },
        "method": {
            "search": "以当前正式多元分散组合为第 0 层，精确枚举两层相邻变体；每层可转移 5 个百分点，或删除一项持仓并将全部权重转入另一资金桶。",
            "neighbour_depth": V4_NEIGHBOUR_DEPTH,
            "allocation_count": len(variants),
            "allocation_policy_pair_count": len(full_records),
            "weight_step": COARSE_GRID_WEIGHT,
            "rebalance_policies": [policy.as_dict() for policy in REBALANCE_POLICIES],
            "cost_model": _research_cost_model_description(config),
            "execution_contract": "前复权价格、本地交易日、T+1 开盘、代理合并、双币现金计息；所有分段均独立以初始资金建仓。",
            "full_sample_use": "用于并列全景和历史领先者筛选，不把单一全样本冠军表述为正式最优策略。",
        },
        "official_baseline": _v4_compact_record(baseline_record),
        "cost_assumptions": dict(_mapping(config.get("cost_model"), "cost_model")),
        "monthly_public_regression": monthly_regression,
        "full_sample": {"records": full_records, "frontiers": frontiers},
        "review": review,
        "named_references": named_references,
        "asset_ablations": asset_ablations,
        "rebalance_attribution": rebalance_attribution,
        "legacy_research": dict(legacy_research or {}),
        "status_counts": {
            status: sum(item["status"] == status for item in review)
            for status in ("robust_candidate", "historical_leader", "baseline_preferred")
        },
    }


def _v4_baseline_neighbourhood(
    *, baseline: Mapping[str, float], universe: Mapping[str, object], depth: int
) -> list[dict[str, object]]:
    """Enumerate a reproducible, legal local allocation graph around baseline."""

    root = {key: float(value) for key, value in baseline.items()}
    seen: dict[str, dict[str, object]] = {
        _allocation_key(root): {"allocation": root, "depth": 0, "history": []}
    }
    frontier = [seen[_allocation_key(root)]]
    for level in range(1, depth + 1):
        next_frontier: list[dict[str, object]] = []
        for parent in frontier:
            allocation = _mapping(parent["allocation"], "v4_parent.allocation")
            history = [dict(item) for item in _sequence(parent["history"], "v4_parent.history")]
            for candidate, action in _v4_one_step_neighbours(allocation=allocation, universe=universe):
                key = _allocation_key(candidate)
                if key in seen:
                    continue
                record = {"allocation": candidate, "depth": level, "history": [*history, action]}
                seen[key] = record
                next_frontier.append(record)
        frontier = next_frontier
    return [seen[key] for key in sorted(seen)]


def _v4_one_step_neighbours(
    *, allocation: Mapping[str, object], universe: Mapping[str, object]
) -> list[tuple[dict[str, float], dict[str, object]]]:
    keys = tuple(str(item) for item in _sequence(universe["keys"], "universe.keys"))
    result: dict[str, tuple[dict[str, float], dict[str, object]]] = {}
    for source in keys:
        if float(allocation[source]) + EPSILON < COARSE_GRID_WEIGHT:
            continue
        for destination in keys:
            if source == destination:
                continue
            candidate = {key: float(value) for key, value in allocation.items()}
            candidate[source] -= COARSE_GRID_WEIGHT
            candidate[destination] += COARSE_GRID_WEIGHT
            _v4_normalize_small_weights(candidate)
            if _allocation_is_valid(candidate, universe):
                action = {
                    "kind": "shift_5pct",
                    "source": source,
                    "destination": destination,
                    "weight": COARSE_GRID_WEIGHT,
                }
                result.setdefault(_allocation_key(candidate), (candidate, action))
    # A full transfer represents deleting a *holding*.  Cash is a funding
    # bucket, not a candidate security, so cash-to-cash full moves would make
    # the neighbourhood materially wider than the V4 protocol specifies.
    for raw_source in _sequence(universe["assets"], "universe.assets"):
        source = str(raw_source)
        weight = float(allocation[source])
        if weight <= EPSILON:
            continue
        for destination in keys:
            if source == destination:
                continue
            candidate = {key: float(value) for key, value in allocation.items()}
            candidate[source] = 0.0
            candidate[destination] += weight
            _v4_normalize_small_weights(candidate)
            if _allocation_is_valid(candidate, universe):
                action = {
                    "kind": "delete_and_transfer",
                    "source": source,
                    "destination": destination,
                    "weight": weight,
                    "is_asset_replacement": source in _sequence(universe["assets"], "universe.assets")
                    and destination in _sequence(universe["assets"], "universe.assets"),
                }
                result.setdefault(_allocation_key(candidate), (candidate, action))
    return [result[key] for key in sorted(result)]


def _v4_normalize_small_weights(allocation: dict[str, float]) -> None:
    for key, value in allocation.items():
        if abs(value) < EPSILON:
            allocation[key] = 0.0


def _v4_find_record(
    records: Sequence[Mapping[str, object]], *, allocation: Mapping[str, float], policy: RebalancePolicy
) -> dict[str, object]:
    candidate_id = _allocation_id(allocation, policy)
    for record in records:
        if str(record["candidate_id"]) == candidate_id:
            return dict(record)
    raise PortfolioStrategyDataUnavailable(f"V4 full sample is missing {candidate_id}")


def _v4_monthly_public_regression(
    *,
    prepared: Mapping[str, object],
    allocation: Mapping[str, float],
    replay_record: Mapping[str, object],
    start: date,
    end: date,
    initial_capital: float,
) -> dict[str, object]:
    """Record a run-time public-interface regression for the official baseline."""

    cash_total = float(allocation["cash_cny"]) + float(allocation["cash_usd"])
    public_replay = run_portfolio_candidate(
        prepared=prepared,
        candidate_id="static_v4_baseline_public_regression",
        candidate={"label": "static V4 monthly regression", "rule": "fixed_weights"},
        fixed_weights={key: value for key, value in allocation.items() if not key.startswith("cash_")},
        cash_ratio={
            "CNY": float(allocation["cash_cny"]) / cash_total,
            "USD": float(allocation["cash_usd"]) / cash_total,
        },
        initial_capital=initial_capital,
    )
    expected = _mapping(replay_record["summary"], "v4_baseline_summary")
    actual = _mapping(public_replay["summary"], "v4_public_summary")
    metric_names = ("ending_nav", "turnover", "total_transaction_cost", "annualized_return", "max_drawdown", "sharpe_ratio")
    differences = {
        name: float(actual[name]) - float(expected[name])
        for name in metric_names
        if actual.get(name) is not None and expected.get(name) is not None
    }
    return {
        "public_interface": "run_portfolio_candidate",
        "policy_id": BASELINE_MONTHLY_POLICY.policy_id,
        "period": {"start": start, "end": end},
        "passed": all(math.isclose(value, 0.0, abs_tol=1e-8) for value in differences.values()),
        "differences": differences,
    }


def _v4_frontiers(
    *, records: Sequence[Mapping[str, object]], baseline: Mapping[str, object]
) -> dict[str, list[dict[str, object]]]:
    sharpe_frontier = sorted(records, key=_development_sort_key)[:V4_FRONTIER_LIMIT]
    return_drawdown_frontier = _v4_return_drawdown_pareto_front(records)[:V4_FRONTIER_LIMIT]
    baseline_summary = _mapping(baseline["summary"], "v4_baseline.summary")
    low_cost_pool = [
        record
        for record in records
        if _meets_winner_constraints(_mapping(record["summary"], "summary"), baseline_summary)
    ]
    low_cost_frontier = sorted(
        low_cost_pool,
        key=lambda record: (
            float(_mapping(record["summary"], "summary").get("turnover_subsequent") or math.inf),
            float(_mapping(record["summary"], "summary").get("transaction_cost_subsequent") or math.inf),
            -float(_mapping(record["summary"], "summary").get("annualized_return") or -math.inf),
            -_sharpe(record),
            float(record["distance_from_baseline"]),
        ),
    )[:V4_FRONTIER_LIMIT]
    return {
        "net_sharpe": [_v4_compact_record(item) for item in sharpe_frontier],
        "return_drawdown_pareto": [_v4_compact_record(item) for item in return_drawdown_frontier],
        "low_turnover_cost": [_v4_compact_record(item) for item in low_cost_frontier],
    }


def _v4_return_drawdown_pareto_front(records: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """Return the return/max-drawdown frontier in O(n log n), without turnover."""

    valid = [
        record
        for record in records
        if _mapping(record["summary"], "summary").get("annualized_return") is not None
        and _mapping(record["summary"], "summary").get("max_drawdown") is not None
    ]
    valid.sort(
        key=lambda record: (
            -float(_mapping(record["summary"], "summary")["annualized_return"]),
            -float(_mapping(record["summary"], "summary")["max_drawdown"]),
            -_sharpe(record),
            str(record["candidate_id"]),
        )
    )
    frontier: list[Mapping[str, object]] = []
    best_drawdown = float("-inf")
    for record in valid:
        drawdown = float(_mapping(record["summary"], "summary")["max_drawdown"])
        if drawdown > best_drawdown + EPSILON:
            frontier.append(record)
            best_drawdown = drawdown
    return frontier


def _v4_review_records(
    *,
    full_records: Sequence[Mapping[str, object]],
    frontiers: Mapping[str, Sequence[Mapping[str, object]]],
    baseline: Mapping[str, object],
) -> list[dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    by_id = {str(item["candidate_id"]): dict(item) for item in full_records}
    for frontier in frontiers.values():
        for compact in frontier:
            candidate_id = str(compact["candidate_id"])
            result[candidate_id] = by_id[candidate_id]
    baseline_summary = _mapping(baseline["summary"], "baseline.summary")
    qualifying = [
        item
        for item in full_records
        if _v4_full_sample_qualifies(_mapping(item["summary"], "summary"), baseline_summary)
        and str(item["candidate_id"]) != str(baseline["candidate_id"])
    ]
    for record in sorted(
        qualifying,
        key=lambda item: (float(item["distance_from_baseline"]), _development_sort_key(item)),
    )[:V4_NEAR_BASELINE_LIMIT]:
        result[str(record["candidate_id"])] = dict(record)
    result[str(baseline["candidate_id"])] = dict(baseline)
    return [result[key] for key in sorted(result)]


def _v4_named_references(
    *,
    prepared: Mapping[str, object],
    baseline: Mapping[str, float],
    universe: Mapping[str, object],
    full_records: Sequence[Mapping[str, object]],
    start: date,
    end: date,
    initial_capital: float,
) -> list[dict[str, object]]:
    """Replay explicitly named historical references without mixing their origin."""

    references: list[dict[str, object]] = [
        {
            "reference_id": "current_baseline",
            "label": "当前多元分散组合（按月）",
            "source": "formal_baseline",
            "description": "当前正式核心仓位；是 V4 的唯一官方比较基准。",
            "allocation": dict(baseline),
            "policy": BASELINE_MONTHLY_POLICY,
        }
    ]
    for scenario in _dividend_structure_scenarios(baseline=baseline, universe=universe):
        references.append(
            {
                "reference_id": f"dividend_{scenario['scenario_id']}",
                "label": f"红利结构：{scenario['label']}（按月）",
                "source": "legacy_dividend_structure",
                "description": str(scenario["description"]),
                "allocation": _mapping(scenario["allocation"], "dividend.allocation"),
                "policy": BASELINE_MONTHLY_POLICY,
            }
        )
    f90 = {key: 0.0 for key in _sequence(universe["keys"], "universe.keys")}
    f90.update(
        {
            "VOO": 0.025,
            "QQQ": 0.175,
            DIVIDEND_LOW_VOL_SYMBOL: 0.15,
            DIVIDEND_QUALITY_SYMBOL: 0.15,
            "518880": 0.20,
            "cash_cny": 0.30,
        }
    )
    if not _allocation_is_valid(f90, universe):
        raise PortfolioStrategyConfigurationError("f90c5178 参考配置不再满足 V4 静态约束")
    references.append(
        {
            "reference_id": "f90c5178",
            "label": "f90c5178（旧 V3 历史候选）",
            "source": "legacy_v3_reference",
            "description": "旧 V3 记录的 QQQ/红利/黄金偏高配置，仅作历史参考，不是 V4 搜索起点。",
            "allocation": f90,
            "policy": next(item for item in REBALANCE_POLICIES if item.policy_id == "quarterly_or_drift_1pct"),
        }
    )
    by_id = {str(item["candidate_id"]): dict(item) for item in full_records}
    result: list[dict[str, object]] = []
    for reference in references:
        allocation = _mapping(reference["allocation"], "named_reference.allocation")
        policy = reference["policy"]
        if not isinstance(policy, RebalancePolicy):
            raise PortfolioStrategyConfigurationError("named reference policy must be a RebalancePolicy")
        candidate_id = _allocation_id(allocation, policy)
        record = by_id.get(candidate_id)
        if record is None:
            replay = _run_static_replay(
                prepared=prepared,
                allocation=allocation,
                policy=policy,
                start=start,
                end=end,
                initial_capital=initial_capital,
            )
            record = _candidate_record(allocation=allocation, policy=policy, replay=replay, baseline=baseline)
            record["source"] = str(reference["source"])
            record["variant_depth"] = None
            record["variant_history"] = []
        result.append(
            {
                "reference_id": str(reference["reference_id"]),
                "label": str(reference["label"]),
                "source": str(reference["source"]),
                "description": str(reference["description"]),
                "record": _v4_compact_record(record),
            }
        )
    return result


def _v4_merge_review_records(
    *, records: Sequence[Mapping[str, object]], named_references: Sequence[Mapping[str, object]]
) -> list[dict[str, object]]:
    merged = {str(item["candidate_id"]): dict(item) for item in records}
    # Named references may lie outside the two-step graph (notably f90c5178).
    # Store their compact full result in the review set so they receive exactly
    # the same segment, year, and stressed-cost treatment.
    for reference in named_references:
        compact = _mapping(reference["record"], "named_reference.record")
        candidate_id = str(compact["candidate_id"])
        if candidate_id not in merged:
            merged[candidate_id] = dict(compact)
    return [merged[key] for key in sorted(merged)]


def _v4_structural_windows(*, dates: Sequence[date], prepared: Mapping[str, object]) -> list[dict[str, object]]:
    real_common_start = max(
        date(2025, 3, 25),
        _actual_start_for_logical_symbol(prepared, DIVIDEND_LOW_VOL_SYMBOL),
        _actual_start_for_logical_symbol(prepared, DIVIDEND_QUALITY_SYMBOL),
    )
    requested = (
        ("structural_1", "2019-12-20 至 2021-12-31", date(2019, 12, 20), date(2021, 12, 31)),
        ("structural_2", "2022-01-01 至 2023-12-13", date(2022, 1, 1), date(2023, 12, 13)),
        ("structural_3", "2023-12-14 至 2025-03-24", date(2023, 12, 14), date(2025, 3, 24)),
        ("real_etf_common", "2025-03-25 至数据截止日", real_common_start, dates[-1]),
    )
    return [_v4_resolve_window(dates=dates, window_id=window_id, label=label, start=start, end=end) for window_id, label, start, end in requested]


def _v4_complete_calendar_year_windows(*, dates: Sequence[date]) -> list[dict[str, object]]:
    last_complete_year = min(2025, dates[-1].year - 1)
    return [
        _v4_resolve_window(
            dates=dates,
            window_id=f"calendar_{year}",
            label=f"{year} 全年",
            start=date(year, 1, 1),
            end=date(year, 12, 31),
        )
        for year in range(2020, last_complete_year + 1)
    ]


def _v4_resolve_window(
    *, dates: Sequence[date], window_id: str, label: str, start: date, end: date
) -> dict[str, object]:
    resolved = [item for item in dates if start <= item <= end]
    if not resolved:
        raise PortfolioStrategyDataUnavailable(f"V4 window {window_id} 没有可用估值日")
    return {"window_id": window_id, "label": label, "requested_start": start, "requested_end": end, "start": resolved[0], "end": resolved[-1]}


def _v4_window_replays(
    *,
    prepared: Mapping[str, object],
    allocation: Mapping[str, float],
    policy: RebalancePolicy,
    windows: Sequence[Mapping[str, object]],
    initial_capital: float,
) -> dict[str, dict[str, object]]:
    return {
        str(window["window_id"]): _v4_replay_overview(
            _run_static_replay(
                prepared=prepared,
                allocation=allocation,
                policy=policy,
                start=_date_value(window["start"]),
                end=_date_value(window["end"]),
                initial_capital=initial_capital,
            )
        )
        for window in windows
    }


def _v4_review_outcome(
    *,
    prepared: Mapping[str, object],
    record: Mapping[str, object],
    official_baseline: Mapping[str, object],
    baseline_segments: Mapping[str, Mapping[str, object]],
    baseline_years: Mapping[str, Mapping[str, object]],
    baseline_pressure: Mapping[str, object],
    segments: Sequence[Mapping[str, object]],
    calendar_years: Sequence[Mapping[str, object]],
    initial_capital: float,
) -> dict[str, object]:
    allocation = _mapping(record["allocation"], "review_record.allocation")
    policy = _policy_from_record(record)
    segment_rows = _v4_window_replays(
        prepared=prepared,
        allocation=allocation,
        policy=policy,
        windows=segments,
        initial_capital=initial_capital,
    )
    year_rows = _v4_window_replays(
        prepared=prepared,
        allocation=allocation,
        policy=policy,
        windows=calendar_years,
        initial_capital=initial_capital,
    )
    pressure = _v4_replay_overview(
        _run_static_replay(
            prepared=prepared,
            allocation=allocation,
            policy=policy,
            start=_date_value(_mapping(segments[0], "segments[0]")["start"]),
            end=_date_value(_mapping(segments[-1], "segments[-1]")["end"]),
            initial_capital=initial_capital,
            cost_pressure=True,
        )
    )
    structural_checks = []
    for window in segments:
        window_id = str(window["window_id"])
        candidate_summary = _mapping(segment_rows[window_id]["summary"], "segment.candidate.summary")
        benchmark_summary = _mapping(baseline_segments[window_id]["summary"], "segment.baseline.summary")
        dominated = _is_pareto_dominated(candidate_summary, benchmark_summary)
        structural_checks.append(
            {
                "window_id": window_id,
                "not_benchmark_dominated": not dominated,
                "drawdown_guardrail_passed": float(candidate_summary["max_drawdown"])
                >= float(benchmark_summary["max_drawdown"]) - V4_SEGMENT_DRAWDOWN_TOLERANCE,
            }
        )
    full_baseline_summary = _mapping(official_baseline["summary"], "official_baseline.summary")
    full_qualified = _v4_full_sample_qualifies(_mapping(record["summary"], "record.summary"), full_baseline_summary)
    annual_underperformance = [
        str(window["window_id"])
        for window in calendar_years
        if float(_mapping(year_rows[str(window["window_id"])]["summary"], "year.candidate.summary")["annualized_return"])
        < float(_mapping(baseline_years[str(window["window_id"])]["summary"], "year.baseline.summary")["annualized_return"]) - 0.02
    ]
    annual_downrank = _v4_has_consecutive_windows(annual_underperformance, prefix="calendar_")
    real_summary = _mapping(segment_rows["real_etf_common"]["summary"], "real.candidate.summary")
    real_baseline = _mapping(baseline_segments["real_etf_common"]["summary"], "real.baseline.summary")
    real_etf_veto = (
        float(real_summary["annualized_return"]) < float(real_baseline["annualized_return"]) - EPSILON
        and float(real_summary["max_drawdown"]) < float(real_baseline["max_drawdown"]) - EPSILON
    )
    pressure_dominated = _is_pareto_dominated(
        _mapping(pressure["summary"], "pressure.summary"),
        _mapping(baseline_pressure["summary"], "pressure_baseline.summary"),
    )
    robust = (
        full_qualified
        and sum(bool(item["not_benchmark_dominated"]) for item in structural_checks) >= 3
        and all(bool(item["drawdown_guardrail_passed"]) for item in structural_checks)
        and not real_etf_veto
        and not annual_downrank
        and not pressure_dominated
    )
    if str(record["candidate_id"]) == str(official_baseline["candidate_id"]):
        status = "baseline_preferred"
    elif robust:
        status = "robust_candidate"
    elif full_qualified:
        status = "historical_leader"
    else:
        status = "baseline_preferred"
    return {
        "candidate": _v4_compact_record(record),
        "status": status,
        "full_sample_qualified": full_qualified,
        "structural_segments": segment_rows,
        "calendar_years": year_rows,
        "pressure_cost": pressure,
        "checks": {
            "structural": structural_checks,
            "real_etf_veto": real_etf_veto,
            "annual_underperformance_windows": annual_underperformance,
            "annual_downrank": annual_downrank,
            "pressure_benchmark_dominated": pressure_dominated,
        },
    }


def _v4_replay_overview(replay: Mapping[str, object]) -> dict[str, object]:
    return {
        "summary": dict(_mapping(replay["summary"], "replay.summary")),
        "rebalance_count": int(replay["rebalance_count"]),
        "pressure_cost_breakdown": dict(_mapping(replay["pressure_cost_breakdown"], "pressure_cost_breakdown")),
    }


def rank_v4_observation_candidates(
    *,
    review: Sequence[Mapping[str, object]],
    official_baseline: Mapping[str, object],
    limit: int = 10,
    near_allocation_distance: float = 0.10,
) -> list[dict[str, object]]:
    """Choose readable representatives from V4's robust candidate region.

    This is deliberately a reporting selection, not a second optimization
    layer.  It may only rank candidates that have already passed V4's fixed
    robustness checks, keeps the best policy for an identical allocation, and
    avoids filling the page with adjacent 5% moves from the same small region.
    """

    if limit <= 0:
        raise PortfolioStrategyConfigurationError("V4 observation candidate limit must be positive")
    if near_allocation_distance < 0:
        raise PortfolioStrategyConfigurationError("V4 near-allocation distance must not be negative")

    baseline_summary = _mapping(official_baseline["summary"], "official_baseline.summary")
    baseline_allocation = _mapping(official_baseline["allocation"], "official_baseline.allocation")
    eligible: list[dict[str, object]] = []
    for outcome in review:
        if str(outcome.get("status")) != "robust_candidate":
            continue
        candidate = _mapping(outcome["candidate"], "review.candidate")
        # f90c5178 is reviewed symmetrically as a named historical reference,
        # but it is not an observation candidate discovered by this V4 search.
        if str(candidate.get("source")) != "baseline_neighbourhood":
            continue
        summary = _mapping(candidate["summary"], "candidate.summary")
        pressure_summary = _mapping(
            _mapping(outcome["pressure_cost"], "candidate.pressure_cost")["summary"],
            "candidate.pressure_cost.summary",
        )
        eligible.append(
            {
                "candidate": dict(candidate),
                "pressure_summary": dict(pressure_summary),
                "pressure_return_drawdown": _return_drawdown_value(pressure_summary),
                "turnover_subsequent": float(summary["turnover_subsequent"]),
                "distance_from_baseline": float(candidate["distance_from_baseline"]),
            }
        )
    if not eligible:
        return []

    score_specs = (
        ("sharpe_ratio", 0.35, True),
        ("annualized_return", 0.25, True),
        ("max_drawdown", 0.20, True),
        ("pressure_return_drawdown", 0.10, True),
        ("turnover_subsequent", 0.05, False),
        ("distance_from_baseline", 0.05, False),
    )
    for metric, weight, higher_is_better in score_specs:
        values = [
            float(_mapping(item["candidate"]["summary"], "candidate.summary")[metric])
            if metric in {"sharpe_ratio", "annualized_return", "max_drawdown"}
            else float(item[metric])
            for item in eligible
        ]
        lower, upper = min(values), max(values)
        for item, value in zip(eligible, values, strict=True):
            normalized = 1.0 if math.isclose(lower, upper, abs_tol=EPSILON) else (value - lower) / (upper - lower)
            if not higher_is_better:
                normalized = 1.0 - normalized
            item.setdefault("score_components", {})[metric] = normalized
            item.setdefault("composite_score", 0.0)
            item["composite_score"] = float(item["composite_score"]) + weight * normalized

    # A policy variation is useful only when it is the best reporting
    # representative for that exact target allocation.
    per_allocation: dict[str, dict[str, object]] = {}
    for item in eligible:
        candidate = _mapping(item["candidate"], "candidate")
        allocation_key = _allocation_key(_mapping(candidate["allocation"], "candidate.allocation"))
        incumbent = per_allocation.get(allocation_key)
        if incumbent is None or _observation_sort_key(item) < _observation_sort_key(incumbent):
            per_allocation[allocation_key] = item
    representatives = sorted(per_allocation.values(), key=_observation_sort_key)

    selected: list[dict[str, object]] = []
    selected_ids: set[str] = set()
    category_specs = (
        ("低换手代表", "turnover_subsequent", False),
        ("平衡代表", "distance_from_baseline", False),
        ("风险调整后效率代表", "sharpe_ratio", True),
        ("收益导向代表", "annualized_return", True),
    )
    for label, metric, higher_is_better in category_specs:
        if len(selected) >= limit:
            break
        candidates = sorted(
            representatives,
            key=lambda item: _observation_category_sort_key(item, metric=metric, higher_is_better=higher_is_better),
        )
        chosen = _first_distinct_observation_candidate(
            candidates=candidates,
            selected=selected,
            near_allocation_distance=near_allocation_distance,
        )
        if chosen is not None:
            chosen["representation"] = label
            selected.append(chosen)
            selected_ids.add(str(_mapping(chosen["candidate"], "candidate")["candidate_id"]))

    for item in representatives:
        if len(selected) >= limit:
            break
        candidate_id = str(_mapping(item["candidate"], "candidate")["candidate_id"])
        if candidate_id in selected_ids:
            continue
        if _first_distinct_observation_candidate(
            candidates=(item,), selected=selected, near_allocation_distance=near_allocation_distance
        ) is None:
            continue
        item["representation"] = _default_observation_representation(item)
        selected.append(item)
        selected_ids.add(candidate_id)

    # The V4 neighbourhood has enough separated legal allocations for ten
    # representatives today.  Keep a deterministic fallback for future
    # configurations where the legal graph is smaller rather than returning a
    # misleadingly short "Top 10" table.
    if len(selected) < min(limit, len(representatives)):
        for item in representatives:
            if len(selected) >= limit:
                break
            candidate_id = str(_mapping(item["candidate"], "candidate")["candidate_id"])
            if candidate_id in selected_ids:
                continue
            item["representation"] = "综合代表（相邻配置不足时补充）"
            selected.append(item)
            selected_ids.add(candidate_id)

    result = []
    for rank, item in enumerate(sorted(selected, key=_observation_sort_key)[:limit], start=1):
        candidate = _mapping(item["candidate"], "candidate")
        summary = _mapping(candidate["summary"], "candidate.summary")
        result.append(
            {
                "rank": rank,
                "candidate_id": candidate["candidate_id"],
                "allocation": dict(_mapping(candidate["allocation"], "candidate.allocation")),
                "policy": dict(_mapping(candidate["policy"], "candidate.policy")),
                "summary": dict(summary),
                "pressure_summary": dict(_mapping(item["pressure_summary"], "pressure_summary")),
                "composite_score": float(item["composite_score"]),
                "score_components": dict(_mapping(item["score_components"], "score_components")),
                "representation": str(item["representation"]),
                "distance_from_baseline": float(item["distance_from_baseline"]),
                "delta_vs_baseline": {
                    metric: float(summary[metric]) - float(baseline_summary[metric])
                    for metric in ("annualized_return", "max_drawdown", "sharpe_ratio", "turnover_subsequent")
                },
                "allocation_changes_vs_baseline": {
                    key: float(_mapping(candidate["allocation"], "candidate.allocation")[key]) - float(baseline_allocation[key])
                    for key in baseline_allocation
                    if abs(float(_mapping(candidate["allocation"], "candidate.allocation")[key]) - float(baseline_allocation[key]))
                    > EPSILON
                },
            }
        )
    return result


def _return_drawdown_value(summary: Mapping[str, object]) -> float:
    drawdown = abs(float(summary["max_drawdown"]))
    return float(summary["annualized_return"]) / drawdown if drawdown > EPSILON else float(summary["annualized_return"])


def _observation_sort_key(item: Mapping[str, object]) -> tuple[float, str]:
    return (-float(item["composite_score"]), str(_mapping(item["candidate"], "candidate")["candidate_id"]))


def _observation_category_sort_key(
    item: Mapping[str, object], *, metric: str, higher_is_better: bool
) -> tuple[float, float, str]:
    candidate = _mapping(item["candidate"], "candidate")
    summary = _mapping(candidate["summary"], "candidate.summary")
    value = float(summary[metric]) if metric in summary else float(item[metric])
    direction = -value if higher_is_better else value
    return (direction, -float(item["composite_score"]), str(candidate["candidate_id"]))


def _first_distinct_observation_candidate(
    *,
    candidates: Sequence[Mapping[str, object]],
    selected: Sequence[Mapping[str, object]],
    near_allocation_distance: float,
) -> dict[str, object] | None:
    for item in candidates:
        allocation = _mapping(_mapping(item["candidate"], "candidate")["allocation"], "candidate.allocation")
        if all(
            _allocation_distance(
                allocation,
                _mapping(_mapping(chosen["candidate"], "candidate")["allocation"], "selected.allocation"),
            ) > near_allocation_distance + EPSILON
            for chosen in selected
        ):
            return dict(item)
    return None


def _default_observation_representation(item: Mapping[str, object]) -> str:
    components = _mapping(item["score_components"], "score_components")
    preferred = max(
        ("风险调整后效率代表", "sharpe_ratio"),
        ("收益导向代表", "annualized_return"),
        ("回撤控制代表", "max_drawdown"),
        ("压力成本韧性代表", "pressure_return_drawdown"),
        key=lambda pair: float(components[pair[1]]),
    )
    return preferred[0]


def _v4_full_sample_qualifies(candidate: Mapping[str, object], baseline: Mapping[str, object]) -> bool:
    candidate_sharpe = candidate.get("sharpe_ratio")
    baseline_sharpe = baseline.get("sharpe_ratio")
    if (
        candidate_sharpe is not None
        and baseline_sharpe is not None
        and float(candidate_sharpe) >= float(baseline_sharpe) + V4_FULL_SHARPE_IMPROVEMENT
    ):
        return True
    candidate_return = candidate.get("annualized_return")
    baseline_return = baseline.get("annualized_return")
    candidate_drawdown = candidate.get("max_drawdown")
    baseline_drawdown = baseline.get("max_drawdown")
    return bool(
        None not in {candidate_return, baseline_return, candidate_drawdown, baseline_drawdown}
        and float(candidate_return) >= float(baseline_return) + RETURN_TOLERANCE
        and float(candidate_drawdown) >= float(baseline_drawdown) - MAX_DRAWDOWN_TOLERANCE
    )


def _v4_has_consecutive_windows(window_ids: Sequence[str], *, prefix: str) -> bool:
    years = sorted(int(item.removeprefix(prefix)) for item in window_ids if item.startswith(prefix))
    return any(next_year == year + 1 for year, next_year in zip(years, years[1:], strict=False))


def _v4_asset_ablations(
    *,
    prepared: Mapping[str, object],
    baseline: Mapping[str, float],
    baseline_record: Mapping[str, object],
    universe: Mapping[str, object],
    start: date,
    end: date,
    initial_capital: float,
) -> list[dict[str, object]]:
    currency_by_key = _mapping(universe["currency_by_key"], "universe.currency_by_key")
    baseline_summary = _mapping(baseline_record["summary"], "baseline.summary")
    result: list[dict[str, object]] = []
    for raw_symbol in _sequence(universe["assets"], "universe.assets"):
        symbol = str(raw_symbol)
        candidate = dict(baseline)
        candidate[symbol] = 0.0
        destination = "cash_cny" if currency_by_key[symbol] == "CNY" else "cash_usd"
        candidate[destination] += float(baseline[symbol])
        if not _allocation_is_valid(candidate, universe):
            continue
        replay = _run_static_replay(
            prepared=prepared,
            allocation=candidate,
            policy=BASELINE_MONTHLY_POLICY,
            start=start,
            end=end,
            initial_capital=initial_capital,
        )
        summary = _mapping(replay["summary"], "ablation.summary")
        result.append(
            {
                "removed_asset": symbol,
                "transfer_destination": destination,
                "allocation": candidate,
                "summary": dict(summary),
                "delta_vs_baseline": _hypothesis_summary_delta(candidate=summary, baseline=baseline_summary),
            }
        )
    return result


def _v4_compact_record(record: Mapping[str, object]) -> dict[str, object]:
    result = {
        "candidate_id": str(record["candidate_id"]),
        "allocation": {key: float(value) for key, value in _mapping(record["allocation"], "record.allocation").items()},
        "policy": dict(_mapping(record["policy"], "record.policy")),
        "summary": dict(_mapping(record["summary"], "record.summary")),
        "rebalance_count": int(record.get("rebalance_count") or 0),
        "distance_from_baseline": float(record.get("distance_from_baseline") or 0.0),
    }
    for key in ("source", "variant_depth", "variant_history"):
        if key in record:
            result[key] = record[key]
    return result


# V5 is a deliberately small, question-led allocation study.  Unlike V4's
# local graph, it treats the user's 30% total short-bond floor as the hard
# constraint and makes the cash, dividend, currency, and rebalancing questions
# explicit in the candidate set.
V5_CASH_TOTALS = (0.30, 0.35, 0.40, 0.45, 0.47, 0.50, 0.55)
V5_CASH_CNY_SHARES = (0.70, 0.80, 0.90)
V5_DIVIDEND_TOTALS = (0.05, 0.1032, 0.15, 0.172)
V5_DIVIDEND_LOW_VOL_SHARES = (0.0, 0.5, 0.70, 1.0)
V5_GOLD_WEIGHTS = (0.05, 0.10, 0.15, 0.20)
V5_TRANSFER_STEPS = (0.025, 0.05)
V5_MINIMUM_CASH_WEIGHT = 0.30
V5_MAX_DRAWDOWN_TOLERANCE = 0.02


def build_static_allocation_v5_report(
    *,
    config: Mapping[str, object],
    score_frame: pd.DataFrame,
    bars: pd.DataFrame,
    calendars: Mapping[str, pd.DataFrame],
    macro_frame: pd.DataFrame,
    market_data_revision_id: str | None,
    initial_capital: float = 1_000_000.0,
) -> dict[str, object]:
    """Run the bounded, read-only V5 study for the configured core portfolio."""

    validate_portfolio_strategies_config(config)
    strategy = _mapping(_mapping(config.get("strategies"), "strategies").get("core_cny_multi_asset"), "core")
    prepared = prepare_portfolio_inputs(
        strategy=strategy,
        config=config,
        score_frame=score_frame,
        bars=bars,
        calendars=calendars,
        macro_frame=macro_frame,
        use_historical_proxies=True,
    )
    dates = _dates(prepared)
    if len(dates) < 2:
        raise PortfolioStrategyDataUnavailable("静态配置 V5 需要至少两个共同估值日")
    universe = _research_universe(prepared)
    baseline = _baseline_allocation(prepared)
    if not _v5_allocation_is_valid(baseline, universe):
        raise PortfolioStrategyConfigurationError("current core allocation violates V5 cash-floor constraints")

    full_start, full_end = dates[0], dates[-1]
    variants = _v5_variants(baseline=baseline, universe=universe)
    full_records: list[dict[str, object]] = []
    for variant in variants:
        allocation = _mapping(variant["allocation"], "v5_variant.allocation")
        for policy in REBALANCE_POLICIES:
            replay = _run_static_replay(
                prepared=prepared,
                allocation=allocation,
                policy=policy,
                start=full_start,
                end=full_end,
                initial_capital=initial_capital,
            )
            record = _candidate_record(allocation=allocation, policy=policy, replay=replay, baseline=baseline)
            record.update(
                {
                    "source": "v5_question_grid",
                    "experiments": [dict(item) for item in _sequence(variant["experiments"], "v5_variant.experiments")],
                }
            )
            full_records.append(record)

    baseline_record = _v4_find_record(
        full_records,
        allocation=baseline,
        policy=BASELINE_MONTHLY_POLICY,
    )
    frontiers = _v4_frontiers(records=full_records, baseline=baseline_record)
    review_records = _v4_review_records(
        full_records=full_records,
        frontiers=frontiers,
        baseline=baseline_record,
    )
    segments = _v4_structural_windows(dates=dates, prepared=prepared)
    calendar_years = _v4_complete_calendar_year_windows(dates=dates)
    baseline_segments = _v4_window_replays(
        prepared=prepared,
        allocation=baseline,
        policy=BASELINE_MONTHLY_POLICY,
        windows=segments,
        initial_capital=initial_capital,
    )
    baseline_years = _v4_window_replays(
        prepared=prepared,
        allocation=baseline,
        policy=BASELINE_MONTHLY_POLICY,
        windows=calendar_years,
        initial_capital=initial_capital,
    )
    baseline_pressure = _run_static_replay(
        prepared=prepared,
        allocation=baseline,
        policy=BASELINE_MONTHLY_POLICY,
        start=full_start,
        end=full_end,
        initial_capital=initial_capital,
        cost_pressure=True,
    )
    review = [
        _v5_review_outcome(
            prepared=prepared,
            record=record,
            official_baseline=baseline_record,
            baseline_segments=baseline_segments,
            baseline_years=baseline_years,
            baseline_pressure=baseline_pressure,
            segments=segments,
            calendar_years=calendar_years,
            initial_capital=initial_capital,
        )
        for record in review_records
    ]
    real_dividend_rows = _v5_real_dividend_rows(
        prepared=prepared,
        variants=variants,
        baseline=baseline,
        real_window=next(item for item in segments if item["window_id"] == "real_etf_common"),
        initial_capital=initial_capital,
    )
    asset_ablations = _v4_asset_ablations(
        prepared=prepared,
        baseline=baseline,
        baseline_record=baseline_record,
        universe=universe,
        start=full_start,
        end=full_end,
        initial_capital=initial_capital,
    )
    rebalance_attribution = [
        _v4_compact_record(record)
        for record in full_records
        if _allocation_key(_mapping(record["allocation"], "allocation")) == _allocation_key(baseline)
    ]
    rebalance_attribution.sort(key=lambda item: str(_mapping(item["policy"], "policy")["policy_id"]))
    robust_candidates = [item for item in review if item["status"] == "robust_candidate"]

    report = {
        "research_version": "V5",
        "config_hash": _config_hash(config),
        "decision": "observation_candidates" if robust_candidates else "keep_baseline",
        "conclusion": (
            "V5 找到满足 30% 短债下限和回撤约束的观察候选；正式配置保持不变。"
            if robust_candidates
            else "V5 的问题网格没有产生足以替代正式基准的稳健候选；正式配置保持不变。"
        ),
        "writes_database": False,
        "writes_configuration": False,
        "sample": {
            "start": full_start,
            "end": full_end,
            "valuation_days": len(dates),
            "market_data_revision_id": market_data_revision_id,
            "proxy_timeline": prepared["proxy_timeline"],
        },
        "constraints": {
            "minimum_total_cash_weight": V5_MINIMUM_CASH_WEIGHT,
            "cash_cny_share_range": [min(V5_CASH_CNY_SHARES), max(V5_CASH_CNY_SHARES)],
            "maximum_risk_weight": 1.0 - V5_MINIMUM_CASH_WEIGHT,
            "maximum_drawdown_deepening": V5_MAX_DRAWDOWN_TOLERANCE,
            "long_only": True,
            "leverage": False,
        },
        "method": {
            "search": "以短债总比例、人民币/美元短债比例、红利总比例及低波/质量拆分、黄金比例和两两资金转移构成固定问题网格。",
            "allocation_count": len(variants),
            "allocation_policy_pair_count": len(full_records),
            "rebalance_policies": [policy.as_dict() for policy in REBALANCE_POLICIES],
            "cost_model": _research_cost_model_description(config),
            "execution_contract": "前复权价格、本地交易日、T+1 开盘、代理合并、双币现金计息；所有分段均独立以初始资金建仓。",
            "full_sample_use": "用于比较配置区域，不把单一历史第一名表述为正式最优策略。",
        },
        "official_baseline": _v4_compact_record(baseline_record),
        "cost_assumptions": dict(_mapping(config.get("cost_model"), "cost_model")),
        "full_sample": {"records": full_records, "frontiers": frontiers},
        "review": review,
        "asset_ablations": asset_ablations,
        "rebalance_attribution": rebalance_attribution,
        "real_dividend_rows": real_dividend_rows,
        "status_counts": {
            status: sum(item["status"] == status for item in review)
            for status in ("robust_candidate", "historical_leader", "baseline_preferred")
        },
    }
    report["question_cards"] = _v5_question_cards(report)
    report["observation_candidates"] = rank_v5_observation_candidates(
        review=[_mapping(item, "v5_review") for item in review],
        official_baseline=_mapping(report["official_baseline"], "official_baseline"),
    )
    report["robust_ranges"] = _v5_robust_ranges(review=[_mapping(item, "v5_review") for item in review])
    return report


def _v5_allocation_is_valid(allocation: Mapping[str, object], universe: Mapping[str, object]) -> bool:
    keys = tuple(str(item) for item in _sequence(universe["keys"], "universe.keys"))
    if set(allocation) != set(keys):
        return False
    values = {key: float(allocation[key]) for key in keys}
    if any(value < -EPSILON or value > 1.0 + EPSILON for value in values.values()):
        return False
    if not math.isclose(sum(values.values()), 1.0, abs_tol=1e-8):
        return False
    total_cash = values["cash_cny"] + values["cash_usd"]
    if total_cash + EPSILON < V5_MINIMUM_CASH_WEIGHT:
        return False
    if total_cash <= EPSILON:
        return False
    cny_share = values["cash_cny"] / total_cash
    return min(V5_CASH_CNY_SHARES) - EPSILON <= cny_share <= max(V5_CASH_CNY_SHARES) + EPSILON


def _v5_variants(*, baseline: Mapping[str, float], universe: Mapping[str, object]) -> list[dict[str, object]]:
    """Create a deterministic set of directly interpretable V5 scenarios."""

    variants: dict[str, dict[str, object]] = {}

    def add(allocation: Mapping[str, float], *, experiment: Mapping[str, object]) -> None:
        candidate = {key: float(value) for key, value in allocation.items()}
        if not _v5_allocation_is_valid(candidate, universe):
            return
        key = _allocation_key(candidate)
        existing = variants.setdefault(key, {"allocation": candidate, "experiments": []})
        experiments = existing["experiments"]
        assert isinstance(experiments, list)
        if dict(experiment) not in experiments:
            experiments.append(dict(experiment))

    add(baseline, experiment={"kind": "baseline", "label": "当前正式配置"})
    for cash_total in V5_CASH_TOTALS:
        add(
            _v5_with_total_cash(baseline=baseline, total_cash=cash_total, cny_share=0.80),
            experiment={"kind": "cash_total", "total_cash": cash_total, "label": f"短债总比例 {cash_total:.0%}"},
        )
    for cash_total in (0.30, 0.47, 0.55):
        for cny_share in V5_CASH_CNY_SHARES:
            add(
                _v5_with_total_cash(baseline=baseline, total_cash=cash_total, cny_share=cny_share),
                experiment={
                    "kind": "cash_currency",
                    "total_cash": cash_total,
                    "cny_share": cny_share,
                    "label": f"短债 {cash_total:.0%}，人民币占 {cny_share:.0%}",
                },
            )

    cn_equity_total = (
        float(baseline[DIVIDEND_LOW_VOL_SYMBOL])
        + float(baseline[DIVIDEND_QUALITY_SYMBOL])
        + float(baseline["159361"])
    )
    for dividend_total in V5_DIVIDEND_TOTALS:
        for low_vol_share in V5_DIVIDEND_LOW_VOL_SHARES:
            allocation = dict(baseline)
            allocation[DIVIDEND_LOW_VOL_SYMBOL] = dividend_total * low_vol_share
            allocation[DIVIDEND_QUALITY_SYMBOL] = dividend_total * (1.0 - low_vol_share)
            allocation["159361"] = cn_equity_total - dividend_total
            add(
                allocation,
                experiment={
                    "kind": "dividend_structure",
                    "dividend_total": dividend_total,
                    "low_vol_share": low_vol_share,
                    "label": f"红利 {dividend_total:.2%}，低波占 {low_vol_share:.0%}",
                },
            )
    for gold_weight in V5_GOLD_WEIGHTS:
        allocation = dict(baseline)
        allocation["cash_cny"] = float(allocation["cash_cny"]) - (gold_weight - float(allocation["518880"]))
        allocation["518880"] = gold_weight
        add(allocation, experiment={"kind": "gold_weight", "gold_weight": gold_weight, "label": f"黄金 {gold_weight:.0%}"})

    keys = tuple(str(item) for item in _sequence(universe["keys"], "universe.keys"))
    for donor, recipient in combinations(keys, 2):
        for step in V5_TRANSFER_STEPS:
            for source, destination in ((donor, recipient), (recipient, donor)):
                if float(baseline[source]) + EPSILON < step:
                    continue
                allocation = dict(baseline)
                allocation[source] -= step
                allocation[destination] += step
                add(
                    allocation,
                    experiment={
                        "kind": "pair_transfer",
                        "source": source,
                        "destination": destination,
                        "weight": step,
                        "label": f"{source} 转 {destination} {step:.1%}",
                    },
                )
    return [variants[key] for key in sorted(variants)]


def _v5_with_total_cash(*, baseline: Mapping[str, float], total_cash: float, cny_share: float) -> dict[str, float]:
    baseline_cash = float(baseline["cash_cny"]) + float(baseline["cash_usd"])
    risk_scale = (1.0 - total_cash) / (1.0 - baseline_cash)
    allocation = {
        key: (float(value) * risk_scale if key not in {"cash_cny", "cash_usd"} else 0.0)
        for key, value in baseline.items()
    }
    allocation["cash_cny"] = total_cash * cny_share
    allocation["cash_usd"] = total_cash * (1.0 - cny_share)
    return allocation


def _v5_review_outcome(
    *,
    prepared: Mapping[str, object],
    record: Mapping[str, object],
    official_baseline: Mapping[str, object],
    baseline_segments: Mapping[str, Mapping[str, object]],
    baseline_years: Mapping[str, Mapping[str, object]],
    baseline_pressure: Mapping[str, object],
    segments: Sequence[Mapping[str, object]],
    calendar_years: Sequence[Mapping[str, object]],
    initial_capital: float,
) -> dict[str, object]:
    allocation = _mapping(record["allocation"], "v5_review_record.allocation")
    policy = _policy_from_record(record)
    segment_rows = _v4_window_replays(
        prepared=prepared,
        allocation=allocation,
        policy=policy,
        windows=segments,
        initial_capital=initial_capital,
    )
    year_rows = _v4_window_replays(
        prepared=prepared,
        allocation=allocation,
        policy=policy,
        windows=calendar_years,
        initial_capital=initial_capital,
    )
    pressure = _v4_replay_overview(
        _run_static_replay(
            prepared=prepared,
            allocation=allocation,
            policy=policy,
            start=_date_value(_mapping(segments[0], "segments[0]")["start"]),
            end=_date_value(_mapping(segments[-1], "segments[-1]")["end"]),
            initial_capital=initial_capital,
            cost_pressure=True,
        )
    )
    structural_checks = []
    for window in segments:
        window_id = str(window["window_id"])
        candidate_summary = _mapping(segment_rows[window_id]["summary"], "v5_segment.candidate.summary")
        benchmark_summary = _mapping(baseline_segments[window_id]["summary"], "v5_segment.baseline.summary")
        structural_checks.append(
            {
                "window_id": window_id,
                "not_benchmark_dominated": not _is_pareto_dominated(candidate_summary, benchmark_summary),
                "drawdown_guardrail_passed": float(candidate_summary["max_drawdown"])
                >= float(benchmark_summary["max_drawdown"]) - V5_MAX_DRAWDOWN_TOLERANCE,
            }
        )
    full_baseline_summary = _mapping(official_baseline["summary"], "v5_baseline.summary")
    full_qualified = _v5_full_sample_qualifies(_mapping(record["summary"], "v5_record.summary"), full_baseline_summary)
    annual_underperformance = [
        str(window["window_id"])
        for window in calendar_years
        if float(_mapping(year_rows[str(window["window_id"])]["summary"], "v5_year.candidate.summary")["annualized_return"])
        < float(_mapping(baseline_years[str(window["window_id"])]["summary"], "v5_year.baseline.summary")["annualized_return"]) - 0.02
    ]
    real_summary = _mapping(segment_rows["real_etf_common"]["summary"], "v5_real.candidate.summary")
    real_baseline = _mapping(baseline_segments["real_etf_common"]["summary"], "v5_real.baseline.summary")
    real_etf_veto = (
        float(real_summary["annualized_return"]) < float(real_baseline["annualized_return"]) - EPSILON
        and float(real_summary["max_drawdown"]) < float(real_baseline["max_drawdown"]) - EPSILON
    )
    pressure_dominated = _is_pareto_dominated(
        _mapping(pressure["summary"], "v5_pressure.summary"),
        _mapping(baseline_pressure["summary"], "v5_pressure_baseline.summary"),
    )
    robust = (
        full_qualified
        and sum(bool(item["not_benchmark_dominated"]) for item in structural_checks) >= 3
        and all(bool(item["drawdown_guardrail_passed"]) for item in structural_checks)
        and not real_etf_veto
        and not _v4_has_consecutive_windows(annual_underperformance, prefix="calendar_")
        and not pressure_dominated
    )
    if str(record["candidate_id"]) == str(official_baseline["candidate_id"]):
        status = "baseline_preferred"
    elif robust:
        status = "robust_candidate"
    elif full_qualified:
        status = "historical_leader"
    else:
        status = "baseline_preferred"
    return {
        "candidate": _v5_compact_record(record),
        "status": status,
        "full_sample_qualified": full_qualified,
        "structural_segments": segment_rows,
        "calendar_years": year_rows,
        "pressure_cost": pressure,
        "checks": {
            "structural": structural_checks,
            "real_etf_veto": real_etf_veto,
            "annual_underperformance_windows": annual_underperformance,
            "annual_downrank": _v4_has_consecutive_windows(annual_underperformance, prefix="calendar_"),
            "pressure_benchmark_dominated": pressure_dominated,
        },
    }


def _v5_full_sample_qualifies(candidate: Mapping[str, object], baseline: Mapping[str, object]) -> bool:
    return bool(
        float(candidate["max_drawdown"]) >= float(baseline["max_drawdown"]) - V5_MAX_DRAWDOWN_TOLERANCE
        and (
            float(candidate["sharpe_ratio"]) >= float(baseline["sharpe_ratio"]) + V4_FULL_SHARPE_IMPROVEMENT
            or float(candidate["annualized_return"]) >= float(baseline["annualized_return"]) + RETURN_TOLERANCE
        )
    )


def _v5_real_dividend_rows(
    *,
    prepared: Mapping[str, object],
    variants: Sequence[Mapping[str, object]],
    baseline: Mapping[str, float],
    real_window: Mapping[str, object],
    initial_capital: float,
) -> list[dict[str, object]]:
    baseline_replay = _run_static_replay(
        prepared=prepared,
        allocation=baseline,
        policy=BASELINE_MONTHLY_POLICY,
        start=_date_value(real_window["start"]),
        end=_date_value(real_window["end"]),
        initial_capital=initial_capital,
    )
    baseline_summary = _mapping(baseline_replay["summary"], "v5_real_dividend_baseline.summary")
    rows = []
    for variant in variants:
        experiments = _sequence(variant["experiments"], "v5_real_dividend.experiments")
        dividend_experiments = [item for item in experiments if _mapping(item, "v5_experiment").get("kind") == "dividend_structure"]
        if not dividend_experiments:
            continue
        allocation = _mapping(variant["allocation"], "v5_real_dividend.allocation")
        replay = _run_static_replay(
            prepared=prepared,
            allocation=allocation,
            policy=BASELINE_MONTHLY_POLICY,
            start=_date_value(real_window["start"]),
            end=_date_value(real_window["end"]),
            initial_capital=initial_capital,
        )
        summary = _mapping(replay["summary"], "v5_real_dividend.summary")
        rows.append(
            {
                "experiment": dict(_mapping(dividend_experiments[0], "v5_dividend_experiment")),
                "allocation": dict(allocation),
                "summary": dict(summary),
                "delta_vs_baseline": _hypothesis_summary_delta(candidate=summary, baseline=baseline_summary),
            }
        )
    return rows


def _v5_question_cards(report: Mapping[str, object]) -> list[dict[str, object]]:
    baseline = _mapping(report["official_baseline"], "v5_baseline")
    baseline_summary = _mapping(baseline["summary"], "v5_baseline.summary")
    records = _sequence(_mapping(report["full_sample"], "v5_full_sample")["records"], "v5_records")
    monthly = [
        _mapping(item, "v5_record")
        for item in records
        if str(_mapping(_mapping(item, "v5_record")["policy"], "v5_policy")["policy_id"]) == BASELINE_MONTHLY_POLICY.policy_id
    ]

    def by_kind(kind: str) -> list[Mapping[str, object]]:
        return [
            item
            for item in monthly
            if any(
                _mapping(experiment, "v5_experiment").get("kind") == kind
                for experiment in _sequence(item.get("experiments") or [], "v5_record.experiments")
            )
        ]

    def best(items: Sequence[Mapping[str, object]]) -> Mapping[str, object] | None:
        return max(
            items,
            key=lambda item: (
                float(_mapping(item["summary"], "v5_summary")["sharpe_ratio"]),
                float(_mapping(item["summary"], "v5_summary")["annualized_return"]),
            ),
            default=None,
        )

    cash_rows = by_kind("cash_total")
    cash_best = best(
        [
            item
            for item in cash_rows
            if _v5_full_sample_qualifies(
                _mapping(item["summary"], "v5_cash.summary"),
                baseline_summary,
            )
        ]
    )
    dividend_rows = by_kind("dividend_structure")
    dividend_best = best(
        [
            item
            for item in dividend_rows
            if _v5_full_sample_qualifies(
                _mapping(item["summary"], "v5_dividend.summary"),
                baseline_summary,
            )
        ]
    )
    ablations = _sequence(report["asset_ablations"], "v5_ablations")
    most_costly_removal = min(
        ablations,
        key=lambda item: float(_mapping(_mapping(item, "v5_ablation")["delta_vs_baseline"], "v5_ablation.delta")["sharpe_ratio"]),
        default=None,
    )
    rebalances = _sequence(report["rebalance_attribution"], "v5_rebalances")
    rebalance_best = max(
        rebalances,
        key=lambda item: float(_mapping(_mapping(item, "v5_rebalance")["summary"], "v5_rebalance.summary")["sharpe_ratio"]),
        default=None,
    )

    def card(
        key: str, title: str, item: Mapping[str, object] | None, *, boundary: str, allocation: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        if item is None:
            return {"key": key, "title": title, "conclusion": "没有可比较数据。", "boundary": boundary}
        summary = _mapping(item["summary"], f"v5_{key}.summary")
        return {
            "key": key,
            "title": title,
            "conclusion": (
                f"月度对照中，这一组夏普最高的配置年化 {float(summary['annualized_return']):.2%}、"
                f"最大回撤 {float(summary['max_drawdown']):.2%}、夏普 {float(summary['sharpe_ratio']):.3f}。"
            ),
            "summary": dict(summary),
            "allocation": dict(allocation or _mapping(item.get("allocation") or {}, f"v5_{key}.allocation")),
            "delta_vs_baseline": {
                metric: float(summary[metric]) - float(baseline_summary[metric])
                for metric in ("annualized_return", "max_drawdown", "sharpe_ratio")
            },
            "boundary": boundary,
        }

    asset_card = {"key": "assets", "title": "标的与比例"}
    if most_costly_removal is None:
        asset_card.update({"conclusion": "没有可比较数据。", "boundary": "删除单项并转入同币种短债，只衡量该标的的历史边际贡献。"})
    else:
        ablation = _mapping(most_costly_removal, "v5_ablation")
        delta = _mapping(ablation["delta_vs_baseline"], "v5_ablation.delta")
        asset_card.update(
            {
                "conclusion": f"删除 {ablation['removed_asset']} 后，月度基准的夏普变化 {float(delta['sharpe_ratio']):+.3f}。",
                "delta_vs_baseline": dict(delta),
                "boundary": "删除单项并转入同币种短债，只衡量该标的的历史边际贡献。",
            }
        )
    rebalance_card = card(
        "rebalance",
        "再平衡",
        rebalance_best,
        boundary="仅改变再平衡规则，目标权重保持当前正式配置。",
    )
    if rebalance_best is not None:
        rebalance_card["policy"] = dict(_mapping(rebalance_best["policy"], "v5_rebalance.policy"))
    cash_card = card(
        "cash",
        "短债现金",
        cash_best,
        boundary="现金比例网格从 30% 开始；该结果不替代家庭备用金判断。",
    )
    if cash_best is not None:
        cash_total = float(_mapping(cash_best["allocation"], "v5_cash.allocation")["cash_cny"]) + float(
            _mapping(cash_best["allocation"], "v5_cash.allocation")["cash_usd"]
        )
        cash_summary = _mapping(cash_best["summary"], "v5_cash.summary")
        cash_card["conclusion"] = (
            f"仅看月度全样本且遵守回撤上限，短债 {cash_total:.0%} 是现金网格中唯一同时提高收益或夏普的档位："
            f"年化 {float(cash_summary['annualized_return']):.2%}、最大回撤 {float(cash_summary['max_drawdown']):.2%}；"
            "它仍需经过完整分段复核，不能直接改成交易目标。"
        )

    dividend_card = card(
        "dividend",
        "红利结构",
        dividend_best,
        boundary="长历史含红利 ETF 代理；真实共同样本单独列在报告中，只作否决检查。",
    )
    if dividend_best is not None:
        experiment = next(
            item
            for item in _sequence(dividend_best["experiments"], "v5_dividend.experiments")
            if _mapping(item, "v5_dividend.experiment").get("kind") == "dividend_structure"
        )
        real_rows = _sequence(report["real_dividend_rows"], "v5_real_dividend_rows")
        real_best = max(
            real_rows,
            key=lambda item: float(_mapping(_mapping(item, "v5_real_row")["summary"], "v5_real.summary")["sharpe_ratio"]),
            default=None,
        )
        long_history = _mapping(dividend_best["summary"], "v5_dividend.summary")
        long_experiment = _mapping(experiment, "v5_dividend.experiment")
        real_note = ""
        if real_best is not None:
            real_experiment = _mapping(_mapping(real_best, "v5_real_row")["experiment"], "v5_real.experiment")
            real_note = (
                f"；真实 ETF 共同样本的夏普最高点则在红利 {float(real_experiment['dividend_total']):.0%}、"
                f"低波占 {float(real_experiment['low_vol_share']):.0%}，两段结论并不相同。"
            )
        dividend_card["conclusion"] = (
            f"长历史代理对照中，红利 {float(long_experiment['dividend_total']):.0%}、"
            f"低波占 {float(long_experiment['low_vol_share']):.0%} 才刚达到收益改进门槛"
            f"（年化 {float(long_history['annualized_return']):.2%}、夏普 {float(long_history['sharpe_ratio']):.3f}）"
            f"{real_note} 因此不能单凭长历史代理结果判断红利应该加仓。"
        )
    if rebalance_best is not None:
        rebalance_summary = _mapping(rebalance_best["summary"], "v5_rebalance.summary")
        baseline_turnover = float(baseline_summary["turnover_subsequent"])
        baseline_cost = float(baseline_summary["transaction_cost_subsequent"])
        policy = _mapping(rebalance_best["policy"], "v5_rebalance.policy")
        rebalance_card["conclusion"] = (
            f"{policy['label']} 的月度全样本夏普最高（{float(rebalance_summary['sharpe_ratio']):.3f}），"
            f"后续换手比按月再平衡少 {baseline_turnover - float(rebalance_summary['turnover_subsequent']):.2%}，"
            f"成本少 {baseline_cost - float(rebalance_summary['transaction_cost_subsequent']):.0f} 元；优势很小，先作为观察规则。"
        )
    return [cash_card, dividend_card, asset_card, rebalance_card]


def _v5_compact_record(record: Mapping[str, object]) -> dict[str, object]:
    result = _v4_compact_record(record)
    result["experiments"] = [dict(item) for item in _sequence(record.get("experiments") or [], "v5_record.experiments")]
    result["source"] = str(record.get("source") or "v5_question_grid")
    return result


def _v5_robust_ranges(*, review: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Summarise overlap across robust candidates without treating it as a target vector."""

    candidates = [
        _mapping(item["candidate"], "v5_range.candidate")
        for item in review
        if str(item.get("status")) == "robust_candidate"
    ]
    if not candidates:
        return []
    dimensions = (
        ("total_cash", "总短债现金", ("cash_cny", "cash_usd")),
        ("gold", "黄金", ("518880",)),
        ("dividend", "红利合计", (DIVIDEND_LOW_VOL_SYMBOL, DIVIDEND_QUALITY_SYMBOL)),
    )
    result = []
    for key, label, allocation_keys in dimensions:
        values = [
            sum(float(_mapping(candidate["allocation"], "v5_range.allocation")[allocation_key]) for allocation_key in allocation_keys)
            for candidate in candidates
        ]
        result.append({"key": key, "label": label, "minimum": min(values), "maximum": max(values)})
    return result


def rank_v5_observation_candidates(
    *,
    review: Sequence[Mapping[str, object]],
    official_baseline: Mapping[str, object],
    limit: int = 3,
) -> list[dict[str, object]]:
    """Choose at most three separated V5 candidates for the Dashboard."""

    baseline_summary = _mapping(official_baseline["summary"], "v5_baseline.summary")
    baseline_allocation = _mapping(official_baseline["allocation"], "v5_baseline.allocation")
    eligible = [item for item in review if str(item.get("status")) == "robust_candidate"]
    eligible.sort(
        key=lambda item: (
            -float(_mapping(_mapping(item["candidate"], "v5_candidate")["summary"], "v5_candidate.summary")["sharpe_ratio"]),
            -float(_mapping(_mapping(item["candidate"], "v5_candidate")["summary"], "v5_candidate.summary")["annualized_return"]),
            str(_mapping(item["candidate"], "v5_candidate")["candidate_id"]),
        )
    )
    selected: list[Mapping[str, object]] = []
    for item in eligible:
        allocation = _mapping(_mapping(item["candidate"], "v5_candidate")["allocation"], "v5_candidate.allocation")
        if all(_allocation_distance(allocation, _mapping(chosen["candidate"], "v5_chosen")["allocation"]) > 0.05 for chosen in selected):
            selected.append(item)
        if len(selected) == limit:
            break
    labels = ("平衡增效观察候选", "不同结构观察候选", "低换手观察候选")
    result = []
    for rank, item in enumerate(selected, start=1):
        candidate = _mapping(item["candidate"], "v5_candidate")
        summary = _mapping(candidate["summary"], "v5_candidate.summary")
        pressure = _mapping(_mapping(item["pressure_cost"], "v5_pressure")["summary"], "v5_pressure.summary")
        allocation = _mapping(candidate["allocation"], "v5_candidate.allocation")
        result.append(
            {
                "rank": rank,
                "representation": labels[rank - 1],
                "candidate_id": candidate["candidate_id"],
                "allocation": dict(allocation),
                "policy": dict(_mapping(candidate["policy"], "v5_candidate.policy")),
                "summary": dict(summary),
                "pressure_summary": dict(pressure),
                "experiments": [dict(item) for item in _sequence(candidate.get("experiments") or [], "v5_candidate.experiments")],
                "delta_vs_baseline": {
                    metric: float(summary[metric]) - float(baseline_summary[metric])
                    for metric in ("annualized_return", "max_drawdown", "sharpe_ratio", "turnover_subsequent")
                },
                "allocation_changes_vs_baseline": {
                    key: float(allocation[key]) - float(baseline_allocation[key])
                    for key in baseline_allocation
                    if abs(float(allocation[key]) - float(baseline_allocation[key])) > EPSILON
                },
            }
        )
    return result
