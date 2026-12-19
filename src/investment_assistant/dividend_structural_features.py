"""Causal asset features from hash-bound, capped research inputs."""

from __future__ import annotations

import gzip
import json
import shutil
from pathlib import Path

import numpy as np
import pandas as pd

from .bounded_dividend_research import tanh
from .dividend_optimization import CASES, read_frozen
from .market_clock import sessions
from .native_score_research import align_observations, observations, read_supplement, sha
from .score_evaluation import ROOT, STANDARD, fingerprint
from .score_experiments import output_directory
from .score_sources import read_capture, write_json


def rsi_sma(price: pd.Series, window: int) -> pd.Series:
    """Cutler RSI: simple trailing gain/loss means; valid flat window is 50."""
    changes = price.diff()
    gains = changes.clip(lower=0).rolling(window, min_periods=window).mean()
    losses = -changes.clip(upper=0).rolling(window, min_periods=window).mean()
    total = gains + losses
    return (100 * gains / total).where(total != 0, 50.0).clip(0, 100)


def structural_technicals(price: pd.Series) -> pd.DataFrame:
    changes = price.pct_change(fill_method=None)
    ma20 = price.rolling(20, min_periods=20).mean()
    ma60 = price.rolling(60, min_periods=60).mean()
    vol20 = changes.rolling(20, min_periods=20).std()
    vol120 = changes.rolling(120, min_periods=120).std()
    ratio = (vol20 / vol120).where(~((vol20 == 0) & (vol120 == 0)), 1.0)
    std60 = price.rolling(60, min_periods=60).std()
    z = ((price - ma60) / std60).where(std60 != 0, 0.0).where(ma60.notna())
    downside = np.sqrt(changes.clip(upper=0).pow(2).rolling(60, min_periods=60).mean() * 252)
    return pd.DataFrame({
        "rsi14_sma": rsi_sma(price, 14) / 10,
        "rsi42_sma": rsi_sma(price, 42) / 10,
        "momentum_20d": tanh(price / price.shift(20) - 1, 0, .08),
        "momentum_60d": tanh(price / price.shift(60) - 1, 0, .12),
        "ma20_deviation": tanh(price / ma20 - 1, 0, .05),
        "drawdown_63d": tanh(price / price.rolling(63, min_periods=63).max() - 1, -.05, .07),
        "ma60_slope_20d": tanh(ma60 / ma60.shift(20) - 1, 0, .04),
        "downside_volatility_60d": tanh(downside, .15, .10),
        "volatility_ratio_20_120": tanh(ratio, 1, .5),
        "price_zscore_60d": tanh(z, 0, 2),
    }, index=price.index)


def relative_fundamentals(data: dict, rates: pd.DataFrame, calendar: pd.DatetimeIndex) -> pd.DataFrame:
    dy = observations(data["index"]["observations"], "date", "dyr.mcw")
    dy.index = pd.DatetimeIndex(dy.index)
    own = pd.DatetimeIndex(sessions(str(dy.index[0].date()), str(calendar[-1].date()), "CN"))
    dy = dy.reindex(own)
    y10, y1 = rates["tcm_y10"].reindex(own), rates["tcm_y1"].reindex(own)
    values = {"dy_cn10y_ratio": tanh(dy / y10.where(y10 > 0), 2., 1.),
              "dy_minus_cn1y": tanh(dy - y1, .03, .02)}
    return pd.DataFrame({k: align_observations(v, calendar, lag=2, carry=5)["value"] for k, v in values.items()}, index=calendar)


