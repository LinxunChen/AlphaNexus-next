from datetime import timedelta

from investment_assistant.dashboard_store import _retain_evidence
from investment_assistant.refresh_policy import check_due, due_at


def publication(dates, original=None):
    return {
        "source": "lixinger",
        "source_version": "v",
        "subject": ".NDX",
        "unit": "ratio",
        "observations": [{"date": d, "value": 30} for d in dates],
        "raw_response": {"data": [{"stockCode": ".NDX", "date": d, "pe_ttm.mcw": 30} for d in (original or dates)]},
    }


def test_late_history_with_an_internal_gap_stays_due_until_raw_dates_match():
    old = publication(["2026-11-24"])
    partial = publication(["2026-11-25", "2026-11-27", "2026-12-01"], ["2026-11-25", "2026-12-01"])
    saved = _retain_evidence(partial, old, "ndx_pe", "2026-12-01")
    assert saved["pending_recovery_dates"] == ["2026-11-27", "2026-11-30"]
    assert (
        _retain_evidence(partial, saved, "ndx_pe", "2026-12-01")["pending_recovery_dates"]
        == saved["pending_recovery_dates"]
    )
    complete = publication(["2026-11-25", "2026-11-27", "2026-11-30", "2026-12-01"])
    assert "pending_recovery_dates" not in _retain_evidence(complete, saved, "ndx_pe", "2026-12-01")
    due = due_at("2026-12-01")
    assert not check_due(due, due + timedelta(days=1), [{"started_at": due.isoformat()}] * 5, pending=True)


def test_internal_gap_uses_original_schedule_even_if_latest_percentile_is_current(monkeypatch):
    from investment_assistant import dashboard_schedule as schedule

    target = "2026-12-01"
    now = due_at(target)
    saved = publication([target])
    monkeypatch.setattr(schedule, "series_freshness", lambda *a, **kw: {"raw_market_current": True})
    monkeypatch.setattr(schedule, "valid_statistic", lambda *a: True)
    monkeypatch.setattr(schedule, "project_metric", lambda *a: {
        "provider_percentiles": {y: {"status": "verified"} for y in ("5", "10")}})
    runs = [{"started_at": now.isoformat()}]
    assert not schedule.refresh_due("ndx_pe", target, now + timedelta(hours=1), runs, saved)
    saved["pending_recovery_dates"] = ["2026-11-30"]
    assert schedule.refresh_due("ndx_pe", target, now + timedelta(hours=1), runs, saved)
    assert not schedule.refresh_due("ndx_pe", target, now + timedelta(hours=1), runs * 5, saved)
