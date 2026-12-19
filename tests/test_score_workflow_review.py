import json

import pandas as pd
import pytest

from investment_assistant.score_workflow_review import DIMENSIONS, attribution, classify, holding_rows, margins


def rows(path, scores, labels=None):
    labels = labels or [0.01 * i for i in range(len(scores))]
    pd.DataFrame(
        [
            dict(
                signal_date=f"2020-{i + 1:02}-01",
                entry_date=f"2020-{i + 1:02}-02",
                exit_date=f"2021-{i + 1:02}-02",
                horizon=12,
                score=s,
                simple_excess=r,
            )
            for i, (s, r) in enumerate(zip(scores, labels, strict=True))
        ]
    ).to_csv(path, index=False)
    return path


def test_mapping_and_window_effects_are_reported_separately(tmp_path):
    old = rows(tmp_path / "old.csv", list(range(1, 10)))
    new = rows(tmp_path / "new.csv", [i * i / 10 for i in range(1, 11)])
    before = dict.fromkeys(DIMENSIONS, "same")
    after = dict(before, score_mapping="square", evaluation_cohort="expanded")
    report = attribution(before, after, old, new)
    assert report["common_cohort"]["G_delta"] == 0
    assert report["common_cohort"]["high_members_equal"]
    assert report["common_cohort"]["pure_mapping_attribution_allowed"]
    assert len(report["full_windows"]["added_origins"]) == 1
    assert report["full_windows"]["before"]["G"] != report["full_windows"]["after"]["G"]


@pytest.mark.parametrize("dimension", ["evaluation_rules", "return_model", "input_vintage"])
def test_changed_basis_does_not_claim_pure_mapping_gain(tmp_path, dimension):
    old = rows(tmp_path / "old.csv", list(range(1, 10)))
    meta = dict.fromkeys(DIMENSIONS, "same")
    result = attribution(meta, dict(meta, **{dimension: "changed"}), old, old)
    assert not result["common_cohort"]["pure_mapping_attribution_allowed"]
    if dimension == "evaluation_rules":
        assert result["common_cohort"]["G_delta"] is None


def test_changed_labels_not_attributable_and_missing_rows_not_dropped(tmp_path):
    old = rows(tmp_path / "old.csv", [1, 2, 3])
    new = rows(tmp_path / "new.csv", [1, 2, 3], [0.01, 0.02, 0.9])
    meta = dict.fromkeys(DIMENSIONS, "same")
    assert attribution(meta, meta, old, new)["common_cohort"]["G_delta"] is None
    frame = pd.read_csv(new)
    frame.loc[1, "score"] = float("nan")
    frame.to_csv(new, index=False)
    with pytest.raises(ValueError, match="nonfinite"):
        holding_rows(new)
    frame.loc[1, "score"] = 2
    pd.concat([frame, frame.iloc[:1]]).to_csv(new, index=False)
    with pytest.raises(ValueError, match="unique"):
        holding_rows(new)


def test_triage_does_not_turn_budget_exhaustion_into_impossibility():
    assert classify({"status": "finite_budget_complete_no_qualified_mapping"})["categories"] == [
        "finite_budget_exhausted"
    ]
    assert classify({"blockers": ["original_rank_economic_support_failed_or_insufficient"]})["categories"] == [
        "return_model_research_required"
    ]
    assert classify({"blockers": ["native_complete_year_support_insufficient"]})["categories"] == [
        "data_or_support_gap"
    ]
    assert classify({"execution_error": "bad CSV"})["categories"] == ["input_or_implementation_error"]
    with pytest.raises(ValueError, match="exhaustive"):
        classify({}, feasibility={"intersection_count": 0})
    result = classify({}, feasibility={"scope": "fixed tested family", "exhaustive": True, "intersection_count": 0})
    assert result["categories"] == ["constraints_infeasible_in_declared_scope"]
    assert result["automatic_rule_change"] is False


def test_margin_reads_bound_thresholds_and_has_no_new_veto():
    import numpy as np

    from investment_assistant.score_distribution import _shape, policy

    rules = policy()
    values = _shape(np.linspace(0.1, 9.9, 100), rules)
    report = dict(standard_id="bound", status="passed", rules=rules, full_period=values)
    first = margins(report)
    rules["maximum_uniform_cdf_distance"] = 0.02
    second = margins(report)

    def get(r):
        return next(x["headroom"] for x in r["margins"] if x["check"] == "uniform_cdf_distance")

    assert get(first) - get(second) == pytest.approx(0.1)
    assert second["status"] == "passed"
    json.dumps(second, allow_nan=False)


def test_economic_ratings_preserve_frozen_evidence_and_keep_shape_separate():
    from investment_assistant.score_history_standard import concentration_review

    checks = {name: dict(status=status) for name, status in (
        ("序准", "样本不足"), ("值准", "不通过"), ("分布", "通过"))}
    report = classify(dict(quality_checks=checks))
    assert report["quality_standard"] == "score-history-quality-v1"
    assert report["ratings"] == {"序准": checks["序准"], "值准": checks["值准"]}
    assert "分布" in checks
    assert not concentration_review(35/100)["review_triggered"]
    concentrated = concentration_review(351/1000)
    assert concentrated["review_triggered"]
    assert not concentrated["economic_veto"]
