"""Additional dividend, path-shape and OHLC/volume research information.

Definitions are asset hypotheses; the shared score/economic engine is unchanged.
"""
from __future__ import annotations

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


def information_technicals(price: pd.Series) -> pd.DataFrame:
    """All rolling windows are complete trailing windows, including missingness."""
    delta = price.diff()
    distance = delta.abs().rolling(60, min_periods=60).sum()
    efficiency = ((price - price.shift(60)) / distance).where(distance != 0, 0.).where(distance.notna())
    returns = price.pct_change(fill_method=None)
    down = returns.clip(upper=0).pow(2).rolling(60, min_periods=60).sum()
    up = returns.clip(lower=0).pow(2).rolling(60, min_periods=60).sum()
    energy = ((down - up) / (down + up)).where(down + up != 0, 0.).where(down.notna())
    ulcer = price.rolling(120, min_periods=120).apply(lambda x: np.sqrt(np.mean((x / np.maximum.accumulate(x) - 1) ** 2)), raw=True)
    return pd.DataFrame({"path_efficiency_60d": 5 + 5 * efficiency,
                         "downside_energy_balance_60d": 5 + 5 * energy,
                         "ulcer_120d": tanh(ulcer, .04, .04)}, index=price.index)


def information_microstructure(rows: pd.DataFrame) -> pd.DataFrame:
    """Dimensionless daily raw H/L and CLV; volume is a weighting proxy only."""
    high, low, close, volume = (rows[k] for k in ["high", "low", "close", "volume"])
    valid = (high >= close) & (close >= low) & (low > 0) & (volume >= 0)
    width = high - low
    location = ((2 * close - high - low) / width).where(width != 0, 0.).where(valid)
    vol = volume.where(valid)
    total = vol.rolling(20, min_periods=20).sum()
    clv = ((location * vol).rolling(20, min_periods=20).sum() / total).where(total != 0, 0.).where(total.notna())
    range_vol = np.sqrt(252 * np.log(high / low).where(valid).pow(2).rolling(20, min_periods=20).mean() / (4 * np.log(2)))
    return pd.DataFrame({"close_location_volume_20d": 5 + 5 * clv,
                         "range_volatility_20d": tanh(range_vol, .15, .10)}, index=rows.index)


def information_fundamentals(data: dict, calendar: pd.DatetimeIndex) -> pd.DataFrame:
    raw = data["index"]["observations"]
    dy, cp = (observations(raw, "date", key) for key in ["dyr.mcw", "cp"])
    dy.index, cp.index = pd.DatetimeIndex(dy.index), pd.DatetimeIndex(cp.index)
    own = pd.DatetimeIndex(sessions(str(dy.index[0].date()), str(calendar[-1].date()), "CN"))
    dy, cp = dy.reindex(own), cp.reindex(own)
    implied = np.log((dy * cp).where((dy > 0) & (cp > 0)))
    log_dy = np.log(dy.where(dy > 0))
    values = {"implied_dividend_growth_120d": tanh(implied - implied.shift(120), 0., .15),
              "dy_instability_120d": tanh(log_dy.diff().rolling(120, min_periods=120).std() * np.sqrt(252), .15, .15)}
    return pd.DataFrame({k: align_observations(v, calendar, lag=2, carry=5)["value"] for k, v in values.items()}, index=calendar)


