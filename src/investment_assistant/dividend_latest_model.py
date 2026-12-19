"""PC_DD v3: common-date rates and release-aware PPI, preserving the original index and account."""

import hashlib
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from . import dividend_quality_model as prior
from . import timing_candidates as tc
from .feature_timing import instant, ordinal
from .market_clock import session_close_at, sessions
from .pipeline import digest

SYMBOL, MARKET, CURRENCY = prior.SYMBOL, prior.MARKET, prior.CURRENCY
VERSION = tc.VERSIONS[SYMBOL]
HISTORY_START, TRACKING_START, SCORE_HISTORY_START = (
    prior.HISTORY_START,
    prior.TRACKING_START,
    prior.SCORE_HISTORY_START,
)
INDEX_START, STAGE = prior.INDEX_START, prior.STAGE
SOURCE_BUNDLE, PREFIX_SHA256, SOURCE_CACHE_KEY = prior.SOURCE_BUNDLE, prior.PREFIX_SHA256, prior.VERSION
SERIES, COEFFICIENTS, DEPENDENCIES = prior.SERIES, prior.COEFFICIENTS, prior.DEPENDENCIES
SEED_EXCLUDE_LATEST, OBSERVATION_INTERPRETATION = prior.SEED_EXCLUDE_LATEST, prior.OBSERVATION_INTERPRETATION
CODE_DEPENDENCIES = [*prior.CODE_DEPENDENCIES, "dividend_latest_model.py", "feature_timing.py", "timing_candidates.py"]
series, raw_scores, validate_account_prices = prior.series, prior.raw_scores, prior.validate_account_prices
_CLOCK = Path(__file__).resolve().parents[2] / "config/159209-timing-v3.json"


def definition():
    return tc.definition(SYMBOL)


def raw_usage(item, target):
    if item["object"] not in {SERIES[k][0] for k in tc.INPUTS[SYMBOL]}:
        return prior.raw_usage(item, target)
    latest = max((r["date"] for r in item["observations"] if r["date"] <= target), default=None)
    limit = 45 if item["object"] == SERIES["ppi"][0] else 7
    age = ordinal(MARKET, target) - ordinal(MARKET, latest) if latest else None
    return dict(
        source_date=latest if age is not None and 0 <= age <= limit else None,
        latest_date=latest,
        lag_sessions=0,
        carry_sessions=age,
    )


def components(snapshot, target=None):
    data = _CLOCK.read_bytes()
    if hashlib.sha256(data).hexdigest() != "eab3337d7eba234469cfdbb039930bde31cfec56827f84bce2b8fa926b94f2d5":
        raise ValueError("159209 时点登记不符")
    policy = json.loads(data)
    day = snapshot["requested_target"]
    if target is not None and target != day:
        raise ValueError("159209 当班目标不符")
    days = [day] if target or snapshot.get("input_scope") == "score_only" else [r["date"] for r in snapshot["prices"]]
    stamp = snapshot["collected_at"]
    live = {day: dict(at=stamp, snapshot=snapshot)} if snapshot.get("kind") == "current_capture" else {}
    # Signed historical receipts determine periods only. Values always come from this frozen snapshot.
    actual = dict(live)
    for d, receipt in policy["received"].items():
        if d not in days or d in actual:
            continue
        packet = {}
        for k, period in receipt["periods"].items():
            source = snapshot["series"][k]
            packet[k] = dict(
                source,
                collected_at=receipt["clocks"][k],
                observations=[r for r in source["observations"] if r["date"] == period],
            )
        actual[d] = dict(at=receipt["at"], snapshot=dict(series=packet))
    x = tc.aligned(SYMBOL, policy["rules"], snapshot, days, frozen_at=stamp, actual=actual)
    tri = series(snapshot["series"]["index_total"]).loc[:day]
    out = pd.DataFrame(index=x.index)
    out["ppi_value"], out["ppi_date"] = x.ppi, x.ppi_date
    out["funding_spread"], out["funding_date"] = x.cd1y - x.cn1y, x.cd1y_date
    out["index_close"], out["index_peak"] = tri.reindex(x.index), tri.cummax().reindex(x.index)
    out["ppi"] = 5 - 5 * np.tanh(out.ppi_value / 0.04)
    out["funding"] = 5 + 5 * np.tanh((out.funding_spread - 0.005) / 0.005)
    out["drawdown"] = 10 * (1 - np.exp((out.index_close / out.index_peak - 1) / 0.20))
    return out


def frames(snapshot):
    return components(snapshot)[list(COEFFICIENTS)]


