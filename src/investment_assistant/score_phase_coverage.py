"""Exact native monthly cohorts; calendar absence is explicit, never shifted."""

from calendar import monthrange

import pandas as pd

from .market_clock import sessions


def cohort(market, start, end, phase, horizon=12):
    if phase not in {"month_end", "day5", "day10", "day15"} or horizon < 1:
        raise ValueError("supported phase and positive horizon required")
    ordinal = None if phase == "month_end" else int(phase[3:])
    dates = sessions(start, end, market)
    following = dict(zip(dates[:-1], dates[1:], strict=True))
    rows, absent, pending = [], [], []

    def position(period):
        year, month = period.year, period.month
        native = sessions(f"{period}-01", f"{period}-{monthrange(year, month)[1]}", market)
        return native[-1] if ordinal is None else native[ordinal - 1] if len(native) >= ordinal else None

    for period in pd.period_range(start[:7], end[:7], freq="M"):
        signal = position(period)
        if signal is None:
            absent.append(dict(month=str(period), reason="signal_ordinal_absent"))
            continue
        if signal not in following:
            continue
        exit_period = period + horizon
        if exit_period > pd.Period(end[:7], freq="M"):
            pending.append(signal)
            continue
        exit_day = position(exit_period)
        if exit_day is None:
            absent.append(dict(month=str(period), reason="exit_ordinal_absent", exit_month=str(exit_period)))
        elif exit_day > end:
            pending.append(signal)
        else:
            rows.append(dict(signal_date=signal, entry_date=following[signal], exit_date=exit_day))
    return dict(rows=rows, calendar_absences=absent, pending_signal_dates=pending)


def validate(definition, outcomes, phase):
    end = min(definition["daily_end"], definition["evaluation_cutoff"])
    actual = pd.DataFrame(outcomes)[["signal_date", "entry_date", "exit_date"]].to_dict("records")
    expected = cohort(definition["market"], definition["daily_start"], end, phase)
    if actual != expected["rows"] or definition["evaluation_signal_dates"] != [
        r["signal_date"] for r in expected["rows"]
    ]:
        raise ValueError("complete mature native cohort/entry/exit differs; no dropped or shifted origins allowed")
    return dict(
        status="passed",
        mature_n=len(actual),
        calendar_absences=expected["calendar_absences"],
        pending_n=len(expected["pending_signal_dates"]),
    )
