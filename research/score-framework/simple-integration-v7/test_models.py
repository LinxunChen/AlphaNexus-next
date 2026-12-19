"""Regression checks for strict factor counting and causal neutral ablation."""

import numpy as np
import pandas as pd
import sg_models as models


def frame_for_pool():
    keys = sorted({k for model in models.pool() for k in model["coefficients"]})
    return pd.DataFrame({k: 5 + 3 * np.sin(np.arange(40) / (j + 3)) for j, k in enumerate(keys)})


def test_no_fourth_information_hidden_inside_interactions():
    assert len(models.pool()) == 62
    for model in models.pool():
        keys = set(model["coefficients"])
        assert len(keys) <= 3
        if model["mode"] == "interaction":
            assert set(model["pair"]) <= keys
        assert not {models.E, models.T} <= keys


def test_missing_retained_input_fails_and_deleted_input_is_no_longer_required():
    frame = frame_for_pool()
    m = next(m for m in models.pool() if m["id"] == "SF036")
    frame.loc[12, models.T] = np.nan
    assert pd.isna(models.path(frame, m).loc[12])
    deleted = models.ablations(m)["delete:" + models.T]
    f055 = next(m for m in models.pool() if m["id"] == "F055")
    np.testing.assert_allclose(models.path(frame, deleted), models.path(frame, f055))


def test_joint_deletion_neutral_and_future_prefix_unchanged():
    frame = frame_for_pool()
    altered = frame.copy()
    altered.iloc[20:] = 9.99
    for model in models.pool():
        np.testing.assert_array_equal(models.path(frame, {**model, "coefficients": {}}), np.full(len(frame), 5.0))
        np.testing.assert_array_equal(models.path(frame, model).iloc[:20], models.path(altered, model).iloc[:20])
