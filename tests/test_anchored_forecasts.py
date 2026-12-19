from copy import deepcopy

import numpy as np
import pytest

from investment_assistant.anchored_forecasts import anchor_model
from investment_assistant.linear_forecasts import predict_linear


def model():
    return dict(mean=0.03, center=[2.0, 5.0], scale=[2.0, 4.0], coefficient=[0.04, 0.12])


@pytest.mark.parametrize("mode", ["anchor", "direction", "level"])
def test_same_model_preserves_prediction_and_does_not_mutate(mode):
    initial = model()
    before = deepcopy(initial)
    composed, fallback = anchor_model(initial, initial, mode=mode)
    x = np.array([[0.0, 0.0], [2.0, 5.0], [10.0, 10.0]])
    np.testing.assert_allclose(predict_linear(composed, x), predict_linear(initial, x), atol=1e-15, rtol=0)
    assert initial == before and fallback is None


def test_direction_ignores_active_level_center_and_uniform_gain_changes():
    first, second = model(), model()
    second.update(mean=0.9, center=[100.0, -50.0], coefficient=[0.4, 1.2])
    a, _ = anchor_model(first, second, mode="direction")
    b, _ = anchor_model(first, first, mode="direction")
    np.testing.assert_allclose(a["coefficient"], b["coefficient"], atol=1e-15, rtol=0)
    assert a["mean"] == b["mean"] and a["center"] == b["center"]


def test_equivalent_active_parameterizations_give_same_raw_slopes():
    initial, active = model(), model()
    alternate = deepcopy(active)
    alternate["scale"] = [4.0, 2.0]
    alternate["coefficient"] = [0.08, 0.06]
    for mode in ["anchor", "direction", "level"]:
        assert anchor_model(initial, active, mode=mode) == anchor_model(initial, alternate, mode=mode)


def test_level_changes_only_prediction_intercept():
    active = model()
    active.update(mean=0.13, coefficient=[2.0, 0.0], center=[-4.0, 20.0])
    composed, _ = anchor_model(model(), active, mode="level")
    x = np.array([[1.0, 1.0], [4.0, 9.0]])
    np.testing.assert_allclose(predict_linear(composed, x) - predict_linear(model(), x), [0.1, 0.1])


def test_zero_active_direction_is_explicit_and_zero_initial_stays_zero():
    active = model()
    active["coefficient"] = [0.0, 0.0]
    composed, fallback = anchor_model(model(), active, mode="direction")
    assert fallback == "zero_active_slope_use_initial"
    np.testing.assert_allclose(composed["coefficient"], model()["coefficient"])
    initial = deepcopy(active)
    composed, _ = anchor_model(initial, model(), mode="direction")
    assert composed["coefficient"] == [0.0, 0.0]


@pytest.mark.parametrize(
    "key,value",
    [
        ("scale", [0.0, 1.0]),
        ("coefficient", [-1.0, 1.0]),
        ("mean", float("nan")),
        ("center", [1.0]),
        ("basis", {"kind": "saturating"}),
    ],
)
def test_invalid_or_nonlinear_models_are_rejected(key, value):
    bad = model()
    bad[key] = value
    with pytest.raises(ValueError):
        anchor_model(model(), bad, mode="anchor")


def test_unknown_mode_and_different_dimensions_rejected():
    with pytest.raises(ValueError):
        anchor_model(model(), model(), mode="unknown")
    one = dict(mean=0.0, center=[0.0], scale=[1.0], coefficient=[1.0])
    with pytest.raises(ValueError):
        anchor_model(model(), one, mode="level")
