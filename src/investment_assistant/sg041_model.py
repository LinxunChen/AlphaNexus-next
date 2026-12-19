"""Frozen SG041: native MA250 inverse response plus H30269 absolute yield."""

import numpy as np
import pandas as pd

from .market_clock import sessions
from .native_score_research import align_observations, observations
from .x0599_model import raw_usage

SYMBOL = "563020"
VERSION = "563020-SG041-v1"
COEFFICIENTS = {"ma250_deviation::low": 1.25, "dy_absolute::high": 0.75}
DEPENDENCIES = {"price": "563020复权行情", "dy": "H30269指数股息率", "cash": "Shibor3M现金参考"}


def definition():
    return {"symbol": SYMBOL, "version": VERSION, "coefficients": COEFFICIENTS,
            "mapping": {"baseline": 5, "clip": [0, 10], "allocation": ".5+.05*score",
                        "price": "own adjusted prices only", "ma250": [0, 0.15],
                        "dy_absolute": [0.05, 0.02], "valuation_macro_lag": 2, "carry": 5,
                        "price_response": "u=1.25*(subscore-5); u*(1+0.25*tanh(u/5))"},
            "research_reference": "final-simple-v24/SG041", "evaluation": "asset-score-evaluation-v1",
            "score_quality": "score-quality-v2", "cash": "Shibor3M percent; lag2 carry5 CN sessions; ACT365",
            "formal_promotion": False}


def frames(snapshot):
    prices = pd.Series({r["date"]: r["adj_close"] for r in snapshot["prices"]}, dtype=float).sort_index()
    prices.index = pd.DatetimeIndex(prices.index)
    raw = observations(snapshot["series"]["dy"]["observations"], "date", "value")
    raw.index = pd.DatetimeIndex(raw.index)
    grid = pd.DatetimeIndex(sessions(str(raw.index.min().date()), str(prices.index.max().date()), "CN"))
    dy = align_observations(5 + 5*np.tanh((raw - 0.05)/0.02), grid, lag=2, carry=5).value
    return pd.DataFrame({"ma250_deviation::low": 5 - 5*np.tanh((prices/prices.rolling(250).mean()-1)/0.15),
                         "dy_absolute::high": dy.reindex(prices.index)}, index=prices.index)


def raw_scores(mapped):
    u = 1.25*(mapped["ma250_deviation::low"]-5)
    return 5 + u*(1+0.25*np.tanh(u/5)) + 0.75*(mapped["dy_absolute::high"]-5)


def calculate(snapshot, target):
    row = frames(snapshot).loc[pd.Timestamp(target)]
    if not np.isfinite(row.to_numpy()).all():
        raise ValueError("SG041必需特征缺失/过期或250日预热不足")
    prices = [r for r in snapshot["prices"] if r["date"] <= target]
    average = float(np.mean([r["adj_close"] for r in prices[-250:]]))
    info = raw_usage(snapshot["series"]["dy"], target)
    adopted = next(r["value"] for r in snapshot["series"]["dy"]["observations"] if r["date"] == info["source_date"])
    price_input = {"series_id": "adj_close", "label": DEPENDENCIES["price"], "value": prices[-1]["adj_close"],
                   "unit": "CNY/份", "observation_date": target, "adopted_session": target,
                   "lag_sessions": 0, "carry_sessions": 0}
    dy_input = {"series_id": "dy", "label": DEPENDENCIES["dy"], "value": adopted, "unit": "ratio",
                "observation_date": info["source_date"], "adopted_session": target,
                "lag_sessions": 2, "carry_sessions": info["carry_sessions"]}
    return [{"id": "ma250_deviation::low", "label": "MA250乖离反向（非对称响应）",
             "subscore": float(row.iloc[0]), "coefficient": 1.25, "inputs": [price_input],
             "contribution_transform": {"kind": "asymmetric_tanh", "gamma": 0.25, "scale": 5.0},
             "mapping": "子分=5-5*tanh((复权收盘/MA250-1)/0.15)；u=1.25*(子分-5)；贡献=u*(1+0.25*tanh(u/5))",
             "reference": {"derived_value": prices[-1]["adj_close"]/average-1, "center": 0, "scale": 0.15,
                           "reference_price": average, "window_sessions": 250, "includes_today": True,
                           "start": prices[-250]["date"], "end": target, "source_date": target, "carry_sessions": 0}},
            {"id": "dy_absolute::high", "label": "H30269绝对股息率", "subscore": float(row.iloc[1]),
             "coefficient": 0.75, "inputs": [dy_input], "mapping": "子分=5+5*tanh((指数股息率-0.05)/0.02)；贡献=0.75*(子分-5)",
             "reference": {"derived_value": adopted, "center": 0.05, "scale": 0.02, **info}}]


def validate_snapshot(snapshot, target, now):
    # Reuse the original input validator, parameterized by the actual dependency contract.
    from .x0599_model import validate_snapshot as validate
    return validate(snapshot, target, now, model=__import__(__name__, fromlist=["definition"]))
