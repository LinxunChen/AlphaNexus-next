"""Service health may recover without inventing a fully scored run."""

import json
from datetime import datetime, timedelta

import pytest

from investment_assistant import factor_production, runtime, scoring_input_guard
from investment_assistant.asset_catalog import ASSETS
from investment_assistant.diagnostic_store import encode
from investment_assistant.pipeline import digest
from investment_assistant.score_admission import save_admission
from investment_assistant.scoring import SCORE_SCHEMA
from investment_assistant.storage import connection, initialize

DAY = "2026-12-11"
NOW = datetime.fromisoformat("2026-12-13T00:30:00+08:00")
STAMP = datetime.fromisoformat(DAY + "T17:00:00+08:00")
SYMBOLS = [a["symbol"] for a in ASSETS]


def sample(tmp_path, monkeypatch, symbol="159361", fault=None):
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    with connection(db) as conn:
        conn.executescript(SCORE_SCHEMA)
    route = dict(path=str(db), model_version="m", model_definition_id="definition")
    monkeypatch.setattr("investment_assistant.notification_store.model_routes", lambda _: {symbol: db})
    monkeypatch.setattr(factor_production, "_active_route", lambda *_: route)
    monkeypatch.setattr(scoring_input_guard, "quant_check", lambda *_: {"status": "passed"})
    record = dict(symbol=symbol, date=DAY, model_version="m", model_definition_id="definition")
    snapshot = dict(kind="current_capture", prices=[{"date": DAY, "close": 121.3}])
    proof = dict(
        candidate=record,
        consumer="量化评分",
        status="blocked",
        checked_at=STAMP.isoformat(),
        fields=[dict(field="close", qualified=False)],
        invalid=["close"],
        snapshot_sha256=digest(snapshot),
    )
    reason = "当期暂停出分：" + str(scoring_input_guard.InputQualificationError(proof))
    decision = save_admission(
        db,
        DAY,
        "m",
        STAMP,
        snapshot=snapshot,
        input_qualification=proof,
        reasons=[dict(reason=reason, rule="required_inputs")],
    )
    attempt = dict(symbol=symbol, target=DAY, model_version="m", status="missing", reason=reason, admission=decision)
    guard = dict(
        dataset="runtime",
        field="originals_accounts",
        rule="append_only",
        status="pass",
        evaluated_in_run=True,
        actual=dict(changed_or_removed={"score_records": []}),
    )
    if fault == "protection":
        guard.update(status="action")
    checks = [guard]
    if fault == "account_check":
        checks.append(dict(dataset=symbol + ":model", field="accounts", rule="current_accounts", status="action"))
    report = dict(
        run_id="report",
        execution_status="complete",
        daily_health=dict(targets={"CN": DAY, "US": DAY}),
        checks=checks,
        padding="x" * 20000,
    )
    with connection(db) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS quality_reports(run_id TEXT,finished_at TEXT,payload TEXT)")
        conn.execute(
            "INSERT INTO quality_reports(run_id,finished_at,payload) VALUES(?,?,?)",
            ("report", (NOW - timedelta(minutes=5)).isoformat(), encode(conn, json.dumps(report))),
        )
        conn.execute(
            "INSERT INTO score_attempts(target,attempted_at,status,reason,payload) VALUES(?,?,?,?,?)",
            (DAY, STAMP.isoformat(), "missing", reason, json.dumps(attempt)),
        )
    tick = runtime.start_tick(db, NOW - timedelta(seconds=10), scheduled=True)
    legs = {
        s: dict(status="already_attempted", target=DAY, tracking=dict(status="already_recorded", tracking_id=s))
        for s in SYMBOLS
    }
    legs[symbol].update(status="missing", reason="本交易日有限重试等待或已耗尽")
    payload = legs.pop("QQQM")
    payload.update(daily_status="complete", dashboard={"status": "complete"}, quality=[], padding="a" * 20000, **legs)
    if symbol == "QQQM":
        payload.update(
            status="already_attempted", score={"status": "missing"}, daily_status="failed", daily_reason=reason
        )
    if fault == "account":
        payload["518850"]["tracking"]["status"] = "failed"
    if fault == "dashboard":
        payload["dashboard"]["status"] = "failed"
    if fault == "inspection":
        payload["quality"] = [{"execution_status": "partial"}]
    if fault == "transport":
        payload[symbol]["source_failure"] = {"classification": "transport"}
    if fault == "other":
        payload["159209"]["status"] = "missing"
    if fault == "target":
        payload[symbol]["target"] = "2026-12-10"
    if fault == "model":
        route["model_version"] = "another"
    if fault == "primary":
        payload.update(status="failed", daily_status="failed")
    runtime.finish_tick(db, tick, NOW, payload)
    return db


def read(db, now=NOW, full=False):
    with connection(db, readonly=True) as conn:
        return runtime.read_runtime(conn, now, include_payloads=full)


