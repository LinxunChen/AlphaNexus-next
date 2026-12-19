"""Accepted seam: display collection -> persisted public product and records."""

import hashlib
import json
from datetime import datetime, timedelta

import pytest
from source_fixtures import source_fields

from investment_assistant.pipeline import collect
from investment_assistant.product import read_product, read_records
from investment_assistant.storage import initialize

AS_OF = datetime.fromisoformat("2026-10-15T03:00:00+00:00")


class DisplaySource:
    datasets = {"DFII10": {"kind": "series", "market": "US", "subject": "DFII10", "unit": "percent"}}

    def fetch(self, key, target):
        return {
            "kind": "series", "subject": "DFII10", "market": "US", "unit": "percent",
            "calendar": "US_FED", "history_start": "2026-10-12",
            "observations": [{"date": "2026-10-12", "value": 1.68},
                             {"date": "2026-10-13", "value": None},
                             {"date": "2026-10-14", "value": 1.80}],
            **source_fields("dashboard/" + key),
            "source_url": "https://fred.stlouisfed.org/series/DFII10",
            "definition_url": "https://fred.stlouisfed.org/series/DFII10",
            "terms": "controlled source for product contract verification",
            "collected_at": AS_OF.isoformat(), "source_available_at": None,
        }


def test_known_exchange_closure_null_is_retained_without_becoming_a_business_gap(tmp_path):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard

    class WeekendNull(DisplaySource):
        datasets = {"ndx_pb": DATASETS["ndx_pb"]}

        def fetch(self, key, target):
            return {**super().fetch(key, target), "subject": ".NDX", "unit": "times",
                    "calendar": "US", "history_start": "2026-10-09",
                    "observations": [{"date": day, "value": value} for day, value in
                                     [("2026-10-09", 1), ("2026-10-10", None),
                                      ("2026-10-12", 2), ("2026-10-13", 3), ("2026-10-14", 4)]]}

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    result = update_dashboard(db, WeekendNull(), AS_OF, pause=lambda _: None)
    assert result["results"]["ndx_pb"]["status"] == "complete"
    publication = read_records(db)["dashboard"]["publications"]["ndx_pb"]
    assert publication["observations"][1] == {"date": "2026-10-10", "value": None}
    assert publication["coverage"]["null_dates"] == ["2026-10-10"]
    assert publication["coverage"]["complete"] is True
    assert publication["coverage"]["excluded_non_observation_dates"] == ["2026-10-10"]


def test_display_source_is_persisted_without_compressing_null_observations(tmp_path):
    from investment_assistant.dashboard_store import update_dashboard

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    result = update_dashboard(db, DisplaySource(), AS_OF, pause=lambda _: None)
    public = read_records(db)["dashboard"]
    assert result["results"]["DFII10"]["status"] == "complete"
    assert public["publications"]["DFII10"]["observations"] == [
        {"date": "2026-10-12", "value": 1.68},
        {"date": "2026-10-13", "value": None},
        {"date": "2026-10-14", "value": 1.80},
    ]
    assert public["publications"]["DFII10"]["coverage"]["null_dates"] == ["2026-10-13"]
    assert public["publications"]["DFII10"]["revision"]
    assert read_records(db)["publication"] is None


@pytest.mark.parametrize("field,wrong", [("subject", "QQQM"), ("unit", "ratio"), ("market", "CN")])
def test_source_cannot_redefine_the_registered_dataset_identity(tmp_path, field, wrong):
    from investment_assistant.dashboard_store import update_dashboard

    class Misidentified(DisplaySource):
        datasets = {"DFII10": {**DisplaySource.datasets["DFII10"], field: wrong}}

        def fetch(self, key, target):
            return {**super().fetch(key, target), field: wrong}

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    result = update_dashboard(db, Misidentified(), AS_OF, pause=lambda _: None)
    assert result["results"]["DFII10"]["status"] == "failed"
    assert read_records(db)["dashboard"]["publications"] == {}
    assert "registered" in read_records(db)["dashboard"]["runs"][-1]["reason"]


