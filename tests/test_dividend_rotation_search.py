"""Expression rotation preserves execution timing, finite budgets and rankings."""

import json

import numpy as np
import pandas as pd
import pytest

from investment_assistant.bounded_dividend_research import make_inputs
from investment_assistant.dividend_boundary_search import boundary_pool
from investment_assistant.dividend_optimization import CASES, signature
from investment_assistant.dividend_rotation_search import (
    PROFILE,
    delay_audit,
    joint_delay_audit,
    select_focus_reviews,
    select_reviews,
)
from investment_assistant.market_clock import sessions
from investment_assistant.native_score_research import sha
from investment_assistant.replay import replay_daily
from investment_assistant.score_evaluation import STANDARD, rank_candidates


def test_finite_rotation_preserves_single_technical_controls_and_native_proxy_cap():
    profile = json.loads(PROFILE.read_text())
    pool = boundary_pool(profile, [])
    assert len(pool) <= profile["expected_unique_candidates"] <= profile["maximum_unique_candidates"] == 900
    assert len({signature(row["coefficients"]) for row in pool}) == len(pool)
    assert {"drawdown_250d::low": 3.0} in [r["coefficients"] for r in pool]
    assert {"drawdown_250d::low": 3.0, "spread_absolute::high": 2.25} in [r["coefficients"] for r in pool]
    assert max(len(r["coefficients"]) for r in pool) <= 4
    assert profile["proxy_maximum_months_including_warmup"] == 18


def test_delay_batch_uses_previous_signal_and_neutral_first_month():
    days = pd.DatetimeIndex(sessions("2024-11-01", "2025-06-30", "CN"))
    price = np.exp(np.arange(len(days)) * 0.0004 + 0.04 * np.sin(np.arange(len(days)) / 12))
    frame = pd.DataFrame({"adj_open": price * 0.998, "adj_close": price, "cash_percent": 2.0}, index=days)
    inputs = make_inputs(frame, "2025-01-01", "2025-06-30")
    scores = np.array([10., 0., 8., 2., 7., 3.])
    daily = pd.DataFrame({"x": scores}, index=pd.DatetimeIndex(inputs.decision_dates))
    got = delay_audit([{"candidate_id": "test", "coefficients": {"x": 1.}}], {"short": (inputs, daily)})["short"]["test"]
    expected = replay_daily(inputs, np.r_[5., scores[:-1]])
    np.testing.assert_allclose([got["cagr"], got["max_drawdown"]], [expected.cagr, expected.max_drawdown], atol=1e-13)


def eligible(key, cagr, dd):
    return {"candidate_id": key, "coefficients": {"drawdown_250d::low": 1.0}, "active_expression_count": 1,
            "experiment_id": "test", "standard_id": "asset-score-evaluation-v1", "standard_sha256": sha(STANDARD),
            "checks": {k: True for k in json.loads(STANDARD.read_text())["hard_checks"]},
            "metrics": {"cagr": cagr, "max_drawdown": dd, "turnover": 0.1, "worst_rolling_excess": 0.01}}


def test_diagnostic_selection_keeps_original_common_order_and_all_native_comparisons():
    rows = [eligible("fast", 0.2, -0.09), eligible("gain", 0.15, -0.09), eligible("risk", 0.099, -0.05)]
    records = {c: rows for c in CASES}
    delays = {c: {r["candidate_id"]: {"double_improvement": r["candidate_id"] != "fast"} for r in rows} for c in CASES}
    reference = {c: {"metrics": {"cagr": 0.1, "max_drawdown": -0.1}} for c in CASES}
    selected, audit = select_reviews(records, delays, reference)
    assert [r["candidate_id"] for r in selected] == [r["candidate_id"] for r in rank_candidates(rows)[:2]]
    assert audit["gain_comparison_ids"] == ["gain"]
    assert audit["risk_comparison_ids"] == ["gain", "risk"]
    assert audit["comparisons_are_diagnostic_not_new_gates"] is True
    reference[CASES[2]]["metrics"]["cagr"] = 0.16
    assert select_reviews(records, delays, reference)[1]["gain_comparison_ids"] == []


