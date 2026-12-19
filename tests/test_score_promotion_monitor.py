from datetime import UTC, datetime

from investment_assistant import score_promotion_monitor as monitor
from investment_assistant.quality import Audit
from investment_assistant.score_promotion_research import reference


def test_scheduled_check_binds_report_native_history_and_current_original(tmp_path, monkeypatch):
    primary = tmp_path / "runtime.sqlite"
    monitor.ledger_path(primary).touch()
    native = tmp_path / "native.csv"
    native.write_text("date,score\n2026-12-03,4\n")
    report = {
        "standard_id": monitor.STANDARD,
        "report_kind": "formal_candidate",
        "decision": "eligible",
        "approval": {"approved_at": "2026-12-04"},
        "as_of": "2026-12-03",
        "report_id": "id",
        "strategy_execution": {"market": "CN"},
        "sources": {"native_backtest": reference(native)},
    }
    monkeypatch.setattr(monitor, "latest_report", lambda *a, **kw: report)
    points = [{"date": "2026-12-03", "score": 4}, {"date": "2026-12-04", "score": 5, "record_kind": "original"}]
    asset = {
        "symbol": "159361",
        "market_timing": {"expected_session": "2026-12-04"},
        "score_history": {"model_version": "v", "archive_id": "h", "points": points},
        "tracking": {"model_version": "v", "model_definition_id": "d", "tracking_id": "t"},
        "score": {
            "model_version": "v",
            "date": "2026-12-04",
            "status": "current",
            "value": 5,
            "explanation": {"model_definition_id": "d"},
        },
    }
    audit = Audit("2026-12-04")
    now = datetime(2026, 12, 6, tzinfo=UTC)

    def check():
        assert monitor.inspect(audit, primary, asset, now)
        return audit.checks[-1]

    assert check()["actual"]["quality"]["report_id"] == "id"
    assert audit.checks[-1]["status"] == "pass" and audit.checks[-1]["evaluated_in_run"]
    points[-1]["record_kind"] = "controlled"
    assert check()["status"] == "action"
    points[-1]["record_kind"] = "original"
    points[0]["score"] = 6
    assert "2026-12-03" in check()["actual"]["quality"]["reason"]
    report["approval"] = None
    assert check()["status"] == "action"
    report["report_kind"] = "retrospective"
    assert not monitor.inspect(audit, primary, asset, now)
