"""Source-boundary contracts for display data, independent of model captures."""

import json
from datetime import UTC, datetime

import pytest

from investment_assistant.dashboard_sources import (
    DashboardSources,
    _cached_berkshire_filing,
    _http_bytes,
    berkshire_filing,
)
from investment_assistant.source_inputs import parse_fred_capture


def test_display_source_preserves_fred_nulls_and_source_percent_units(tmp_path, monkeypatch):
    raw = b"observation_date,BAMLH0A0HYM2\n2026-10-09,3.02\n2026-10-12,\n2026-10-13,3.20\n"
    when = datetime(2026, 10, 15, tzinfo=UTC)
    receipt = parse_fred_capture(raw, "BAMLH0A0HYM2", completed_at=when, request_started_at=when)
    monkeypatch.setattr("investment_assistant.dashboard_sources.collect_fred_capture", lambda key: (raw, receipt))
    result = DashboardSources(tmp_path).fetch("BAMLH0A0HYM2", "2026-10-14")
    assert result["unit"] == "percent"
    assert result["observations"] == [{"date": "2026-10-09", "value": 3.02},
                                      {"date": "2026-10-12", "value": None},
                                      {"date": "2026-10-13", "value": 3.20}]
    assert result["source_available_at"] is None
    assert result["collected_at"] == when.isoformat()
    assert "滚动3年" in result["terms"]


def test_display_index_rejects_another_asset_and_retains_decimal_dividend_yield(tmp_path, monkeypatch):
    response = {"code": 1, "data": [{"stockCode": "H30269", "date": "2026-10-14", "dyr.mcw": .0412}]}
    monkeypatch.setattr("investment_assistant.dashboard_sources._http_json", lambda *args, **kwargs: response)
    source = DashboardSources(tmp_path, token="dummy00")
    result = source.fetch("h30269_dy", "2026-10-14")
    assert result["subject"] == "H30269"
    assert result["unit"] == "ratio"
    assert result["observations"][0]["value"] == .0412
    assert "dummy00" not in str(result)
    response["data"][0]["stockCode"] = "932315"
    with pytest.raises(ValueError, match="subject mismatch"):
        DashboardSources(tmp_path, token="dummy00").fetch("h30269_dy", "2026-10-14")


def _filing(*, b_shares="3000", equity="12", other="-99", include_b=True, share_date="2026-06-30"):
    contexts = []
    facts = []
    for name, member, value, metric in [
        ("a", "us-gaap:CommonClassAMember", "2", "us-gaap:CommonStockSharesOutstanding"),
        ("b", "us-gaap:CommonClassBMember", b_shares, "us-gaap:CommonStockSharesOutstanding"),
        ("e", "", equity, "us-gaap:StockholdersEquity"),
        ("component", "us-gaap:RetainedEarningsMember", other, "us-gaap:StockholdersEquity"),
    ]:
        if name == "b" and not include_b:
            continue
        member_xml = f'<xbrldi:explicitmember dimension="us-gaap:StatementClassOfStockAxis">{member}</xbrldi:explicitmember>' if member else ""
        unit = "USD" if "Equity" in metric else "shares"
        day = "2026-06-30" if unit == "USD" else share_date
        contexts.append(f'<xbrli:context id="{name}"><xbrli:identifier>0001067983</xbrli:identifier>{member_xml}<xbrli:instant>{day}</xbrli:instant></xbrli:context>')
        scale = 'scale="6"' if unit == "USD" else ""
        facts.append(f'<ix:nonfraction name="{metric}" contextRef="{name}" unitRef="{unit}" {scale}>{value}</ix:nonfraction>')
    units = '<xbrli:unit id="USD"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit><xbrli:unit id="shares"><xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unit>'
    return (units + "".join(contexts + facts)).encode()


def test_sec_book_value_uses_period_end_classes_and_parent_equity_only():
    filing = {"filed": "2026-08-10", "report_date": "2026-06-30"}
    result = berkshire_filing(_filing(), filing)
    assert result["equivalent_b_shares"] == 6000
    assert result["parent_equity_usd"] == 12000000
    assert result["book_value_per_b_share"] == 2000
    assert result["share_date"] == result["report_date"]
    assert result["effective_date"] == "2026-08-11"
    with pytest.raises(ValueError, match="lacks verified"):
        berkshire_filing(_filing(include_b=False), filing)
    with pytest.raises(ValueError, match="unsupported SEC numeric transformation"):
        berkshire_filing(_filing().replace(b'<ix:nonfraction ', b'<ix:nonfraction format="ixt:numcommadecimal" '), filing)
    with pytest.raises(ValueError, match="invalid SEC decimal"):
        berkshire_filing(_filing(b_shares="3,00"), filing)
    with pytest.raises(ValueError, match="period identity mismatch"):
        berkshire_filing(_filing(share_date="2026-07-29"), filing)


