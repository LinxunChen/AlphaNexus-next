"""Source checks remain reachable even while retained observations are usable."""

import json

import pytest
from bs4 import BeautifulSoup

from investment_assistant.dashboard_presentation import render_dashboard_groups


@pytest.mark.parametrize(
    ("dates", "statuses", "expected"),
    [
        (["2026-10-16"] * 2, ["current"] * 2, [["DFII10", "T10YIE"]]),
        (["2026-10-16", "2026-10-19"], ["current"] * 2, [["DFII10"], ["T10YIE"]]),
        (["2026-10-16"] * 2, ["stale", "current"], [["DFII10"], ["T10YIE"]]),
        ([None, None], ["missing"] * 2, [["DFII10"], ["T10YIE"]]),
    ],
)
def test_source_refresh_is_visible_once_per_source_without_opening_details(dates, statuses, expected):
    metrics = [
        {
            "key": key, "label": label, "group": "macro", "date": day,
            "status": status, "value": 2.5, "unit": "%",
            "freshness": {"publication_state": "scheduled_wait", "raw_market_current": False},
        }
        for key, label, day, status in zip(
            ["DFII10", "T10YIE"], ["10年期实际利率", "10年期通胀预期"], dates, statuses, strict=True
        )
    ]
    html = render_dashboard_groups({"symbol": "QQQM", "market": "US", "dashboard": metrics})
    soup = BeautifulSoup(html, "html.parser")
    controls = soup.select("[data-refresh-keys]")
    assert [json.loads(button["data-refresh-keys"]) for button in controls] == expected
    for button in controls:
        assert button.find_parent("summary") or button.find_parent(class_="group-date")
        assert "立即更新" in button["title"]
    assert not soup.select("details[open]")
    assert len(soup.select(".group")) == 1
