"""Real exchange absence is distinct from missing quotes and future maturity."""

import numpy as np
import pandas as pd
import pytest

from investment_assistant.market_clock import sessions
from investment_assistant.monthly_sampling import CALENDAR_CONTRACT, CONTRACT, holding_labels


def arrays():
    days = np.asarray(sessions("2025-01-02", "2026-03-31", "CN"))
    prices = np.linspace(100, 120, len(days))
    return dict(dates=days, opens=prices - 0.5, closes=prices, cash_daily_factor=np.full(len(days), 1.0001))


def plan(start="2025-02", end="2026-02"):
    return dict(
        market="CN",
        monthly_sampling=dict(
            kind="trading_day_ordinal", ordinal=15, signal_months=[start, end], contract=str(CALENDAR_CONTRACT)
        ),
    )


def test_real_signal_and_exit_absences_remain_explicit():
    result = holding_labels(arrays(), 12, plan())
    assert not result.signal_date.str.startswith("2026-02").any()
    row = result.loc[result.signal_date.str.startswith("2025-02")].iloc[0]
    assert row.calendar_absence_reason == "exit_ordinal_absent"
    assert pd.isna(row.exit_date) and pd.isna(row.log_return)
    assert result.attrs["calendar_absences"] == [
        dict(month="2025-02", reason="exit_ordinal_absent", exit_month="2026-02"),
        dict(month="2026-02", reason="signal_ordinal_absent"),
    ]
    pending = result.loc[result.signal_date.str.startswith("2026-01")].iloc[0]
    assert pd.isna(pending.calendar_absence_reason) and pd.isna(pending.exit_date)


def test_absence_contract_never_conceals_a_missing_price():
    source = arrays()
    for key in source:
        source[key] = np.delete(source[key], -30)
    with pytest.raises(ValueError, match="complete native sampling calendar"):
        holding_labels(source, 12, plan())


def test_legacy_contract_keeps_rejecting_absent_ordinal():
    spec = plan()
    spec["monthly_sampling"]["contract"] = str(CONTRACT)
    with pytest.raises(ValueError, match="ordinal does not exist"):
        holding_labels(arrays(), 12, spec)


def test_close_entry_uses_real_close_and_records_same_absence():
    source = arrays()
    source.pop("opens")
    spec = plan("2025-03", "2025-03")
    spec["holding_execution"] = "next_session_close"
    row = holding_labels(source, 12, spec).iloc[0]
    start = list(source["dates"]).index(row.entry_date)
    end = list(source["dates"]).index(row.exit_date)
    assert row.log_return == pytest.approx(np.log(source["closes"][end] / source["closes"][start]))


def test_calendar_contract_requires_native_market():
    spec = plan()
    spec.pop("market")
    with pytest.raises(ValueError, match="explicit native market"):
        holding_labels(arrays(), 12, spec)


def test_only_absent_signal_month_preserves_empty_schema():
    result = holding_labels(arrays(), 12, plan("2026-02", "2026-02"))
    assert result.empty and "signal_date" in result and "log_return" in result
    assert result.attrs["calendar_absences"] == [dict(month="2026-02", reason="signal_ordinal_absent")]


def test_partial_future_exit_month_stays_pending():
    source = arrays()
    keep = source["dates"] <= "2026-03-05"
    source = {k: v[keep] for k, v in source.items()}
    result = holding_labels(source, 12, plan("2025-03", "2025-03"))
    row = result.iloc[0]
    assert pd.isna(row.exit_date) and pd.isna(row.calendar_absence_reason)