def test_sec_cache_preserves_original_and_rechecks_integrity(tmp_path, monkeypatch):
    filing = {"accession": "0000000000-26-000001", "filed": "2026-08-10", "report_date": "2026-06-30",
              "url": "https://www.sec.gov/Archives/controlled.htm", "form": "10-Q"}
    fetched = []

    def fetch(*args, **kwargs):
        fetched.append(args[0])
        return _filing()

    monkeypatch.setattr("investment_assistant.dashboard_sources._http_bytes", fetch)
    first = _cached_berkshire_filing(tmp_path, filing)
    raw_path = tmp_path / (filing["accession"] + ".html")
    assert raw_path.read_bytes() == _filing()
    assert _cached_berkshire_filing(tmp_path, filing) == first
    assert len(fetched) == 1
    # A local parsed JSON cannot silently bring forward the public filing date.
    item_path = tmp_path / (filing["accession"] + ".json")
    tampered = {**first, "effective_date": "2026-06-30"}
    item_path.write_text(json.dumps(tampered))
    assert _cached_berkshire_filing(tmp_path, filing)["effective_date"] == "2026-08-11"
    assert len(fetched) == 1
    # Corrupted original evidence requires a fresh official response.
    raw_path.write_bytes(b"corrupt")
    assert _cached_berkshire_filing(tmp_path, filing) == first
    assert len(fetched) == 2


def test_sec_latest_failure_stops_before_historical_requests(tmp_path, monkeypatch):
    submissions = {"cik": "1067983", "tickers": ["BRK-B"], "filings": {"files": [], "recent": {
        "form": ["10-Q", "10-Q"], "filingDate": ["2026-08-10", "2026-05-10"],
        "accessionNumber": ["newest", "older"], "primaryDocument": ["new.htm", "old.htm"],
        "reportDate": ["2026-06-30", "2026-03-31"]}}}
    monkeypatch.setattr("investment_assistant.dashboard_sources._http_json", lambda *args, **kwargs: submissions)
    fetched = []

    def fail(cache, filing):
        fetched.append(filing["accession"])
        raise RuntimeError("controlled outage")

    monkeypatch.setattr("investment_assistant.dashboard_sources._cached_berkshire_filing", fail)
    with pytest.raises(ValueError, match="latest SEC filing not verified"):
        DashboardSources(tmp_path).fetch("brkb_pb", "2026-10-14")
    assert fetched == ["newest"]


def test_sec_identification_is_host_specific_and_not_exposed_in_errors(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "controlled-private-identification")
    seen = []

    def fail(request, **kwargs):
        seen.append(request.get_header("User-agent"))
        raise OSError("controlled-private-identification")

    monkeypatch.setattr("investment_assistant.dashboard_sources.urlopen", fail)
    for url in ("https://www.sec.gov/Archives/controlled.htm", "https://example.org/controlled.json"):
        with pytest.raises(RuntimeError) as raised:
            _http_bytes(url)
        assert "controlled-private-identification" not in str(raised.value)
    assert seen == ["controlled-private-identification", "AlphaNexus-next personal research"]


def _publish_native_brk_prices(db):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import update_dashboard
    from investment_assistant.market_clock import sessions
    from investment_assistant.storage import initialize

    class NativePrice:
        datasets = {"price:BRK-B": DATASETS["price:BRK-B"]}

        def fetch(self, key, target):
            return {"kind": "price", "subject": "BRK-B", "symbol": "BRK-B", "market": "US", "currency": "USD",
                    "unit": "USD/share", "calendar": "US", "history_start": "1996-05-09",
                    "source": "yfinance", "source_version": "yfinance-0.2.66;auto_adjust=false;repair=false", "source_url": "https://finance.yahoo.com/quote/BRK-B/history/",
                    "definition_url": "https://www.berkshirehathaway.com/compab.pdf", "terms": "controlled data",
                    "identity": {"symbol": "BRK-B", "currency": "USD"},
                    "collected_at": "2026-10-15T03:00:00+00:00", "source_available_at": None,
                    "rows": [{"date": day, "close": 1000., "adj_close": 1000., "source_available_at": None}
                             for day in sessions("1996-05-09", target, "US")]}

    initialize(db)
    result = update_dashboard(db, NativePrice(), datetime.fromisoformat("2026-10-15T03:00:00+00:00"), pause=lambda _: None)
    assert result["status"] == "complete"


