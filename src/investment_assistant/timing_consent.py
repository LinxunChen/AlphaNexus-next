"""A dated, report-specific exception. The archived checks remain unchanged."""

from .score_timing_promotion import _finite, _quality_changes

REPORT = "477b53ee27173a8b1ac7256140bab9a9dd66ad97994a8a5d3f5038bcc612955d"
MODEL = "159209-PCDD-RESEARCH-OBS-v3"
DEFINITION = "b46cfff54fec8be369cadec651f50c89a6e05c528ecf560e44241f40d4903bd4"
ALLOWED = ("holding_drawdown", "tail_drawdown")
LIMIT = 0.0025


def exception_evidence(report):
    if (
        report.get("report_id") != REPORT
        or report.get("asset") != "159209"
        or report.get("model_version") != MODEL
        or report.get("model_definition_id") != DEFINITION
        or report.get("upgrade_mode") != "timing"
        or report.get("strategy_scope") != "score_only"
        or report["timing_policy"]["id"] != "score-timing-review-20261215"
        or report["timing_policy"]["stage"] != "research_observation_unqualified"
        or report["timing_policy"]["scope"] != "same_qualification_only"
        or report["rows"] != 419
        or report["availability"]["missing"]
    ):
        raise ValueError("分组回撤例外仅限已呈交的 159209 v3 本轮报告")
    old, new = report["prior_metrics"], report["metrics"]
    issues = {k: [] for k in ("rank", "value", "distribution")}
    _quality_changes(old, new, issues)
    reasons = [f"高组 {k} 上升或缺失" for k in ALLOWED]
    if (
        issues != dict(rank=reasons, value=[], distribution=[])
        or report["checks"]["rank"] != dict(status="failed", detail="，".join(reasons))
        or any(report["checks"][k]["status"] != "passed" for k in ("value", "distribution", "strategy", "upgrade"))
    ):
        raise ValueError("原有其他风险、样本或晋升要求不可放宽")
    bounds = {}
    for k in ALLOWED:
        before, after = (q["rank"]["metrics"]["high"][k] for q in (old, new))
        if not (_finite(before) and _finite(after) and 0 <= before < after <= before + LIMIT):
            raise ValueError("分组回撤缺证或超出本轮单项上限")
        bounds[k] = dict(before=before, after=after, increase=after - before, max_increase=LIMIT)
    return dict(schema_version="timing-consent-v1", report_id=REPORT, group="high", bounds=bounds)


def apply_consent(report, auth):
    if not auth or "timing_exception" not in auth:
        return report
    evidence = exception_evidence(report)
    if auth["timing_exception"] != evidence or report["decision"] != "ineligible":
        raise ValueError("分组回撤例外与原审批不符")
    return dict(report, original_decision=report["decision"], decision="timing_eligible", timing_exception=evidence)
