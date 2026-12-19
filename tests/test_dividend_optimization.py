"""Bounded adaptive search and quantitative reporting match shared contracts."""

import json

import numpy as np
import pandas as pd

from investment_assistant.bounded_dividend_research import make_inputs
from investment_assistant.dividend_optimization import (
    PROFILE,
    choose_seeds,
    coarse_pool,
    extend_pool,
    focused,
    quantitative_constraints,
    signature,
)
from investment_assistant.market_clock import sessions
from investment_assistant.native_score_research import sha
from investment_assistant.replay import replay_daily, rolling_and_stage_guard, worst_rolling_excess
from investment_assistant.score_evaluation import STANDARD


def test_finite_pool_covers_core_and_does_not_duplicate_zero_weight_families():
    profile = json.loads(PROFILE.read_text())
    pool = coarse_pool(profile)
    assert len(pool) == 909
    assert len({signature(row["coefficients"]) for row in pool}) == 909
    assert sum(focused(row) for row in pool) == 108
    assert all(1 <= len(row["coefficients"]) <= 3 and all(v in (0.5, 1, 1.5) for v in row["coefficients"].values()) for row in pool)
    assert all(list(row["coefficients"]) == sorted(row["coefficients"]) for row in pool)


def eligible(candidate_id, coefficients, cagr, **changes):
    standard = json.loads(STANDARD.read_text())
    return {"candidate_id": candidate_id, "coefficients": coefficients, "active_expression_count": len(coefficients),
            "experiment_id": "test", "standard_id": standard["standard_id"], "standard_sha256": sha(STANDARD),
            "checks": {k: True for k in standard["hard_checks"]},
            "metrics": {"cagr": cagr, "max_drawdown": -0.1, "turnover": 0.3, "worst_rolling_excess": 0.01}, **changes}


def test_seeds_obey_shared_economic_ranking_and_include_focused_core():
    profile = json.loads(PROFILE.read_text())
    core = {"dy_percentile_10y::high": 0.5, "ma250_deviation::low": 1, "spread_absolute::high": 0.5}
    rows = [eligible("a", {"momentum_120d::low": 1}, 0.20), eligible("b", core, 0.10),
            eligible("failed", core, 0.40, checks={"return": False})]
    assert [r["candidate_id"] for r in choose_seeds(rows, profile)] == ["a", "b"]


def test_refinement_preserves_budget_excludes_duplicates_and_registers_stable_ids():
    profile = json.loads(PROFILE.read_text())
    pool = coarse_pool(profile)
    seeds = [row for row in pool if focused(row)][:6]
    original = json.dumps(pool)
    fine = extend_pool(seeds, pool, profile, additional=False)
    assert len(fine) <= 162
    assert json.dumps(pool) == original
    assert len({signature(r["coefficients"]) for r in pool + fine}) == len(pool + fine)
    additions = extend_pool(fine[:3], pool + fine, profile, additional=True)
    assert len(additions) <= 18
    assert len(pool + fine + additions) <= 1089
    assert all(len(r["coefficients"]) <= 4 for r in additions)
    assert len({r["candidate_id"] for r in pool + fine + additions}) == len(pool + fine + additions)


def test_complete_constraint_values_equal_shared_guard_and_ranking_metric():
    days = pd.DatetimeIndex(sessions("2023-06-01", "2026-09-30", "CN"))
    prices = np.exp(np.arange(len(days)) * 0.0002 + 0.07 * np.sin(np.arange(len(days)) / 20))
    frame = pd.DataFrame({"adj_open": prices * 0.998, "adj_close": prices, "cash_percent": 2.0}, index=days)
    for start, months, counts in [("2023-07-01", 39, (16, 4)), ("2025-01-01", 21, (0, 0))]:
        inputs = make_inputs(frame, start, "2026-09-30")
        candidate = replay_daily(inputs, np.linspace(2, 8, months))
        baseline = replay_daily(inputs, np.full(months, 5.0))
        actual = quantitative_constraints(inputs, candidate, baseline)
        guard = rolling_and_stage_guard(inputs, candidate, baseline)
        assert tuple(actual["rolling"][str(h)]["count"] for h in (24, 36)) == counts
        extras = [r["extra_drawdown"] for r in actual["stages"]]
        extras.extend(r["extra_drawdown"] for v in actual["rolling"].values() for r in v["windows"])
        np.testing.assert_allclose(max(extras), guard["worst_extra_drawdown"], atol=1e-13)
        if months >= 36:
            assert [r["year"] for r in actual["annual"]] == [2024, 2025]
            np.testing.assert_allclose(min(r["bottom_quarter_mean_excess"] for r in actual["rolling"].values()), worst_rolling_excess(candidate, baseline), atol=1e-13)
        else:
            assert actual["rolling"]["36"]["worst_extra_drawdown"] is None
            assert [r["year"] for r in actual["annual"]] == [2025]


def test_initial_and_adaptive_registrations_exist_before_evaluation(tmp_path, monkeypatch):
    import investment_assistant.dividend_optimization as optimizer

    source = tmp_path / "source"
    source.mkdir()
    (source / "evidence-manifest.json").write_text("frozen")
    output = tmp_path / "output"

    def create(path):
        path.mkdir()
        return path

    monkeypatch.setattr(optimizer, "output_directory", create)
    monkeypatch.setattr(optimizer, "read_frozen", lambda _: ({"experiment_id": "source-test"}, {}))

    def fake_evaluate(pool, data, experiment_id, directory, stage):
        saved = json.loads((directory / "preregistration.json").read_text())
        assert saved["evaluation_started"] is False
        assert len(saved["coarse_candidates"]) == 909
        assert saved["profile"]["maximum_unique_search_candidates"] == 1089
        optimizer.save_compressed(directory / f"{stage}-{optimizer.CASES[0]}.json.gz", [])
        return {case: [] for case in optimizer.CASES}

    def fake_review(*args):
        assert (output / "fine-registration.json").exists()
        assert (output / "additional-registration.json").exists()
        assert (output / "review-registration.json").exists()
        return {}

    monkeypatch.setattr(optimizer, "evaluate_pool", fake_evaluate)
    monkeypatch.setattr(optimizer, "review_candidate", fake_review)
    result = optimizer.run_optimization(source, output)
    assert result["coarse_count"] == 909
    assert result["fine_count"] == result["additional_count"] == 0
