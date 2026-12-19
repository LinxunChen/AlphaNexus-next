"""Focused pages must retain the full public view's values and navigation."""
from datetime import UTC, datetime

from investment_assistant.asset_catalog import ASSETS
from investment_assistant.presentation import render_product
from investment_assistant.product import read_product
from investment_assistant.storage import initialize

NOW = datetime(2026, 10, 18, 3, tzinfo=UTC)


def test_focused_page_matches_complete_render_for_each_asset_and_fee(tmp_path):
    from investment_assistant.product import read_asset_page

    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    full = read_product(db, NOW)
    for identity in ASSETS:
        for fee in ('0', '0.0005', '0.001', 'invalid'):
            page = read_asset_page(db, NOW, identity['symbol'], friction=fee)
            assert page['assets'][0] == next(a for a in full['assets'] if a['symbol'] == identity['symbol'])
            assert render_product(page, symbol=identity['symbol'], friction=fee) == render_product(full, symbol=identity['symbol'], friction=fee)


def test_calendar_dates_and_announced_boundary_remain_exact():
    from investment_assistant.market_clock import session_close_at, sessions, timing

    assert sessions('2026-07-01', '2026-07-07') == ['2026-07-01', '2026-07-02', '2026-07-06', '2026-07-07']
    assert sessions('2026-09-30', '2026-10-09', 'CN') == ['2026-09-30', '2026-10-08', '2026-10-09']
    assert session_close_at('2026-11-27', 'US').isoformat() == '2026-11-27T18:00:00+00:00'
    assert timing(datetime(2026, 12, 31, 10, tzinfo=UTC), 'CN')['next_due_at'] == '2027-01-04T09:00:00+00:00'
    assert timing(datetime(2027, 12, 31, 10, tzinfo=UTC), 'CN')['next_due_at'] is None
