from datetime import UTC, date, datetime, timedelta

import exchange_calendars as xcals

from investment_assistant.market_clock import calendar, sessions, timing


def test_2027_sessions_match_the_seven_published_holiday_periods():
    # Complete holiday periods from 国办发明电〔2026〕10号, including weekends.
    holiday_periods = [
        (date(2027, 1, 1), date(2027, 1, 3)),
        (date(2027, 2, 5), date(2027, 2, 13)),
        (date(2027, 4, 3), date(2027, 4, 5)),
        (date(2027, 5, 1), date(2027, 5, 5)),
        (date(2027, 6, 9), date(2027, 6, 9)),
        (date(2027, 9, 15), date(2027, 9, 15)),
        (date(2027, 10, 1), date(2027, 10, 7)),
    ]
    days = [date(2027, 1, 1) + timedelta(days=offset) for offset in range(365)]
    expected = [d.isoformat() for d in days if d.weekday() < 5
                and not any(start <= d <= end for start, end in holiday_periods)]
    assert len(expected) == 243
    assert sessions("2027-01-01", "2027-12-31", "CN") == expected


def test_shared_calendar_preserves_prior_exchange_sessions_and_market_hours():
    upstream = xcals.get_calendar("XSHG", start="2010-01-01", end="2026-12-31")
    cn = calendar("CN")
    assert upstream.schedule.equals(cn.schedule.loc[:"2026-12-31"])
    assert cn.next_session("2026-12-31").date() == date(2027, 1, 4)
    assert cn.session_open("2027-01-04").to_pydatetime() == datetime(2027, 1, 4, 1, 30, tzinfo=UTC)
    assert cn.session_close("2027-12-31").to_pydatetime() == datetime(2027, 12, 31, 7, tzinfo=UTC)
    clock = timing(datetime(2026, 12, 31, 10, tzinfo=UTC), "CN")
    assert clock["expected_session"] == "2026-12-31"
    assert clock["next_due_at"] == "2027-01-04T09:00:00+00:00"
