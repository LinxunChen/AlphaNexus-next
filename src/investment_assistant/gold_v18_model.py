"""Continued expanding-cohort gold scoring from the approved model and dated source packets."""

import gzip
import hashlib
import json
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from . import gold_model
from .gold_v18_sources import FROZEN_THROUGH, MACRO_KEYS, origin_days, verify_fields
from .learned_ordinal_cohorts import generate
from .long_horizon_research import holding_labels
from .market_clock import sessions
from .native_score_research import align_observations
from .pipeline import digest

SYMBOL = "518850"
VERSION = "518850-V18-ECB-J4-POSTCLOSE-v1"
STAGE = "qualified-score"
HISTORY_START = gold_model.HISTORY_START
SCORE_HISTORY_START = "2020-12-02"
TRACKING_START = gold_model.TRACKING_START
SEED_EXCLUDE_LATEST = True
COEFFICIENTS = {"v18_return_risk": 1.0}
DEPENDENCIES = {
    "price": "518850 自身复权行情",
    "DFII10": "美国十年期实际利率",
    "DFII10_chg60": "美国实际利率60交易日变化",
    "ECB_FIXED6_CHANGE": "六币种美元篮子60交易日变化",
    "cash": "三个月 Shibor 现金参考",
}
SCORING_DEPENDENCIES = set(DEPENDENCIES)
CODE_DEPENDENCIES = [
    "gold_v18_model.py",
    "gold_v18_sources.py",
    "gold_model.py",
    "gold_macro_receipt_features.py",
    "gold_dollar_basket_ecb.py",
    "gold_dollar_basket.py",
    "learned_ordinal_cohorts.py",
    "partial_risk_research.py",
    "linear_ordinal_estimate.py",
    "long_horizon_research.py",
]
BUNDLE = Path(__file__).resolve().parents[2] / "config/gold-v18-approved-state.json.gz"
STATE_SHA = "28f39808deb421de7332f361789253a3afe0f41916aba0b6aaf7d290984aecfd"


@lru_cache(maxsize=4)
def _load(raw):
    if hashlib.sha256(raw).hexdigest() == STATE_SHA:
        return json.loads(gzip.decompress(raw))
    if hashlib.sha256(raw).hexdigest() != "075bdf8ed89629bb11fe55b1bf96aab68b561672606497a85727943d6a273b1f":
        raise ValueError("黄金 v18 训练起点与已批准的冻结包不同")
    state = json.loads(gzip.decompress(raw))
    if state["source_state_sha256"] != STATE_SHA:
        raise ValueError("黄金训练标签与原始训练版本不匹配")
    return state


def bundle():
    return _load(BUNDLE.read_bytes())


def definition():
    return bundle()["model"].copy()


def technical(snapshot):
    prices = pd.Series({r["date"]: r["adj_close"] for r in snapshot["prices"]}, dtype=float)
    daily = np.log(prices / prices.shift())
    direction = (5 + 5 * daily.rolling(60).sum() / daily.abs().rolling(60).sum()).clip(0, 10)
    risk = gold_model.frames(snapshot).iloc[:, 0]
    risk.index = risk.index.strftime("%Y-%m-%d")
    return pd.DataFrame({"ER60": direction, "DOWN_ATAN_MEM3": risk})


def feature_row(tech, day, macro):
    er, risk = tech.loc[day, ["ER60", "DOWN_ATAN_MEM3"]]
    level, change, dollar = [macro[k]["value"] for k in MACRO_KEYS]
    return [
        er,
        risk,
        level,
        change,
        dollar,
        (er - 5) / 5 * np.tanh(change / 0.5),
        (er - 5) / 5 * np.tanh(dollar / 0.05),
    ]


def native_path(snapshot, target):
    rows = pd.DataFrame(snapshot["prices"]).set_index("date").loc[slice(SCORE_HISTORY_START, target)]
    dates = rows.index.to_numpy(dtype=str)
    grid = pd.DatetimeIndex(dates)
    values = pd.Series({r["date"]: r["value"] for r in snapshot["series"]["cash"]["observations"]}, dtype=float)
    values.index = pd.DatetimeIndex(values.index)
    # Prefix as filed, including the corrected April/May 2022 tenor. Fresh cash is used for later sessions only.
    factors = pd.Series(bundle()["cash_factors"]).reindex(dates)
    if target > FROZEN_THROUGH:
        alignment = pd.DatetimeIndex(sessions(FROZEN_THROUGH[:4] + "-01-01", target, "CN"))
        newer = grid[grid > FROZEN_THROUGH]
        rates = align_observations(values, alignment, lag=2, carry=5).value.reindex(newer)
        gaps = pd.Series(grid, index=grid).diff().dt.days.reindex(newer)
        factors.loc[newer.strftime("%Y-%m-%d")] = (1 + rates / 100 * gaps / 365).to_numpy()
    if not np.isfinite(factors.to_numpy()).all():
        raise ValueError("黄金 v18 训练持有期缺少三个月 Shibor")
    periods = grid.to_period("M")
    ends = np.flatnonzero(periods[:-1] != periods[1:])
    latest_month = periods[-1]
    complete = sessions(str(latest_month.start_time.date()), str(latest_month.end_time.date()), "CN")[-1] == target
    terminal = np.r_[ends, len(dates) - 1] if complete else ends
    return dict(
        dates=dates,
        opens=rows.adj_open.to_numpy(),
        closes=rows.adj_close.to_numpy(),
        cash_daily_factor=factors.to_numpy(),
        decision_dates=dates[ends],
        execution_indices=ends + 1,
        month_end_indices=terminal[1:],
    )


