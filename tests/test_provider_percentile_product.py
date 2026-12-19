"""Accepted seam: saved source observations -> public product and page."""

from datetime import UTC, datetime

import pytest
from source_fixtures import fred_evidence, source_fields

from investment_assistant.asset_catalog import DATASETS
from investment_assistant.dashboard_store import update_dashboard
from investment_assistant.market_clock import sessions
from investment_assistant.presentation import render_product
from investment_assistant.product import read_product, read_records
from investment_assistant.storage import initialize

NOW = datetime(2026, 10, 15, 10, tzinfo=UTC)


class IndexSource:
    datasets = {"h30269_dy": DATASETS["h30269_dy"]}

    def fetch(self, key, target):
        days = sessions("2021-10-15", "2026-10-15", "CN")
        rows = [{"date": day, "value": .06} for day in days]
        rows[10]["value"] = .04
        rows[-1]["value"] = .0411
        return {**self.datasets[key], "history_start": days[0], "calendar": "CN", "source": "lixinger",
                **source_fields("dashboard/" + key),
                "source_url": "https://open.lixinger.com/api/cn/index/fundamental",
                "definition_url": "https://www.lixinger.com/api/open-api/html-doc/cn/index/fundamental",
                "terms": "controlled observations, not real source verification", "observations": rows,
                "collected_at": NOW.isoformat(), "source_available_at": None,
                "provider_percentiles": {"5": {"value": .08264462809917356, "raw_value": .0008264462809917355,
                                              "source": "lixinger", "subject": "H30269", "date": days[-1],
                                              "metric": "dyr.y5.mcw.cvpos", "window": "y5", "current_value": .0411}}}


def test_verified_provider_percentile_is_selected_without_replacing_local_reference(tmp_path):
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    assert update_dashboard(db, IndexSource(), NOW, pause=lambda _: None)["status"] == "complete"
    before = read_records(db)
    public = read_product(db, NOW)
    asset = next(a for a in public["assets"] if a["symbol"] == "563020")
    metric = next(m for m in asset["dashboard"] if m["key"] == "h30269_dy")
    assert metric["percentiles"]["5"]["value"] == pytest.approx(.16501650165016502)
    assert metric["percentiles"]["5"]["samples"] == 1212
    selected = metric["display_percentiles"]["5"]
    assert selected["method"] == "provider_precomputed"
    assert selected["value"] == pytest.approx(.08264462809917356)
    assert selected["samples"] is None  # Provider did not supply an actual sample count.
    assert selected["verification"]["reference_samples"] == 1210
    assert selected["verification"]["matched"] is True
    html = render_product(public, symbol="563020")
    card = html.split('<article class="metric" data-dashboard-metric="h30269_dy">')[1].split('</article>')[0]
    assert "现有历史分位" in card and "实际覆盖" in card
    assert "近5年历史分位" not in card
    assert "本地复算" in html and "0.17%" in html
    assert "5年分位：可用 · 供应商预计算" in render_product(public, tab="data", symbol="563020")
    assert all(isinstance(m["display_percentiles"], dict) for a in public["assets"] for m in a["dashboard"])
    assert read_records(db) == before


def test_original_provider_features_are_collected_saved_and_publicly_selected(tmp_path, monkeypatch):
    from investment_assistant.dashboard_sources import DashboardSources

    raw = IndexSource().fetch("h30269_dy", "2026-10-15")

    def external_json(url, *, body, **kwargs):
        if "date" in body:
            return {"code": 1, "data": [{"stockCode": "H30269", "date": "2026-10-15T00:00:00+08:00",
                                         "dyr.mcw": .0411, "dyr.y5.mcw.cvpos": .0008264462809917355,
                                         "dyr.y10.mcw.cvpos": .21}]}
        return {"code": 1, "data": [{"stockCode": "H30269", "date": r["date"], "dyr.mcw": r["value"]}
                                    for r in raw["observations"]]}

    monkeypatch.setattr("investment_assistant.dashboard_sources._http_json", external_json)
    source = DashboardSources(tmp_path / "cache", token="dummy00")
    source.datasets = {"h30269_dy": DATASETS["h30269_dy"]}
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    assert update_dashboard(db, source, NOW, pause=lambda _: None)["status"] == "complete"
    records = read_records(db)
    stored = records["dashboard"]["publications"]["h30269_dy"]
    assert stored["provider_percentiles"]["5"]["raw_value"] == .0008264462809917355
    assert stored["provider_percentiles"]["5"]["metric"] == "dyr.y5.mcw.cvpos"
    metric = next(m for m in read_product(db, NOW)["assets"][2]["dashboard"] if m["key"] == "h30269_dy")
    assert metric["display_percentiles"]["5"]["method"] == "provider_precomputed"
    assert "dummy00" not in str(records)