def validate_snapshot(snapshot, target, now):
    if (snapshot.get("symbol"), snapshot.get("market")) != (SYMBOL, MARKET) or snapshot.get("kind") not in {
        "current_capture",
        "historical_rebuild",
        "controlled",
    }:
        raise ValueError("PC_DD输入主体/阶段错误")
    if snapshot.get("prefix_sha256") != PREFIX_SHA256:
        raise ValueError("PC_DD历史初始化身份不符")
    stamp = instant(snapshot["collected_at"])
    if stamp.tzinfo is None or stamp > now:
        raise ValueError("PC_DD采集时间未知或未来")
    cutoff = stamp if snapshot.get("input_scope") == "score_only" else now
    for item in snapshot["series"].values():
        captured = instant(item["collected_at"])
        if captured.tzinfo is None or captured > cutoff:
            raise ValueError("PC_DD采集时间未知或未来")
    if snapshot.get("input_scope") == "score_only":
        from .dividend_session import verify_session

        close = session_close_at(target, MARKET)
        if (
            snapshot["kind"] != "current_capture"
            or snapshot.get("requested_target") != target
            or target < SCORE_HISTORY_START
            or close is None
            or close > stamp
            or "prices" in snapshot
            or "cash" in snapshot["series"]
        ):
            raise ValueError("159209单日评分快照的范围、时点或交易日错误")
        verify_session(snapshot["session_receipt"], target, stamp)
    else:
        validate_account_prices(snapshot["prices"], target)
    if not set(DEPENDENCIES) - {"price"} <= snapshot["series"].keys() or set(snapshot["series"]) - SERIES.keys():
        raise ValueError("PC_DD必需序列缺失或混入未知对象")
    for key, item in snapshot["series"].items():
        if (item["object"], item["unit"]) != SERIES[key]:
            raise ValueError(key + "：主体或单位错误")
        days = [r["date"] for r in item["observations"]]
        if not days or days != sorted(set(days)) or days[-1] > target:
            raise ValueError(key + "：日期缺失/重复/未来")
        if key == "index_total" and days != sessions(INDEX_START, target, MARKET):
            raise ValueError("932315累计高点必须保留完整原始日历")
        for row in item["observations"]:
            if key != "cash" and (row.get("withdrawn") or row.get("status") in {"withdrawn", "invalid", "conflict"}):
                raise ValueError(key + "：已撤回或实际冲突")
            v = row["value"]
            if key != "cash" and v is None:
                raise ValueError(key + "：已报告观测缺失，不以旧期替代")
            if v is not None and (
                isinstance(v, bool)
                or not isinstance(v, (int, float))
                or not math.isfinite(v)
                or key == "index_total"
                and v <= 0
            ):
                raise ValueError(key + "：数值无效")
        if key != "cash" and raw_usage(item, target)["source_date"] is None:
            raise ValueError(key + "：采用日期缺失或延用到期")
    row = components(snapshot, target).loc[pd.Timestamp(target)]
    if not np.isfinite(
        row[["ppi_value", "funding_spread", "index_close", "index_peak", *COEFFICIENTS]].to_numpy(float)
    ).all():
        raise ValueError("PC_DD目标期来源缺失/过期")
    return digest(definition())


def calculate(snapshot, target):
    row = components(snapshot, target).loc[pd.Timestamp(target)]
    tri = series(snapshot["series"]["index_total"]).loc[:target]
    factors = []
    for key, label, dependencies, mapped in [
        ("ppi", "PPI状态", ["ppi"], "5−5×tanh(PPI同比/4个百分点)"),
        ("funding", "一年期融资溢价", ["cd1y", "cn1y"], "5＋5×tanh((CD1Y−国债1Y−50bp)/50bp)"),
        ("drawdown", "同指数累计高点回撤", ["index_total"], "10×(1−exp(相对完整历史高点回撤/0.20))"),
    ]:
        inputs = []
        for dep in dependencies:
            item = snapshot["series"][dep]
            info = raw_usage(item, target)
            if key == "funding":
                info["source_date"] = str(row.funding_date)
                info["carry_sessions"] = ordinal(MARKET, target) - ordinal(MARKET, info["source_date"])
            if key == "ppi":
                info["source_date"] = str(row.ppi_date)
                info["carry_sessions"] = ordinal(MARKET, target) - ordinal(MARKET, info["source_date"])
            source = next(r for r in item["observations"] if r["date"] == info["source_date"])
            value = source["value"] if dep == "index_total" else source["value"] * 100
            point = dict(
                series_id=dep,
                label=DEPENDENCIES[dep],
                value=value,
                unit="指数点" if dep == "index_total" else "%",
                observation_date=source.get("reference_date", source["date"]),
                adopted_session=target,
                lag_sessions=info["lag_sessions"],
                carry_sessions=info["carry_sessions"],
            )
            if key == "ppi":
                point.update(release_date=source["date"], publication_basis=source.get("publication_basis"))
            inputs.append(point)
        reference = dict(
            source_date=min(i["observation_date"] for i in inputs),
            carry_sessions=max(i["carry_sessions"] or 0 for i in inputs),
        )
        if key == "drawdown":
            inputs.append(
                dict(
                    series_id="index_peak",
                    label="完整历史累计高点",
                    value=float(tri.max()),
                    unit="指数点",
                    observation_date=str(tri.idxmax().date()),
                    adopted_session=target,
                    lag_sessions=0,
                    carry_sessions=0,
                )
            )
            reference.update(start=INDEX_START, end=target, peak_date=str(tri.idxmax().date()))
        factors.append(
            dict(
                id=key,
                label=label,
                subscore=float(row[key]),
                coefficient=COEFFICIENTS[key],
                inputs=inputs,
                mapping=mapped,
                reference=reference,
            )
        )
    return factors
