"""SG041 CENTER45 with same-session H30269. Cash timing is independent."""

import sys

import numpy as np
import pandas as pd

from . import sg041_center45_model as prior
from . import timing_candidates, x0599_model

SYMBOL, VERSION = prior.SYMBOL, timing_candidates.VERSIONS[prior.SYMBOL]
MARKET, CURRENCY, STAGE = prior.MARKET, prior.CURRENCY, prior.STAGE
HISTORY_START, SCORE_HISTORY_START, TRACKING_START = (
    prior.HISTORY_START,
    prior.SCORE_HISTORY_START,
    prior.TRACKING_START,
)
SEED_EXCLUDE_LATEST, SOURCE_CACHE_KEY = prior.SEED_EXCLUDE_LATEST, prior.SOURCE_CACHE_KEY
RESEARCH_DEFINITION_ID = prior.RESEARCH_DEFINITION_ID
COEFFICIENTS, DEPENDENCIES = prior.COEFFICIENTS, prior.DEPENDENCIES
FINAL_SCORE_MAPPING, OBSERVATION_INTERPRETATION = prior.FINAL_SCORE_MAPPING, prior.OBSERVATION_INTERPRETATION
CODE_DEPENDENCIES = [*prior.CODE_DEPENDENCIES, "sg041_model.py", "timing_candidates.py", "x0599_model.py"]
raw_scores = prior.raw_scores


def definition():
    return timing_candidates.definition(SYMBOL)


def raw_usage(item, target):
    if item["object"] != "H30269":
        return prior.raw_usage(item, target)
    rows = [r["date"] for r in item["observations"] if r["date"] <= target and r.get("value") is not None]
    latest = max(rows, default=None)
    return dict(
        source_date=target if latest == target else None,
        latest_date=latest,
        lag_sessions=0,
        carry_sessions=0 if latest == target else None,
    )


def frames(snapshot):
    prices = timing_candidates.prices(snapshot)
    rows = timing_candidates.keyed(snapshot, ["dy"])["dy"]
    dy = pd.Series({pd.Timestamp(d): r["value"] for d, r in rows.items()}, dtype=float).reindex(prices.index)
    return pd.DataFrame(
        {
            "ma250_deviation::low": 5 - 5 * np.tanh((prices / prices.rolling(250).mean() - 1) / 0.15),
            "dy_absolute::high": 5 + 5 * np.tanh((dy - 0.05) / 0.02),
        }
    )


def validate_snapshot(snapshot, target, now):
    identity = x0599_model.validate_snapshot(snapshot, target, now, model=sys.modules[__name__])
    if not np.isfinite(raw_scores(frames(snapshot)).loc[pd.Timestamp(target)]):
        raise ValueError("SG041 当日股息率或250日均线缺失")
    return identity


def calculate(snapshot, target):
    row = frames(snapshot).loc[pd.Timestamp(target)]
    if not np.isfinite(row.to_numpy()).all():
        raise ValueError("SG041必需特征缺失/过期或250日预热不足")
    prices = [r for r in snapshot["prices"] if r["date"] <= target]
    average = float(np.mean([r["adj_close"] for r in prices[-250:]]))
    info = raw_usage(snapshot["series"]["dy"], target)
    adopted = next(r["value"] for r in snapshot["series"]["dy"]["observations"] if r["date"] == info["source_date"])
    price_input = {
        "series_id": "adj_close",
        "label": DEPENDENCIES["price"],
        "value": prices[-1]["adj_close"],
        "unit": "CNY/份",
        "observation_date": target,
        "adopted_session": target,
        "lag_sessions": 0,
        "carry_sessions": 0,
    }
    dy_input = {
        "series_id": "dy",
        "label": DEPENDENCIES["dy"],
        "value": adopted,
        "unit": "ratio",
        "observation_date": info["source_date"],
        "adopted_session": target,
        "lag_sessions": 0,
        "carry_sessions": info["carry_sessions"],
    }
    return [
        {
            "id": "ma250_deviation::low",
            "label": "MA250乖离反向（非对称响应）",
            "subscore": float(row.iloc[0]),
            "coefficient": 1.25,
            "inputs": [price_input],
            "contribution_transform": {"kind": "asymmetric_tanh", "gamma": 0.25, "scale": 5.0},
            "mapping": "子分=5-5*tanh((复权收盘/MA250-1)/0.15)；u=1.25*(子分-5)；贡献=u*(1+0.25*tanh(u/5))",
            "reference": {
                "derived_value": prices[-1]["adj_close"] / average - 1,
                "center": 0,
                "scale": 0.15,
                "reference_price": average,
                "window_sessions": 250,
                "includes_today": True,
                "start": prices[-250]["date"],
                "end": target,
                "source_date": target,
                "carry_sessions": 0,
            },
        },
        {
            "id": "dy_absolute::high",
            "label": "H30269绝对股息率",
            "subscore": float(row.iloc[1]),
            "coefficient": 0.75,
            "inputs": [dy_input],
            "mapping": "子分=5+5*tanh((指数股息率-0.05)/0.02)；贡献=0.75*(子分-5)",
            "reference": {"derived_value": adopted, "center": 0.05, "scale": 0.02, **info},
        },
    ]