def prepare_information_inputs(source: Path, directory: Path, profile_path: Path) -> dict:
    profile = json.loads(profile_path.read_text())
    parent, data = read_frozen(source)
    own_path, proxy_path = (ROOT / profile[k] for k in ["own_capture", "proxy_capture"])
    directory = output_directory(directory)
    binding = {"parent_manifest_sha256": sha(source / "evidence-manifest.json"), "parent_experiment_id": parent["experiment_id"],
               "profile": parent["profile"], "standard_sha256": sha(STANDARD), "feature_profile": profile["new_features"],
               "search_profile_sha256": sha(profile_path), "feature_code_sha256": sha(Path(__file__)),
               "capture_manifests": {str(p.relative_to(ROOT)): sha(p / "manifest.json") for p in [own_path, proxy_path]},
               "evaluation_started": False}
    experiment_id = fingerprint(binding)
    write_json(directory / "preregistration.json", {"experiment_id": experiment_id, **binding})
    own_manifest, own = read_capture(own_path)
    proxy_manifest, proxy = read_supplement(proxy_path)
    switch = pd.Timestamp("2023-12-14")
    prices = pd.read_csv(source / "stitched-prices.csv.gz", index_col="date", float_precision="round_trip")
    prices.index = pd.DatetimeIndex(prices.index)
    frames = []
    for capture, mask in [(proxy, prices.index < switch), (own, prices.index >= switch)]:
        etf = pd.DataFrame(capture["etf"]["rows"])
        etf.index = pd.DatetimeIndex(etf.trade_date)
        if etf.index.has_duplicates:
            raise ValueError("duplicated OHLC/volume date")
        # Reindex to precisely the capped execution-price calendar, never older proxy bars.
        frames.append(etf.reindex(prices.index[mask])[["high", "low", "close", "volume"]])
    bars = pd.concat(frames).sort_index()
    if bars.isna().any().any() or not ((bars.high >= bars.close) & (bars.close >= bars.low) & (bars.low > 0) & (bars.volume >= 0)).all():
        raise ValueError("OHLC/volume missing or invalid inside capped calendar")
    calendar = pd.DatetimeIndex(sessions("2010-01-04", own_manifest["as_of"], "CN"))
    ov, pv = information_fundamentals(own, calendar), information_fundamentals(proxy, calendar)
    fundamental = pd.concat([pv.loc[pv.index < switch], ov.loc[ov.index >= switch]])
    technical = pd.concat([information_technicals(prices.feature_close), information_microstructure(bars)], axis=1)
    strict = pd.concat([information_technicals(prices.loc[prices.index >= switch, "feature_close"]),
                        information_microstructure(bars.loc[bars.index >= switch])], axis=1)
    shutil.copyfile(source / "stitched-prices.csv.gz", directory / "stitched-prices.csv.gz")
    admission = {}
    for case, (inputs, old) in data.items():
        extra = pd.concat([fundamental, strict if case == CASES[2] else technical], axis=1).reindex(old.index)
        expanded = old.copy()
        for key in extra:
            expanded[key + "::high"], expanded[key + "::low"] = extra[key], 10 - extra[key]
        keys = sorted(set(expanded) - set(old))
        monthly = expanded.reindex(pd.DatetimeIndex(inputs.decision_dates))
        admission[case] = {"old_expressions": len(old.columns), "new_expressions": len(keys), "total_expressions": len(expanded.columns),
                           "missing_new_monthly": {k: int(monthly[k].isna().sum()) for k in keys}, "old_expressions_unchanged": expanded[list(old)].equals(old)}
        if len(keys) != profile["new_features"]["expected_new_expressions"] or any(admission[case]["missing_new_monthly"].values()):
            raise ValueError("new monthly information unavailable; no default fill")
        target = directory / case
        target.mkdir()
        shutil.copyfile(source / case / "inputs.npz", target / "inputs.npz")
        pd.DataFrame({"date": inputs.dates}).to_csv(target / "daily-nav.csv.gz", index=False)
        pd.DataFrame({"signal_date": inputs.decision_dates}).to_csv(target / "monthly-scores.csv", index=False)
        expanded.to_csv(target / "daily-atoms.csv.gz", index_label="date")
        write_json(target / "report.json", {"role": "input dates and stages only; no inherited model decisions", "stages": inputs.stages})
    write_json(directory / "admission.json", {"cases": admission, "price_manifest_sha256": sha(source / "evidence-manifest.json"),
               "bar_dates": [str(bars.index[0].date()), str(bars.index[-1].date())], "proxy_last_date": str(bars.index[bars.index < switch][-1].date()),
               "proxy_as_of": proxy_manifest["as_of"], "own_as_of": own_manifest["as_of"], "historical_pit": "unverified",
               "microstructure_boundary": "raw same-fund H/L/CLV; rolling volume weights cross the switch only in capped-warmup cases; not actual fund flows"})
    write_json(directory / "evidence-manifest.json", {"experiment_id": experiment_id, "files": {str(p.relative_to(directory)): sha(p) for p in sorted(directory.rglob("*")) if p.is_file()}})
    return {"experiment_id": experiment_id, "cases": admission, "database_writes": False}
