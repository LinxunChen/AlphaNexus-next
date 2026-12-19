"""Accepted public CLI and independent research seam; controlled Tiingo/clock."""

import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

import exchange_calendars as xcals
import pandas as pd
import pytest
from tiingo_research_fixture import install_transport, wire_row

from investment_assistant import __main__ as cli
from investment_assistant import tiingo_prices as tp

AS_OF = datetime.fromisoformat("2026-10-13T02:00:00+00:00")


@pytest.fixture
def tiingo(tmp_path, monkeypatch):
    def display_http(*args, **kwargs):
        raise OSError("controlled unrelated display outage")

    monkeypatch.setattr("investment_assistant.dashboard_sources.urlopen", display_http)
    monkeypatch.setattr("investment_assistant.source_inputs.urlopen", display_http)
    monkeypatch.setattr("investment_assistant.futu_client.FutuClient._quote_credentials", display_http)
    days = xcals.get_calendar("XNYS", start="1999-01-01").sessions_in_range("1999-03-10", "2026-10-20")
    frame = pd.DataFrame(
        {"Open": 200.0, "Close": 202.0, "Adj Close": 101.0, "Dividends": 0.0, "Stock Splits": 0.0},
        index=days,
    )
    state = {"frame": frame, "fail": False, "requests": []}

    def daily(symbol, end):
        state["requests"].append((symbol, end))
        if state["fail"]:
            raise tp.failure("transport", stage="http")
        bars = state["frame"].loc[tp.LISTINGS[symbol][1]:end]
        return [wire_row(day.date().isoformat(), o, c, o * adj / c, adj, div, split)
                for day, o, c, adj, div, split in bars.itertuples(name=None)]

    install_transport(monkeypatch, tmp_path / "raw", daily)
    monkeypatch.setattr("time.sleep", lambda _: None)
    return state


def invoke(monkeypatch, capsys, tmp_path, command, *, now=AS_OF, extra=()):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(cli, "datetime", Clock)
    # Acquisition timestamps must share the controlled CLI clock; otherwise
    # the seven-day test starts from the machine's actual date and drifts.
    monkeypatch.setattr("investment_assistant.pipeline.datetime", Clock)
    monkeypatch.setattr(
        sys,
        "argv",
        ["investment_assistant", command, "--db", str(tmp_path / "main.sqlite"),
         "--archive-db", str(tmp_path / "qqq.sqlite"), *map(str, extra)],
    )
    with pytest.raises(SystemExit) as exited:
        cli.main()
    return exited.value.code, json.loads(capsys.readouterr().out)


def test_qqq_initial_history_is_available_through_readonly_research_cli(tmp_path, monkeypatch, capsys, tiingo):
    code, result = invoke(monkeypatch, capsys, tmp_path, "qqq-collect")
    assert code == 0
    assert result["status"] == "ready"
    assert result["symbol"] == "QQQ"
    assert result["expected_session"] == "2026-10-12"
    code, saved = invoke(monkeypatch, capsys, tmp_path, "qqq-read")
    assert code == 0
    assert saved["publication"]["rows"][0]["date"] == "1999-03-10"
    assert saved["publication"]["rows"][-1]["date"] == "2026-10-12"
    assert saved["publication"]["source_admission"]["binding"] == "price/QQQ/tiingo"
    assert saved["publication"]["source_receipt"]["symbol"] == "QQQ"
    assert saved["publication"]["rows"][0]["adj_open"] == 100
    assert saved["publication"]["rows"][0]["dividend"] == 0
    assert saved["publication"]["coverage"]["complete"] is True
    assert len(saved["runs"]) == 1
    assert not (tmp_path / "main.sqlite").exists()


