"""Bind the eight engineering gates to the formal decision, switch and scheduled worker."""

import json
from datetime import datetime

from .score_promotion_report import IDENTITY, STANDARD, validate_package
from .score_release_workflow import check_ref


def validate_promotion(value, handoff, matches, evidence, started):
    """The caller has checked every evidence fingerprint, all eight gates and the worker interval."""
    proofs = handoff["promotion"]
    ledger = evidence(proofs["ledger"])
    pack_path = evidence(proofs["package"])
    package = json.loads(pack_path.read_text())
    archived = validate_package(package, ledger, require_approval=True)
    report_id = archived["report_id"]
    if archived["decision"] == "timing_eligible" and value.get("stage") != archived["timing_policy"]["stage"]:
        raise ValueError("时效切换的验收不能授予评分资格")
    published = json.loads(evidence(handoff["artifacts"]["score_meaning"]).read_text())
    extra = {"report_id", "decision", "filed_at", "approval"}
    if archived.get("timing_exception"):
        if (archived.get("original_decision") != "ineligible"
                or archived["timing_exception"] != archived["approval"].get("timing_exception")):
            raise ValueError("分组回撤例外与同版本的用户批准不匹配")
        extra.update({"timing_exception", "original_decision"})
    if (
        value["quality_standard"] != STANDARD
        or value["promotion_report_id"] != report_id
        or value["market"] != package["market"]
        or any(archived[k] != value[k] for k in IDENTITY)
        or {k: v for k, v in archived.items() if k not in extra} != published
    ):
        raise ValueError("八项验收未绑定已呈交并获准的同一晋升报告")
    ready = json.loads(evidence(proofs["readiness"]).read_text())
    applied = json.loads(evidence(proofs["apply"]).read_text())
    spec = json.loads(check_ref(ready["inputs"]["spec"]).read_text())
    keys = (*IDENTITY, "tracking_id", "target")
    if (
        ready.get("schema_version") != "score-release-readiness-v1"
        or ready.get("status") != "prepared"
        or ready["identity"]["stage"] != ("research-observation" if archived["decision"] == "timing_eligible" else "qualified-score")
        or ready["identity"] != spec["identity"]
        or any(ready["identity"][k] != value[k] for k in keys)
        or ready["promotion"]["report_id"] != report_id
        or spec["package"]["sha256"] != proofs["package"]["sha256"]
    ):
        raise ValueError("工程准备记录、正式预检包与晋升报告不同")
    if (
        applied.get("changes_live_state") is not True
        or applied.get("status") != "score_prerequisite_passed"
        or any(applied[k] != value[k] for k in IDENTITY)
        or applied.get("promotion_report_id") != report_id
        or applied.get("preflight_sha256") != proofs["package"]["sha256"]
    ):
        raise ValueError("缺少同报告、同版本的实际切换回执")
    consent = archived["approval"]["approved_at"]
    when = datetime.fromisoformat(applied["applied_at"])
    tick = json.loads(evidence(value["gates"]["automatic_monitor"]["worker_tick"]).read_text())
    if not (datetime.fromisoformat(consent) <= when and started <= when <= datetime.fromisoformat(tick["started_at"])):
        raise ValueError("正式切换必须在批准之后、真实巡检之前")
    if ready["promotion"].get("factor_registration_required"):
        from .factor_model_registry import verify_switch
        verify_switch(spec["primary_db"], applied, archived["factor_qualification"])
    if not any(
        q.get("rule") == STANDARD.replace("-", "_")
        and q["actual"].get("version_binding") is True
        and q["actual"].get("current_coverage") is True
        and q["actual"].get("archive_id")
        and q["actual"].get("model_definition_id") == value["model_definition_id"]
        and q["actual"]["quality"].get("report_id") == report_id
        and q["actual"]["quality"].get("approved_at") == consent
        for q in matches
    ):
        raise ValueError("缺少同报告、同批准且覆盖当期的真实逐日评分巡检")
    return report_id
