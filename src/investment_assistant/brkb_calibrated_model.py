"""BRK X with a frozen, pre-evaluation calibration; raw ranking is unchanged."""

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import brkb_x_model as base
from .fixed_score_shape import map_scores

SYMBOL, MARKET, CURRENCY = base.SYMBOL, base.MARKET, base.CURRENCY
VERSION = "BRK-B-X-CAL-v2"
HISTORY_START = base.HISTORY_START
TRACKING_START = "2013-06-03"
SCORE_HISTORY_START = "2013-05-01"
SEED_EXCLUDE_LATEST = True
COEFFICIENTS, DEPENDENCIES = base.COEFFICIENTS, base.DEPENDENCIES
SOURCE_BUNDLE = base.BUNDLE
SOURCE_CACHE_KEY = base.VERSION
BUNDLE = Path(__file__).resolve().parents[2]/"data/local-artifacts/brkb-calibrated-release-v32/bundle"
CALIBRATION_SHA256 = "246f6c1230807d8f7dea88c31b5b3f0dfa7146c5f3aeddc7557b3f82d27b3daf"
raw_usage = base.raw_usage
aligned_financials = base.aligned_financials


def calibration():
    content = (BUNDLE/"calibration.json").read_bytes()
    if hashlib.sha256(content).hexdigest() != CALIBRATION_SHA256:
        raise ValueError("固定初训校准文件指纹变化")
    value = json.loads(content)
    if value["latest_available"] != "2013-04-30" or value["parameters"]["n"] != 60:
        raise ValueError("固定成熟训练身份变化")
    return value


def definition():
    c = calibration()
    return dict(symbol=SYMBOL, market=MARKET, currency=CURRENCY, version=VERSION,
        coefficients=COEFFICIENTS,
        mapping=dict(kind="fixed_training_cdf_blend_v1", baseline=5, clip=[0, 10], allocation=".5+.05*score",
            window_quarters=12, require_prior_periods=13, blend=.25, width_multiplier=1.,
            calibration_cutoff=c["latest_available"], calibration_sha256=CALIBRATION_SHA256,
            calibration_training_sha256=c["training_sha256"], center=c["parameters"]["center"],
            formula="0.75*fixed_mean_IQR_tanh(X)+0.25*fixed_initial_training_CDF_shape(X)",
            financial_expiry_calendar_days=180, financial_clock=base.definition()["mapping"]["financial_clock"]),
        research_reference="v30 original trial221; fixed initial60; historical development not independent",
        evaluation="score-review-standard-v6", score_quality="asset-score-quality-v5",
        acceptance_revision="observation-pragmatic-v1", cash=base.definition()["cash"],
        meaning="5 is an ordinary relative-opportunity band within reviewed tolerance; not expected return or probability",
        formal_promotion=False)


def frames(snapshot):
    raw = aligned_financials(snapshot).yield_value
    scores = pd.Series(np.nan, index=raw.index, dtype=float)
    keep = (raw.index > calibration()["latest_available"]) & np.isfinite(raw.to_numpy())
    scores.loc[keep] = map_scores(raw.loc[keep].to_numpy(), calibration()["parameters"])
    result = pd.DataFrame({next(iter(COEFFICIENTS)): scores})
    result.index = pd.DatetimeIndex(result.index)
    return result


def raw_scores(mapped):
    return mapped[next(iter(COEFFICIENTS))]


def validate_snapshot(snapshot, target, now):
    result = base.validate_snapshot(snapshot, target, now)
    if target <= calibration()["latest_available"] or not np.isfinite(frames(snapshot).loc[pd.Timestamp(target)].iloc[0]):
        raise ValueError("固定初训当时尚不可用或当前分数缺失")
    return result


def calculate(snapshot, target):
    factors = base.calculate(snapshot, target)
    factor = factors[0]
    c = calibration()
    factor["subscore"] = float(map_scores([factor["reference"]["derived_value"]], c["parameters"])[0])
    if target <= c["latest_available"]:
        raise ValueError("不能回填初训完成前的评分")
    factor["mapping"] = "原始X盈利收益率不变；75%固定均值/IQR映射+25%初训分布形状，2013-04-30后参数固定"
    factor["reference"].update(center=c["parameters"]["center"], scale=c["parameters"]["scale"],
        blend=.25, calibration_cutoff=c["latest_available"], calibration_sha256=CALIBRATION_SHA256,
        interpretation="5分为普通相对机会档，不等于平均未来收益或胜率；原排序/G保持，删年敏感性另列")
    return factors
