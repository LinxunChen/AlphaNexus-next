"""Display observations through collection and the accepted public product seam."""

from datetime import UTC, datetime

import pytest
from source_fixtures import fred_evidence, source_fields

from investment_assistant.product import read_product, read_records
from investment_assistant.storage import initialize

NOW = datetime(2026, 10, 15, 2, tzinfo=UTC)


def test_macro_level_and_twenty_observation_change_have_distinct_units(tmp_path):
    from investment_assistant.dashboard_store import update_dashboard

    class Source:
        datasets = {
            "BAMLH0A0HYM2": {"kind": "series", "market": "US", "subject": "BAMLH0A0HYM2", "unit": "percent"},
            "DFII10": {"kind": "series", "market": "US", "subject": "DFII10", "unit": "percent"},
        }

        def fetch(self, key, target):
            # 21 actual source observations; US federal holiday Oct 12 excluded.
            days = ["2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18", "2026-09-21", "2026-09-22", "2026-09-23", "2026-09-24", "2026-09-25", "2026-09-28", "2026-09-29", "2026-09-30", "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07", "2026-10-08", "2026-10-09", "2026-10-13", "2026-10-14"]
            if key == "BAMLH0A0HYM2":
                days = sorted([*days[1:], "2026-10-12"])
            start, end = (3.02, 3.20) if key == "BAMLH0A0HYM2" else (1.68, 1.80)
            rows = [{"date": day, "value": end if i == 20 else start} for i, day in enumerate(days)]
            if key == "DFII10":
                rows = sorted([*rows, {"date": "2026-10-12", "value": None}], key=lambda r:r["date"])
            return {**self.datasets[key], **source_fields("dashboard/" + key), **fred_evidence(key, rows), "source_url": "https://fred.stlouisfed.org/series/" + key,
                    "definition_url": "https://fred.stlouisfed.org/series/" + key, "terms": "controlled fixture", "calendar": "US_FED", "history_start": days[0],
                    "collected_at": NOW.isoformat(), "source_available_at": None,
                    "observations": rows}

    db = tmp_path / "display.sqlite"
    initialize(db)
    result = update_dashboard(db, Source(), NOW, scheduled=False, pause=lambda _: None)
    assert result["status"] == "complete"
    metrics = {row["key"]: row for row in read_product(db, NOW)["assets"][0]["dashboard"]}
    assert metrics["BAMLH0A0HYM2"]["value"] == pytest.approx(320)
    assert metrics["BAMLH0A0HYM2"]["unit"] == "bp"
    assert metrics["BAMLH0A0HYM2"]["change"]["value"] == pytest.approx(18)
    assert metrics["DFII10"]["value"] == pytest.approx(1.8)
    assert metrics["DFII10"]["change"]["value"] == pytest.approx(12)
    assert metrics["DFII10"]["change"]["start_date"] == "2026-09-15"
    assert read_records(db)["dashboard"]["publications"]["DFII10"]["observations"][0]["value"] == 1.68


def test_partial_percentile_keeps_actual_coverage_and_unknown_supplier_window(tmp_path):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard

    class Source:
        datasets = {"ndx_pb": DATASETS["ndx_pb"]}

        def fetch(self, key, target):
            return {**self.datasets[key], **source_fields("dashboard/" + key), "source_url": "https://example.test/index",
                    "definition_url": "https://example.test/index", "terms": "controlled fixture", "calendar": "US", "history_start": "2026-10-08",
                    "collected_at": NOW.isoformat(), "source_available_at": None, "provider_percentiles": {"5": {"value": 77, "window": None}},
                    "observations": [{"date": day, "value": value} for day, value in zip(["2026-10-08", "2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14"], [1, 2, 3, 4, 2], strict=True)]}

    db = tmp_path / "display.sqlite"
    initialize(db)
    update_dashboard(db, Source(), NOW, scheduled=False, pause=lambda _: None)
    metric = next(row for row in read_product(db, NOW)["assets"][0]["dashboard"] if row["key"] == "ndx_pb")
    p5 = metric["percentiles"]["5"]
    assert p5["value"] == pytest.approx(60)
    assert p5["status"] == "insufficient_history"
    assert p5["samples"] == 5
    assert p5["actual_start"] == "2026-10-08"
    assert metric["provider_percentiles"]["5"]["status"] == "unknown_window"


