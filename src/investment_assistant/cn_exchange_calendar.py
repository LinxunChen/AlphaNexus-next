"""Shanghai and Shenzhen share the mainland holiday schedule and session hours.

2027 provisional schedule: 国办发明电〔2026〕10号 and the exchanges' trading
rules (SSE 2.4.1, SZSE 2.3.1). See docs/runtime-operations.md for sources.
"""
import pandas as pd
from exchange_calendars.exchange_calendar_xshg import XSHGExchangeCalendar


class MainlandCalendar2027(XSHGExchangeCalendar):
    @classmethod
    def precomputed_holidays(cls):
        # Weekend make-up workdays stay closed under the exchange weekmask.
        weekday_closures = pd.DatetimeIndex([
            "2027-01-01",                                            # 元旦
            "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10",
            "2027-02-11", "2027-02-12",                               # 春节
            "2027-04-05",                                            # 清明
            "2027-05-03", "2027-05-04", "2027-05-05",                 # 劳动节
            "2027-06-09",                                            # 端午
            "2027-09-15",                                            # 中秋
            "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06",
            "2027-10-07",                                            # 国庆
        ])
        return super().precomputed_holidays().union(weekday_closures)


def mainland_calendar(*, start: str):
    # Prefer the upstream exchange schedule when it starts covering this year.
    calendar_type = XSHGExchangeCalendar if XSHGExchangeCalendar.bound_max().year >= 2027 else MainlandCalendar2027
    from .market_publications import mainland_days

    extra = mainland_days()
    if not extra:
        return calendar_type(start=start, end=calendar_type.bound_max())

    class ExtendedMainland(calendar_type):
        @classmethod
        def precomputed_holidays(cls):
            return super().precomputed_holidays().union(pd.DatetimeIndex(extra))

    return ExtendedMainland(start=start, end=ExtendedMainland.bound_max())