def test_qqq_frozen_snapshot_survives_open_revision_and_rejects_tampering(tmp_path, monkeypatch, capsys, tiingo):
    invoke(monkeypatch, capsys, tmp_path, "qqq-collect")
    extra = ("--snapshot-dir", tmp_path / "snapshots")
    code, frozen = invoke(monkeypatch, capsys, tmp_path, "qqq-freeze", extra=extra)
    assert code == 0
    first_path = Path(frozen["snapshot_path"])
    original = {p.name: p.read_bytes() for p in first_path.iterdir()}
    code, repeated = invoke(monkeypatch, capsys, tmp_path, "qqq-freeze", extra=extra)
    assert code == 0 and repeated["snapshot_id"] == frozen["snapshot_id"]
    assert {p.name: p.read_bytes() for p in first_path.iterdir()} == original
    tiingo["frame"].loc["2026-10-09", "Open"] = 180
    invoke(monkeypatch, capsys, tmp_path, "qqq-collect")
    _, updated = invoke(monkeypatch, capsys, tmp_path, "qqq-read")
    assert updated["publication"]["reconciliation"]["mode"] == "full"
    assert updated["publication"]["reconciliation"]["changed_sessions"] == ["2026-10-09"]
    code, old = invoke(monkeypatch, capsys, tmp_path, "qqq-read", extra=("--snapshot", first_path))
    assert code == 0 and old["publication"]["rows"][-2]["adj_open"] == 100
    _, new = invoke(monkeypatch, capsys, tmp_path, "qqq-freeze", extra=extra)
    assert new["snapshot_id"] != frozen["snapshot_id"]
    assert {p.name: p.read_bytes() for p in first_path.iterdir()} == original
    (first_path / "prices.json").write_bytes(original["prices.json"] + b" ")
    code, bad = invoke(monkeypatch, capsys, tmp_path, "qqq-read", extra=("--snapshot", first_path))
    assert code == 1 and bad["status"] == "failed"
    assert "snapshot" in bad["reason"]


def test_qqq_gaps_block_freeze_and_full_history_recovery_retains_old_versions(tmp_path, monkeypatch, capsys, tiingo):
    full = tiingo["frame"].copy()
    tiingo["frame"] = full.drop(pd.Timestamp("1999-03-11"))
    code, gap = invoke(monkeypatch, capsys, tmp_path, "qqq-collect")
    assert code == 1 and gap["status"] == "failed"
    assert "incomplete_calendar" in gap["last_run"]["reason"]
    assert gap["coverage"] is None
    code, blocked = invoke(monkeypatch, capsys, tmp_path, "qqq-freeze")
    assert code == 1 and "failed" in blocked["reason"]
    tiingo["frame"] = full
    code, recovered = invoke(monkeypatch, capsys, tmp_path, "qqq-collect")
    assert code == 0 and recovered["status"] == "ready"
    assert recovered["reconciliation"]["mode"] == "full"
    assert "1999-03-11" in recovered["reconciliation"]["added_sessions"]
    _, saved = invoke(monkeypatch, capsys, tmp_path, "qqq-read")
    assert len(saved["versions"]) == 1
    assert saved["versions"][0]["coverage"]["complete"]
    assert len(saved["raw_batches"]) == 1


@pytest.mark.parametrize("field,value", [("Dividends", 0.7), ("Stock Splits", 2.0)])
def test_qqq_action_revision_and_weekly_old_history_check_are_persisted(tmp_path, monkeypatch, capsys, tiingo, field, value):
    invoke(monkeypatch, capsys, tmp_path, "qqq-collect")
    tiingo["frame"].loc["2026-10-09", field] = value
    code, revised = invoke(monkeypatch, capsys, tmp_path, "qqq-collect")
    assert code == 0
    assert revised["reconciliation"]["mode"] == "full"
    changed = revised["reconciliation"]["changed_sessions"]
    assert changed[-1] == "2026-10-09"
    assert changed[0] == ("1999-03-10" if field == "Stock Splits" else "2026-10-09")
    code, incremental = invoke(monkeypatch, capsys, tmp_path, "qqq-collect", now=datetime.fromisoformat("2026-10-14T02:00:00+00:00"))
    assert code == 0 and incremental["reconciliation"]["mode"] == "full"
    assert incremental["reconciliation"]["added_sessions"] == ["2026-10-13"]
    tiingo["frame"].loc["2000-01-03", "Adj Close"] = 90
    code, weekly = invoke(monkeypatch, capsys, tmp_path, "qqq-collect", now=datetime.fromisoformat("2026-10-21T02:00:00+00:00"))
    assert code == 0 and weekly["reconciliation"]["mode"] == "full"
    assert weekly["reconciliation"]["changed_sessions"] == ["2000-01-03"]