def prepare_structural_inputs(source: Path, directory: Path, profile_path: Path) -> dict:
    directory = output_directory(directory)
    profile = json.loads(profile_path.read_text())
    parent, data = read_frozen(source)
    own_path, proxy_path, rates_path = (ROOT / profile[k] for k in ("own_capture", "proxy_capture", "rates_capture"))
    binding = {"parent_manifest_sha256": sha(source / "evidence-manifest.json"), "parent_experiment_id": parent["experiment_id"],
               "profile": parent["profile"], "standard_sha256": sha(STANDARD), "feature_profile": profile["new_features"],
               "search_profile_sha256": sha(profile_path), "feature_code_sha256": sha(Path(__file__)),
               "capture_manifests": {str(path.relative_to(ROOT)): sha(path / "manifest.json") for path in [own_path, proxy_path, rates_path]},
               "evaluation_started": False}
    experiment_id = fingerprint(binding)
    write_json(directory / "preregistration.json", {"experiment_id": experiment_id, **binding})
    own_manifest, own_data = read_capture(own_path)
    proxy_manifest, proxy_data = read_supplement(proxy_path)
    macro_manifest = json.loads((rates_path / "manifest.json").read_text())
    for name, digest in macro_manifest["files"].items():
        path = (rates_path / name).resolve()
        if not path.is_relative_to(rates_path.resolve()) or sha(path) != digest:
            raise ValueError("structural macro snapshot mismatch")
    raw_rates = json.loads(gzip.decompress((rates_path / "rates.json.gz").read_bytes()))["observations"]
    rates = pd.DataFrame({key: observations(raw_rates, "date", key) for key in ["tcm_y10", "tcm_y1"]})
    rates.index = pd.DatetimeIndex(rates.index)
    prices = pd.read_csv(source / "stitched-prices.csv.gz", index_col="date", float_precision="round_trip")
    prices.index = pd.DatetimeIndex(prices.index)
    calendar = pd.DatetimeIndex(sessions("2010-01-04", own_manifest["as_of"], "CN"))
    own_extra = relative_fundamentals(own_data, rates, calendar)
    proxy_extra = relative_fundamentals(proxy_data, rates, calendar)
    switch = pd.Timestamp("2023-12-14")
    valuation = pd.concat([proxy_extra.loc[proxy_extra.index < switch], own_extra.loc[own_extra.index >= switch]])
    technical = structural_technicals(prices.feature_close)
    strict_technical = structural_technicals(prices.loc[prices.index >= switch, "feature_close"])
    shutil.copyfile(source / "stitched-prices.csv.gz", directory / "stitched-prices.csv.gz")
    admission = {}
    for case, (inputs, old) in data.items():
        extra = pd.concat([valuation, strict_technical if case == CASES[2] else technical], axis=1).reindex(old.index)
        expanded = old.copy()
        for key in extra:
            expanded[key + "::high"] = extra[key]
            expanded[key + "::low"] = 10 - extra[key]
        monthly = expanded.reindex(pd.DatetimeIndex(inputs.decision_dates))
        new_keys = sorted(set(expanded) - set(old))
        admission[case] = {"old_expressions": len(old.columns), "new_expressions": len(new_keys), "total_expressions": len(expanded.columns),
                           "missing_new_monthly": {k: int(monthly[k].isna().sum()) for k in new_keys}, "old_expressions_unchanged": expanded[list(old)].equals(old)}
        if len(new_keys) != profile["new_features"]["expected_new_expressions"] or any(admission[case]["missing_new_monthly"].values()):
            raise ValueError("structural monthly input unavailable; no default values permitted")
        target = directory / case
        target.mkdir()
        shutil.copyfile(source / case / "inputs.npz", target / "inputs.npz")
        pd.DataFrame({"date": inputs.dates}).to_csv(target / "daily-nav.csv.gz", index=False)
        pd.DataFrame({"signal_date": inputs.decision_dates}).to_csv(target / "monthly-scores.csv", index=False)
        expanded.to_csv(target / "daily-atoms.csv.gz", index_label="date")
        write_json(target / "report.json", {"role": "input dates and stages only, no inherited model decisions", "stages": inputs.stages})
    write_json(directory / "admission.json", {"cases": admission, "price_manifest_sha256": sha(source / "evidence-manifest.json"),
                                             "capture_manifests": {str(path.relative_to(ROOT)): sha(path / "manifest.json") for path in [own_path, proxy_path, rates_path]},
                                             "own_as_of": own_manifest["as_of"], "proxy_as_of": proxy_manifest["as_of"], "historical_pit": "unverified"})
    write_json(directory / "evidence-manifest.json", {"experiment_id": experiment_id, "files": {str(p.relative_to(directory)): sha(p) for p in sorted(directory.rglob("*")) if p.is_file()}})
    return {"experiment_id": experiment_id, "cases": admission, "database_writes": False}
