"""Asset-neutral model paths and canonical identities for bounded research."""

from __future__ import annotations

import itertools
from typing import Any

import numpy as np
import pandas as pd

from .score_evaluation import fingerprint


def canonical(model: dict) -> dict:
    weights = {k: float(v) for k, v in sorted(model["coefficients"].items()) if float(v) != 0}
    if any(not np.isfinite(v) or v < 0 for v in weights.values()):
        raise ValueError("coefficients must be finite and nonnegative")
    result: dict[str, Any] = {"coefficients": weights}
    response = model.get("response")
    if response:
        if response.get("kind") != "asymmetric_tanh":
            raise ValueError("unsupported response; implement a versioned model adapter")
        if response["factor"] not in weights:
            response = None
        else:
            gamma, scale = float(response["gamma"]), float(response.get("scale", 5))
            if not np.isfinite([gamma, scale]).all() or scale <= 0:
                raise ValueError("invalid response parameters")
            if gamma != 0:
                result["response"] = {
                    "kind": "asymmetric_tanh",
                    "factor": response["factor"],
                    "gamma": gamma,
                    "scale": scale,
                }
    return result


def signature(model: dict) -> str:
    return fingerprint(canonical(model))


def path(frame: pd.DataFrame, model: dict, weights: dict | None = None) -> pd.Series:
    weights = model["coefficients"] if weights is None else weights
    contributions = {key: weight * (frame[key] - 5) for key, weight in weights.items()}
    response = model.get("response", {})
    key = response.get("factor")
    if key in contributions:
        value = contributions[key]
        contributions[key] = value * (1 + response["gamma"] * np.tanh(value / response.get("scale", 5)))
    zero = pd.Series(0.0, index=frame.index)
    return (5 + sum(contributions.values(), zero)).clip(0, 10).where(frame[list(weights)].notna().all(axis=1))


def mapping_neighbors(model: dict) -> list[dict]:
    response = model.get("response")
    return (
        [{**model, "response": {**response, "gamma": response["gamma"] * ratio}} for ratio in (0.8, 1.2)]
        if response
        else []
    )


def ablations(model: dict) -> dict[str, dict]:
    keys = list(model["coefficients"])
    result = {}
    for size in range(1, len(keys) + 1):
        for deleted in itertools.combinations(keys, size):
            result["delete:" + "+".join(deleted)] = {
                **model,
                "coefficients": {k: v for k, v in model["coefficients"].items() if k not in deleted},
            }
    if model.get("response"):
        result["remove_mapping"] = {k: v for k, v in model.items() if k != "response"}
    return result
