"""Exchange sessions and actual closes; inherited from the old market-clock seam."""

from datetime import UTC, datetime, timedelta
from threading import RLock
from typing import Any

import exchange_calendars as xcals

from .cn_exchange_calendar import MainlandCalendar2027, mainland_calendar

CALENDARS = {"US": ("XNYS", 11700), "CN": ("XSHG", 7200)}


_calendars: dict[str, Any] = {}
_calendar_lock = RLock()
_versions = {}


def us_end():
    from .market_publications import entries

    # The library's default end is fixed at import time. Refresh even in long-running workers.
    return f"{max(datetime.now(UTC).year + 2, int(max(entries('US'), default='0')))}-12-31"


def calendar(market: str, first_year: int | None = None):
    lower = 1990 if market == 'US' else 2010
    # Page projections query recent prices, longer research windows and then
    # full account history. Build the supported range once, rather than rebuild
    # holiday schedules for each progressively earlier start date.
    from .market_publications import _id

    year = lower
    version = _id("CN") if market == "CN" else us_end()
    with _calendar_lock:
        saved = _calendars.get(market)
        if saved is None or saved.first_session.year > year or _versions.get(market) != version:
            start = f'{year}-01-01'
            saved = mainland_calendar(start=start) if market == 'CN' else xcals.get_calendar(CALENDARS[market][0], start=start, end=version)
            _calendars[market] = saved
            _versions[market] = version
        return saved


def sessions(start: str, end: str, market: str = "US") -> list[str]:
    cal = calendar(market, int(start[:4]) - 1)
    # Some verified years end on a weekend. Never extend beyond the published year.
    if end > cal.last_session.date().isoformat() and end[:4] == str(cal.last_session.year):
        end = cal.last_session.date().isoformat()
        if start > end:
            return []
    labels = cal.sessions_in_range(start, end)
    return labels.to_numpy(dtype='datetime64[D]').astype(str).tolist()


def session_close_at(day: str, market: str) -> datetime | None:
    """Scheduled close of this daily observation, never its fetch timestamp."""
    try:
        cal = calendar(market, int(day[:4]) - 1)
        if cal.is_session(day):
            return cal.session_close(day).to_pydatetime().astimezone(UTC)
    except (KeyError, ValueError):
        pass
    return None


def session_on_or_before(cal, day: str):
    """Allow the final non-trading days within a covered year only."""
    last = cal.last_session.date().isoformat()
    if day > last and day[:4] == last[:4]:
        return cal.last_session
    return cal.date_to_session(day, direction="previous")


def timing(now: datetime, market: str = "US") -> dict[str, Any]:
    if now.tzinfo is None:
        raise ValueError("as_of must be timezone aware")
    cal = calendar(market, now.year - 1)
    from .market_publications import _id
    edition = _id(market)
    today = now.astimezone(cal.tz).date().isoformat()
    current = session_on_or_before(cal, today)
    delay = timedelta(seconds=CALENDARS[market][1])
    close = cal.session_close(current).to_pydatetime()
    if now < close:
        current = cal.previous_session(current)
        close = cal.session_close(current).to_pydatetime()
    due = close + delay
    expected = current if now >= due else cal.previous_session(current)
    if now < due:
        next_due = due
    else:
        # The last announced session is still usable even if the next year's
        # holidays are not yet published.
        following = cal.next_session(current) if current < cal.last_session else None
        next_due = cal.session_close(following).to_pydatetime() + delay if following is not None else None
    return {
        "market": market,
        "calendar": CALENDARS[market][0],
        "timezone": str(cal.tz),
        "closed_session": current.date().isoformat(),
        "expected_session": expected.date().isoformat(),
        "actual_close": close.astimezone(UTC).isoformat(),
        "due_at": due.astimezone(UTC).isoformat(),
        "next_due_at": next_due.astimezone(UTC).isoformat() if next_due is not None else None,
        "eligible": now >= due,
        "calendar_version": (xcals.__version__ + "+" + edition if edition else
                             f"{xcals.__version__}+cn2027-gwy-20261105" if isinstance(cal, MainlandCalendar2027)
                             else xcals.__version__),
    }
