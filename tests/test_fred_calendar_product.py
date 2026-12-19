"""Source-observation periods through persisted public reads, never a private seam."""

import hashlib
from datetime import UTC, date, datetime, timedelta

import pytest
from source_fixtures import source_fields

from investment_assistant.asset_catalog import DATASETS
from investment_assistant.dashboard_store import update_dashboard
from investment_assistant.product import read_product
from investment_assistant.storage import initialize

NOW = datetime(2026, 10, 15, 2, tzinfo=UTC)


def weekdays(start, end):
    day, stop = date.fromisoformat(start), date.fromisoformat(end)
    result = []
    while day <= stop:
        if day.weekday() < 5:
            result.append(day.isoformat())
        day += timedelta(days=1)
    return result


class CapturedFred:
    def __init__(self, key, rows, *, remove=None, drop_evidence=False):
        self.datasets = {key: DATASETS[key]}
        self.rows, self.remove, self.drop_evidence = rows, remove, drop_evidence

    def fetch(self, key, target):
        # Controlled external CSV receipt; its explicit nulls remain separate
        # from a subsequently dropped observation row.
        raw_sha = hashlib.sha256(str(self.rows).encode()).hexdigest()
        payload = {**self.datasets[key], **source_fields("dashboard/" + key),
                   "source_url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + key,
                   "definition_url": "https://fred.stlouisfed.org/series/" + key,
                   "terms": "controlled external source fixture", "calendar": self.datasets[key].get("calendar", "US_FED"),
                   "history_start": self.rows[0]["date"], "collected_at": NOW.isoformat(), "source_available_at": None,
                   "observations": [row for row in self.rows if row["date"] != self.remove],
                   "source_missing_dates": [row["date"] for row in self.rows if row["value"] is None],
                   "raw_sha256": raw_sha,
                   "source_receipt": {"series_id": key, "raw_sha256": raw_sha, "receipt_sha256": "1" * 64}}
        if self.drop_evidence:
            del payload["source_missing_dates"]
        return payload


def public_metric(tmp_path, key, rows, **options):
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    assert update_dashboard(db, CapturedFred(key, rows, **options), NOW, pause=lambda _: None)["status"] == "complete"
    assets = read_product(db, NOW)["assets"]
    return next(row for asset in assets for row in asset["dashboard"] if row["key"] == key)


def test_oas_cannot_silently_drop_a_federal_holiday_observation(tmp_path):
    rows = [{"date": day, "value": 3.20 if day == "2026-10-14" else 3.02}
            for day in weekdays("2026-09-14", "2026-10-14")]
    metric = public_metric(tmp_path, "BAMLH0A0HYM2", rows, remove="2026-10-12")
    assert metric["change"]["status"] == "incomplete_history"
    assert metric["change"]["value"] is None
    assert "2026-10-12" in metric["change"]["missing_dates"]


@pytest.mark.parametrize("removed", [None, "2026-05-31"])
def test_oas_month_end_weekend_is_a_real_observation_period(tmp_path, removed):
    days = sorted(weekdays("2026-05-04", "2026-06-01") + ["2026-05-31"])
    rows = [{"date": day, "value": 3.20 if day == "2026-06-01" else 3.02} for day in days]
    metric = public_metric(tmp_path, "BAMLH0A0HYM2", rows, remove=removed)
    assert metric["value"] == pytest.approx(320)
    if removed:
        assert metric["change"]["status"] == "incomplete_history"
        assert metric["change"]["value"] is None
        assert removed in metric["change"]["missing_dates"]
    else:
        assert metric["change"]["status"] == "available"
        assert metric["change"]["value"] == pytest.approx(18)
        assert metric["change"]["observations"] == 21
        assert metric["change"]["start_date"] == "2026-05-05"
        assert metric["change"]["end_date"] == "2026-06-01"


def test_declared_federal_holiday_null_is_retained_and_does_not_fake_an_extra_period(tmp_path):
    rows = [{"date": day, "value": None if day == "2026-10-12" else 1.80 if day == "2026-10-14" else 1.68}
            for day in weekdays("2026-09-14", "2026-10-14")]
    metric = public_metric(tmp_path, "DFII10", rows)
    assert metric["change"]["status"] == "available"
    assert metric["change"]["value"] == pytest.approx(12)
    assert metric["change"]["observations"] == 21
    assert metric["change"]["start_date"] == "2026-09-15"
    assert metric["coverage"]["scheduled_non_observation_dates"] == ["2026-10-12"]
    assert metric["coverage"]["source_missing_dates"] == ["2026-10-12"]


