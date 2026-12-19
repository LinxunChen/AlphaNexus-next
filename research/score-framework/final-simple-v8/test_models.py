"""Regression protections for one-map budget, causal paths and neutral deletions."""

import final_models as models
import numpy as np
import pandas as pd


def frame_for_pool():
    keys = sorted({k for model in models.pool() for k in model["coefficients"]})
    return pd.DataFrame({k: 5 + 3 * np.sin(np.arange(40) / (j + 3)) for j, k in enumerate(keys)})


def test_finite_three_factor_one_mode_budget():
    assert len(models.pool()) == 75
    for model in models.pool():
        assert len(model["coefficients"]) <= 3
        assert not ({models.E, models.T} <= set(model["coefficients"]))
        assert isinstance(model["mode"], str)
        assert model["mode"] in {
            "linear",
            "asymmetric",
            "total_map",
            "price_gain",
            "price_asinh",
            "curve_bound",
            "disagreement",
        }


def test_missing_required_input_is_not_neutral_filled():
    frame = frame_for_pool()
    model = next(m for m in models.pool() if m["id"] == "SG010")
    frame.loc[12, models.T] = np.nan
    assert pd.isna(models.path(frame, model).loc[12])
    deleted = models.ablations(model)["delete:" + models.T]
    control = next(m for m in models.pool() if m["id"] == "SF008")
    np.testing.assert_allclose(models.path(frame, deleted), models.path(frame, control))


def test_joint_neutralization_and_future_prefix_independence():
    frame = frame_for_pool()
    changed = frame.copy()
    changed.iloc[20:] = 9.99
    for model in models.pool():
        np.testing.assert_allclose(
            models.path(frame, {**model, "coefficients": {}}), np.full(len(frame), 5.0), atol=1e-12
        )
        np.testing.assert_array_equal(models.path(frame, model).iloc[:20], models.path(changed, model).iloc[:20])


def test_alternative_price_gains_match_parent_neutral_curvature():
    frame = pd.DataFrame({models.A: [5.0, 5.001, 4.999], models.D: [5.0] * 3})
    for shape in ("root", "rational", "atan"):
        m = {"mode": "price_gain", "shape": shape, "gain": 0.25, "coefficients": {models.A: 1.0, models.D: 0.75}}
        scores = models.path(frame, m)
        assert scores.iloc[0] == 5.0
        # Common local quadratic uplift gamma*a^2/5; stable around neutral.
        np.testing.assert_allclose((scores.iloc[1:].to_numpy() - [5.001, 4.999]) / 1e-6, [0.05, 0.05], atol=1e-6)
