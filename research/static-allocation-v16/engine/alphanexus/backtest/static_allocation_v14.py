"""V14 contract for the fixed monthly 3/30 static-allocation study."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from alphanexus.backtest.static_allocation_parameters import fingerprint
from alphanexus.backtest.static_allocation_v13 import V13_PROTOCOL
from alphanexus.backtest.static_allocation_v13_research import _whole_policy, run_static_allocation_v13

# Keep search coverage and every allocation / robustness gate identical to
# V13.1.  The only investment-execution change is the pre-committed monthly
# 3 percentage point / 30 percent relative-drift rule.
V14_PROTOCOL: dict[str, Any] = {
    **V13_PROTOCOL,
    "version": "static-v14",
    "fixed_search_policy": "monthly_3pp_or_30pct",
    "rule_sensitivity": "fixed_after_v13_1_review",
}


def monthly_3_30_policy(core_weight: float) -> Any:
    return _whole_policy(frequency="monthly", absolute=0.03, relative=0.30, core_weight=core_weight)


def run_static_allocation_v14(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Run the V13.1 coverage engine under V14's frozen execution policy."""
    config = kwargs["config"]
    core_weight = float(config["portfolio_layer"]["core_weight"])
    result = run_static_allocation_v13(
        *args,
        **kwargs,
        fixed_policy_override=monthly_3_30_policy(core_weight),
        include_rebalancing_sensitivity=False,
        run_contract_protocol=V14_PROTOCOL,
        extra_implementation_paths=(
            Path(__file__),
            Path(__file__).parents[1] / "reporting" / "static_allocation_v14.py",
        ),
    )
    result["research_version"] = "V14"
    result["protocol"] = V14_PROTOCOL
    result["protocol_hash"] = fingerprint(V14_PROTOCOL)
    result["rebalancing_selection"] = {
        "policy": monthly_3_30_policy(core_weight).as_dict(),
        "status": "fixed_after_targeted_review",
        "reason": "月度 3/30 在已完成的代表性规则复核中保留相同回撤、较低交易负担和足够的触发灵敏度；V14 不再重新优化规则。",
    }
    primary = next(
        (item for item in result.get("representatives", []) if "全局均衡型" in str(item.get("style", ""))),
        None,
    )
    dominated_by: list[str] = []
    if primary is not None:
        current = primary["summary"]
        for item in result.get("historical_compatibility", {}).get("anchors", []):
            classification = item.get("classification", {})
            summary = item.get("summary", {})
            if not classification.get("hard_robustness_passed"):
                continue
            comparisons = (
                float(summary["annualized_return"]) >= float(current["annualized_return"]) - 1e-12,
                float(summary["max_drawdown"]) >= float(current["max_drawdown"]) - 1e-12,
                float(summary["sharpe_ratio"] or -999.0) >= float(current["sharpe_ratio"] or -999.0) - 1e-12,
                float(summary["annualized_turnover_subsequent"])
                <= float(current["annualized_turnover_subsequent"]) + 1e-12,
            )
            strict = (
                float(summary["annualized_return"]) > float(current["annualized_return"]) + 1e-12
                or float(summary["max_drawdown"]) > float(current["max_drawdown"]) + 1e-12
                or float(summary["sharpe_ratio"] or -999.0) > float(current["sharpe_ratio"] or -999.0) + 1e-12
                or float(summary["annualized_turnover_subsequent"])
                < float(current["annualized_turnover_subsequent"]) - 1e-12
            )
            if all(comparisons) and strict:
                dominated_by.append(str(item["label"]))
    result["search"]["historical_regression"] = {"passed": not dominated_by, "dominated_by": dominated_by}
    if dominated_by:
        result["search"]["review_complete"] = False
        result["historical_compatibility"]["complete"] = False
        result["historical_compatibility"]["reason"] = "历史候选在同口径下严格支配本轮全局均衡型：" + "、".join(dominated_by)
    return result
