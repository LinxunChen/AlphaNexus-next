"""No live Yahoo traffic: recovery must be a validated history read in the failing scope."""

import json
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from yahoo_transport_fixture import ticker_with_daily_response
from yfinance.exceptions import YFRateLimitError

from investment_assistant import yahoo_cooldown as yc
from investment_assistant.provider import YahooPrices

NOW = datetime(2026, 10, 20, 23, 30, tzinfo=UTC)


@pytest.fixture
def limited(tmp_path, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(yc, "utc_now", lambda: clock[0])
    monkeypatch.setattr(yc, "jitter_seconds", lambda: 0)
    gate = yc.YahooCooldown(tmp_path / "provider-state")
    try:
        with gate.request():
            raise YFRateLimitError()
    except yc.YahooDeferred:
        pass
    clock[0] += timedelta(minutes=15)
    return gate, clock


def test_cached_metadata_success_cannot_clear_history_rate_limit(limited):
    gate, clock = limited
    before = gate.path.read_bytes()
    with gate.request():
        pass
    assert gate.path.read_bytes() == before
    try:
        with gate.request():
            raise YFRateLimitError()
    except yc.YahooDeferred as e:
        assert e.retry_at == (clock[0] + timedelta(minutes=30)).isoformat()


@pytest.mark.parametrize("fault", ["wrong_symbol", "wrong_currency", "missing_adjusted", "empty", "nan", "gap"])
def test_failed_or_invalid_history_cannot_reset_escalation(tmp_path, monkeypatch, limited, fault):
    gate, clock = limited

    class Ticker:
        def __init__(self, symbol, **kwargs):
            self.symbol = symbol

        def history(self, **kwargs):
            if fault == "empty":
                return pd.DataFrame(columns=["Close", "Adj Close"])
            frame = pd.DataFrame(
                {"Close": [100.0, 101.0], "Adj Close": [99.0, 100.0]},
                index=pd.to_datetime(["2026-10-19", "2026-10-20"]),
            )
            if fault == "missing_adjusted":
                frame = frame.drop(columns="Adj Close")
            if fault == "nan":
                frame.loc[frame.index[0], "Adj Close"] = float("nan")
            if fault == "gap":
                frame = frame.iloc[:1]
            return frame

        @property
        def history_metadata(self):
            return {
                "symbol": "QQQ" if fault == "wrong_symbol" else self.symbol,
                "currency": "CNY" if fault == "wrong_currency" else "USD",
            }

    monkeypatch.setattr("investment_assistant.provider.yf.Ticker", ticker_with_daily_response(Ticker))
    provider = YahooPrices(tmp_path / "cache", yahoo_state_dir=gate.directory)
    before = gate.path.read_bytes()
    try:
        provider.fetch("2026-10-19", "2026-10-20")
    except RuntimeError:
        pass
    assert gate.path.read_bytes() == before


def test_other_symbol_cannot_clear_scope_but_valid_same_history_can(limited):
    gate, clock = limited
    # Start a new real limit that identifies the failing history operation.
    with pytest.raises(yc.YahooDeferred):
        with gate.request(scope="history:QQQM"):
            raise YFRateLimitError()
    clock[0] += timedelta(minutes=30)
    before = gate.path.read_bytes()
    rows = [
        {"date": "2026-10-19", "close": 100.0, "adj_close": 99.0},
        {"date": "2026-10-20", "close": 101.0, "adj_close": 100.0},
    ]
    with gate.request(scope="history:BRK-B") as attempt:
        yc.confirm_history(attempt, rows, "2026-10-19", "2026-10-20")
    assert gate.path.read_bytes() == before
    with gate.request(scope="history:QQQM") as attempt:
        yc.confirm_history(attempt, rows, "2026-10-19", "2026-10-20")
    assert gate.status(clock[0])["status"] == "available"


def test_dxy_or_partial_success_does_not_erase_history_backoff(limited):
    gate, clock = limited
    before = gate.path.read_bytes()
    with gate.request(scope="chart:DX-Y.NYB"):
        pass
    with gate.request(scope="history:QQQM") as attempt:
        yc.confirm_history(
            attempt, [{"date": "2026-10-19", "close": 100.0, "adj_close": 99.0}], "2026-10-19", "2026-10-20"
        )
    assert gate.path.read_bytes() == before


def test_complete_display_history_confirms_recovery_without_changing_frame(limited, tmp_path, monkeypatch):
    from investment_assistant.dashboard_sources import DashboardSources

    gate, clock = limited
    frame = pd.DataFrame(
        {"Close": [100.0, 101.0], "Adj Close": [99.0, 100.0]}, index=pd.to_datetime(["2026-10-19", "2026-10-20"])
    )

    class Ticker:
        def __init__(self, symbol, **kwargs):
            self.symbol = symbol

        def history(self, **kwargs):
            return frame

        @property
        def history_metadata(self):
            return {"symbol": self.symbol, "currency": "USD"}

    monkeypatch.setattr("investment_assistant.dashboard_sources.yf.Ticker", ticker_with_daily_response(Ticker))
    source = DashboardSources(tmp_path / "cache")
    source.yahoo_cooldown = gate
    result, identity = source._yahoo("BRK-B", "2026-10-19", "2026-10-20")
    assert result is frame
    assert gate.status(clock[0])["status"] == "available"


def test_bad_history_retains_raw_evidence_and_prior_publication(tmp_path, monkeypatch):
    from investment_assistant.pipeline import collect
    from investment_assistant.storage import connection, initialize, latest

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    clock = [NOW]
    monkeypatch.setattr(yc, "utc_now", lambda: clock[0])
    bad = [False]

    class Ticker:
        def __init__(self, symbol, **kwargs):
            self.symbol = symbol

        def history(self, **kwargs):
            return pd.DataFrame(
                {"Close": [100.0, 101.0], "Adj Close": [float("nan") if bad[0] else 99.0, 100.0]},
                index=pd.to_datetime(["2026-10-19", "2026-10-20"]),
            )

        @property
        def history_metadata(self):
            return {"symbol": self.symbol, "currency": "USD"}

    monkeypatch.setattr("investment_assistant.provider.yf.Ticker", ticker_with_daily_response(Ticker))
    provider = YahooPrices(tmp_path / "cache")
    assert collect(db, provider, NOW, history_start="2026-10-19", pause=lambda _: None)["status"] == "complete"
    with connection(db, readonly=True) as c:
        original = latest(c)
    bad[0] = True
    result = collect(db, provider, NOW, history_start="2026-10-19", pause=lambda _: None)
    assert result["status"] == "failed"
    with connection(db, readonly=True) as c:
        assert latest(c) == original
        raw = json.loads(c.execute("SELECT payload FROM raw_batches ORDER BY id DESC LIMIT 1").fetchone()[0])
        assert raw[0]["adj_close"] == {"$nonfinite": "NaN"}


def test_legacy_history_reader_clears_only_verified_history_scope(limited, tmp_path, monkeypatch):
    from investment_assistant.yahoo_cooldown import confirm_history
    from investment_assistant.yahoo_history import DailyHistory

    gate, clock = limited
    # A valid full history, not metadata alone, clears the same scope.
    frame = pd.DataFrame(
        {
            "Open": [100.0, 101.0],
            "High": [102.0, 103.0],
            "Low": [99.0, 100.0],
            "Close": [101.0, 102.0],
            "Adj Close": [100.0, 101.0],
            "Volume": [1000.0, 1001.0],
        },
        index=pd.to_datetime(["2026-10-19", "2026-10-20"]),
    )

    class Ticker:
        def __init__(self, symbol, **kwargs):
            self.symbol = symbol

        def history(self, **kwargs):
            return frame

        @property
        def history_metadata(self):
            return {"symbol": self.symbol, "currency": "USD"}

    monkeypatch.setattr("investment_assistant.yahoo_history.yf.Ticker", ticker_with_daily_response(Ticker))
    history = DailyHistory(gate, tmp_path / "chart-evidence")
    bars, identity = history.read("QQQM", "2026-10-19", "2026-10-20", purpose="archived_research")
    assert identity["symbol"] == "QQQM" and bars["Adj Close"].iloc[0] == 100.
    samples = [{"date": d.date().isoformat(), "close": r["Close"], "adj_close": r["Adj Close"]} for d,r in bars.iterrows()]
    with gate.request(scope="history:QQQM") as attempt:
        confirm_history(attempt, samples, "2026-10-19", "2026-10-20")
    assert gate.status(clock[0])["status"] == "available"


@pytest.mark.parametrize("failed_scope", ["chart:DX-Y.NYB", "history:QQQM"])
def test_valid_dxy_confirms_only_its_own_failure_scope(limited, tmp_path, monkeypatch, failed_scope):
    from investment_assistant.dashboard_sources import DashboardSources

    gate, clock = limited
    with pytest.raises(yc.YahooDeferred):
        with gate.request(scope=failed_scope):
            raise YFRateLimitError()
    clock[0] += timedelta(minutes=30)
    before = gate.path.read_bytes()
    response = {
        "chart": {
            "result": [
                {
                    "meta": {"symbol": "DX-Y.NYB", "currency": "USD", "exchangeTimezoneName": "America/New_York"},
                    "timestamp": [int(datetime(2026, 10, d, 20, tzinfo=UTC).timestamp()) for d in [19, 20]],
                    "indicators": {"quote": [{"close": [100.0, 101.0]}]},
                }
            ]
        }
    }
    monkeypatch.setattr("investment_assistant.dashboard_sources._http_json", lambda url: response)
    source = DashboardSources(tmp_path / "dxy")
    source.yahoo_cooldown = gate
    result = source._dollar("2026-10-20")
    assert [r["value"] for r in result["observations"]] == [100.0, 101.0]
    if failed_scope == "chart:DX-Y.NYB":
        assert gate.status(clock[0])["status"] == "available"
    else:
        assert gate.path.read_bytes() == before


def test_cached_daily_frame_without_new_http_body_cannot_confirm_recovery(tmp_path, monkeypatch, limited):
    from investment_assistant.source_errors import SourceReadError

    gate, _ = limited
    before = gate.path.read_bytes()

    class Cached:
        def __init__(self, symbol, **kwargs):
            self.history_metadata = {"symbol": symbol, "currency": "USD"}

        def history(self, **kwargs):
            return pd.DataFrame({"Close": [100., 101.], "Adj Close": [99., 100.]},
                                index=pd.to_datetime(["2026-10-19", "2026-10-20"]))

    monkeypatch.setattr("investment_assistant.provider.yf.Ticker",
                        ticker_with_daily_response(Cached, already_retains=True))
    provider = YahooPrices(tmp_path / "cache", yahoo_state_dir=gate.directory)
    with pytest.raises(SourceReadError) as exc:
        provider.fetch("2026-10-19", "2026-10-20")
    assert exc.value.evidence["classification"] == "daily_chart_receipt_missing"
    assert gate.path.read_bytes() == before