@pytest.mark.parametrize("fault", ["subject", "date", "window", "metric", "current_value", "source",
                                 "units", "boolean", "nonfinite", "mismatch", "short", "gap"])
def test_unreliable_provider_statistic_falls_back_without_claiming_more_history(tmp_path, fault):
    class Unreliable(IndexSource):
        def fetch(self, key, target):
            payload = super().fetch(key, target)
            stat = payload["provider_percentiles"]["5"]
            if fault in {"subject", "date", "window", "metric", "source"}:
                stat[fault] = {"subject": "932315", "date": "2026-10-14", "window": "y10",
                               "metric": "pb.y5.mcw.cvpos", "source": "unverified-vendor"}[fault]
            elif fault == "current_value":
                stat["current_value"] = .0412
            elif fault == "units":
                stat["value"] = stat["raw_value"]
            elif fault == "boolean":
                stat["value"] = True
            elif fault == "nonfinite":
                stat["value"] = float("nan")
            elif fault == "mismatch":
                stat.update(value=77, raw_value=.77)
            elif fault == "short":
                payload["observations"] = payload["observations"][-500:]
                payload["history_start"] = payload["observations"][0]["date"]
            elif fault == "gap":
                payload["observations"].pop(500)
            return payload

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    assert update_dashboard(db, Unreliable(), NOW, pause=lambda _: None)["status"] == "complete"
    metric = read_product(db, NOW)["assets"][2]["dashboard"][0]
    selected = metric["display_percentiles"]["5"]
    assert selected["method"] == "local_empirical"
    assert selected["value"] == metric["percentiles"]["5"]["value"]
    assert selected["selection_reason"]
    assert metric["provider_percentiles"]["5"]["status"] != "available"
    if fault in {"short", "gap"}:
        assert selected["status"] in {"insufficient_history", "incomplete_history"}


def test_historical_read_does_not_use_a_future_provider_statistic(tmp_path):
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    update_dashboard(db, IndexSource(), NOW, pause=lambda _: None)
    before = read_records(db)
    metric = read_product(db, NOW.replace(day=14))["assets"][2]["dashboard"][0]
    assert metric["date"] == "2026-10-14"
    assert metric["display_percentiles"]["5"]["method"] == "local_empirical"
    assert metric["provider_percentiles"]["5"]["status"] == "unknown_window"
    assert read_records(db) == before


