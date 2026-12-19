"""Known annual return / maximum drawdown cases for the selected window."""

import copy
from datetime import date

import pytest
from test_tracking_windows import result, tracking_asset

from investment_assistant.market_clock import sessions
from investment_assistant.tracking_presentation import render_tracking
from investment_assistant.tracking_statistics import interval_calmar


def calmar_points(market="US"):
    dates = sessions("2025-01-02", "2026-01-02", market)
    points = [{"date": day, "nav": 100.0, "phase": "historical", "record_kind": "controlled_history"}
              for day in dates]
    points[10]["nav"] = 120.0
    points[11]["nav"] = 96.0
    points[-1]["nav"] = 120.0
    return points


@pytest.mark.parametrize("market", ["US", "CN"])
def test_calmar_compounds_over_actual_calendar_days_and_uses_same_window_drawdown(market):
    points = calmar_points(market)
    original = copy.deepcopy(points)
    days = (date.fromisoformat(points[-1]["date"]) - date.fromisoformat(points[0]["date"])).days
    expected_cagr = 1.2 ** (365 / days) - 1
    value = interval_calmar(points, market=market, initial_capital=100)
    assert value["status"] == "available"
    assert value["annualized_return"] == pytest.approx(expected_cagr)
    assert value["max_drawdown"] == pytest.approx(0.20)
    assert value["value"] == pytest.approx(expected_cagr / 0.20)
    assert points == original
    # Excluding the early drawdown makes the remainder monotonic. Do not carry
    # the earlier peak or drawdown into the selected window.
    assert interval_calmar(points[20:], market=market)["status"] == "zero_drawdown"


def test_negative_return_is_not_converted_to_a_positive_calmar():
    points = calmar_points()
    points[-1]["nav"] = 80.0
    value = interval_calmar(points, market="US")
    assert value["annualized_return"] == pytest.approx(-0.20)
    assert value["max_drawdown"] == pytest.approx(1 / 3)
    assert value["value"] == pytest.approx(-0.60)


def test_total_loss_has_negative_one_calmar():
    points = calmar_points()
    points[-1]["nav"] = 0.0
    value = interval_calmar(points, market="US")
    assert value["annualized_return"] == -1
    assert value["max_drawdown"] == 1
    assert value["value"] == -1


def test_all_preserves_initial_cost_but_closing_window_does_not_recharge_it():
    points = [{**p, "nav": 99.0} for p in calmar_points()]
    whole = interval_calmar(points, market="US", initial_capital=100)
    assert whole["annualized_return"] == pytest.approx(-0.01)
    assert whole["max_drawdown"] == pytest.approx(0.01)
    assert whole["value"] == pytest.approx(-1)
    assert interval_calmar(points, market="US")["status"] == "zero_drawdown"


def test_net_value_scale_does_not_change_calmar():
    points = calmar_points()
    baseline = interval_calmar(points, market="US")
    scaled = [{**p, "nav": p["nav"] * 3.7} for p in points]
    assert interval_calmar(scaled, market="US")["value"] == pytest.approx(baseline["value"])


@pytest.mark.parametrize("bad", [None, -1.0, float("nan"), float("inf")])
def test_invalid_net_value_does_not_create_a_ratio(bad):
    points = calmar_points()
    points[40]["nav"] = bad
    assert interval_calmar(points, market="US")["status"] == "missing"


def test_short_sample_missing_session_invalid_cash_and_overflow_are_explicit():
    points = calmar_points()
    assert interval_calmar(points[:20], market="US")["status"] == "insufficient"
    assert interval_calmar(points[:21], market="US")["status"] == "available"
    assert interval_calmar(points, market="UNKNOWN")["status"] == "unsupported_market"
    del points[15]
    assert interval_calmar(points, market="US")["status"] == "missing"
    points = calmar_points()
    points[40]["cash_valid"] = False
    assert interval_calmar(points, market="US")["status"] == "missing"
    points = [{**p, "nav": 1e-308} for p in calmar_points()]
    points[-1]["nav"] = 1e308
    assert interval_calmar(points, market="US")["status"] == "missing"


@pytest.mark.parametrize("symbol", ["QQQM", "BRK-B", "563020", "159209", "159361", "518850", "NEW"])
def test_public_table_places_calmar_after_sharpe_for_every_asset(symbol):
    asset = tracking_asset(symbol)
    market = "CN" if symbol in {"563020", "159209", "159361", "518850"} else "US"
    points = calmar_points(market)
    asset["tracking"].update(market=market, start=points[0]["date"], boundary=points[-1]["date"])
    for scenario in asset["tracking"]["scenarios"]:
        scenario["points"] = copy.deepcopy(points)
    days = (date.fromisoformat(points[-1]["date"]) - date.fromisoformat(points[0]["date"])).days
    expected = (1.2 ** (365 / days) - 1) / 0.20
    for embedded in (False, True):
        html = render_tracking(asset, embedded=embedded, friction="0.001")
        assert html.count('class="result-calmar"') == 3
        assert html.index('<dt>区间夏普率</dt>') < html.index('<dt>区间卡玛比率</dt>')
        assert result(html, "model", "calmar") == pytest.approx(expected)
        assert result(html, "model", "max-drawdown") == pytest.approx(-0.20)
    cropped = render_tracking(asset, window="year", embedded=True, friction="0.001")
    assert result(cropped, "model", "calmar") == pytest.approx(expected)