def test_qqq_failed_or_late_source_retains_previous_prices_and_requires_manual_recovery(tmp_path, monkeypatch, capsys, tiingo):
    invoke(monkeypatch, capsys, tmp_path, "qqq-collect")
    _, before = invoke(monkeypatch, capsys, tmp_path, "qqq-read")
    tiingo["fail"] = True
    code, failed = invoke(monkeypatch, capsys, tmp_path, "qqq-collect")
    assert code == 1 and failed["last_run"]["attempts"] == 1
    _, saved = invoke(monkeypatch, capsys, tmp_path, "qqq-read")
    assert saved["status"] == "failed" and saved["publication"] == before["publication"]
    assert len(saved["versions"]) == 1 and len(saved["raw_batches"]) == 1
    assert invoke(monkeypatch, capsys, tmp_path, "qqq-freeze")[0] == 1
    tiingo["fail"] = False
    now = datetime.fromisoformat("2026-10-14T02:00:00+00:00")
    tiingo["frame"] = tiingo["frame"].loc[:"2026-10-12"]
    code, late = invoke(monkeypatch, capsys, tmp_path, "qqq-collect", now=now)
    assert code == 1 and late["status"] == "failed"
    assert "target_not_published" in late["last_run"]["reason"]


def test_qqq_readonly_and_wrong_database_paths_do_not_modify_data(tmp_path, monkeypatch, capsys, tiingo):
    from investment_assistant.storage import initialize

    main = tmp_path / "main.sqlite"
    initialize(main)
    original = main.read_bytes()
    code, rejected = invoke(monkeypatch, capsys, tmp_path, "qqq-collect", extra=("--archive-db", main))
    assert code == 1 and "separate" in rejected["reason"]
    assert main.read_bytes() == original
    other = tmp_path / "other-qqqm.sqlite"
    initialize(other)
    other_original = other.read_bytes()
    code, rejected = invoke(monkeypatch, capsys, tmp_path, "qqq-collect", extra=("--archive-db", other))
    assert code == 1 and "symbol" in rejected["reason"]
    assert other.read_bytes() == other_original
    invoke(monkeypatch, capsys, tmp_path, "qqq-collect")
    archive = tmp_path / "qqq.sqlite"
    original_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
    invoke(monkeypatch, capsys, tmp_path, "qqq-read")
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == original_hash


def test_worker_updates_qqq_even_if_qqqm_fails_and_does_not_repeat_target(tmp_path, monkeypatch, capsys, tiingo):
    from investment_assistant.storage import initialize

    # This worker test exercises only the archive transport. Do not let
    # independent dashboard transports reach a publisher.
    def no_display(*args, **kwargs):
        raise OSError("controlled unrelated display outage")

    monkeypatch.setattr(cli.TiingoDashboard, "fetch", no_display)
    monkeypatch.setattr(cli.TiingoDashboard, "fetch_for_audit", no_display)
    initialize(tmp_path / "main.sqlite")
    # The controlled price source can supply QQQM history as well; no Lixinger
    # credentials are available, so the scoring path fails independently.
    monkeypatch.delenv("LIXINGER_API_TOKEN", raising=False)
    code, first = invoke(monkeypatch, capsys, tmp_path, "worker", extra=("--once",))
    assert code == 1 and first["daily_status"] == "failed"
    assert first["research_archive"]["status"] == "ready"
    before = len(tiingo["requests"])
    _, repeated = invoke(monkeypatch, capsys, tmp_path, "worker", extra=("--once",))
    assert repeated["research_archive"]["collection"]["status"] == "already_attempted"
    assert len(tiingo["requests"]) == before
    _, archive = invoke(monkeypatch, capsys, tmp_path, "qqq-read")
    assert len(archive["runs"]) == 1


@pytest.mark.parametrize("command", ["read", "score", "worker", "records"])
def test_qqqm_public_read_or_score_rejects_qqq_archive_without_writing(tmp_path, monkeypatch, capsys, tiingo, command):
    invoke(monkeypatch, capsys, tmp_path, "qqq-collect")
    path = tmp_path / "qqq.sqlite"
    original = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="symbol mismatch"):
        if command == "records":
            from investment_assistant.product import read_records

            read_records(path)
        else:
            invoke(monkeypatch, capsys, tmp_path, command, extra=("--db", path, "--once"))
    assert hashlib.sha256(path.read_bytes()).hexdigest() == original
