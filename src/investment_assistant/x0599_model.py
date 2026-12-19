"""Frozen 563020 X0599 adapter; uses the shared research feature definitions."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from .bounded_dividend_research import macro_features, technical_features
from .dividend_structural_features import structural_technicals
from .native_score_research import align_observations, observations
from .pipeline import digest

SYMBOL = "563020"
VERSION = "563020-X0599-v1"
COEFFICIENTS = {
    "cn10y_change_60d::high": 0.5,
    "drawdown_250d::low": 2.0,
    "dy_change_60d::high": 0.5,
    "ma60_deviation::low": 1.0,
    "momentum_60d::low": 1.0,
    "spread_absolute::high": 1.5,
    "term_spread_change_60d::low": 0.5,
}
LABELS = {
    "cn10y_change_60d": "10年国债收益率60日变化",
    "drawdown_250d": "250日回撤反向",
    "dy_change_60d": "指数股息率60日变化",
    "ma60_deviation": "MA60乖离反向",
    "momentum_60d": "60日收益反向",
    "spread_absolute": "绝对股债利差",
    "term_spread_change_60d": "期限利差60日变化反向",
}
DEPENDENCIES = {
    "price": "563020复权行情",
    "dy": "H30269指数股息率",
    "cn10y": "中国10年国债收益率",
    "cn1y": "中国1年国债收益率",
    "cash": "Shibor3M现金参考",
}


def definition():
    return {
        "symbol": SYMBOL,
        "version": VERSION,
        "coefficients": COEFFICIENTS,
        "mapping": {
            "baseline": 5,
            "clip": [0, 10],
            "allocation": ".5+.05*score",
            "valuation_macro_lag": 2,
            "carry": 5,
            "price": "own adjusted prices only",
            "drawdown": [-0.10, 0.10],
            "dy_change60": [0, 0.005],
            "ma60": [0, 0.10],
            "momentum60": [0, 0.12],
            "spread": [0.02, 0.02],
            "rate_changes": [0, 0.005],
        },
        "evaluation": "asset-score-evaluation-v1",
        "cash": "Shibor3M percent; lag2 carry5 CN sessions; ACT365",
        "formal_promotion": False,
    }


def frames(snapshot):
    prices = pd.DataFrame(snapshot["prices"]).set_index("date").sort_index()
    prices.index = pd.DatetimeIndex(prices.index)
    raw = snapshot["series"]
    dy = observations(raw["dy"]["observations"], "date", "value")
    dy.index = pd.DatetimeIndex(dy.index)
    rates = pd.DataFrame(
        {
            field: observations(raw[key]["observations"], "date", "value")
            for key, field in [("cn10y", "tcm_y10"), ("cn1y", "tcm_y1")]
        }
    )
    rates.index = pd.DatetimeIndex(rates.index)
    from .market_clock import sessions

    start = min(str(dy.index.min().date()), str(rates.index.min().date()), str(prices.index.min().date()))
    calendar = pd.DatetimeIndex(sessions(start, str(prices.index.max().date()), "CN"))
    # Reuse only the selected fundamental expressions. Computing decade ranks is
    # unnecessary for this frozen model; the full helper remains the reference.
    dy = dy.reindex(pd.DatetimeIndex(sessions(str(dy.index.min().date()), str(prices.index.max().date()), "CN")))
    spread = dy - rates.tcm_y10.reindex(dy.index)
    from .bounded_dividend_research import tanh

    fundamentals = pd.DataFrame(
        {
            "dy_change_60d": align_observations(tanh(dy.diff(60), 0, 0.005), calendar, lag=2, carry=5).value,
            "spread_absolute": align_observations(tanh(spread, 0.02, 0.02), calendar, lag=2, carry=5).value,
        }
    )
    high = pd.concat(
        [
            technical_features(prices.adj_close),
            structural_technicals(prices.adj_close),
            fundamentals.reindex(prices.index),
            macro_features(rates, calendar).reindex(prices.index),
        ],
        axis=1,
    )
    selected = pd.DataFrame(
        {k: high[k.split("::")[0]] if k.endswith("::high") else 10 - high[k.split("::")[0]] for k in COEFFICIENTS},
        index=prices.index,
    )
    return selected


def raw_usage(item, target):
    """Both actual freshness and adopted date retained; historical lag is explicit."""
    from .market_clock import sessions

    rows = [r for r in item["observations"] if r["date"] <= target and r.get("value") is not None]
    if not rows:
        return {"source_date": None, "carry_sessions": None, "lag_sessions": 2}
    calendar = pd.DatetimeIndex(sessions(min(r["date"] for r in rows), target, "CN"))
    values = observations(rows, "date", "value")
    values.index = pd.DatetimeIndex(values.index)
    aligned = align_observations(values, calendar, lag=2, carry=5).iloc[-1]
    source_date = aligned["source_date"] if pd.notna(aligned["source_date"]) else None
    carry = (
        len(calendar) - 1 - (int(calendar.searchsorted(pd.Timestamp(source_date), side="right")) + 1)
        if source_date
        else None
    )
    return {
        "source_date": source_date,
        "latest_date": max(r["date"] for r in rows),
        "carry_sessions": carry,
        "lag_sessions": 2,
    }


def calculate(snapshot, target):
    mapped = frames(snapshot)
    row = mapped.loc[pd.Timestamp(target)]
    if not np.isfinite(row.to_numpy()).all():
        raise ValueError("必需特征缺失/过期或预热不足：" + ", ".join(row.index[row.isna()]))
    factors = []
    for key, weight in COEFFICIENTS.items():
        name = key.split("::")[0]
        dep = (
            ["price"]
            if name in {"drawdown_250d", "ma60_deviation", "momentum_60d"}
            else ["dy"]
            if name == "dy_change_60d"
            else ["dy", "cn10y"]
            if name == "spread_absolute"
            else ["cn10y", "cn1y"]
            if name == "term_spread_change_60d"
            else ["cn10y"]
        )
        basis = factor_basis(snapshot, target, key)
        inputs = []
        for d in dep:
            info = (
                {"source_date": target, "lag_sessions": 0, "carry_sessions": 0}
                if d == "price"
                else {"source_date": basis["source_date"], "lag_sessions": 2, "carry_sessions": basis["carry_sessions"]}
            )
            inputs.append(
                {
                    "series_id": "adj_close" if d == "price" else d,
                    "label": DEPENDENCIES[d],
                    "value": snapshot["prices"][-1]["adj_close"]
                    if d == "price"
                    else next(
                        (r["value"] for r in snapshot["series"][d]["observations"] if r["date"] == info["source_date"]),
                        None,
                    ),
                    "unit": "CNY/份" if d == "price" else "ratio",
                    "observation_date": info["source_date"],
                    "adopted_session": target,
                    "lag_sessions": info["lag_sessions"],
                    "carry_sessions": info["carry_sessions"],
                }
            )
        factors.append(
            {
                "id": key,
                "label": LABELS[name],
                "subscore": float(row[key]),
                "coefficient": weight,
                "inputs": inputs,
                "mapping": f"5 + 5*tanh((x-({basis['center']}))/{basis['scale']}); {'反向取10减子分' if key.endswith('::low') else '正向'}",
                "reference": {"direction": key.split("::")[1], **basis},
            }
        )
    return factors


def validate_snapshot(snapshot, target, now, *, model=None):
    from .market_clock import sessions

    if snapshot.get("symbol") != SYMBOL or snapshot.get("kind") not in {
        "current_capture",
        "controlled",
        "historical_rebuild",
    }:
        raise ValueError("563020输入身份错误")
    from datetime import datetime

    stamp = datetime.fromisoformat(snapshot["collected_at"])
    if stamp.tzinfo is None or stamp > now:
        raise ValueError("输入实际采集时间未知或未来")
    prices = snapshot["prices"]
    if not prices or [r["date"] for r in prices] != sessions("2023-12-14", target, "CN"):
        raise ValueError("563020自身行情缺失/重复/日期未追平")
    if any(
        not all(
            isinstance(r.get(k), (int, float)) and not isinstance(r[k], bool) and math.isfinite(r[k]) and r[k] > 0
            for k in ["open", "close", "adj_open", "adj_close"]
        )
        for r in prices
    ):
        raise ValueError("563020行情非正数或无可执行价格")
    expected = {
        "dy": ("H30269", "ratio"),
        "cn10y": ("CN10Y", "ratio"),
        "cn1y": ("CN1Y", "ratio"),
        "cash": ("cn_shibor_3m", "percent"),
    }
    if model is not None:
        expected = {k: v for k, v in expected.items() if k in model.DEPENDENCIES}
    if set(snapshot["series"]) != set(expected):
        raise ValueError("563020必需输入不完整")
    for key, identity in expected.items():
        item = snapshot["series"][key]
        if (item["object"], item["unit"]) != identity:
            raise ValueError(key + ": 输入对象/单位错误")
        collected = datetime.fromisoformat(item["collected_at"])
        if collected.tzinfo is None or collected > now:
            raise ValueError(key + ": 实际采集时间未知或未来")
        rows = item["observations"]
        dates = [r["date"] for r in rows]
        if not dates or dates != sorted(set(dates)) or dates[-1] > target:
            raise ValueError(key + ": 输入日期缺失/重复/未来")
        if any(
            r["value"] is not None
            and (
                isinstance(r["value"], bool)
                or not isinstance(r["value"], (int, float))
                or not math.isfinite(r["value"])
            )
            for r in rows
        ):
            raise ValueError(key + ": 数值无效")
        lower, upper = (0.0, 1.0) if key == "dy" else (0.0, 100.0) if key == "cash" else (-0.1, 1.0)
        if any(r["value"] is not None and not lower <= r["value"] <= upper for r in rows):
            raise ValueError(key + ": 数值超出声明单位范围")
        if getattr(model, "raw_usage", raw_usage)(item, target)["source_date"] is None:
            raise ValueError(key + ": 输入过期")
    return digest(model.definition() if model else definition())


def factor_basis(snapshot, target, key):
    """Exact adopted derived observation, including both change endpoints."""
    from .market_clock import sessions

    name = key.split("::")[0]
    settings = {
        "drawdown_250d": (-0.10, 0.10, 250),
        "ma60_deviation": (0.0, 0.10, 60),
        "momentum_60d": (0.0, 0.12, 60),
        "dy_change_60d": (0.0, 0.005, 60),
        "spread_absolute": (0.02, 0.02, 1),
        "cn10y_change_60d": (0.0, 0.005, 60),
        "term_spread_change_60d": (0.0, 0.005, 60),
    }
    center, scale, window = settings[name]
    prices = pd.Series({r["date"]: r["adj_close"] for r in snapshot["prices"]}, dtype=float)
    prices.index = pd.DatetimeIndex(prices.index)
    if name in {"drawdown_250d", "ma60_deviation", "momentum_60d"}:
        p = prices.loc[:target]
        reference = (
            p.iloc[-window:].max()
            if name == "drawdown_250d"
            else p.iloc[-window:].mean()
            if name == "ma60_deviation"
            else p.iloc[-window - 1]
        )
        value = float(p.iloc[-1] / reference - 1)
        return {
            "derived_value": value,
            "center": center,
            "scale": scale,
            "window_sessions": window,
            "reference_price": float(reference),
            "start": str(p.index[-window if name != "momentum_60d" else -window - 1].date()),
            "end": target,
            "source_date": target,
            "carry_sessions": 0,
        }
    raw = snapshot["series"]
    start = min(raw[k]["observations"][0]["date"] for k in ["dy", "cn10y", "cn1y"])
    grid = pd.DatetimeIndex(sessions(start, target, "CN"))
    series = {
        k: pd.Series({r["date"]: r["value"] for r in raw[k]["observations"]}, dtype=float)
        for k in ["dy", "cn10y", "cn1y"]
    }
    for k, v in series.items():
        v.index = pd.DatetimeIndex(v.index)
        series[k] = v.reindex(grid)
    base = (
        series["dy"]
        if name == "dy_change_60d"
        else series["cn10y"]
        if name == "cn10y_change_60d"
        else series["dy"] - series["cn10y"]
        if name == "spread_absolute"
        else series["cn10y"] - series["cn1y"]
    )
    derived = base if name == "spread_absolute" else base.diff(60)
    aligned = align_observations(derived, grid, lag=2, carry=5).iloc[-1]
    source_date = aligned["source_date"]
    end = int(grid.get_loc(pd.Timestamp(source_date)))
    carry = len(grid) - 1 - end - 2
    return {
        "derived_value": float(aligned["value"]),
        "center": center,
        "scale": scale,
        "window_sessions": window,
        "start": str(grid[end - window].date()) if window > 1 else source_date,
        "end": source_date,
        "source_date": source_date,
        "carry_sessions": carry,
        "endpoint_value": float(base.iloc[end]),
        "startpoint_value": float(base.iloc[end - window]) if window > 1 else None,
    }
