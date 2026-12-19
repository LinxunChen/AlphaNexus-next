"""Finite boundary expansion never changes allocation, ranking or input policy."""

import json

import pytest

from investment_assistant.dividend_boundary_search import PROFILE, boundary_pool, second_technical_pool, verify_previous
from investment_assistant.dividend_optimization import signature


def references():
    return [
        {"candidate_id": "REF-global", "coefficients": {"cn10y_change_20d::high": 0.5, "dy_absolute::high": 0.25, "momentum_120d::low": 1.75, "spread_percentile_10y::high": 1.0}},
        {"candidate_id": "REF-core1", "coefficients": {"dy_percentile_10y::high": 0.25, "ma250_deviation::low": 1.75, "spread_percentile_10y::high": 1.25}},
        {"candidate_id": "REF-core2", "coefficients": {"dy_percentile_10y::high": 0.25, "ma250_deviation::low": 1.75, "spread_percentile_10y::high": 1.0}},
        {"candidate_id": "REF-simple", "coefficients": {"drawdown_250d::low": 1.5, "spread_absolute::high": 1.5}},
    ]


def test_boundary_grid_is_finite_unique_and_contains_previous_best_formulas():
    profile = json.loads(PROFILE.read_text())
    pool = boundary_pool(profile, references())
    tokens = {signature(row["coefficients"]) for row in pool}
    assert len(pool) == len(tokens) == 908
    assert all(signature(row["coefficients"]) in tokens for row in references())
    assert max(max(row["coefficients"].values()) for row in pool) == 5.0
    assert all(1 <= len(row["coefficients"]) <= 4 for row in pool)
    assert profile["proxy_maximum_months_including_warmup"] == 18
    assert len(pool) + profile["fine"]["maximum_new_candidates"] + profile["second_technical"]["maximum_new_candidates"] == 1406


def test_second_technical_preserves_four_expression_limit_and_frozen_replacement():
    profile = json.loads(PROFILE.read_text())
    seed = references()[0]
    pool = boundary_pool(profile, references())
    proposals = second_technical_pool([seed], pool, profile)
    assert len(proposals) <= 4
    assert len({signature(row["coefficients"]) for row in pool + proposals}) == len(pool + proposals)
    assert all(len(row["coefficients"]) == 4 for row in proposals)
    assert all("dy_absolute::high" not in row["coefficients"] for row in proposals)
    assert all("momentum_120d::low" in row["coefficients"] for row in proposals)


def test_tampered_previous_evidence_stops_before_model_reuse(tmp_path):
    (tmp_path / "evidence-manifest.json").write_text(json.dumps({"files": {"report.json": "wrong"}}))
    (tmp_path / "report.json").write_text("changed")
    with pytest.raises(ValueError, match="fingerprint mismatch"):
        verify_previous(tmp_path)


def test_boundary_preregistration_is_written_before_economic_evaluation(tmp_path, monkeypatch):
    import investment_assistant.dividend_boundary_search as search

    profile = json.loads(PROFILE.read_text())
    source, previous, output = tmp_path / "source", tmp_path / "previous", tmp_path / "output"
    for path in (source, previous):
        path.mkdir()
        (path / "evidence-manifest.json").write_text("frozen")
    for key, row in zip(profile["previous_reference_ids"], references(), strict=True):
        (previous / f"{key}-review.json").write_text(json.dumps({search.CASES[0]: row}))
    profile.update(frozen_source=str(source), previous_experiment=str(previous))
    profile_path = tmp_path / "profile.json"
    profile_path.write_text(json.dumps(profile))
    monkeypatch.setattr(search, "PROFILE", profile_path)
    monkeypatch.setattr(search, "read_frozen", lambda _: ({"experiment_id": "source"}, {}))
    monkeypatch.setattr(search, "verify_previous", lambda _: {"experiment_id": "previous"})

    def create(path):
        path.mkdir()
        return path

    def evaluate(pool, data, experiment_id, directory, stage):
        saved = json.loads((directory / "preregistration.json").read_text())
        assert saved["evaluation_started"] is False
        assert len(saved["coarse_candidates"]) == 908
        assert saved["profile"]["maximum_unique_candidates"] == 1406
        from investment_assistant.dividend_optimization import save_compressed
        save_compressed(directory / f"coarse-{search.CASES[0]}.json.gz", [])
        return {case: [] for case in search.CASES}

    monkeypatch.setattr(search, "output_directory", create)
    monkeypatch.setattr(search, "evaluate_pool", evaluate)
    monkeypatch.setattr(search, "review_candidate", lambda *args: None)
    result = search.run_boundary(output)
    assert result["coarse_count"] == 908
    assert result["fine_count"] == result["additional_count"] == 0
