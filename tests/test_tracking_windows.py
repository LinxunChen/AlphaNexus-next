"""Window comparisons use a common date and each strategy's own opening value."""

import copy
import json
import re

import pytest

from investment_assistant.tracking_presentation import render_tracking


def tracking_asset(symbol="QQQM"):
    paths = {
        "model": [150.0, 120.0, 108.0, 132.0],
        "fixed75": [130.0, 80.0, 72.0, 84.0],
        "hold100": [180.0, 200.0, 150.0, 240.0],
    }
    dates = ["2024-01-02", "2025-01-06", "2025-06-02", "2026-01-05"]
    return {
        "symbol": symbol,
        "tracking": {
            "status": "active", "symbol": symbol, "start": dates[0],
            "boundary": dates[2], "initial_capital": 100.0,
            "model_version": "controlled-v1", "record_kind": "controlled_history",
            "first_real_month_end": "unverified", "research_views": [],
            "scenarios": [
                {"strategy": strategy, "friction": 0.001,
                 "points": [{"date": day, "nav": nav,
                             "phase": "historical" if day <= dates[2] else "simulated",
                             "record_kind": "controlled_history"}
                            for day, nav in zip(dates, values, strict=True)]}
                for strategy, values in paths.items()
            ],
        },
    }


def chart_rows(html):
    return json.loads(re.search(r'<script id="tracking-data" type="application/json">(.*?)</script>', html)[1])["rows"]


def result(html, strategy, field):
    attributes = re.search(rf'<article[^>]+data-result-strategy="{strategy}"[^>]+>', html)[0]
    value = re.search(rf'data-{field}="([^"]*)"', attributes)[1]
    return float(value) if value else None


@pytest.mark.parametrize("symbol", ["QQQM", "BRK-B", "563020", "159209", "159361", "518850", "NEW"])
def test_shared_tracking_defaults_to_all_history_for_current_and_new_assets(symbol):
    asset = tracking_asset(symbol)
    for embedded in (False, True):
        html = render_tracking(asset, friction="0.001", embedded=embedded)
        assert 'aria-current="true">全部' in html
        assert chart_rows(html)[0]["date"] == "2024-01-02"
        assert result(html, "model", "nav") == 132.0
        assert result(html, "model", "return") == pytest.approx(0.32)
        assert "累计净值" in html
    invalid = render_tracking(asset, window="invalid", friction="0.001")
    assert chart_rows(invalid)[0]["date"] == "2024-01-02"


def test_year_rebases_chart_results_and_readout_without_mutating_accounts():
    asset = tracking_asset()
    original = copy.deepcopy(asset)
    html = render_tracking(asset, window="year", friction="0.001", embedded=True)
    rows = chart_rows(html)
    # Latest saved Jan 5 minus 365 days is a Sunday; use the next saved session.
    assert rows[0]["date"] == "2025-01-06"
    assert rows[0]["values"] == {"model": 100.0, "fixed75": 100.0, "hold100": 100.0}
    assert rows[-1]["values"] == pytest.approx({"model": 110.0, "fixed75": 105.0, "hold100": 120.0})
    for strategy, gain, drawdown in [("model", 0.10, -0.10), ("fixed75", 0.05, -0.10), ("hold100", 0.20, -0.25)]:
        assert result(html, strategy, "return") == pytest.approx(gain)
        assert result(html, strategy, "max-drawdown") == pytest.approx(drawdown)
        assert result(html, strategy, "nav") == pytest.approx((1 + gain) * 100)
    assert 'data-point-nav="model">110.0000</b>' in html
    assert "区间净值" in html
    assert asset == original
    whole = render_tracking(asset, window="all", friction="0.001")
    assert chart_rows(whole)[0]["values"]["model"] == 150.0
    assert result(whole, "model", "return") == pytest.approx(0.32)
    assert result(whole, "model", "max-drawdown") == pytest.approx(-0.28)


def test_short_year_uses_first_close_while_all_preserves_initial_purchase_cost():
    asset = tracking_asset()
    asset["tracking"]["start"] = "2026-01-05"
    for scenario in asset["tracking"]["scenarios"]:
        scenario["points"] = [{**scenario["points"][-1], "nav": 99.9}]
    year = render_tracking(asset, window="year", friction="0.001")
    whole = render_tracking(asset, window="all", friction="0.001")
    assert chart_rows(year)[0]["values"]["model"] == 100.0
    assert result(year, "model", "return") == 0.0
    assert result(year, "model", "max-drawdown") == 0.0
    assert result(whole, "model", "return") == pytest.approx(-0.001)
    assert result(whole, "model", "max-drawdown") == pytest.approx(-0.001)
    assert "两个范围日期相同" in year


@pytest.mark.parametrize("base", [None, 0.0])
def test_invalid_year_base_is_missing_without_moving_the_comparison_start(base):
    asset = tracking_asset()
    asset["tracking"]["scenarios"][0]["points"][1]["nav"] = base
    html = render_tracking(asset, window="year", friction="0.001")
    rows = chart_rows(html)
    assert rows[0]["date"] == "2025-01-06"
    assert all(row["values"]["model"] is None for row in rows)
    assert result(html, "model", "return") is None
    assert result(html, "model", "max-drawdown") is None
    assert rows[0]["values"]["fixed75"] == 100.0


def test_missing_value_inside_year_keeps_gap_and_unknown_drawdown():
    asset = tracking_asset()
    asset["tracking"]["scenarios"][0]["points"][2]["nav"] = None
    html = render_tracking(asset, window="year", friction="0.001")
    rows = chart_rows(html)
    assert rows[0]["values"]["model"] == 100.0
    assert rows[1]["values"]["model"] is None
    assert result(html, "model", "return") == pytest.approx(0.10)
    assert result(html, "model", "max-drawdown") is None