@pytest.mark.parametrize("symbol", SYMBOLS)
def test_closed_gap_only_changes_live_health(tmp_path, monkeypatch, symbol):
    db = sample(tmp_path, monkeypatch, symbol)
    for full in (False, True):
        state = read(db, full=full)
        assert state["status"] == state["health_status"] == "normal"
        assert state["reviewed_gaps"][0]["symbol"] == symbol
        assert state["last_complete"] is None
        assert state["last_finished"]["status"] == state["history"][0]["status"] == "degraded"
        if full:
            assert state["latest"]["payload"]["runtime_status"] == "degraded"
        else:
            assert state["latest"]["payload"] is None
    with connection(db) as c:
        c.execute("UPDATE score_qualification_snapshots SET payload='{}'")
    assert read(db)["status"] == "degraded"


@pytest.mark.parametrize(
    "fault",
    [
        "account",
        "account_check",
        "protection",
        "dashboard",
        "inspection",
        "transport",
        "other",
        "target",
        "model",
        "primary",
    ],
)
def test_unrelated_failures_never_inherit_clearance(tmp_path, monkeypatch, fault):
    db = sample(tmp_path, monkeypatch, fault=fault)
    expected = "abnormal" if fault in ("account", "account_check", "protection") else "degraded"
    state = read(db)
    assert state["status"] == state["health_status"] == expected
    assert not state["reviewed_gaps"]


def test_weekend_clearance_expires_and_never_hides_an_outage(tmp_path, monkeypatch):
    db = sample(tmp_path, monkeypatch)
    stale = read(db, NOW + timedelta(minutes=11))
    assert stale["status"] == "overdue" and stale["health_status"] == "abnormal"
    runtime.start_tick(db, NOW + timedelta(seconds=1), scheduled=True)
    active = read(db, NOW + timedelta(seconds=2))
    assert active["status"] == "running" and active["health_status"] == "normal"
    monday = NOW + timedelta(days=1, hours=20)
    runtime.start_tick(db, monday, scheduled=True)
    assert not read(db, monday)["reviewed_gaps"]


def test_new_attempt_and_changed_qualification_reopen_without_rewriting_run(tmp_path, monkeypatch):
    db = sample(tmp_path, monkeypatch)
    assert read(db)["health_status"] == "normal"
    with monkeypatch.context() as change:
        change.setattr(scoring_input_guard, "quant_check", lambda *_: {"status": "blocked"})
        assert read(db)["status"] == "degraded"
    with connection(db) as c:
        c.execute(
            "INSERT INTO score_attempts(target,attempted_at,status,reason,payload) VALUES(?,?,?,?,?)",
            (DAY, (NOW + timedelta(seconds=1)).isoformat(), "missing", "transport", "{}"),
        )
    assert read(db, NOW + timedelta(seconds=2))["status"] == "degraded"
    assert read(db, NOW)["status"] == "normal"


def test_running_worker_does_not_clear_prior_failure_or_claim_a_stale_check(tmp_path, monkeypatch):
    db = sample(tmp_path, monkeypatch, fault="account")
    runtime.start_tick(db, NOW + timedelta(seconds=1), scheduled=True)
    active = read(db, NOW + timedelta(seconds=2))
    assert active["status"] == "running" and active["health_status"] == "abnormal"
    with connection(db) as c:
        c.execute(
            "UPDATE runtime_ticks SET started_at=? WHERE status=?",
            ((NOW + timedelta(minutes=11)).isoformat(), "running"),
        )
    late = read(db, NOW + timedelta(minutes=12))
    assert late["status"] == "running" and late["health_status"] == "unverified"
    assert not late["reviewed_gaps"]


def test_complete_cycle_and_selected_history_keep_their_own_status(tmp_path, monkeypatch):
    db = sample(tmp_path, monkeypatch)
    original = read(db, full=True)["latest"]
    tick = runtime.start_tick(db, NOW + timedelta(seconds=1), scheduled=True)
    payload = original["payload"]
    payload["159361"]["status"] = "complete"
    runtime.finish_tick(db, tick, NOW + timedelta(seconds=2), payload)
    current = read(db, NOW + timedelta(seconds=3))
    assert current["status"] == "complete" and current["health_status"] == "normal"
    assert current["last_complete"]["id"] == tick and not current["reviewed_gaps"]
    assert current["history"][1]["status"] == "degraded"


def test_unverifiable_guard_cannot_clear_a_gap(tmp_path, monkeypatch):
    db = sample(tmp_path, monkeypatch)
    with connection(db) as c:
        c.execute("DELETE FROM quality_reports")
    assert read(db)["health_status"] == "degraded"


def test_current_day_cannot_reuse_a_later_qualification(tmp_path, monkeypatch):
    db = sample(tmp_path, monkeypatch)
    friday = STAMP + timedelta(hours=2)
    with connection(db) as c:
        c.execute(
            "UPDATE runtime_ticks SET started_at=?,finished_at=?",
            ((friday - timedelta(seconds=1)).isoformat(), friday.isoformat()),
        )
        c.execute("UPDATE quality_reports SET finished_at=?", (friday.isoformat(),))
    assert read(db, friday)["status"] == "degraded"


def test_archive_label_does_not_inherit_live_clearance():
    from investment_assistant.quality_presentation import _runtime_note

    assert _runtime_note({"status": "degraded"}) == "运行有缺口"
    assert _runtime_note({"status": "normal", "health_status": "normal"}) == "后台正常"
    assert _runtime_note({"status": "running", "health_status": "degraded"}) == "后台降级"
    assert "后台异常" in _runtime_note({"status": "overdue", "health_status": "abnormal"})