@pytest.mark.parametrize("focus", [False, True])
def test_registration_and_review_list_are_saved_before_calculation(tmp_path, monkeypatch, focus):
    import investment_assistant.dividend_rotation_search as search

    profile = json.loads(PROFILE.read_text())
    parent, source, output = tmp_path / "previous", tmp_path / "source", tmp_path / "output"
    parent.mkdir()
    source.mkdir()
    (source / "evidence-manifest.json").write_text("frozen")
    saved = {c: {"coefficients": {"x": 1.}, "standard_sha256": sha(STANDARD)} for c in CASES}
    (parent / "B1209-review.json").write_text(json.dumps(saved))
    (parent / "evidence-manifest.json").write_text(json.dumps({"files": {"B1209-review.json": sha(parent / "B1209-review.json")}}))
    profile.update(frozen_source=str(source), references=[{"directory": str(parent), "id": "B1209"}], coarse_families=[{"x": [1.]}], expected_unique_candidates=1)
    if focus:
        profile.update(review_mode="c0471_refinement", joint_costs=[0.0005, 0.001])
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(profile))
    monkeypatch.setattr(search, "PROFILE", path)
    monkeypatch.setattr(search, "read_frozen", lambda _: ({"experiment_id": "source"}, {"case": (None, pd.DataFrame(columns=["x"]))}))
    monkeypatch.setattr(search, "output_directory", lambda p: (p.mkdir(), p)[1])

    def evaluate(pool, data, experiment_id, directory, stage):
        assert json.loads((directory / "preregistration.json").read_text())["evaluation_started"] is False
        return {c: [] for c in CASES}

    def review(*args):
        assert json.loads((output / "review-registration.json").read_text())["diagnostics_started"] is False

    monkeypatch.setattr(search, "evaluate_pool", evaluate)
    monkeypatch.setattr(search, "delay_audit", lambda *args: {})
    monkeypatch.setattr(search, "joint_delay_audit", lambda *args: {})
    monkeypatch.setattr(search, "review_candidate", review)
    assert search.run_rotation(output)["unique_candidates"] == 1


def test_joint_cost_and_delay_use_same_cost_baseline_and_scalar_execution():
    days = pd.DatetimeIndex(sessions("2024-11-01", "2025-06-30", "CN"))
    price = np.exp(np.arange(len(days)) * 0.0004 + 0.04 * np.sin(np.arange(len(days)) / 12))
    frame = pd.DataFrame({"adj_open": price * 0.998, "adj_close": price, "cash_percent": 2.0}, index=days)
    inputs = make_inputs(frame, "2025-01-01", "2025-06-30")
    scores = np.array([10., 0., 8., 2., 7., 3.])
    daily = pd.DataFrame({"x": scores}, index=pd.DatetimeIndex(inputs.decision_dates))
    result = joint_delay_audit([{"candidate_id": "test", "coefficients": {"x": 1.}}], {"short": (inputs, daily)}, [0.0005, 0.001])["short"]["test"]
    for row in result["joint"]:
        c = replay_daily(inputs, np.r_[5., scores[:-1]], friction=row["friction"])
        b = replay_daily(inputs, np.full(6, 5.), friction=row["friction"])
        np.testing.assert_allclose([row["cagr"], row["max_drawdown"], row["baseline_cagr"]], [c.cagr, c.max_drawdown, b.cagr], atol=1e-13)
    expected = replay_daily(inputs, scores, friction=0.001)
    np.testing.assert_allclose(result["original_cost_001"]["cagr"], expected.cagr, atol=1e-13)


def test_focus_requires_native_gain_all_drawdowns_and_all_joint_pressures():
    rows = [eligible("joint_bad", .3, -.05), eligible("gain", .2, -.07), eligible("native_bad", .18, -.08), eligible("risk", .15, -.06)]
    records = {c: json.loads(json.dumps(rows)) for c in CASES}
    records[CASES[2]][2]["metrics"]["cagr"] = .09
    delays = {c: {r["candidate_id"]: {"double_improvement": True} for r in rows} for c in CASES}
    joint = {c: {r["candidate_id"]: {"original_cost_001": {"double_improvement": True}, "joint": [{"double_improvement": r["candidate_id"] != "joint_bad"}]} for r in rows} for c in CASES}
    reference = {c: {"metrics": {"cagr": .1, "max_drawdown": -.1}} for c in CASES}
    chosen, views = select_focus_reviews(records, delays, joint, reference)
    assert views["focus_ids_in_common_order"] == ["gain", "risk"]
    assert views["risk_representative_ids"] == ["risk"]
    assert views["strict_native_representative_ids"] == ["gain"]
    assert [r["candidate_id"] for r in chosen] == ["joint_bad", "gain", "risk"]
    records[CASES[1]][1]["metrics"]["max_drawdown"] = -.11
    assert select_focus_reviews(records, delays, joint, reference)[1]["focus_ids_in_common_order"] == ["risk"]


def test_refinement_profile_has_fixed_unique_pool_and_unchanged_proxy_cap():
    profile = json.loads((PROFILE.parent / "563020-refinement-v6.json").read_text())
    pool = boundary_pool(profile, [])
    assert len(pool) == len({signature(r["coefficients"]) for r in pool}) == profile["expected_unique_candidates"] == 751
    assert profile["proxy_maximum_months_including_warmup"] == 18
    assert profile["joint_costs"] == [0.0005, 0.001]