def test_historical_public_read_cuts_off_all_series_calculations(tmp_path):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard

    class Source:
        datasets = {"ndx_pb": DATASETS["ndx_pb"]}

        def fetch(self, key, target):
            return {**self.datasets[key], **source_fields("dashboard/" + key),
                    "source_url": "https://example.test/index", "definition_url": "https://example.test/index",
                    "terms": "controlled fixture", "calendar": "US", "history_start": "2026-10-08",
                    "collected_at": NOW.isoformat(), "source_available_at": None,
                    "calculation": "供应商总市值加权（mcw）",
                    "observations": [{"date": day, "value": value} for day, value in zip(
                        ["2026-10-08", "2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14"],
                        [1, 2, 3, 4, 5], strict=True)]}

    db = tmp_path / "display.sqlite"
    initialize(db)
    update_dashboard(db, Source(), NOW, scheduled=False, pause=lambda _: None)
    metric = next(row for row in read_product(db, datetime(2026, 10, 13, 2, tzinfo=UTC))["assets"][0]["dashboard"] if row["key"] == "ndx_pb")
    assert metric["date"] == "2026-10-12"
    assert metric["value"] == 3
    assert metric["coverage"]["end"] == "2026-10-12"
    assert metric["percentiles"]["5"]["samples"] == 3
    assert metric["percentiles"]["5"]["end"] == "2026-10-12"
    assert "总市值加权" in metric["method"]


def test_cn_ex_dividend_quote_keeps_raw_price_and_uses_adjusted_return(tmp_path):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard

    class Source:
        datasets = {"price:563020": DATASETS["price:563020"]}

        def fetch(self, key, target):
            return {**self.datasets[key], **source_fields("dashboard/" + key),
                    "source_url": "https://example.test/price", "definition_url": "https://example.test/fund",
                    "terms": "controlled fixture", "calendar": "CN", "history_start": "2023-12-14",
                    "collected_at": NOW.isoformat(), "source_available_at": None,
                    "rows": [{"date": "2026-10-13", "close": 100, "adj_close": 99},
                             {"date": "2026-10-14", "close": 99, "adj_close": 100}]}

    db = tmp_path / "display.sqlite"
    initialize(db)
    update_dashboard(db, Source(), NOW, scheduled=False, pause=lambda _: None)
    quote = next(asset for asset in read_product(db, NOW)["assets"] if asset["symbol"] == "563020")["quote"]
    assert quote["close"] == 99
    assert quote["change_percent"] == pytest.approx((100 / 99 - 1) * 100)
    assert "前复权" in quote["change_basis"]


def test_cn_quote_header_keeps_same_day_close_and_cannot_fabricate_weekend_hour(tmp_path):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard
    from investment_assistant.presentation import render_product

    class Source:
        datasets = {'price:563020': DATASETS['price:563020']}

        def fetch(self, key, target):
            return {**self.datasets[key], **source_fields("dashboard/" + key),
                    'source_url': 'https://example.test/price', 'definition_url': 'https://example.test/fund',
                    'terms': 'controlled fixture', 'calendar': 'CN', 'history_start': '2023-12-14',
                    'collected_at': NOW.isoformat(), 'source_available_at': None,
                    'rows': [{'date': '2026-10-14', 'close': 100, 'adj_close': 100}]}

    db = tmp_path / 'close.sqlite'
    initialize(db)
    update_dashboard(db, Source(), NOW, pause=lambda _: None)
    product = read_product(db, NOW)
    header = render_product(product, symbol='563020').split('<header class="asset-header">')[1].split('</header>')[0]
    assert 'A股交易日' in header and '10-14' in header and '收盘' in header
    assert '2026-10-14' in header and '15:00' not in header
    assert read_records(db)['dashboard']['publications']['price:563020']['rows'][0]['date'] == '2026-10-14'
    # Controlled malformed presentation input: never invent a close on a weekend.
    next(a for a in product['assets'] if a['symbol'] == '563020')['quote']['date'] = '2026-10-17'
    header = render_product(product, symbol='563020').split('<header class="asset-header">')[1].split('</header>')[0]
    assert '2026-10-17' in header and '收盘时刻待核验' in header and '15:00' not in header
