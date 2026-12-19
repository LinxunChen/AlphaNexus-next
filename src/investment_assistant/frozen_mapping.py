"""Rebuild the original experiment's raw feature mappings and preserve gaps."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from .r006_model import _aligned, pchip


def frozen_atoms(root: Path) -> pd.DataFrame:
    features = pd.read_csv(root / "raw-features.csv.gz", float_precision="round_trip")
    valuations = pd.read_csv(root / "raw-valuations.csv.gz", float_precision="round_trip")
    rates = pd.read_csv(root / "aligned-rates.csv", index_col="date", parse_dates=True, float_precision="round_trip")
    days = rates.index

    def feature(key):
        rows = features.loc[features.feature_name == key]
        return pd.Series(rows.feature_value.to_numpy(), index=pd.DatetimeIndex(rows.trade_date)).sort_index()

    prefix = pd.DataFrame(
        json.loads((root / "valuation-prefix.json").read_text())["payload"]["data"]
        + json.loads((root / "valuation-gap.json").read_text())["payload"]["data"]
    )
    values = {}
    for key, metric in [
        ("pe_ratio", "pe_ttm.mcw"),
        ("pb_ratio", "pb.mcw"),
        ("pe_percentile_5y", "pe_ttm.y5.mcw.cvpos"),
    ]:
        rows = valuations.loc[valuations.field_name == key]
        old = pd.Series(rows.field_value.to_numpy(), index=pd.DatetimeIndex(rows.trade_date)).sort_index()
        addition = pd.Series(prefix[metric].to_numpy(), index=pd.DatetimeIndex(prefix.date.str[:10])).sort_index()
        overlap = old.index.intersection(addition.index)
        if float((old.loc[overlap] - addition.loc[overlap]).abs().max()) > 1e-10:
            raise ValueError("historical raw valuation revision conflict")
        merged = pd.concat([old, addition.loc[~addition.index.isin(old.index)]]).sort_index()
        values[key] = _aligned(merged, days)

    def rank(value, window=1260):
        return 10 * value.rolling(window, min_periods=window).rank(pct=True)

    drawdown = feature("drawdown_from_52w_high").reindex(days)
    result = pd.DataFrame(
        {
            "pe_absolute_25_60::high": ((60 - values["pe_ratio"]) / 35 * 10).clip(0, 10),
            "v4_0_percentile_5y::high": 10 * (1 - values["pe_percentile_5y"]),
            "v4_1_absolute_3_12::high": ((12 - values["pb_ratio"]) / 9 * 10).clip(0, 10),
            "macd_histogram_pct_12_26_9::low": 10 - rank(feature("macd_histogram_pct_12_26_9")).reindex(days),
            "pchip_drawdown_v1::high": pchip(drawdown.clip(-0.4, 0)),
            "v4_6_high_curve::low": 10 - rank(rates.DGS2, 252),
            "us_inflation_expectation_change_20d::high": rank(
                _aligned(feature("us_inflation_expectation_change_20d"), days)
            ),
        },
        index=days,
    )
    for key, raw, low in [
        ("quantile_tanh_rates_DGS1MO_change20::low", rates.DGS1MO.diff(20), True),
        ("quantile_linear_rates_5y_2y_change20::high", (rates.DGS5 - rates.DGS2).diff(20), False),
    ]:
        past = raw.shift(1).rolling(1260, min_periods=1260)
        mid = past.median()
        width = pd.Series(np.where(raw >= mid, past.quantile(0.9) - mid, mid - past.quantile(0.1)), index=days).clip(
            lower=0.1
        )
        z = (raw - mid) / width
        result[key] = 10 - (5 + 5 * np.tanh(z)) if low else (5 + 4 * z).clip(0, 10)
    return result