@pytest.mark.parametrize("response", ["outage", "another_subject", "another_date", "invalid_ratio", "null_date", "integer_date", "null_row"])
def test_provider_feature_failure_preserves_good_raw_level_and_local_percentile(tmp_path, monkeypatch, response):
    from investment_assistant.dashboard_sources import DashboardSources

    raw = IndexSource().fetch("h30269_dy", "2026-10-15")

    def external_json(url, *, body, **kwargs):
        if "date" not in body:
            return {"code": 1, "data": [{"stockCode": "H30269", "date": r["date"], "dyr.mcw": r["value"]}
                                        for r in raw["observations"]]}
        if response == "outage":
            raise OSError("controlled-provider-statistics-outage")
        row = {"stockCode": "H30269", "date": "2026-10-15", "dyr.mcw": .0411,
               "dyr.y5.mcw.cvpos": 100, "dyr.y10.mcw.cvpos": None}
        if response == "another_subject":
            row["stockCode"] = "932315"
        elif response == "another_date":
            row["date"] = "2026-10-14"
        elif response == "null_date":
            row["date"] = None
        elif response == "integer_date":
            row["date"] = 20261015
        elif response == "null_row":
            return {"code": 1, "data": [None]}
        return {"code": 1, "data": [row]}

    monkeypatch.setattr("investment_assistant.dashboard_sources._http_json", external_json)
    source = DashboardSources(tmp_path / "cache", token="dummy00")
    source.datasets = {"h30269_dy": DATASETS["h30269_dy"]}
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    assert update_dashboard(db, source, NOW, pause=lambda _: None)["status"] == "complete"
    metric = read_product(db, NOW)["assets"][2]["dashboard"][0]
    assert metric["value"] == pytest.approx(4.11)
    assert metric["display_percentiles"]["5"]["method"] == "local_empirical"
    assert metric["display_percentiles"]["5"]["value"] == pytest.approx(.16501650165016502)
    assert metric["display_percentiles"]["5"].get("selection_reason")


def test_valuation_card_uses_ten_years_while_retaining_five_year_details(tmp_path):
    class TenYearSource(IndexSource):
        def fetch(self, key, target):
            payload = super().fetch(key, target)
            days = sessions("2016-10-15", "2026-10-15", "CN")
            rows = [{"date": day, "value": .06} for day in days]
            rows[-200]["value"] = .04
            rows[-1]["value"] = .0411
            payload.update(observations=rows, history_start=days[0])
            payload["provider_percentiles"]["10"] = {
                **payload["provider_percentiles"]["5"], "window": "y10", "metric": "dyr.y10.mcw.cvpos",
                "value": .041203131437989286, "raw_value": .00041203131437989286}
            return payload

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    assert update_dashboard(db, TenYearSource(), NOW, pause=lambda _: None)["status"] == "complete"
    public = read_product(db, NOW)
    metric = public["assets"][2]["dashboard"][0]
    html = render_product(public, symbol="563020")
    card = html.split('<article class="metric" data-dashboard-metric="h30269_dy">')[1].split('</article>')[0]
    assert "近10年历史分位" in card and "供应商预计算" in card
    assert "近5年历史分位" not in card
    assert metric["percentile_years"] == 10
    assert metric["percentiles"]["5"]["samples"] == 1212


@pytest.mark.parametrize("fault", [None, "large_gap", "leading_gap", "leading_null", "mismatch"])
def test_only_small_internal_gaps_can_use_disclosed_provider_ten_year_reference(tmp_path, fault):
    class Sparse(IndexSource):
        datasets = {"ndx_pe": DATASETS["ndx_pe"]}

        def fetch(self, key, target):
            days = sessions("2016-10-14", "2026-10-14", "US")
            rows = [{"date": day, "value": 40.0} for day in days]
            rows[-200]["value"] = 20.0
            rows[-1]["value"] = 29.0
            del rows[500:510]
            if fault == "large_gap":
                del rows[700:750]
            elif fault == "leading_gap":
                del rows[:10]
            elif fault == "leading_null":
                rows[0]["value"] = None
            raw = .00039984006397441024 if fault != "mismatch" else .77
            return {**self.datasets[key], **source_fields("dashboard/" + key),
                    "calendar": "US", "source_metric": "pe_ttm.mcw", "history_start": rows[0]["date"],
                    "source_url": "https://open.lixinger.com/api/us/index/fundamental",
                    "definition_url": "https://www.lixinger.com/api/open-api/html-doc/us/index/fundamental",
                    "terms": "controlled", "collected_at": NOW.isoformat(), "source_available_at": None,
                    "observations": rows, "provider_percentiles": {"10": {"value": raw*100, "raw_value": raw,
                     "source": "lixinger", "subject": ".NDX", "date": days[-1], "window": "y10",
                     "metric": "pe_ttm.y10.mcw.cvpos", "current_value": 29.0}}}

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    assert update_dashboard(db, Sparse(), NOW, pause=lambda _: None)["status"] == "complete"
    before = read_records(db)
    product = read_product(db, NOW)
    metric = next(m for m in product["assets"][0]["dashboard"] if m["key"] == "ndx_pe")
    selected = metric["display_percentiles"]["10"]
    html = render_product(product)
    card = html.split('<article class="metric" data-dashboard-metric="ndx_pe">')[1].split('</article>')[0]
    if fault is None:
        assert selected["method"] == "provider_precomputed"
        assert selected["status"] == "incomplete_history"
        assert selected["coverage_fraction"] == pytest.approx(.9960206923995225)
        assert "近10年参考分位" in card and "缺10" in card and "供应商预计算" in card
        assert "近10年历史分位" not in card
    else:
        assert selected["method"] == "local_empirical"
    assert read_records(db) == before