@pytest.mark.parametrize("fault", ["duplicate", "unordered", "future", "nonfinite", "bool", "unit", "object", "availability", "collection_before_observation", "missing_value"])
def test_invalid_display_batch_retains_the_last_committed_publication(tmp_path, fault):
    from investment_assistant.dashboard_store import update_dashboard

    class Invalid(DisplaySource):
        def fetch(self, key, target):
            payload = super().fetch(key, target)
            rows = payload["observations"]
            if fault == "duplicate":
                rows.append(rows[-1])
            elif fault == "unordered":
                rows.reverse()
            elif fault == "future":
                rows[-1]["date"] = "2026-10-16"
            elif fault == "nonfinite":
                rows[-1]["value"] = float("nan")
            elif fault == "bool":
                rows[-1]["value"] = True
            elif fault == "unit":
                payload["unit"] = "ratio"
            elif fault == "object":
                payload["subject"] = "QQQM"
            elif fault == "availability":
                payload["source_available_at"] = "2026-10-16T00:00:00+00:00"
            elif fault == "collection_before_observation":
                payload["collected_at"] = "2026-10-12T00:00:00+00:00"
            else:
                del rows[-1]["value"]
            return payload

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    update_dashboard(db, DisplaySource(), AS_OF, pause=lambda _: None)
    original = read_records(db)["dashboard"]["publications"]
    result = update_dashboard(db, Invalid(), AS_OF, scheduled=False, pause=lambda _: None)
    assert result["results"]["DFII10"]["status"] == "failed"
    persisted = read_records(db)["dashboard"]
    assert persisted["publications"] == original
    assert persisted["runs"][-1]["attempts"] == 3
    assert len(persisted["runs"][-1]["attempt_log"]) == 3
    assert persisted["runs"][-1]["reason"]


def test_a_failed_display_source_does_not_block_other_datasets_or_change_qqqm(tmp_path):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard

    class PrimaryPrices:
        name = "yfinance"
        version = "yfinance-0.2.66;auto_adjust=false;repair=false"

        def fetch(self, start, end):
            return [{"date": day, "close": price, "adj_close": price}
                    for day, price in [("2026-10-12", 100), ("2026-10-13", 101), ("2026-10-14", 102)]]

    class PartialFailure(DisplaySource):
        datasets = {key: DATASETS[key] for key in ("DFII10", "T10YIE")}
        token = "dummy00"

        def fetch(self, key, target):
            if key == "DFII10":
                raise OSError(f"provider unavailable token={self.token}")
            payload = super().fetch(key, target)
            payload["subject"] = key
            return payload

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    collect(db, PrimaryPrices(), AS_OF, history_start="2026-10-12", pause=lambda _: None)
    primary = read_product(db, AS_OF)["assets"][0]
    original = read_records(db)
    result = update_dashboard(db, PartialFailure(), AS_OF, pause=lambda _: None)
    persisted = read_records(db)
    # Identical transport failures stop after the second attempt.
    assert result["results"]["DFII10"]["status"] == "failed"
    assert result["results"]["DFII10"]["attempts"] == 2
    assert result["results"]["T10YIE"]["status"] == "complete"
    assert set(persisted["dashboard"]["publications"]) == {"T10YIE"}
    assert persisted["publication"] == original["publication"]
    assert persisted["observations"] == original["observations"]
    current = read_product(db, AS_OF)["assets"][0]
    for field in ("quote", "technical", "score", "tracking"):
        assert current[field] == primary[field]
    assert PartialFailure.token not in json.dumps(persisted)


def test_scheduled_attempts_are_per_key_and_market_target_and_revisions_remain_readable(tmp_path):
    from investment_assistant.dashboard_store import update_dashboard

    class Revised(DisplaySource):
        def fetch(self, key, target):
            payload = super().fetch(key, target)
            payload["observations"][-1]["value"] = 1.95
            return payload

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    update_dashboard(db, DisplaySource(), AS_OF, pause=lambda _: None)
    original = read_records(db)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    repeated = update_dashboard(db, Revised(), AS_OF, pause=lambda _: None)
    assert repeated["results"]["DFII10"]["status"] == "already_attempted"
    assert read_records(db) == original
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    update_dashboard(db, Revised(), AS_OF, scheduled=False, pause=lambda _: None)
    persisted = read_records(db)["dashboard"]
    current = persisted["publications"]["DFII10"]
    prior = original["dashboard"]["publications"]["DFII10"]
    assert persisted["history"] == [prior, current]
    assert current["revision"] != prior["revision"]
    assert current["previous_revision"] == prior["revision"]


