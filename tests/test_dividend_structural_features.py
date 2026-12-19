"""New factors remain causal, scale-free and in the shared additive model."""

import json

import numpy as np
import pandas as pd

from investment_assistant.dividend_optimization import CASES, signature
from investment_assistant.dividend_rotation_search import select_structural_reviews, structural_pool
from investment_assistant.dividend_structural_features import relative_fundamentals, rsi_sma, structural_technicals
from investment_assistant.market_clock import sessions
from investment_assistant.native_score_research import sha
from investment_assistant.score_evaluation import ROOT, STANDARD


def test_cutler_rsi_known_flat_rising_and_falling_windows():
    for values, expected in [(np.full(80, 100.), 50.), (100. + np.arange(80), 100.), (100. - np.arange(80), 0.)]:
        actual = rsi_sma(pd.Series(values), 14)
        assert actual.iloc[:14].isna().all()
        np.testing.assert_allclose(actual.iloc[14:], expected)


def test_technical_prefix_causality_rescaling_and_full_warmup():
    dates = pd.bdate_range("2023-01-01", periods=400)
    price = pd.Series(np.exp(np.arange(400) * .001 + .05 * np.sin(np.arange(400) / 17)), index=dates)
    full = structural_technicals(price)
    prefix = structural_technicals(price.iloc[:250])
    pd.testing.assert_frame_equal(prefix, full.iloc[:250])
    np.testing.assert_allclose(structural_technicals(price * 17.3), full, rtol=1e-10, atol=1e-10, equal_nan=True)
    assert full.volatility_ratio_20_120.iloc[:120].isna().all()
    assert full.iloc[120:].notna().all().all()
    assert ((full.dropna() >= 0) & (full.dropna() <= 10)).all().all()
    missing = price.copy()
    missing.iloc[200] = np.nan
    assert structural_technicals(missing).iloc[200].isna().all()


def test_relative_value_units_two_session_lag_and_unavailable_denominator():
    dates = pd.DatetimeIndex(sessions("2025-01-02", "2025-02-28", "CN"))
    data = {"index": {"observations": [{"date": str(day.date()), "dyr.mcw": .05} for day in dates]}}
    rates = pd.DataFrame({"tcm_y10": .025, "tcm_y1": .02}, index=dates)
    result = relative_fundamentals(data, rates, dates)
    assert result.iloc[:2].isna().all().all()
    np.testing.assert_allclose(result.iloc[2:], 5.)
    rates.tcm_y10 = 0.
    assert relative_fundamentals(data, rates, dates).dy_cn10y_ratio.isna().all()


def test_structural_templates_are_unique_and_avoid_opposite_expression_pairs():
    profile = json.loads((ROOT / "research/contracts/assets/563020-structural-v7.json").read_text())
    refs = [{"coefficients": co} for co in [
        {"drawdown_250d::low": 3., "ma60_deviation::low": 1., "spread_absolute::high": 2.25},
        {"drawdown_250d::low": 3., "ma60_deviation::low": 1.25, "spread_absolute::high": 2.},
        {"drawdown_250d::low": 3., "spread_absolute::high": 2.25}]]
    pool = structural_pool(profile, refs)
    assert len(pool) == len({signature(r["coefficients"]) for r in pool}) == profile["expected_unique_candidates"] == 635
    assert all(len({k.split("::")[0] for k in r["coefficients"]}) == len(r["coefficients"]) <= 4 for r in pool)
    assert profile["proxy_maximum_months_including_warmup"] == 18
    assert profile["new_features"]["expected_new_expressions"] == 24
    assert any("multi_horizon_drawdown_consensus" in r["families"] for r in pool)


def test_structural_selection_requires_complete_smoothness_and_reports_material_view():
    def row(key, gain, dd, smooth="passed"):
        return {"candidate_id": key, "coefficients": {"x": 1.}, "active_expression_count": 1,
                "experiment_id": "test", "standard_id": "asset-score-evaluation-v1", "standard_sha256": sha(STANDARD),
                "checks": {k: True for k in json.loads(STANDARD.read_text())["hard_checks"]},
                "metrics": {"cagr": gain, "max_drawdown": dd, "turnover": .1, "worst_rolling_excess": .01}, "smoothness": {"status": smooth}}
    rows = [row("unstable", .2, -.05, "failed"), row("material", .15, -.07), row("small", .12, -.08)]
    records = {c: rows for c in CASES}
    delay = {c: {r["candidate_id"]: {"double_improvement": True} for r in rows} for c in CASES}
    joint = {c: {r["candidate_id"]: {"joint": [{"double_improvement": True}], "original_cost_001": {"double_improvement": True}} for r in rows} for c in CASES}
    reference = {c: {"metrics": {"cagr": .115, "max_drawdown": -.082}} for c in CASES}
    _, views = select_structural_reviews(records, delay, joint, reference, {"material_comparison": {"native_cagr_gain": .005, "native_drawdown_improvement": .005}})
    assert views["focus_ids_in_common_order"] == ["material", "small"]
    assert views["material_ids_in_common_order"] == ["material"]
    assert "unstable" not in views["qualified_ids_in_common_order"]
