"""Exact explanations bound to one score; no dashboard-driven or causal narrative."""

import math
from typing import Any

from .pipeline import digest


def additive_explanation(identity: dict, factors: list[dict], *, baseline: float = 5.0) -> dict:
    if not factors or len({factor["id"] for factor in factors}) != len(factors):
        raise ValueError("unique actual factors required")
    rows = []
    for factor in factors:
        subscore, coefficient = factor["subscore"], factor["coefficient"]
        if not all(
            isinstance(v, (float, int)) and not isinstance(v, bool) and math.isfinite(v)
            for v in [subscore, coefficient]
        ):
            raise ValueError("finite exact factors required")
        value = coefficient * (subscore - baseline)
        transform = factor.get("contribution_transform")
        if transform:
            if transform != {"kind": "asymmetric_tanh", "gamma": 0.25, "scale": 5.0}:
                raise ValueError("unknown contribution transform")
            value *= 1 + transform["gamma"] * math.tanh(value / transform["scale"])
        rows.append({**factor, "contribution": value})
    raw = baseline + sum(row["contribution"] for row in rows)
    score = min(10.0, max(0.0, raw))
    result = {
        **identity,
        "kind": "exact_additive",
        "baseline": baseline,
        "factors": rows,
        "raw_score": raw,
        "clip_adjustment": score - raw,
        "score": score,
        "explanation_version": "exact-additive-v1",
    }
    if identity.get('final_score_mapping'):
        from .fixed_score_warp import map_scores, parameters
        mapping = parameters([], dict(mapping=identity['final_score_mapping'], reference=dict(
            cutoff='1900-01-01', signal_dates=[], minimum_n=0, minimum_years=0)))
        final = float(map_scores([score], mapping)[0])
        result.update(pre_mapping_score=score, final_mapping_adjustment=final-score, score=final,
                      explanation_version='exact-additive-fixed-map-v1')
    result["record_id"] = digest(result)
    return result


def change_explanation(current: dict, previous: dict | None, trading_days: list[str]) -> dict:
    if previous is None:
        return {"status": "unavailable", "reason": "暂无可比分数"}
    for key in ["symbol", "model_version", "explanation_version", "record_kind", "reference_contract", "final_score_mapping"]:
        if current.get(key) != previous.get(key):
            return {"status": "incomparable", "reason": "模型版本、解释参照或原始/重算记录变化，暂停直接比较"}
    if current["date"] not in trading_days or previous["date"] not in trading_days:
        return {"status": "incomparable", "reason": "比较日期不在已验证交易日中"}
    gap = trading_days.index(current["date"]) - trading_days.index(previous["date"])
    if gap <= 0:
        return {"status": "incomparable", "reason": "无更早有效交易日"}
    if current["kind"] != "exact_additive" or previous["kind"] != "exact_additive":
        return {"status": "incomparable", "reason": "该算法尚未接入变化解释"}
    old = {row["id"]: row for row in previous["factors"]}
    if set(old) != {row["id"] for row in current["factors"]} or current["baseline"] != previous["baseline"]:
        return {"status": "incomparable", "reason": "模型构成或计算中心变化，暂停直接比较"}
    rows = []
    for row in current["factors"]:
        if (row["coefficient"] != old[row["id"]]["coefficient"]
                or row.get("contribution_transform") != old[row["id"]].get("contribution_transform")):
            return {"status": "incomparable", "reason": "模型系数变化，暂停直接比较"}
        rows.append(
            {
                "id": row["id"],
                "label": row["label"],
                "contribution": row["contribution"] - old[row["id"]]["contribution"],
            }
        )
    adjustment = current["clip_adjustment"] - previous["clip_adjustment"]
    if current.get('final_score_mapping'):
        rows.append(dict(id='final_score_mapping', label='末端映射调整',
            contribution=current['final_mapping_adjustment']-previous['final_mapping_adjustment']))
    return {
        "status": "available",
        "from_date": previous["date"],
        "to_date": current["date"],
        "sessions": gap,
        "label": "较前日变化" if gap == 1 else f"{previous['date']} 至 {current['date']}，跨 {gap} 个交易日",
        "factors": rows,
        "clip_adjustment": adjustment,
        "score": current["score"] - previous["score"],
        "previous_score": previous["score"],
        "current_score": current["score"],
        "previous_clip_adjustment": previous["clip_adjustment"],
        "current_clip_adjustment": current["clip_adjustment"],
    }


def summary(explanation: dict[str, Any]) -> str:
    if explanation.get("kind") == "exact_rule":
        return "当前模型中，" + explanation["active_branch"]["description"]
    rows = sorted(
        [row for row in explanation.get("factors", []) if abs(row["contribution"]) >= 0.05],
        key=lambda row: (-abs(row["contribution"]), row["id"]),
    )[:3]
    if not rows:
        return "当前模型中，各项贡献较小或相互抵消；完整结果见详情。"
    return (
        "当前模型中，"
        + "；".join(
            f"{row['label']}{'加分' if row['contribution'] > 0 else '减分'} {abs(row['contribution']):.3f}"
            for row in rows
        )
        + "。"
    )