def test_sec_pb_reuses_only_committed_current_native_price_without_writes(tmp_path, monkeypatch):
    from investment_assistant.storage import connection

    db = tmp_path / "runtime.sqlite"
    _publish_native_brk_prices(db)
    submissions = {"cik": "1067983", "tickers": ["BRK-B"], "filings": {"files": [], "recent": {
        "form": ["10-Q"], "filingDate": ["2026-08-10"], "accessionNumber": ["controlled"],
        "primaryDocument": ["new.htm"], "reportDate": ["2026-06-30"]}}}
    monkeypatch.setattr("investment_assistant.dashboard_sources._http_json", lambda *args, **kwargs: submissions)
    monkeypatch.setattr("investment_assistant.dashboard_sources._cached_berkshire_filing", lambda cache, filing: berkshire_filing(_filing(), filing))
    source = DashboardSources(tmp_path / "cache", price_db=db)

    def unexpected(*args, **kwargs):
        pytest.fail("current committed own prices must not require another Yahoo request")

    monkeypatch.setattr(source, "_yahoo", unexpected)
    with connection(db, readonly=True) as conn:
        before = conn.execute("SELECT count(*) FROM runs").fetchone()[0]
        revision = conn.execute("SELECT revision FROM dashboard_publications").fetchone()[0]
    result = source.fetch("brkb_pb", "2026-10-14")
    assert result["observations"][-1]["date"] == "2026-10-14"
    assert result["observations"][-1]["value"] == .5
    assert result["price_dependency"]["origin"] == "committed-price-publication"
    assert result["price_dependency"]["revision"] == revision
    assert len(result["price_dependency"]["rows_sha256"]) == 64
    with connection(db, readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == before
    assert list(source.datasets).index("price:BRK-B") < list(source.datasets).index("brkb_pb")


def test_sec_pb_does_not_reuse_stale_corrupted_or_failed_price_publications(tmp_path):
    from investment_assistant.pipeline import digest
    from investment_assistant.storage import connection

    db = tmp_path / "runtime.sqlite"
    _publish_native_brk_prices(db)
    source = DashboardSources(tmp_path / "cache", price_db=db)
    assert source._stored_berkshire_prices("2016-10-14", "2026-10-14") is not None
    assert source._stored_berkshire_prices("2016-10-15", "2026-10-15") is None
    with connection(db) as conn:
        row = conn.execute("SELECT payload FROM dashboard_publications").fetchone()
        original = json.loads(row["payload"])
        damaged = json.loads(row["payload"])
        damaged["rows"][-1]["close"] = 1001.
        conn.execute("UPDATE dashboard_publications SET payload=?", (json.dumps(damaged),))
    assert source._stored_berkshire_prices("2016-10-14", "2026-10-14") is None
    # Even a self-consistent hash cannot make an incomplete price window valid.
    damaged = json.loads(row["payload"])
    damaged["rows"].pop(-20)
    added = {"key", "target", "run_id", "revision", "previous_revision", "published_at", "coverage", "quality",
             "collected_at", "source_available_at"}
    damaged["revision"] = digest({key: value for key, value in damaged.items() if key not in added})
    with connection(db) as conn:
        conn.execute("UPDATE dashboard_publications SET payload=?,revision=?", (json.dumps(damaged), damaged["revision"]))
    assert source._stored_berkshire_prices("2016-10-14", "2026-10-14") is None
    with connection(db) as conn:
        conn.execute("UPDATE dashboard_publications SET payload=?,revision=?", (json.dumps(original), original["revision"]))
        conn.execute("INSERT INTO runs(id,target,started_at,status,mode) VALUES('later-failed','2026-10-14','2026-10-15T04:00:00+00:00','failed','dashboard_manual')")
        conn.execute("INSERT INTO dashboard_runs(run_id,key,target) VALUES('later-failed','price:BRK-B','2026-10-14')")
    assert source._stored_berkshire_prices("2016-10-14", "2026-10-14") is None
