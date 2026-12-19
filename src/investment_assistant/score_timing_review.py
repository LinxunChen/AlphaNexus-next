"""Bounded, observed-result timing review. Keep the approved A500 policy byte-for-byte intact."""

import json
import math
from numbers import Real

from .score_promotion_report import CONTRACTS
from .score_timing_promotion import _finite, _quality_changes, _worse

POLICY = "score-timing-review-20261215"
RULE = json.loads((CONTRACTS / (POLICY + ".json")).read_bytes())


def evaluate(study):
    old, new = (study[k]["quality"] for k in ("revised", "exp"))
    paired = study["timing_only"]["comparison"]
    issues = {k: [] for k in ("rank", "value", "distribution", "strategy", "upgrade")}
    _quality_changes(old, new, issues)
    if not (
        study["rows"] == study["revised"]["valid"] == study["exp"]["valid"] == paired["common_days"]
        and old["mature_days"] == new["mature_days"] == paired["common_mature_days"] > 0
    ):
        issues["upgrade"].append("原生日历或成熟样本不齐")
    limit = RULE["max_decline"]

    def compare(key, label, a, b, margin):
        if not (_finite(a) and _finite(b)):
            issues[key].append(label + "缺证")
        elif _worse(a - margin, b):
            issues[key].append(f"{label}下降{100 * (a - b):.4f}个百分点，允许{margin * 100:.2f}")

    for k, label in [("advantage", "排序优势"), ("spread", "高低组差距")]:
        compare("rank", label, *(paired["differences"][x][k] for x in ("old", "new")), limit)
    bias = [s["value"]["differences"]["middle_bias"] for s in (old, new)]
    compare("value", "中档偏差表现", *(-abs(x) if _finite(x) else None for x in bias), limit)
    stress = paired["stress"]
    if stress["supported"] != stress["checks"] or stress["checks"] <= 0 or stress["unsupported"]:
        issues["upgrade"].append("删月样本不足")
    compare("upgrade", "最差删月排序优势", 0, stress["minima"].get("gain", {}).get("value"), RULE["max_stress_decline"])
    account = study["strategy"]
    if account["skipped"]:
        issues["strategy"].append("缺月末信号")
    for fee in RULE["fees_bps"]:
        data = account[str(fee)]
        if any(
            not isinstance(data[k][v], Real) or isinstance(data[k][v], bool) or not math.isfinite(data[k][v])
            for k in ("full", "fixed75", "matched", "exp", "revised")
            for v in ("cagr", "dd", "weight")
        ):
            issues["strategy"].append("缺少有效对照")
        for key, label, margin in [("cagr", "年化", limit), ("dd", "最大回撤表现", 0)]:
            compare("strategy", str(fee) + "基点" + label, data["revised"][key], data["exp"][key], margin)
    if study["strategy_replay"]["status"] != "passed":
        issues["strategy"].append(study["strategy_replay"]["detail"])
    details = dict(
        rank="排序两项各自符合容差，高组风险未升",
        value="中档偏差在容差内，无新增失格",
        distribution="无新增调查或支持缺口",
        strategy="各档年化在容差内，回撤未扩大",
        upgrade="逐日覆盖完整，删月复核在容差内",
    )
    return {k: dict(status="failed" if v else "passed", detail="，".join(v) or details[k]) for k, v in issues.items()}