@lru_cache(maxsize=1)
def proxy_cohort():
    data = bundle()
    spec = data["algorithm"]
    # Same 12-month targets as the frozen cohort without redistributing daily quotes.
    if "proxy_path" in data:
        path = {k: np.asarray(v) for k, v in data["proxy_path"].items()}
        labels = holding_labels(path, 12)
    else:
        path = data["proxy_drawdowns"]
        labels = pd.DataFrame(data["proxy_labels"])
    features = pd.DataFrame.from_dict(data["proxy_origins"], orient="index", columns=spec["feature_set"]["columns"])
    return dict(
        id="proxy",
        subject="518880",
        origin_eligibility={"signal_date_lte": "2020-05-29"},
        labels=labels,
        features=features,
        path_inputs=path,
    )


def estimate(snapshot, target):
    data = bundle()
    spec = data["algorithm"]
    cols = spec["feature_set"]["columns"]
    tech = technical(snapshot)
    current = {k: snapshot["series"][k] for k in MACRO_KEYS}
    if any(v["target"] != target for v in current.values()):
        raise ValueError("黄金宏观输入与出分日不一致")
    past = snapshot["v18_origin_receipts"]
    if set(past) != set(origin_days(target)):
        raise ValueError("黄金 v18 新增月末训练案例缺少原始宏观版本")
    features = pd.DataFrame.from_dict(data["native_origins"], orient="index", columns=cols)
    for day, fields in sorted(past.items()):
        if any(v["target"] != day for v in fields.values()):
            raise ValueError("黄金月末训练输入时点不符")
        features.loc[day] = feature_row(tech, day, fields)
    path = native_path(snapshot, target)
    native = dict(id="native", subject=SYMBOL, path_inputs=path, labels=holding_labels(path, 12), features=features)
    query = pd.DataFrame([feature_row(tech, target, current)], index=[target], columns=cols)
    scores, audit, _, _ = generate(
        query,
        [proxy_cohort(), native],
        {spec["id"]: spec["parameters"]},
        {"interaction": spec["feature_set"]},
        {"update": spec["policy"]},
    )
    return float(scores.iat[0, 0]), audit.iloc[0]


def frames(snapshot):
    """Reconstruct the approved historical path with its documented missing dates."""
    target = snapshot["prices"][-1]["date"]
    scores = pd.Series(bundle()["historical_scores"], dtype=float).loc[:target]
    if target > FROZEN_THROUGH and snapshot.get("series", {}).get("DFII10", {}).get("target") == target:
        scores.loc[target] = estimate(snapshot, target)[0]
    scores.index = pd.DatetimeIndex(scores.index)
    return scores.to_frame("v18_return_risk")


def raw_scores(mapped):
    return mapped["v18_return_risk"]


def raw_usage(item, target):
    if item.get("object") not in MACRO_KEYS:
        return gold_model.raw_usage(item, target)
    witness = item["evidence"]["latest"]
    return dict(
        source_date=item["observation_date"],
        latest_date=target,
        lag_sessions=2 if item["source"] == "fred" else 1,
        carry_sessions=witness.get("carry_cn_sessions", 0),
    )


def calculate(snapshot, target):
    score, audit = estimate(snapshot, target)
    row = snapshot["prices"][-1]
    if row["date"] != target:
        raise ValueError("黄金 v18 当前收盘价不属于评分日")
    inputs = [
        dict(
            series_id="adj_close",
            label=DEPENDENCIES["price"],
            value=row["adj_close"],
            unit="CNY/份",
            observation_date=target,
            adopted_session=target,
            lag_sessions=0,
            carry_sessions=0,
        )
    ]
    for key in MACRO_KEYS:
        item = snapshot["series"][key]
        use = raw_usage(item, target)
        inputs.append(
            dict(
                series_id=key,
                label=DEPENDENCIES[key],
                value=item["value"],
                unit=item["unit"],
                observation_date=use["source_date"],
                adopted_session=target,
                lag_sessions=use["lag_sessions"],
                carry_sessions=use["carry_sessions"],
            )
        )
    details = {
        k: float(audit[k])
        for k in ("predicted_return", "reference_return", "predicted_drawdown", "reference_drawdown", "stress_gap")
    }
    details.update(
        mature_cases=int(audit["n"]),
        unfinished_cases=int(audit["active_pool_n"]),
        latest_maturity=audit["latest_exit"],
        fit_id=audit["fit_id"],
    )
    return [
        dict(
            id="v18_return_risk",
            label="黄金一年期收益与回撤综合评分",
            subscore=score,
            coefficient=1.0,
            provenance_kind="final_model_output",
            inputs=inputs,
            reference=details,
            mapping="按已到期历史案例估算超现金收益与回撤，纳入尚未到期案例的回撤压力，再将净吸引力换算为 0 到 10 分。",
        )
    ]


def validate_snapshot(snapshot, target, now):
    if set(snapshot.get("series", {})) != {"cash", *MACRO_KEYS}:
        raise ValueError("黄金 v18 缺少已登记输入或混入其他来源")
    gold_model.validate_snapshot({**snapshot, "series": {"cash": snapshot["series"]["cash"]}}, target, now)
    verify_fields({k: snapshot["series"][k] for k in MACRO_KEYS})
    for origin in snapshot["v18_origin_receipts"].values():
        verify_fields(origin)
    calculate(snapshot, target)
    return digest(definition())
