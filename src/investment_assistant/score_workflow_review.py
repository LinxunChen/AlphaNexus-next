"""Offline change attribution and failure triage; never changes financial rules."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from .forecast_opportunity import simple_outcomes
from .forecast_research import groups
from .score_history_standard import concentration_review, economic_ratings, standard

DIMENSIONS = (
    "return_model",
    "score_mapping",
    "input_vintage",
    "evaluation_cohort",
    "evaluation_rules",
    "execution_rules",
)
KEYS = ["signal_date", "entry_date", "exit_date", "horizon"]


def holding_rows(path):
    path = Path(path)
    if path.suffix == ".csv":
        frame = pd.read_csv(path, float_precision="round_trip")
    else:
        value = json.loads(path.read_text())
        frame = pd.DataFrame(value["rows"] if isinstance(value, dict) else value)
    if "horizon" not in frame:
        frame["horizon"] = 12
    if frame.empty or frame.horizon.nunique() != 1 or not set(KEYS) <= set(frame):
        raise ValueError("unique complete holding identities and one horizon required")
    if frame[KEYS].isna().any().any() or frame.duplicated(KEYS).any():
        raise ValueError("unique complete holding identities and one horizon required")
    if "simple_excess" not in frame:
        frame = simple_outcomes(frame)
    if "score" not in frame:
        frame["score"] = frame["prediction"]
    if not np.isfinite(frame[["score", "simple_excess"]].to_numpy(dtype=float)).all():
        raise ValueError("missing/nonfinite score or outcomes; do not drop rows")
    return frame.set_index(KEYS).sort_index()


def rank_result(frame):
    if frame.empty:
        return dict(n=0, G=None, high_origins=[])
    selected = groups(frame.score) == "high"
    high = frame.loc[selected]
    return dict(
        n=len(frame),
        G=float(high.simple_excess.mean() - frame.simple_excess.mean()) if len(high) else None,
        high_origins=[list(k) for k in high.index],
    )


def attribution(before, after, old_rows, new_rows):
    """Separate same-label common-cohort mapping effects from window/vintage effects."""
    if not all(k in before and k in after for k in DIMENSIONS):
        raise ValueError("all six change dimensions must be explicit")
    old, new = holding_rows(old_rows), holding_rows(new_rows)
    keys = old.index.intersection(new.index)
    a, b = old.loc[keys], new.loc[keys]
    labels_equal = bool(len(keys)) and np.array_equal(a.simple_excess.to_numpy(), b.simple_excess.to_numpy())
    # Cash/currency/clock definitions must be embedded in evaluation_rules; changed
    # rules cannot be attributed to mapping even when numbers happen to coincide.
    comparable = labels_equal and before["evaluation_rules"] == after["evaluation_rules"]
    mapping_only = (
        comparable
        and before["return_model"] == after["return_model"]
        and before["input_vintage"] == after["input_vintage"]
    )
    left, right = rank_result(a), rank_result(b)
    delta = right["G"] - left["G"] if comparable and left["G"] is not None and right["G"] is not None else None
    return dict(
        status="passed",
        scope="change disclosure, not model or release qualification",
        dimensions={k: dict(before=before[k], after=after[k], changed=before[k] != after[k]) for k in DIMENSIONS},
        common_cohort=dict(
            status="comparable" if comparable else "not_comparable",
            n=len(keys),
            labels_equal=labels_equal,
            before=left,
            after=right,
            G_delta=delta,
            high_members_equal=left["high_origins"] == right["high_origins"],
            pure_mapping_attribution_allowed=mapping_only,
        ),
        full_windows=dict(
            before=rank_result(old),
            after=rank_result(new),
            added_origins=[list(k) for k in new.index.difference(old.index)],
            removed_origins=[list(k) for k in old.index.difference(new.index)],
        ),
        interpretation="Only identical-label, identical-rule common cohorts support mapping attribution; strategy results require their own four controls.",
    )


def margins(distribution):
    """Read thresholds from the bound report, not a copied asset-specific policy."""
    rules, full = distribution["rules"], distribution["full_period"]
    rows = []

    def add(name, value, low=None, high=None):
        distances = ([value - low] if low is not None else []) + ([high - value] if high is not None else [])
        rows.append(dict(check=name, value=value, lower=low, upper=high, headroom=min(distances),
                         qualification_gate=rules.get("shape_policy") != "diagnostic"))

    add("median", full["median"], *rules["median_bounds"])
    for i, value in enumerate(full["fixed_bin_masses"]):
        add("fixed_bin_" + str(i), value, *rules["fixed_bin_mass_bounds"])
    for field, key in [
        ("uniform_cdf_distance", "maximum_uniform_cdf_distance"),
        ("maximum_sliding_interval_mass", "maximum_sliding_interval_mass"),
        ("near_endpoint_mass", "maximum_near_endpoint_combined_mass"),
        ("near_lower_mass", "maximum_near_endpoint_each_mass"),
        ("near_upper_mass", "maximum_near_endpoint_each_mass"),
        ("exact_endpoint_mass", "maximum_exact_endpoint_mass"),
    ]:
        add(field, full[field], high=rules[key])
    result = dict(
        status=distribution["status"],
        standard=distribution["standard_id"],
        margins=rows,
        use="diagnostic only; no new veto or automatic recalibration",
        annual=distribution.get("annual", {}),
        rolling_12_month=distribution.get("rolling_12_month", {}),
    )
    if rules.get("shape_policy") == "diagnostic":
        result["concentration_review"] = concentration_review(full["maximum_sliding_interval_mass"])
    return result


def classify(result, *, feasibility=None):
    """Classify evidence, not error prose. Failure alone is never an impossibility proof."""
    status = result.get("status", result.get("objective_status"))
    blockers = result.get("blockers", [])
    checks = result.get("checks", {})
    failed = [k for k, v in checks.items() if v != "passed"]
    categories = []
    if status == "limited_research_complete":
        categories.append("limited_research_completed")
        if result.get("qualification_blockers"):
            categories.append("data_or_support_gap")
    if result.get("execution_error"):
        categories.append("input_or_implementation_error")
    economic = [x for x in blockers if "rank_economic" in x or "purpose_requires" in x or x == "original_rank_failed"]
    if set(blockers) - set(economic) or any(v == "insufficient" for v in checks.values()) or status == "insufficient":
        categories.append("data_or_support_gap")
    if economic:
        categories.append("return_model_research_required")
    if status == "distribution_review_required":
        categories.append("distribution_investigation_required")
    if checks.get('source_rank') == 'not_passed' and 'return_model_research_required' not in categories:
        categories.append('return_model_research_required')
    if feasibility is not None:
        # A diagnostic receipt must name scope and a complete search; no general
        # claim based on running out of candidates or finding one failed boundary.
        if not feasibility.get("scope") or feasibility.get("exhaustive") is not True:
            raise ValueError("bounded exhaustive feasibility scope required")
        if feasibility.get("intersection_count") == 0:
            categories.append("constraints_infeasible_in_declared_scope")
    if not categories:
        categories.append(
            "passed"
            if status in {"passed", "score_prerequisite_passed"}
            else "finite_budget_exhausted"
            if status == "finite_budget_complete_no_qualified_mapping"
            else "mapping_or_acceptance_failure"
        )
    actions = dict(
        limited_research_completed="有限研究完成；保留各项失败和不足，不能打包发布或继承评分资格",
        input_or_implementation_error="repair reader/checker before financial search",
        data_or_support_gap="identify missing evidence; no mapping can create observations",
        return_model_research_required="return to economic research with separately authorized scope",
        distribution_investigation_required="检查已有评分曲线并补充分布原因与证据；不继续搜索映射",
        constraints_infeasible_in_declared_scope="stop this fixed-map search; review constraints with explicit authorization",
        finite_budget_exhausted="stop; not proof of impossibility; inspect repeated constraint failures before any new budget",
        mapping_or_acceptance_failure="continue only within remaining frozen budget; inspect role/calendar/precision first",
        passed="prepare strategy and engineering evidence; no automatic live promotion",
    )
    report = dict(
        categories=categories,
        failed_checks=failed,
        blockers=blockers,
        actions=[actions[k] for k in categories],
        user_message=("序准不通过：先检查数据和评价口径，再优化评分算法；停止末端映射调优。"
                      if 'return_model_research_required' in categories else
                      "有限研究已完成；样本不足和失败仍保留，未授予评分或发布资格。" if 'limited_research_completed' in categories else
                      "样本不足：补充证据，不能靠映射凑通过。" if 'data_or_support_gap' in categories else
                      "分布调查尚未完成，需核对已有曲线和原因。" if 'distribution_investigation_required' in categories else
                      "分别核对序准与值准评级、分布调查和策略功能验收。"),
        automatic_rule_change=False,
    )
    if "quality_checks" in result:
        report["quality_standard"] = standard()["standard_id"]
        report["ratings"] = economic_ratings(result["quality_checks"])
    return report
