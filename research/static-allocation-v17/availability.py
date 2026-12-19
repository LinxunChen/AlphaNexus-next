"""Calendar-time availability overlay. No edits to the governed snapshot or V16."""

from bisect import bisect_left, bisect_right
from datetime import date, timedelta

import numpy as np


def monday(day):
    return day - timedelta(days=day.weekday())


def observations(frame, key):
    rows = frame.loc[frame.series_key == key].sort_values("observation_date")
    values = {date.fromisoformat(str(r.observation_date)[:10]): float(r.observation_value) for r in rows.itertuples()}
    if not values or len(values) != len(rows) or not np.isfinite(list(values.values())).all():
        raise ValueError(f"ambiguous or incomplete {key}")
    return values


def releases(frame, h10, end):
    # Extra listings can be corrections. Delay the entire week until the last listing.
    weekly = {}
    for day in sorted(date.fromisoformat(s) for s in h10["release_dates"]):
        weekly[monday(day)] = day
    fx = observations(frame, "usd_cny_spot")
    by_week = {}
    for obs, v in fx.items():
        week = monday(obs) + timedelta(days=7)
        if week not in weekly or v <= 0 or obs.weekday() > 4:
            raise ValueError(f"check H.10 calendar or FX input at {obs}")
        by_week[week] = (weekly[week], obs, v)
    week = min(by_week)
    while week <= end:
        if week not in weekly or (weekly[week] < end and week not in by_week):
            raise ValueError(f"missing H.10 week {week}")
        week += timedelta(days=7)
    # Next SOFR observation is a conservative proxy for the next SIFMA business day.
    # No guessing at the right boundary. Release day is always excluded, even in the US.
    sofr = observations(frame, "us_sofr")
    shibor = observations(frame, "cn_shibor_3m")
    return {
        "FX": list(by_week.values()),
        "USD": [(b, a, sofr[a]) for a, b in zip(sofr, list(sofr)[1:], strict=False)],
        "CNY": [(d, d, v) for d, v in shibor.items()],
    }


def available_curves(prepared, frame, h10):
    dates = prepared["valuation_dates"]
    curves, audit = {}, {}
    for key, events in releases(frame, h10, dates[-1]).items():
        stamps = [event[0] for event in events]
        market = "CN" if key == "CNY" else "US"
        sessions = sorted(prepared["calendars_by_market"][market])
        curves[key], audit[key] = {}, []
        for day in dates:
            index = bisect_left(stamps, day) - 1
            if index < 0:
                raise ValueError(f"missing warm-up for {key} at {day}")
            stamp, obs, value = events[index]
            lag = bisect_right(sessions, day) - bisect_right(sessions, stamp)
            # A dated Tuesday/Wednesday delay must be present, never pad a missing week.
            delayed = (
                key == "FX"
                and index + 1 < len(events)
                and monday(day) == monday(stamps[index + 1])
                and stamps[index + 1].weekday() in (1, 2)
            )
            if not obs <= stamp < day or lag > (7 if delayed else 5):
                raise ValueError(f"stale or future {key} at {day}")
            curves[key][day] = value
            audit[key].append([str(day), str(obs), str(stamp), value, lag])
    return dict(prepared, fx_curve=curves["FX"], rate_curves={k: curves[k] for k in ("USD", "CNY")}), audit


def windows(dates, months):
    """Carry from preceding month-end. Require evidence that the final month closed."""
    last = {}
    for i, d in enumerate(dates):
        last[d.year * 12 + d.month] = i
    if sorted(last) != list(range(min(last), max(last) + 1)):
        raise ValueError("month missing")
    stop = max(last)
    if (dates[-1] + timedelta(days=1)).month == dates[-1].month:
        stop -= 1
    pairs = [(last[k - months], last[k]) for k in last if k <= stop and k - months in last]
    if not pairs:
        raise ValueError(f"insufficient complete months for {months}")
    return pairs
