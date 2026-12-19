"""Economic inputs for the frozen R006 neighborhood, with asset-native mixed macro scores."""
import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import numpy as np
import pandas as pd

from .r006_model import _aligned

MANIFEST_SHA = 'bf2be4a7f8fa3d7f0d9910e186753bdde611f64af225f3c4586e4e396ad59dae'
VALUATIONS_SHA = '1364c248abd982dbf212a1439659307d7ebb354bebdfead66754e84c7d8d1305'
DEFAULT_CAPTURES = Path(__file__).resolve().parents[2] / 'data/research/tiingo'


def _checked(path, digest):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError(f'R006 economic input fingerprint changed: {path.name}')
    return raw


def _read_table(root, manifest, name):
    raw = _checked(root / name, manifest['files'][name]['sha256'])
    frame = pd.read_csv(BytesIO(raw), compression='gzip', index_col='date', float_precision='round_trip')
    frame.index = pd.DatetimeIndex(frame.index)
    return frame


def _rank(series, window):
    return series.rolling(window, min_periods=window).rank(pct=True)


def _value_atoms(valuations, shared, calendar):
    def aligned(name):
        values = shared.get(name, valuations[name])
        return _aligned(values.dropna().sort_index(), calendar)

    names = ('pe', 'pb', 'ps')
    bounds = (((10, 40), (15, 45), (20, 50)), ((1, 8), (2, 10), (3, 12)), ((1, 6), (2, 8), (3, 10)))
    atoms = {'dividend_yield_percentile_5y_full': 10 * aligned('dividend_yield_percentile_5y')}
    for i, (name, anchors) in enumerate(zip(names, bounds, strict=True)):
        value = aligned(name + '_ratio')
        relative = (10 * (1 - aligned(name + '_percentile_5y'))).clip(0, 10)
        atoms[f'v4_{i}_percentile_5y'] = relative
        for cheap, expensive in anchors:
            absolute = ((expensive - value) / (expensive - cheap) * 10).clip(0, 10)
            atoms[f'v4_{i}_absolute_{cheap}_{expensive}'] = absolute
            atoms[f'v4_{i}_half_absolute_{cheap}_{expensive}_half_5y'] = (relative + absolute) / 2
    atoms['pe_absolute_25_60'] = ((60 - aligned('pe_ratio')) / 35 * 10).clip(0, 10)
    return atoms


def _macro_dimension(features, native, calendar):
    # Both ranks and the inverse trend depend on the asset the user is reviewing.
    # Preserve the original broad-index fallback when that listing lacks five years of history.
    vol = _rank(native['realized_vol_60d'].reindex(calendar), 1260) * 10
    momentum = _rank(-native['momentum_60d'].reindex(calendar), 1260) * 10
    vix = _rank(features['us_vix_percentile_5y'].reindex(calendar), 1260) * 10
    trend = native['trend_dimension_score'].reindex(calendar)
    composite = .36 * vix + .27 * vol + .27 * momentum + .10 * (10 - trend)
    dollar = features['macro_indicator_us_dollar_index_change_score'].reindex(calendar)
    score = (.25 * composite + .75 * dollar).fillna(features['macro_indicator_us_vix_percentile_5y_score'])
    return _aligned(score, calendar)


def shared_neighbor_atoms(frozen, calendar, shared, native_features, *, captures=None):
    """Rebuild the 72 independent receivers and, when native features exist, two mixed receivers.

    Registered historical independent month-end readings supply otherwise missing early vintages.
    Outside those dates, values require their actual raw inputs. No equity archive is opened here.
    """
    root = (Path(captures) if captures is not None else DEFAULT_CAPTURES) / 'r006-neighbor-inputs'
    manifest = json.loads(_checked(root / 'manifest.json', MANIFEST_SHA))
    features = _read_table(root, manifest, 'macro-features.csv.gz')
    levels = _read_table(root, manifest, 'macro-levels.csv.gz')
    recorded = _read_table(root, manifest, 'monthly-nonprice.csv.gz')
    values_raw = _checked(Path(frozen) / 'raw-valuations.csv.gz', VALUATIONS_SHA)
    values = pd.read_csv(BytesIO(values_raw), compression='gzip', float_precision='round_trip')
    if set(values.source_name) != {'lixinger'}:
        raise ValueError('R006 requires Lixinger valuation observations')
    values = values.pivot(index='trade_date', columns='field_name', values='field_value')
    values.index = pd.DatetimeIndex(values.index)
    calendar = pd.DatetimeIndex(calendar)
    out = _value_atoms(values, shared, calendar)
    for name in features:
        aligned = _aligned(features[name].dropna(), calendar)
        if name.endswith('_20d'):
            out[name] = _rank(aligned, 1260) * 10
        elif name.startswith('macro_indicator_'):
            out[name] = aligned
    level = {key: _aligned(levels[key].dropna(), calendar) for key in levels}
    out['v4_4_high_vix'] = 10 * _rank(level['us_vix'], 1260)
    out['v4_5_low_10y_yield'] = 10 * (1 - _rank(level['us10y_yield'], 2520))
    out['v4_6_high_curve'] = 10 * _rank(level['us_2s10s_spread'], 252)
    change = level['us_dollar_index'].pct_change(20, fill_method=None) * 100
    out['v4_7_weak_dollar'] = ((3 - change) / 6 * 10).clip(0, 10)
    result = pd.DataFrame({key + '::' + side: s if side == 'high' else 10 - s
                           for key, s in out.items() for side in ('high', 'low')}, index=calendar)
    if set(result) != set(recorded):
        raise ValueError('R006 economic receiver coverage differs from the registered universe')
    result = result.fillna(recorded.reindex(calendar))
    if native_features is not None and not native_features.empty:
        dimension = _macro_dimension(features, native_features, calendar)
        result['macro_dimension_score::high'] = dimension
        result['macro_dimension_score::low'] = 10 - dimension
    # These registered inputs end on the actual source vintage. Later samples need new evidence.
    result.loc[calendar > features.index[-1], :] = np.nan
    return result