def test_unfinished_display_batch_is_private_and_shares_the_existing_writer_lease(tmp_path):
    from investment_assistant.dashboard_store import update_dashboard

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    update_dashboard(db, DisplaySource(), AS_OF, pause=lambda _: None)
    original = read_records(db)["dashboard"]["publications"]

    class ReadsDuringFetch(DisplaySource):
        name = 'yahoo'

        def fetch(self, key, target):
            assert read_records(db)["dashboard"]["publications"] == original
            assert update_dashboard(db, DisplaySource(), AS_OF, scheduled=False)["status"] == "busy"
            assert collect(db, self, AS_OF, pause=lambda _: None)["status"] == "busy"
            raise OSError("incomplete source request")

    result = update_dashboard(db, ReadsDuringFetch(), AS_OF, scheduled=False, pause=lambda _: None)
    assert result["status"] == "failed"
    assert read_records(db)["dashboard"]["publications"] == original


def test_expired_writer_cannot_publish_over_its_successor(tmp_path):
    from investment_assistant.dashboard_store import update_dashboard

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    future = AS_OF + timedelta(minutes=11)

    class Superseded(DisplaySource):
        def fetch(self, key, target):
            update_dashboard(db, DisplaySource(), future, scheduled=False, pause=lambda _: None)
            payload = super().fetch(key, target)
            payload["observations"][-1]["value"] = 999
            return payload

    result = update_dashboard(db, Superseded(), AS_OF, scheduled=False, pause=lambda _: None)
    persisted = read_records(db)["dashboard"]
    assert result["results"]["DFII10"]["status"] == "interrupted"
    assert len(persisted["history"]) == 1
    assert persisted["publications"]["DFII10"]["observations"][-1]["value"] == 1.80
    assert [run["status"] for run in persisted["runs"]] == ["interrupted", "complete"]


def test_reading_a_legacy_runtime_does_not_create_display_storage(tmp_path):
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    assert read_records(db)["dashboard"] == {"publications": {}, "runs": [], "history": []}
    read_product(db, AS_OF)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before


def test_each_display_dataset_uses_its_own_market_update_target(tmp_path):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard

    class TwoMarkets(DisplaySource):
        datasets = {key: DATASETS[key] for key in ("DFII10", "h30269_dy")}

        def fetch(self, key, target):
            payload = super().fetch(key, target)
            contract = self.datasets[key]
            payload.update(subject=contract["subject"], market=contract["market"], unit=contract["unit"],
                           calendar=contract.get("calendar", contract["market"]))
            return payload

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    update_dashboard(db, TwoMarkets(), datetime.fromisoformat("2026-10-15T09:01:00+00:00"), pause=lambda _: None)
    persisted = read_records(db)["dashboard"]["publications"]
    assert persisted["DFII10"]["target"] == "2026-10-14"
    assert persisted["h30269_dy"]["target"] == "2026-10-15"


@pytest.mark.parametrize("symbol", ["BRK-B", "563020", "159209", "159361", "518850"])
def test_each_price_dataset_preserves_its_own_identity_currency_and_history_boundary(tmp_path, symbol):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard

    key = "price:" + symbol

    class OwnPrices(DisplaySource):
        datasets = {key: DATASETS[key]}

        def fetch(self, dataset, target):
            payload = super().fetch(dataset, target)
            del payload["observations"]
            payload.update(self.datasets[dataset], calendar=self.datasets[dataset]["market"],
                           rows=[{"date": day, "close": close, "adj_close": close}
                                 for day, close in [("2026-10-12", 20), ("2026-10-13", 21), ("2026-10-14", 22)]])
            return payload

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    update_dashboard(db, OwnPrices(), AS_OF, pause=lambda _: None)
    public = next(asset for asset in read_product(db, AS_OF)["assets"] if asset["symbol"] == symbol)
    original = read_records(db)["dashboard"]["publications"][key]
    assert public["quote"]["close"] == 22
    assert public["quote"]["unit"] == DATASETS[key]["currency"] + "/share"
    assert public["coverage"]["expected_start"] == DATASETS[key]["history_start"]
    assert public["coverage"]["complete"] is False
    assert "2026-10-09" in public["coverage"]["missing_sessions"]
    technical = {item["key"]: item for item in public["technical"]}
    for indicator in ("ma60", "ma250"):
        assert technical[indicator]["status"] == "incomplete_window"
        assert technical[indicator]["value"] is None
    for indicator in ("drawdown_history", "drawdown_previous", "rsi14"):
        assert technical[indicator]["status"] == "incomplete_history"
        assert technical[indicator]["value"] is None

    class WrongProxy(OwnPrices):
        def fetch(self, dataset, target):
            return {**super().fetch(dataset, target), "symbol": "QQQM"}

    result = update_dashboard(db, WrongProxy(), AS_OF, scheduled=False, pause=lambda _: None)
    assert result["status"] == "failed"
    assert read_records(db)["dashboard"]["publications"][key] == original


