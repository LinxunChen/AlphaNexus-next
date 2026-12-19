"""Price-native inputs to the frozen R006 neighbor experiment."""

import numpy as np
import pandas as pd


def _segments(series, branches):
    """Old trend maps have real jumps, including at zero. Preserve their boundary rules."""
    values = np.full(len(series), np.nan)
    for selected, left, right, low, high in branches:
        weight = ((series[selected] - left) / (right - left)).clip(0, 1)
        values[selected.to_numpy()] = low + (high - low) * weight
    return pd.Series(values, index=series.index)


def native_features(close, adj_high, adj_low):
    changes = close.pct_change(fill_method=None)
    ma20 = close.rolling(20).mean()
    ma60 = close.rolling(60).mean()
    cross = ma20 / ma60 - 1
    momentum = close / close.shift(60) - 1
    drawdown = close / close.rolling(252, min_periods=1).max() - 1
    fast, slow = (close.ewm(span=n, min_periods=n, adjust=False).mean() for n in (12, 26))
    macd = fast - slow
    low = adj_low.rolling(120).min()
    width = adj_high.rolling(120).max() - low
    raw = pd.DataFrame({
        "ma20_vs_ma60": cross, "momentum_60d": momentum, "drawdown_from_52w_high": drawdown,
        "realized_vol_60d": changes.rolling(60).std(),
        "downside_vol_60d": changes.clip(upper=0).rolling(60).apply(lambda x: np.mean(x*x)**0.5, raw=True),
        "rsv_120d": ((close - low) / width).where(width > 0),
        "macd_histogram_pct_12_26_9": (macd - macd.ewm(span=9, min_periods=9, adjust=False).mean()) / close,
    }, index=close.index)
    for n in (20, 120):
        raw[f"momentum_{n}d"] = close / close.shift(n) - 1
    for n in (120, 250):
        raw[f"price_vs_ma{n}"] = close / close.rolling(n).mean() - 1
    delta = close.diff()
    for n in (14, 30):
        gain = delta.clip(lower=0).ewm(alpha=1/n, min_periods=n, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1/n, min_periods=n, adjust=False).mean()
        rsi = (100 - 100 / (1 + gain / loss)).where(loss != 0, 100.)
        raw[f"rsi_{n}d"] = rsi.where((gain != 0) | (loss != 0), 50.)
    raw["trend_indicator_ma_cross_score"] = _segments(cross, (
        (cross < 0, -.10, 0, 0, 3), ((cross >= 0) & (cross <= .05), 0, .05, 8, 10),
        ((cross > .05) & (cross <= .10), .05, .10, 7, 5), (cross > .10, .10, .20, 4, 2),
    ))
    raw["trend_indicator_momentum_score"] = _segments(momentum, (
        (momentum < -.15, -.30, -.15, 0, 2), ((momentum >= -.15) & (momentum <= 0), -.15, 0, 3, 5),
        ((momentum > 0) & (momentum <= .15), 0, .15, 8, 10),
        ((momentum > .15) & (momentum <= .25), .15, .25, 7, 6), (momentum > .25, .25, .40, 4, 2),
    ))
    raw["trend_indicator_drawdown_score"] = _segments(drawdown, (
        (drawdown >= -.03, -.03, 0, 7, 6), ((drawdown >= -.12) & (drawdown < -.03), -.12, -.03, 8, 10),
        ((drawdown >= -.20) & (drawdown < -.12), -.20, -.12, 4, 5), (drawdown < -.20, -.40, -.20, 0, 2),
    ))
    raw["trend_dimension_score"] = raw.filter(like="trend_indicator_").mean(axis=1)
    return raw


def native_neighbor_atoms(features):
    scores = {}
    for key, values in features.items():
        high = values if key.endswith("_score") else 10 * values.rolling(1260, min_periods=1260).rank(pct=True)
        scores[key + "::high"] = high
        scores[key + "::low"] = 10 - high
    return pd.DataFrame(scores)


def tiingo_features(payload, calendar):
    """Use native high/low from the same hash-verified Tiingo response for the 120-day RSV."""
    from . import tiingo_prices as tp
    raw = tp.raw_response(tp.CACHE, payload["source_receipt"]["prices"])
    frame = pd.DataFrame(raw)
    frame.index = pd.DatetimeIndex(frame.date.str[:10])
    frame = frame.loc[calendar[0]:calendar[-1]]
    in_range = (frame.adjHigh >= frame[["adjOpen", "adjClose"]].max(axis=1)) & (
        frame.adjLow <= frame[["adjOpen", "adjClose"]].min(axis=1))
    if not in_range.all():
        raise ValueError("invalid Tiingo adjusted daily high/low range")
    return native_features(frame.adjClose, frame.adjHigh, frame.adjLow)
