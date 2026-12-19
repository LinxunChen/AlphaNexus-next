"""Quote dates used only for Yahoo DX-Y.NYB five- and twenty-period changes."""

from datetime import date, timedelta

from .source_calendars import dxy_expected_day

DXY_CHANGE_POLICY = "yahoo-dxy-us-thanksgiving-v1"


def is_us_thanksgiving(day: date) -> bool:
    return day.month == 11 and day.weekday() == 3 and 22 <= day.day <= 28


def dxy_change_days(target: str, periods: int) -> list[str]:
    """Return the calendar endpoints and all quote dates between them, oldest first."""
    day = date.fromisoformat(target)
    window: list[str] = []
    while len(window) <= periods:
        if dxy_expected_day(day) and not is_us_thanksgiving(day):
            window.append(day.isoformat())
        day -= timedelta(days=1)
    return window[::-1]
