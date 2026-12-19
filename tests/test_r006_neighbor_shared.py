from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from investment_assistant import r006_neighbor_shared as ns
from investment_assistant.market_clock import sessions


def test_mixed_macro_uses_native_risk_and_short_listing_uses_existing_vix_fallback():
    calendar = pd.bdate_range('2010-01-04', periods=1400)
    signal = np.arange(len(calendar), dtype=float)
    features = pd.DataFrame({'us_vix_percentile_5y': signal / 1400,
                             'macro_indicator_us_dollar_index_change_score': 5.,
                             'macro_indicator_us_vix_percentile_5y_score': 3.}, index=calendar)
    native = pd.DataFrame({'realized_vol_60d': signal, 'momentum_60d': signal,
                           'trend_dimension_score': 4.}, index=calendar)
    long_result = ns._macro_dimension(features, native, calendar)
    changed = native.assign(realized_vol_60d=-signal)
    assert long_result.iloc[-1] > ns._macro_dimension(features, changed, calendar).iloc[-1]
    assert ns._macro_dimension(features, native.tail(200), calendar).iloc[-1] == 3.


def test_registered_economic_rows_and_august_rebuild_use_only_pure_sources(monkeypatch):
    root = Path(ns.__file__).resolve().parents[2]
    frozen = root / 'research/qqq-r006-v1/frozen'
    captures = ns.DEFAULT_CAPTURES
    evidence = captures / 'r006-neighbor-inputs'
    if not evidence.is_dir():
        pytest.skip('local governed macro inputs unavailable')
    dates = pd.DatetimeIndex(sessions('2006-05-04', '2026-11-25'))
    # Current-path reads are bounded to the pure extracts and Lixinger's standalone table.
    allowed = {frozen/'raw-valuations.csv.gz', *(evidence/name for name in ('manifest.json','macro-features.csv.gz',
                                                                           'macro-levels.csv.gz','monthly-nonprice.csv.gz'))}
    path_read = Path.read_bytes
    def only_economic(path):
        assert path in allowed, path
        return path_read(path)
    monkeypatch.setattr(Path, 'read_bytes', only_economic)
    result = ns.shared_neighbor_atoms(frozen, dates, {}, pd.DataFrame(), captures=captures)
    recorded = pd.read_csv(evidence/'monthly-nonprice.csv.gz', index_col='date', float_precision='round_trip')
    recorded.index = pd.DatetimeIndex(recorded.index)
    assert recorded.shape == (124,72)
    np.testing.assert_allclose(result.loc[recorded.index,recorded.columns], recorded, rtol=0, atol=1e-12)
    assert result.loc['2026-08-31'].notna().sum() == 72
    since = result.loc['2026-08-31']
    assert since['v4_7_weak_dollar::high'] == pytest.approx(6.416522441030873)
    assert since['v4_4_high_vix::high'] == pytest.approx(1.7182539682539684)
    assert result.loc['2026-09-01':].isna().all(axis=None)
