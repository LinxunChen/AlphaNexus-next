"""Known differential returns and independent cash-flow ledgers for Sharpe."""

import copy
from datetime import date
from math import sqrt
from statistics import mean, stdev

import pytest
from test_tracking_windows import result, tracking_asset

from investment_assistant.market_clock import sessions
from investment_assistant.tracking_presentation import render_tracking
from investment_assistant.tracking_statistics import interval_sharpe


def ledgers(market="US", constant=False):
    dates = sessions("2025-01-02", "2025-03-07", market)
    points, cash_points, excess = [], [], []
    nav = cash = 100.0
    for index, day in enumerate(dates):
        elapsed = (date.fromisoformat(day) - date.fromisoformat(dates[index - 1])).days if index else 0
        cash_return = 0.0001 * elapsed
        differential = 0.003 if constant else (0.010, -0.005, 0.004)[index % 3]
        nav *= 1 + cash_return + differential
        cash *= 1 + cash_return
        trades = []
        if index in (0, 7, 14):
            # change is a share quantity, not a cash amount. Include both fees
            # and a sale so neither is mistaken for cash interest.
            quantity, price = {0: (75.0, 1.0), 7: (2.0, 4.0), 14: (-3.0, 2.0)}[index]
            cost = abs(quantity) * price * 0.001
            cash -= quantity * price + cost
            trades = [{"execution_date": day, "change": quantity, "price": price, "cost": cost}]
        points.append({"date": day, "nav": nav, "phase": "historical", "record_kind": "controlled_history"})
        cash_points.append({**points[-1], "cash": cash, "trades": trades, "cash_factor": 1.0})
        excess.append(differential)
    return points, cash_points, excess


@pytest.mark.parametrize("market", ["US", "CN"])
def test_sharpe_uses_excess_returns_sample_deviation_and_selected_interval(market):
    points, cash_points, excess = ledgers(market)
    original = copy.deepcopy((points, cash_points))
    whole = interval_sharpe(points, cash_points, market=market, initial_capital=100)
    assert whole["status"] == "available"
    assert whole["value"] == pytest.approx(mean(excess) / stdev(excess) * sqrt(252))
    # Start from a closing value; neither the preceding return nor entry costs
    # are reintroduced into a cropped window.
    year = interval_sharpe(points[5:], cash_points[5:], market=market)
    assert year["value"] == pytest.approx(mean(excess[6:]) / stdev(excess[6:]) * sqrt(252))
    assert year["returns"] == len(points) - 6
    assert (points, cash_points) == original


def test_rebasing_net_values_does_not_change_sharpe():
    points, cash_points, _ = ledgers()
    original = interval_sharpe(points, cash_points, market="US")
    scaled = [{**p, "nav": p["nav"] / points[0]["nav"] * 100} for p in points]
    assert interval_sharpe(scaled, cash_points, market="US")["value"] == pytest.approx(original["value"])


def test_all_includes_initial_purchase_cost_and_year_excludes_starting_day():
    points, cash_points, excess = ledgers()
    points[0]["nav"] *= 0.999
    observed = [points[0]["nav"] / 100 - 1]
    for previous, current in zip(points, points[1:], strict=False):
        elapsed = (date.fromisoformat(current["date"]) - date.fromisoformat(previous["date"])).days
        observed.append(current["nav"] / previous["nav"] - 1 - 0.0001 * elapsed)
    value = interval_sharpe(points, cash_points, market="US", initial_capital=100)
    assert value["value"] == pytest.approx(mean(observed) / stdev(observed) * sqrt(252))
    year = interval_sharpe(points[1:], cash_points[1:], market="US")
    assert year["value"] == pytest.approx(mean(excess[2:]) / stdev(excess[2:]) * sqrt(252))


def test_missing_session_is_not_treated_as_one_daily_return():
    points, cash_points, _ = ledgers()
    del points[10]
    del cash_points[10]
    assert interval_sharpe(points, cash_points, market="US")["status"] == "missing"


@pytest.mark.parametrize("defect", ["nav", "cash", "trades", "trade_price", "invalid_cash", "date_mismatch", "overflow"])
def test_missing_ledger_data_is_not_dropped_or_replaced_with_zero_cash_rate(defect):
    points, cash_points, _ = ledgers()
    if defect == "nav":
        points[10]["nav"] = None
    elif defect == "cash":
        del cash_points[10]["cash"]
    elif defect == "trades":
        del cash_points[10]["trades"]
    elif defect == "trade_price":
        del cash_points[7]["trades"][0]["price"]
    elif defect == "invalid_cash":
        cash_points[10]["cash_valid"] = False
    elif defect == "date_mismatch":
        cash_points[10]["date"] = "2025-01-01"
    else:
        points[9]["nav"], points[10]["nav"] = 1e-308, 1e308
    assert interval_sharpe(points, cash_points, market="US")["status"] == "missing"


def test_short_sample_zero_volatility_and_unsupported_market_are_explicit():
    points, cash_points, _ = ledgers()
    assert interval_sharpe(points[:20], cash_points[:20], market="US")["status"] == "insufficient"
    assert interval_sharpe(points[:21], cash_points[:21], market="US")["status"] == "available"
    assert interval_sharpe(points, cash_points, market="UNKNOWN")["status"] == "unsupported_market"
    points, cash_points, _ = ledgers(constant=True)
    assert interval_sharpe(points, cash_points, market="US")["status"] == "zero_volatility"


def test_negative_sharpe_keeps_its_sign():
    points, cash_points, _ = ledgers()
    for index, point in enumerate(points):
        point["nav"] *= 0.99 ** index
    assert interval_sharpe(points, cash_points, market="US")["value"] < 0


def test_skipped_execution_does_not_invent_trade_cash_flows():
    points, cash_points, _ = ledgers()
    expected = interval_sharpe(points, cash_points, market="US")["value"]
    cash_points[10]["trades"] = [{"status": "skipped", "price": None, "date": cash_points[10]["date"]}]
    assert interval_sharpe(points, cash_points, market="US")["value"] == pytest.approx(expected)


@pytest.mark.parametrize("symbol", ["QQQM", "BRK-B", "563020", "159209", "159361", "518850", "NEW"])
def test_all_assets_share_tab_order_and_visible_sharpe_column(symbol):
    asset = tracking_asset(symbol)
    market = "CN" if symbol in {"563020", "159209", "159361", "518850"} else "US"
    points, cash_points, excess = ledgers(market)
    asset["tracking"].update(market=market, start=points[0]["date"], boundary=points[-1]["date"])
    for scenario in asset["tracking"]["scenarios"]:
        scenario["points"] = copy.deepcopy(cash_points if scenario["strategy"] == "fixed75" else points)
    for embedded in (False, True):
        html = render_tracking(asset, embedded=embedded, friction="0.001")
        assert html.index('>全部期间</a>') < html.index('>近1年</a>')
        assert html.count('class="result-sharpe"') == 3
        assert result(html, "model", "sharpe") == pytest.approx(mean(excess) / stdev(excess) * sqrt(252))
        assert 'data-sharpe-status="available"' in html
    year = render_tracking(asset, window="year", embedded=True, friction="0.001")
    assert result(year, "model", "sharpe") == pytest.approx(mean(excess[1:]) / stdev(excess[1:]) * sqrt(252))
