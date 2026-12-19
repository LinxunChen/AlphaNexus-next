"""Relative checks for a change in observation time only. Never grants qualification."""

import json
import math

from .score_promotion_metrics import EPS, RULES
from .score_promotion_report import CONTRACTS

POLICY = "score-timing-promotion-v1"
RULE = json.loads((CONTRACTS / (POLICY + ".json")).read_bytes())


def check_definition(old, new):
    fixed = set(old) | set(new)
    fixed.difference_update(RULE["timing_delta"])
    if (
        old.keys() != new.keys()
        or old["version"] == new["version"]
        or any(old[k] != new[k] for k in fixed)
        or any(type(x["lag_sessions"]) is not int for x in (old, new))
        or not 0 <= new["lag_sessions"] < old["lag_sessions"]
    ):
        raise ValueError("时效切换只允许版本号和提前取值发生变化")


def _finite(x):
    return type(x) in (int, float) and math.isfinite(x)


def _worse(old, new):
    return not (_finite(old) and _finite(new)) or new + EPS < old


def _quality_changes(old, new, issues):
    for key in ("rank", "value", "distribution"):
        a, b = old[key], new[key]
        if a["passed"] and not b["passed"]:
            issues[key].append("原已通过的绝对检查退步")
        for group, data in a["support"].items():
            if any(b["support"][group][k] > data[k] for k in ("missing_days", "missing_months")):
                issues[key].append(f"{group} 支持缺口扩大")
        if key == "distribution":
            issues[key].extend(sorted(set(b["triggers"]) - set(a["triggers"])))
            continue
        for name, threshold in (("middle_low", 0), ("high_middle", 0), ("spread", RULES["economics"]["spread"])):
            prior, current = (q["differences"][name] for q in (a, b))
            if _finite(prior) and (not _finite(current) or (current <= threshold and _worse(prior, current))):
                issues[key].append(f"{name} 收益差出现或扩大缺口")
        for risk in RULE["risk_limits"]:
            before, after = (q["metrics"]["high"][risk] for q in (a, b))
            if _finite(before) and _worse(after, before):
                issues[key].append(f"高组 {risk} 上升或缺失")


def evaluate(study):
    """Consume only paired computations. The release path always rebuilds these inputs."""
    old, new = (study[k]["quality"] for k in ("revised", "exp"))
    paired = study["timing_only"]["comparison"]
    issues = {k: [] for k in ("rank", "value", "distribution", "strategy", "upgrade")}
    _quality_changes(old, new, issues)
    if not (
        study["rows"] == study["revised"]["valid"] == study["exp"]["valid"] == paired["common_days"]
        and old["mature_days"] == new["mature_days"] == paired["common_mature_days"] > 0
    ):
        issues["upgrade"].append("两版日历、逐日出分或成熟样本不完整")
    for key, bound in (("advantage", "minimum_gain"), ("spread", "minimum_spread_change")):
        prior, current = (paired["differences"][k][key] for k in ("old", "new"))
        if not (_finite(prior) and _finite(current)) or _worse(RULE[bound], current - prior):
            issues["rank"].append(f"{key} 下降或缺失")
    bias = [q["value"]["differences"]["middle_bias"] for q in (old, new)]
    if not all(map(_finite, bias)) or _worse(abs(bias[1]), abs(bias[0])):
        issues["value"].append("中档绝对偏差扩大或缺失")
    stress = paired["stress"]
    if not (
        stress["supported"] == stress["checks"] > 0
        and not stress["unsupported"]
        and not _worse(RULE["minimum_stress_gain"], stress["minima"].get("gain", {}).get("value"))
    ):
        issues["upgrade"].append("删月后排序优势下降或证据不足")
    account = study["strategy"]
    if account["skipped"]:
        issues["strategy"].append("月末信号缺失")
    for fee in RULE["fees_bps"]:
        data = account[str(fee)]
        if any(
            not _finite(data[k][m]) for k in ("full", "fixed75", "matched", "revised", "exp") for m in ("cagr", "dd")
        ):
            issues["strategy"].append("缺少有效对照")
        for metric in ("cagr", "dd"):
            if _worse(data["revised"][metric], data["exp"][metric]):
                issues["strategy"].append(f"{fee}基点 {metric} 退步")
    details = dict(
        rank="排序优势和高低组差距均未下降，高组风险未上升",
        value="中档偏差未扩大，原有样本不足继续披露",
        distribution="没有新增分布异常或扩大支持缺口，保留原调查项",
        strategy="三档交易成本下年化和回撤均未退步，不变更账户策略",
        upgrade="全量同日比较和删月压力复核通过，仅支持原资格内的取值时点切换",
    )
    return {k: dict(status="failed" if v else "passed", detail="，".join(v) or details[k]) for k, v in issues.items()}
