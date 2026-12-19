"""Independent identities, causal windows and source-unit boundaries."""
import numpy as np
import pandas as pd

from investment_assistant.dividend_information_features import (
    information_fundamentals,
    information_microstructure,
    information_technicals,
)
from investment_assistant.market_clock import sessions


def test_path_causal_scale_and_missing_windows():
    p = pd.Series(np.exp(.001 * np.arange(300) + .05 * np.sin(np.arange(300) / 11)), index=pd.bdate_range('2024-01-01', periods=300))
    actual = information_technicals(p)
    pd.testing.assert_frame_equal(actual.iloc[:230], information_technicals(p.iloc[:230]))
    np.testing.assert_allclose(actual, information_technicals(p * 31), atol=1e-11, equal_nan=True)
    assert actual.ulcer_120d.iloc[:119].isna().all()
    assert actual.iloc[119:].notna().all().all()
    p.iloc[200] = np.nan
    assert information_technicals(p).iloc[200].isna().all()


def test_path_exact_rising_falling_flat_and_ulcer():
    rising = information_technicals(pd.Series(np.arange(1., 141.)))
    falling = information_technicals(pd.Series(np.arange(141., 1., -1)))
    flat = information_technicals(pd.Series(np.ones(140)))
    np.testing.assert_allclose(rising.path_efficiency_60d.iloc[60:], 10)
    np.testing.assert_allclose(falling.path_efficiency_60d.iloc[60:], 0)
    np.testing.assert_allclose(rising.downside_energy_balance_60d.iloc[60:], 0)
    np.testing.assert_allclose(falling.downside_energy_balance_60d.iloc[60:], 10)
    np.testing.assert_allclose(flat.iloc[119:, :2], 5)
    window = np.arange(121., 1., -1)
    ulcer = np.sqrt(np.mean((window / 121 - 1) ** 2))
    np.testing.assert_allclose(falling.ulcer_120d.iloc[-1], 5 + 5 * np.tanh((ulcer - .04) / .04))


def test_microstructure_known_identities_and_scale_invariance():
    bars = pd.DataFrame({'high': [2.] * 40, 'low': [1.] * 40, 'close': [2.] * 40, 'volume': [10.] * 40})
    actual = information_microstructure(bars)
    assert actual.iloc[:19].isna().all().all()
    np.testing.assert_allclose(actual.close_location_volume_20d.iloc[19:], 10.)
    np.testing.assert_allclose(actual.range_volatility_20d.iloc[19:], 5 + 5 * np.tanh((np.sqrt(252 * np.log(2) / 4) - .15) / .1))
    scaled = bars.copy()
    scaled[['high', 'low', 'close']] *= 20
    scaled.volume *= 13
    np.testing.assert_allclose(actual, information_microstructure(scaled), equal_nan=True)
    bars.loc[25, 'low'] = np.nan
    assert information_microstructure(bars).iloc[25:].isna().all().all()
    bars.loc[:, ['high', 'low', 'close', 'volume']] = [1., 1., 1., 0.]
    np.testing.assert_allclose(information_microstructure(bars).close_location_volume_20d.iloc[19:], 5.)


def test_dividend_numerator_cancels_price_with_two_session_lag():
    dates = pd.DatetimeIndex(sessions('2023-01-03', '2024-12-31', 'CN'))
    p = 100 * np.exp(np.arange(len(dates)) * .001)
    data = {'index': {'observations': [{'date': str(d.date()), 'cp': float(v), 'dyr.mcw': float(5 / v)} for d, v in zip(dates, p, strict=True)]}}
    result = information_fundamentals(data, dates)
    assert result.implied_dividend_growth_120d.iloc[:122].isna().all()
    np.testing.assert_allclose(result.implied_dividend_growth_120d.iloc[122:], 5., atol=1e-12)
    prefix = information_fundamentals({'index': {'observations': data['index']['observations'][:200]}}, dates[:200])
    pd.testing.assert_frame_equal(prefix, result.iloc[:200])
    for record in data['index']['observations'][250:260]:
        record['cp'] = 0
    delayed = information_fundamentals(data, dates).implied_dividend_growth_120d
    assert delayed.iloc[252:257].notna().all()  # shared bounded carry, no backwards fill
    assert delayed.iloc[257:262].isna().all()
