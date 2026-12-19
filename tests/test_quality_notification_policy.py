"""Exercise notification limits and backlog handling through the real dispatcher."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta

from investment_assistant.quality_notify import dispatch_notifications
from investment_assistant.quality_store import SCHEMA
from investment_assistant.storage import connection, initialize

NOW = datetime(2026, 10, 20, 2, tzinfo=UTC)  # 10:00 Beijing


class Sender:
    def __init__(self, acceptance="accepted"):
        self.calls = []
        self.acceptance = acceptance

    def send(self, title, content):
        self.calls.append((title, content))
        return {"acceptance": self.acceptance}


def report(db, at, sources, *, enqueue=True):
    if not db.exists():
        initialize(db)
    incidents = [{
        "id": source, "source": source, "scope": "today", "category": "data",
        "severity": "error", "verification": "confirmed", "assets": ["QQQM"],
        "datasets": [source], "checks": [{
            "key": source, "dataset": source, "field": "value", "rule": "raw_catchup",
            "status": "action",
        }], "extent": 1, "summary": "数据未更新", "handling": "等待复核",
        "human_action": "持续失败时检查来源",
    } for source in sources]
    run = at.isoformat()
    value = {
        "run_id": run, "mode": "light", "finished_at": run,
        "daily_health": {
            "status": "issues" if sources else "normal", "incidents": incidents,
            "verified_keys": ["fred", "yahoo", "lixinger"],
            "events": [{"transition": "new", "incident": i} for i in incidents],
        },
    }
    with connection(db) as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO quality_reports VALUES (?,?,?,?,?,?)",
                     (run, "light", "2026-10-19", run, "fixture", json.dumps(value)))
        if enqueue:
            conn.execute("INSERT INTO quality_outbox(id,run_id,status,next_at) VALUES (?,?,'pending',?)",
                         (run, run, run))
    return value


def test_night_is_quiet_and_pending_is_not_lost(tmp_path):
    db = tmp_path / "runtime.sqlite"
    at = NOW.replace(hour=16)  # midnight in Beijing on the following date
    report(db, at, ["fred"])
    sender = Sender()
    assert dispatch_notifications(db, at, sender) == []
    assert not sender.calls
    assert len(dispatch_notifications(db, at + timedelta(hours=8), sender)) == 1


def test_new_reports_cannot_bypass_daily_cap_or_restart(tmp_path):
    db = tmp_path / "runtime.sqlite"
    sender = Sender()
    for hours, sources in [(0, ["fred"]), (2, ["fred", "yahoo"]), (4, ["fred", "yahoo", "lixinger"])]:
        at = NOW + timedelta(hours=hours)
        report(db, at, sources)
        dispatch_notifications(db, at, sender, limit=20)
    assert len(sender.calls) == 2
    restarted = Sender()
    assert dispatch_notifications(db, NOW + timedelta(hours=5), restarted) == []
    assert not restarted.calls
    # Next Beijing day at 08:00: the current pending state may use the new quota.
    assert len(dispatch_notifications(db, NOW + timedelta(hours=22), restarted)) == 1
    assert len(restarted.calls) == 1


def test_close_transitions_wait_and_backlog_uses_latest_state(tmp_path):
    db = tmp_path / "runtime.sqlite"
    sender = Sender()
    report(db, NOW, ["fred"])
    dispatch_notifications(db, NOW, sender)
    report(db, NOW + timedelta(minutes=2), ["fred", "yahoo"])
    assert dispatch_notifications(db, NOW + timedelta(minutes=2), sender) == []
    latest = report(db, NOW + timedelta(minutes=5), ["fred", "lixinger"], enqueue=False)
    dispatch_notifications(db, NOW + timedelta(hours=1), sender)
    assert len(sender.calls) == 2
    assert "lixinger" in sender.calls[-1][1]
    assert "yahoo" not in sender.calls[-1][1]
    assert latest["run_id"] in sender.calls[-1][1]
    assert dispatch_notifications(db, NOW + timedelta(hours=2), sender) == []


def test_unsent_transient_failure_does_not_send_stale_alert_or_recovery(tmp_path):
    db = tmp_path / "runtime.sqlite"
    report(db, NOW, ["fred"])
    report(db, NOW + timedelta(minutes=1), [], enqueue=False)
    sender = Sender()
    assert dispatch_notifications(db, NOW + timedelta(minutes=2), sender) == []
    assert not sender.calls


def test_ambiguous_outcomes_consume_budget_and_never_resend_same_snapshot(tmp_path):
    db = tmp_path / "runtime.sqlite"
    sender = Sender("unknown")
    report(db, NOW, ["fred"])
    dispatch_notifications(db, NOW, sender)
    # A new report with the same incident must not evade unknown-delivery dedup.
    report(db, NOW + timedelta(hours=1), ["fred"])
    assert dispatch_notifications(db, NOW + timedelta(hours=1), sender) == []
    report(db, NOW + timedelta(hours=2), ["fred", "yahoo"])
    dispatch_notifications(db, NOW + timedelta(hours=2), sender)
    report(db, NOW + timedelta(hours=3), ["fred", "yahoo", "lixinger"])
    assert dispatch_notifications(db, NOW + timedelta(hours=3), sender) == []
    assert len(sender.calls) == 2


def test_coalesced_digest_rejection_retries_even_if_latest_report_has_no_events(tmp_path):
    db = tmp_path / "runtime.sqlite"
    report(db, NOW, ["fred"])
    latest = report(db, NOW + timedelta(minutes=1), ["fred"], enqueue=False)
    with connection(db) as conn:
        latest["daily_health"]["events"] = []
        conn.execute("UPDATE quality_reports SET payload=? WHERE run_id=?",
                     (json.dumps(latest), latest["run_id"]))
    sender = Sender("rejected")
    assert dispatch_notifications(db, NOW + timedelta(minutes=2), sender)[0]["status"] == "failed"
    sender.acceptance = "accepted"
    assert dispatch_notifications(db, NOW + timedelta(minutes=3), sender)[0]["status"] == "accepted"
    assert len(sender.calls) == 2


def test_interrupted_claim_retains_snapshot_and_counts_as_possibly_sent(tmp_path):
    db = tmp_path / "runtime.sqlite"
    latest = report(db, NOW, ["fred"])
    receipt = {"acceptance": "unknown", "checked_at": NOW.isoformat(),
               "daily_health": latest["daily_health"]}
    with connection(db) as conn:
        conn.execute("UPDATE quality_outbox SET status='sending',attempts=1,receipt=?", (json.dumps(receipt),))
    sender = Sender()
    assert dispatch_notifications(db, NOW + timedelta(minutes=6), sender) == []
    with connection(db, readonly=True) as conn:
        row = conn.execute("SELECT status,receipt FROM quality_outbox").fetchone()
    assert row["status"] == "ambiguous"
    assert json.loads(row["receipt"])["daily_health"] == latest["daily_health"]
    assert not sender.calls


def test_concurrent_dispatch_cannot_send_while_another_claim_is_in_flight(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    db = tmp_path / "runtime.sqlite"
    report(db, NOW, ["fred"])
    claimed, release = Event(), Event()

    class BlockingSender(Sender):
        def send(self, title, content):
            claimed.set()
            assert release.wait(5)
            return super().send(title, content)

    sender = BlockingSender()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(dispatch_notifications, db, NOW, sender)
        try:
            assert claimed.wait(5)
            report(db, NOW + timedelta(seconds=1), ["fred", "yahoo"])
            other = Sender()
            assert dispatch_notifications(db, NOW + timedelta(seconds=1), other) == []
            assert not other.calls
        finally:
            release.set()
        assert len(future.result()) == 1
    assert len(sender.calls) == 1


def test_extra_freshness_field_is_silent_but_new_numeric_failure_is_not():
    from investment_assistant.quality_notification_policy import _same_impact

    before = {"datasets": ["fred"], "checks": [{"dataset": "fred", "rule": "raw_catchup"}], "extent": 1}
    after = deepcopy(before)
    after["checks"].append({"dataset": "fred", "rule": "display_eligibility"})
    after["extent"] = 2
    assert _same_impact(before, after)
    after["checks"].append({"dataset": "fred", "rule": "numeric_verification"})
    assert not _same_impact(before, after)


def test_partial_source_recheck_does_not_drop_unverified_failed_fields():
    from investment_assistant.daily_health import daily_events

    def summary(states):
        incidents = []
        for category, status in [("data", "action"), ("inspection", "unknown")]:
            checks = [{"key": key, "dataset": key, "field": "value", "rule": "raw_catchup"}
                      for key, state in states.items() if state == status]
            if checks:
                incidents.append({
                    "id": category, "source": "fred", "scope": "today", "category": category,
                    "checks": checks, "extent": len(checks), "assets": ["QQQM"],
                    "datasets": [c["dataset"] for c in checks], "repair_keys": [],
                    "severity": "error" if category == "data" else "unchecked",
                    "verification": "confirmed" if category == "data" else "incomplete",
                })
        return {"status": "issues", "incidents": incidents,
                "verified_keys": [key for key, state in states.items() if state == "pass"]}

    first = summary({"DGS2": "action", "DGS5": "action"})
    partial = summary({"DGS2": "action", "DGS5": "unknown"})
    daily_events(first, partial)
    known = next(i for i in partial["incidents"] if i["category"] == "data")
    assert {c["key"] for c in known["checks"]} == {"DGS2", "DGS5"}
    later = summary({"DGS2": "pass", "DGS5": "unknown"})
    assert not any(e["transition"] == "recovered" for e in daily_events(partial, later))
    stable = deepcopy(later)
    assert daily_events(later, stable) == []
