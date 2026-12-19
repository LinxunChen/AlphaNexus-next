"""The close of a scoring window must not end account processing or clear a real block."""
from datetime import datetime
import json

import pytest

from investment_assistant import observation_models as models, quality, quality_commands, x0599_runtime as runtime
from investment_assistant.storage import connection, initialize


def local(day, clock):
    return datetime.fromisoformat(f"2026-12-{day}T{clock}+08:00")


@pytest.fixture(params=[models.dividend_latest_model, models.gold_treasury_model])
def active(tmp_path, request):
    model = request.param
    db = tmp_path / "runtime.sqlite"
    path = tmp_path / "model.sqlite"
    initialize(db)
    initialize(path)
    with connection(db) as c:
        c.execute("CREATE TABLE observation_models(symbol TEXT PRIMARY KEY, path TEXT)")
        c.execute("INSERT INTO observation_models VALUES (?,?)", (model.SYMBOL, str(path)))
    with connection(path) as c:
        c.execute("CREATE TABLE model_activation(payload TEXT)")
        c.execute("INSERT INTO model_activation VALUES (?)", (json.dumps({"model_version": model.VERSION}),))
    return db, model, path


@pytest.mark.parametrize("automatic", [True, False])
@pytest.mark.parametrize("blocked", [True, False])
def test_closed_repair_does_not_rescore_or_spend_budget(active, monkeypatch, automatic, blocked):
    from investment_assistant import notification_repair

    db, model, path = active
    now = local(16, "23:30:00")
    key = "model:" + model.SYMBOL
    directory = quality_commands._directory(db)
    directory.mkdir()
    cmd = dict(id="test", action="repair", keys=[key], state="queued", attempts=0,
               created_at=now.isoformat(), next_at=now.isoformat(), incident_id="gap")
    if automatic:
        cmd["automation"] = {"key_targets": {key: "2026-12-16"}}
    quality_commands._write(directory / "test.json", cmd)
    monkeypatch.setattr(notification_repair, "validate_command", lambda *a: True)
    monkeypatch.setattr(notification_repair, "shared_budget_available", lambda *a, **kw: pytest.fail("late budget"))
    monkeypatch.setattr(runtime, "update_observation", lambda *a, **kw: pytest.fail("late update"))
    monkeypatch.setattr(models, "inputs_for_active_model", lambda *a, **kw: pytest.fail("late inputs"))
    def inspect(*a, **kw):
        assert key not in kw["reread_keys"]
        return dict(run_id="checked", execution_status="complete",
                    daily_health=dict(status="issues" if blocked else "normal",
                                      incidents=[dict(id="gap")] if blocked else [], waiting=[]))
    monkeypatch.setattr(quality, "run_quality", inspect)
    quality_commands.process_commands(db, object, None, None, None, now, pause=lambda _: None)
    result = quality_commands.command_status(db, now)["requests"][0]
    assert result["state"] == "finished"
    assert result["outcome"] == ("issues_remain" if blocked else "not_verified")
    assert result["sources"][0]["status"] == "window_closed"


@pytest.mark.parametrize("day,clock", [(16, "19:30:00"), (16, "20:07:44"), (16, "21:28:38"),
                                        (16, "23:30:22"), (17, "09:31:00"), (17, "16:59:59")])
def test_only_accounts_outside_the_scoring_window(active, monkeypatch, day, clock):
    from investment_assistant import observation_schedule as schedule

    db, model, path = active
    now = local(day, clock)
    source = object()
    called = []
    monkeypatch.setattr(runtime, "activation_valid", lambda conn: dict(model_version=model.VERSION))
    monkeypatch.setattr(runtime, "verify_retained", lambda conn: called.append("protected"))
    monkeypatch.setattr(runtime, "run_observation", lambda *a, **kw: pytest.fail("late scoring"))
    def accounts(*args, **kwargs):
        assert args == (path, source, model, now, True)
        called.append("accounts")
        return {"status": "already_recorded"}
    monkeypatch.setattr(runtime, "_advance_observation_accounts", accounts)
    result = schedule.run_observation(db, source, now, scheduled=True, symbol=model.SYMBOL)
    assert result["status"] == "already_attempted" and result["window_closed"]
    assert result["target"] == "2026-12-16"
    assert result["tracking"]["status"] == "already_recorded"
    assert called == ["protected", "accounts"]


def test_next_window_and_prior_routes_still_use_full_checks(active, monkeypatch):
    from investment_assistant import observation_schedule as schedule

    db, model, path = active
    monkeypatch.setattr(runtime, "run_observation", lambda *a, **kw: {"status": "missing", "reason": "real conflict"})
    for clock in ("17:00:00", "19:25:00", "19:29:59"):
        result = schedule.run_observation(db, object(), local(17, clock), symbol=model.SYMBOL)
        assert result["reason"] == "real conflict"
    old = models.gold_v18_model if model.SYMBOL == "518850" else models.dividend_quality_model
    with connection(path) as c:
        c.execute("INSERT INTO model_activation VALUES (?)", (json.dumps({"model_version": old.VERSION}),))
    assert schedule.run_observation(db, object(), local(16, "23:30:00"), symbol=model.SYMBOL)["reason"] == "real conflict"
