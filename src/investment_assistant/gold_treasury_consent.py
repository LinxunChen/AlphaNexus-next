"""One reviewed 518850 study. No production input, calendar or simulation exceptions."""

from pathlib import Path

from .pipeline import digest

STUDY = "9b78416cadaf8aa199791a91eb4e260d97e9d4b83bd31c78675a94935f005d9b"
SCOPE = "1546815470202702e0bf4b8a758fcbbe512ab9228437d8616e072012fa383df9"
MANIFEST = "3861a782b500b87e434d14b8681a870684b29a97c36ca824c98bb849d2496d1d"
COMPARISON = "75cf1d2e544365f452e85feeba4c849ab25c3c2c7687e9d84e751407053b0ab0"


def review(study):
    from .score_promotion_research import checked, read

    ref = study.get("exception_review")
    if ref is None:
        return None
    original = {k: v for k, v in study.items() if k not in ("_frozen_sources", "_trial_path")}
    if digest(original) != STUDY or ref["sha256"] != SCOPE:
        raise ValueError("黄金专项批准仅适用于原登记版本、输入与评价窗口")
    evidence = read(checked(Path.cwd(), ref))
    for key in ("reviewed", "previous", "old_result", "reconstruction"):
        checked(Path.cwd(), evidence[key])
    return evidence


def historical_rates(study, path):
    from .score_promotion_research import reference

    if not review(study):
        return False
    if reference(path)["sha256"] != MANIFEST:
        raise ValueError("专项历史时点例外不适用于其他日线、期次或观察原件")
    return True


def replacement(study, comparison):
    evidence = review(study)
    if not evidence:
        return comparison
    if digest(comparison) != COMPARISON:
        raise ValueError("实际换版结果与逐项批准的五项报告不同")
    return dict(
        status="passed",
        passed=True,
        reasons=[
            "本版特批。仅历史财政部发布时间允许明确推定，线上须按推理时实收最新有效值。"
            "原换版标准未过。" + "。".join(comparison["reasons"])
        ],
        original=comparison,
        exception_review=study["exception_review"],
        reviewed=evidence["reviewed"],
    )


def review_time(report, rid, approval):
    """Verify the original five-column filing and its exact machine transcript separately."""
    from .score_promotion_research import checked, read

    ref = report["replacement"]["exception_review"]
    if rid != "a1a43e13e8b6c2d406547e1d031f73790c804aba6313bf3d37db815f57357e2f" or ref["sha256"] != SCOPE:
        raise ValueError("批准只对应本次已呈交的黄金报告")
    evidence = read(checked(Path.cwd(), ref))
    if (
        report["replacement"]["reviewed"] != evidence["reviewed"]
        or approval.get("reviewed") != evidence["reviewed"]
        or any(approval.get(k) != evidence[k] for k in ("user_reference", "approved_at", "statement"))
    ):
        raise ValueError("会话、批准时间或已审阅的报告不一致")
    checked(Path.cwd(), evidence["reviewed"])
    return evidence["reviewed_at"]
