"""Frozen DOWN_ATAN_MEM3, using only 518850 own adjusted closing history."""

import math
from datetime import datetime

import numpy as np
import pandas as pd

from .market_clock import sessions
from .pipeline import digest
from .x0599_model import raw_usage as raw_usage

SYMBOL = "518850"
VERSION = "518850-DOWN-ATAN-MEM3-v1"
HISTORY_START = "2020-06-05"
TRACKING_START = "2021-01-04"
COEFFICIENTS = {"downrisk20::high": 1.0}
DEPENDENCIES = {"price": "518850自身复权行情", "cash": "Shibor3M现金参考（仅模拟账户）"}
SCORING_DEPENDENCIES = {"price"}
ALPHA = 1 - 2 ** (-1 / 3)


def definition():
    return {
        "symbol": SYMBOL,
        "version": VERSION,
        "coefficients": COEFFICIENTS,
        "mapping": {
            "baseline": 5,
            "clip": [0, 10],
            "allocation": ".5+.05*score",
            "price": "own adjusted prices only",
            "return": "log(P/P.shift(1))",
            "risk": "sqrt(504*EWM(min(r,0)^2))",
            "risk_halflife": 20,
            "min_periods": 120,
            "adjust": False,
            "raw_score": "5-(10/pi)*atan((risk-.15)/.08)",
            "memory_halflife": 3,
            "initial_score": 5,
            "missing": "NaN; restart from5 after missing",
            "cash_lag": 2,
            "cash_carry": 5,
        },
        "research_reference": "518850/extension-v3/round2-risk-response/DOWN_ATAN_MEM3",
        "history_start": HISTORY_START,
        "tracking_start": TRACKING_START,
        "evaluation": "asset-score-evaluation-v1",
        "score_quality": "score-quality-v2",
        "cash": "Shibor3M percent; lag2 carry5 CN sessions; ACT365",
        "qualification_limits": "Early518880 counterexample; historicalPIT and independent future unverified; risk state, not gold valuation",
        "formal_promotion": False,
    }


def _series(snapshot):
    p = pd.Series({r["date"]: r["adj_close"] for r in snapshot["prices"]}, dtype=float).sort_index()
    p.index = pd.DatetimeIndex(p.index)
    r = np.log(p / p.shift())
    risk = np.sqrt(504 * r.clip(upper=0).pow(2).ewm(halflife=20, min_periods=120, adjust=False).mean())
    raw = 5 - (10 / np.pi) * np.arctan((risk - 0.15) / 0.08)
    # Exact neutral seed/reset semantics from the frozen research adapter.
    value = pd.Series(np.nan, index=raw.index, dtype=float)
    valid = raw.notna().to_numpy()
    starts = np.flatnonzero(valid & ~np.r_[False, valid[:-1]])
    ends = np.flatnonzero(valid & ~np.r_[valid[1:], False]) + 1
    for start, end in zip(starts, ends, strict=True):
        value.iloc[start:end] = (
            pd.Series(np.r_[5.0, raw.iloc[start:end].to_numpy()]).ewm(halflife=3, adjust=False).mean().to_numpy()[1:]
        )
    return risk, raw, value


def frames(snapshot):
    return _series(snapshot)[2].to_frame("downrisk20::high")


def raw_scores(mapped):
    return mapped["downrisk20::high"]


def calculate(snapshot, target):
    own = {**snapshot, "prices": [r for r in snapshot["prices"] if r["date"] <= target]}
    risk, raw, smoothed = _series(own)
    day = pd.Timestamp(target)
    if day not in smoothed.index or not math.isfinite(smoothed.loc[day]):
        raise ValueError("518850自身收益预热不足或下行风险状态缺失")
    index = smoothed.index.get_loc(day)
    previous = float(smoothed.iloc[index - 1]) if index and pd.notna(smoothed.iloc[index - 1]) else 5.0
    row = own["prices"][-1]
    return [
        {
            "id": "downrisk20::high",
            "label": "自身下行风险（3日半衰记忆）",
            "subscore": float(smoothed.loc[day]),
            "coefficient": 1.0,
            "inputs": [
                {
                    "series_id": "adj_close",
                    "label": DEPENDENCIES["price"],
                    "value": row["adj_close"],
                    "unit": "CNY/份",
                    "observation_date": target,
                    "adopted_session": target,
                    "lag_sessions": 0,
                    "carry_sessions": 0,
                }
            ],
            "mapping": "r=log(P/P前日)；风险=sqrt(504*EW(min(r,0)^2))，半衰20、min120；原分=5-(10/pi)*atan((风险-.15)/.08)；输出=(1-alpha)*前状态+alpha*原分，alpha=1-2^(-1/3)，初值5",
            "reference": {
                "derived_value": float(risk.loc[day]),
                "center": 0.15,
                "scale": 0.08,
                "raw_risk_score": float(raw.loc[day]),
                "previous_memory_score": previous,
                "memory_alpha": ALPHA,
                "memory_initial_score": 5,
                "source_date": target,
                "start": own["prices"][0]["date"],
                "end": target,
                "includes_today": True,
                "window_sessions": len(own["prices"]),
                "carry_sessions": 0,
            },
        }
    ]


def validate_snapshot(snapshot, target, now):
    if (snapshot.get("symbol"), snapshot.get("market")) != (SYMBOL, "CN") or snapshot.get("kind") not in {
        "current_capture",
        "controlled",
        "historical_rebuild",
    }:
        raise ValueError("518850原生输入身份错误")
    stamp = datetime.fromisoformat(snapshot["collected_at"])
    if stamp.tzinfo is None or stamp > now:
        raise ValueError("实际采集时间未知或未来")
    rows = snapshot.get("prices", [])
    if [r["date"] for r in rows] != sessions(HISTORY_START, target, "CN"):
        raise ValueError("518850自身行情缺失/重复/日期未追平，禁止代理预热")
    for row in rows:
        if any(
            isinstance(row.get(k), bool)
            or not isinstance(row.get(k), (int, float))
            or not math.isfinite(row[k])
            or row[k] <= 0
            for k in ["open", "close", "adj_open", "adj_close"]
        ):
            raise ValueError("518850价格或复权单位无效")
        if not math.isclose(row["adj_open"] / row["open"], row["adj_close"] / row["close"], rel_tol=1e-10):
            raise ValueError("518850开收盘复权单位不一致")
    if set(snapshot.get("series", {})) - {"cash"}:
        raise ValueError("黄金评分混入未登记宏观输入")
    if "cash" in snapshot.get("series", {}):
        cash = snapshot["series"]["cash"]
        if (cash.get("object"), cash.get("unit")) != ("cn_shibor_3m", "percent"):
            raise ValueError("现金主体/单位错误")
        captured = datetime.fromisoformat(cash["collected_at"])
        if captured.tzinfo is None or captured > now:
            raise ValueError("现金采集时间未知/未来")
        dates = [r["date"] for r in cash["observations"]]
        if dates != sorted(set(dates)) or (dates and dates[-1] > target):
            raise ValueError("现金日期重复/未来")
        if any(
            r["value"] is not None
            and (
                isinstance(r["value"], bool)
                or not isinstance(r["value"], (int, float))
                or not math.isfinite(r["value"])
                or not 0 <= r["value"] <= 100
            )
            for r in cash["observations"]
        ):
            raise ValueError("现金百分数无效")
    calculate(snapshot, target)
    return digest(definition())