@pytest.mark.parametrize("removed", [None, "2026-04-03"])
def test_treasury_good_friday_value_is_counted_and_cannot_be_dropped(tmp_path, removed):
    rows = [{"date": day, "value": 1.80 if day == "2026-04-08" else 1.68}
            for day in weekdays("2026-03-10", "2026-04-08")]
    metric = public_metric(tmp_path, "DFII10", rows, remove=removed)
    if removed:
        assert metric["change"]["status"] == "incomplete_history"
        assert metric["change"]["value"] is None
        assert removed in metric["change"]["missing_dates"]
    else:
        assert metric["change"]["status"] == "available"
        assert metric["change"]["value"] == pytest.approx(12)
        assert metric["change"]["start_date"] == "2026-03-11"


def test_unexplained_null_cannot_be_compressed_into_twenty_periods(tmp_path):
    rows = [{"date": day, "value": None if day in {"2026-10-07", "2026-10-12"}
             else 1.80 if day == "2026-10-14" else 1.68}
            for day in weekdays("2026-09-14", "2026-10-14")]
    metric = public_metric(tmp_path, "DFII10", rows)
    assert metric["value"] == pytest.approx(1.80)
    assert metric["change"]["status"] == "unknown_calendar"
    assert metric["change"]["value"] is None
    assert metric["change"]["calendar_evidence"]["unknown_missing_dates"] == ["2026-10-07"]


def test_observation_count_without_source_missingness_evidence_is_unknown(tmp_path):
    rows = [{"date": day, "value": 3.20} for day in weekdays("2026-09-14", "2026-10-14")]
    metric = public_metric(tmp_path, "BAMLH0A0HYM2", rows, drop_evidence=True)
    assert metric["value"] == pytest.approx(320)
    assert metric["change"]["status"] == "unknown_calendar"
    assert metric["change"]["value"] is None


def test_historical_read_does_not_import_future_source_nulls(tmp_path):
    rows = [{"date": day, "value": None if day in {"2026-09-07", "2026-10-12"} else 1.68}
            for day in weekdays("2026-09-01", "2026-10-14")]
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    update_dashboard(db, CapturedFred("DFII10", rows), NOW, pause=lambda _: None)
    earlier = datetime(2026, 10, 7, 2, tzinfo=UTC)
    metric = next(row for row in read_product(db, earlier)["assets"][0]["dashboard"] if row["key"] == "DFII10")
    assert metric["change"]["status"] == "available"
    assert metric["change"]["value"] == 0
    assert metric["change"]["end_date"] == "2026-10-06"
    assert "2026-10-12" not in metric["coverage"]["source_missing_dates"]


@pytest.mark.parametrize('key,day,asof,dates', [
    ('DFII10', '2026-04-03', datetime(2026, 4, 4, 2, tzinfo=UTC), ['2026-04-01', '2026-04-02', '2026-04-03']),
    ('BAMLH0A0HYM2', '2026-05-31', datetime(2026, 6, 1, 2, tzinfo=UTC), ['2026-05-28', '2026-05-29', '2026-05-31']),
])
def test_native_macro_day_is_not_discarded_when_stock_market_is_closed(tmp_path, key, day, asof, dates):
    db = tmp_path / 'native-day.sqlite'
    initialize(db)
    rows = [{'date': item, 'value': 3.2 if item == day else 3.02} for item in dates]
    result = update_dashboard(db, CapturedFred(key, rows), asof, scheduled=False, pause=lambda _: None)
    assert result['status'] == 'complete'
    assert result['results'][key]['target'] == day
    metric = next(item for item in read_product(db, asof)['assets'][0]['dashboard'] if item['key'] == key)
    assert metric['date'] == day
    assert metric['status'] == 'current'
    assert metric['value'] == pytest.approx(320 if key == 'BAMLH0A0HYM2' else 3.2)
