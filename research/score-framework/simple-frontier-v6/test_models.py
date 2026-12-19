"""Regression checks for research eligibility and neutral-deletion semantics."""

import candidate_models as models
import numpy as np
import pandas as pd


def frame_for_pool():
    keys = sorted({k for model in models.pool() for k in model["coefficients"]})
    return pd.DataFrame({k: 5 + 3 * np.sin(np.arange(40) / (j + 3)) for j, k in enumerate(keys)})


def test_missing_retained_input_fails_but_deleted_input_is_not_required():
    frame = frame_for_pool()
    frame.loc[12, models.E] = np.nan
    parent = next(m for m in models.pool() if m["id"] == "F067")
    assert pd.isna(models.path(frame, parent).loc[12])
    deleted = models.ablations(parent)["delete:" + models.E]
    expected = next(m for m in models.pool() if m["id"] == "F055")
    np.testing.assert_allclose(models.path(frame, deleted), models.path(frame, expected))


def test_complete_deletion_is_neutral_even_for_interactions_and_maps():
    frame = frame_for_pool()
    for model in models.pool():
        neutral = {**model, "coefficients": {}}
        np.testing.assert_array_equal(models.path(frame, neutral), np.full(len(frame), 5.0))


def test_fixed_pool_small_and_prefix_not_influenced_by_future_outliers():
    frame = frame_for_pool()
    altered = frame.copy()
    altered.iloc[20:] = 9.99
    assert len(models.pool()) == 68
    for model in models.pool():
        assert len(model["coefficients"]) <= 3
        np.testing.assert_array_equal(models.path(frame, model).iloc[:20], models.path(altered, model).iloc[:20])
