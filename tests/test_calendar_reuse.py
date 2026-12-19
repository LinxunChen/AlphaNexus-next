from types import SimpleNamespace

from investment_assistant import market_clock


def test_progressively_older_queries_build_only_one_calendar_per_market(monkeypatch):
    calls=[]
    def make(name, *, start, end=None):
        assert end == (market_clock.us_end() if name == 'XNYS' else None)
        calls.append((name,start))
        return SimpleNamespace(first_session=SimpleNamespace(year=int(start[:4])))
    monkeypatch.setattr(market_clock, '_calendars', {})
    monkeypatch.setattr(market_clock.xcals, 'get_calendar', make)
    monkeypatch.setattr(market_clock, 'mainland_calendar', lambda *, start: make('XSHG', start=start))
    for market in ['US','CN']:
        for year in [2025,2021,2015,None]:
            market_clock.calendar(market,year)
    assert calls==[('XNYS','1990-01-01'),('XSHG','2010-01-01')]
