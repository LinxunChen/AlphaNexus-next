# ruff: noqa: E402
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[3] / "src")]
import models
import run

from investment_assistant.x0599_model import COEFFICIENTS


def test_structures_causal_bounded_and_no_artificial_jump():
    dates = pd.bdate_range("2023-01-01", periods=400)
    f = pd.DataFrame({k: 5 + 4 * np.sin(np.arange(400) / 17 + j) for j, k in enumerate(COEFFICIENTS)}, index=dates)
    for m in models.pool():
        a = models.path(f, m)
        b = models.path(f.iloc[:333], m)
        np.testing.assert_allclose(a.iloc[:333], b, atol=1e-12)
        assert a.between(0, 10).all()
        near = pd.DataFrame({k: [5 - 1e-9, 5, 5 + 1e-9] for k in COEFFICIENTS}, index=dates[:3])
        assert models.path(near, m).diff().abs().max() < 1e-6


def test_weekly_schedule_next_open_and_calendar_windows():
    _, data = run.read_frozen(run.SOURCE)
    for i, _ in data.values():
        w = run.weekly_inputs(i)
        assert w.execution_indices[0] == 0 and w.month_end_indices[-1] == len(i.dates) - 1
        for j in range(1, len(w.execution_indices)):
            assert str(i.dates[w.execution_indices[j] - 1]) == str(w.decision_dates[j])
            assert pd.Timestamp(str(w.decision_dates[j])).to_period("W-FRI") != pd.Timestamp(
                str(i.dates[w.execution_indices[j]])
            ).to_period("W-FRI")
        assert len(i.month_end_indices) in (21, 33, 39)


def test_weekly_frequency_does_not_change_daily_score():
    _, data = run.read_frozen(run.SOURCE)
    i, f = next(iter(data.values()))
    m = models.pool()[1]
    a = models.path(f, m)
    w = run.weekly_inputs(i)
    ss = run.weekly_scores(a, w, "none")
    np.testing.assert_allclose(ss, a.reindex(pd.DatetimeIndex(w.decision_dates)))
    np.testing.assert_array_equal(a, models.path(f, m))


def test_month_lag_cannot_shrink_to_week_lag():
    _, data = run.read_frozen(run.SOURCE)
    i, f = next(iter(data.values()))
    w = run.weekly_inputs(i)
    a = models.path(f, models.pool()[1])
    m = run.weekly_scores(a, w, "calendar_month")
    week = run.weekly_scores(a, w, "week")
    assert not np.allclose(m, week)
    assert m[0] == 5


def test_actual_turnover_matches_shared_replay():
    _, data = run.read_frozen(run.SOURCE)
    for i, f in data.values():
        for inputs in (i, run.weekly_inputs(i)):
            s = models.path(f, models.pool()[1])
            ss = run.weekly_scores(s, inputs, "none")
            r = run.replay_daily(inputs, ss)
            stats = run.trade_stats(inputs, r, ss)
            assert abs(stats["annual_one_way_turnover"] - r.turnover) < 1e-12
            assert 0 <= stats["opposite_matched_20session_fraction"] <= 1