def test_vxn_keeps_five_years_and_short_valuation_shows_actual_coverage(tmp_path):
    class Source(IndexSource):
        datasets = {"VXNCLS": DATASETS["VXNCLS"], "a500_pe": DATASETS["a500_pe"]}

        def fetch(self, key, target):
            days = sessions("2016-10-14" if key == "VXNCLS" else "2024-09-23", target, "US" if key == "VXNCLS" else "CN")
            from investment_assistant.source_calendars import fred_row_dates
            rows = [{'date': d, 'value': 20.0 if d in set(days) else None}
                    for d in (fred_row_dates(key, days[0], target) if key == 'VXNCLS' else days)]
            return {**self.datasets[key], **(fred_evidence(key, rows) if key == 'VXNCLS' else {}), **source_fields("dashboard/" + key),
                    "source_url": "https://example.test", "definition_url": "https://example.test/definition", "terms": "controlled", "calendar": self.datasets[key]["market"],
                    "history_start": days[0], "collected_at": NOW.isoformat(), "source_available_at": None,
                    "observations": rows}

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    update_dashboard(db, Source(), NOW, pause=lambda _: None)
    product = read_product(db, NOW)
    qqq = render_product(product)
    vxn = qqq.split('<article class="metric" data-dashboard-metric="VXNCLS">')[1].split('</article>')[0]
    assert "近5年历史分位" in vxn
    a500 = render_product(product, symbol="159361")
    card = a500.split('<article class="metric" data-dashboard-metric="a500_pe">')[1].split('</article>')[0]
    assert "现有历史分位" in card and "2024-09-23" in card
    assert "近10年历史分位" not in card and "10年" in card


def test_lagging_index_observation_keeps_its_own_full_ten_year_window(tmp_path, monkeypatch):
    from investment_assistant.dashboard_sources import DashboardSources

    current = "2026-10-13"
    days = sessions("2016-10-13", current, "US")
    values = {d: 40.0 for d in days}
    values[days[-200]], values[current] = 20.0, 29.0
    raw = 1 / (len(days) - 2)

    def external_json(url, *, body, **kwargs):
        if "date" in body:
            return {"code": 1, "data": [{"stockCode": ".NDX", "date": current,
                    "pe_ttm.mcw": 29.0, "pe_ttm.y10.mcw.cvpos": raw}]}
        return {"code": 1, "data": [{"stockCode": ".NDX", "date": d, "pe_ttm.mcw": v}
                for d, v in values.items() if body["startDate"] <= d <= body["endDate"]]}

    monkeypatch.setattr("investment_assistant.dashboard_sources._http_json", external_json)
    source = DashboardSources(tmp_path / "cache", token="controlled")
    source.datasets = {"ndx_pe": DATASETS["ndx_pe"]}
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    update_dashboard(db, source, NOW, pause=lambda _: None)
    metric = next(m for m in read_product(db, NOW)["assets"][0]["dashboard"] if m["key"] == "ndx_pe")
    assert metric["date"] == current
    assert metric["percentiles"]["10"]["status"] == "available"
    assert metric["display_percentiles"]["10"]["method"] == "provider_precomputed"
    assert metric["display_percentiles"]["10"]["verification"]["matched"] is True