def test_source_cannot_publish_an_index_under_a_different_calendar(tmp_path):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard

    class WrongCalendar(DisplaySource):
        datasets = {"h30269_dy": DATASETS["h30269_dy"]}

        def fetch(self, key, target):
            payload = super().fetch(key, target)
            payload.update(self.datasets[key], calendar="US")
            return payload

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    result = update_dashboard(db, WrongCalendar(), AS_OF, pause=lambda _: None)
    assert result["status"] == "failed"
    assert read_records(db)["dashboard"]["publications"] == {}


@pytest.mark.parametrize("key,non_session,days", [
    ("ndx_pb", "2026-10-10", ["2026-10-08", "2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14"]),
    ("h30269_pb", "2026-10-01", ["2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14"]),
])
def test_exchange_calendar_scalar_rejects_non_session_values_and_preserves_publication(tmp_path, key, non_session, days):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard

    class IndexSource(DisplaySource):
        datasets = {key: DATASETS[key]}
        extra = False

        def fetch(self, dataset, target):
            payload = super().fetch(dataset, target)
            observations = [{"date": day, "value": 2.0} for day in days]
            if self.extra:
                observations.append({"date": non_session, "value": 999.0})
            payload.update(self.datasets[dataset],
                           history_start=min(non_session, days[0]), calendar=self.datasets[dataset]["market"],
                           observations=sorted(observations, key=lambda row: row["date"]))
            return payload

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    source = IndexSource()
    assert update_dashboard(db, source, AS_OF, pause=lambda _: None)["status"] == "complete"
    original = read_records(db)["dashboard"]["publications"][key]
    source.extra = True
    result = update_dashboard(db, source, AS_OF, scheduled=False, pause=lambda _: None)
    assert result["status"] == "failed"
    persisted = read_records(db)["dashboard"]
    assert persisted["publications"][key] == original
    assert "non-session" in persisted["runs"][-1]["reason"]
    assert next(row for asset in read_product(db, AS_OF)["assets"] for row in asset["dashboard"] if row["key"] == key)["value"] == 2.0


def test_later_dataset_gets_fresh_writer_lease_after_long_batch(tmp_path, monkeypatch):
    from datetime import timedelta

    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard

    elapsed = [0.0]
    monkeypatch.setattr("time.monotonic", lambda: elapsed[0])
    db = tmp_path / "lease.sqlite"
    initialize(db)
    rival_results = []

    class Rival:
        datasets = {"DFII10": DATASETS["DFII10"]}

        def fetch(self, key, target):
            return {**self.datasets[key], **source_fields("dashboard/" + key),
                    "source_url": "https://example.test", "definition_url": "https://example.test",
                    "terms": "controlled fixture", "calendar": "US_FED", "history_start": target,
                    "collected_at": (AS_OF + timedelta(seconds=elapsed[0])).isoformat(),
                    "observations": [{"date": target, "value": 1}]}

    class Source:
        datasets = {key: DATASETS[key] for key in ("ndx_pe", "ndx_pb", "VXNCLS")}

        def fetch(self, key, target):
            if key != "VXNCLS":
                elapsed[0] += 360  # each item still within its own 10-minute lease
            else:
                rival_results.append(update_dashboard(db, Rival(), AS_OF + timedelta(seconds=elapsed[0]),
                                                      scheduled=False, pause=lambda _: None))
            return {**self.datasets[key], **source_fields("dashboard/" + key),
                    "source_url": "https://example.test", "definition_url": "https://example.test",
                    "terms": "controlled fixture", "calendar": "US", "history_start": target,
                    "collected_at": (AS_OF + timedelta(seconds=elapsed[0])).isoformat(),
                    "observations": [{"date": target, "value": 1}]}

    result = update_dashboard(db, Source(), AS_OF, scheduled=False, pause=lambda _: None)
    assert result["status"] == "complete"
    assert rival_results[0]["status"] == "busy"
