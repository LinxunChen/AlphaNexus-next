from datetime import datetime
import json
import sqlite3

import pytest

from investment_assistant import gold_treasury_consent as consent
from investment_assistant import gold_treasury_model as model
from investment_assistant import gold_v18_model as old
from investment_assistant import observation_models as router
from investment_assistant.pipeline import digest


def test_frozen_treasury_state_and_incumbent_do_not_alias():
    assert digest(model.definition()) == "bf043e8b77014ea7ee71c4986ffdb8f1c793d763cdc02c2c6ebc8011884b5cfe"
    state = model.bundle()
    assert len(state["historical_scores"]) == 1463
    assert list(state["extension"]) == ["2026-12-15"]
    assert model.frames({"prices": [{"date": state["through"]}]}).shape == (1463, 1)
    assert model.frames({"prices": [{"date": "2026-12-15"}]}).shape == (1464, 1)
    for key in ("native_origins", "proxy_origins"):
        assert state[key].keys() == old.bundle()[key].keys()
        assert state[key] != old.bundle()[key]
    assert state["algorithm"]["parameters"] == old.bundle()["algorithm"]["parameters"]
    assert router.model_for_version(model.VERSION) is model
    assert router.model_for_version(old.VERSION) is old
    assert router.score_identity(model)["formal_promotion"]
    with pytest.raises(ValueError):
        model._load(model.STATE.read_bytes() + b"extra")


def test_candidate_timing_is_not_inherited_from_fred():
    for name in model.rates.FIELDS:
        data = dict(object=name, observation_date="2026-12-14")
        usage = model.raw_usage(data, "2026-12-15")
        assert usage["lag_sessions"] == int(name == "ECB_FIXED6_CHANGE")
        assert usage["source_date"] == "2026-12-14"


@pytest.mark.parametrize("at", ["16:59:59", "19:30:01"])
def test_candidate_closed_clock_rejects_before_lookup(tmp_path, at):
    date = "2026-12-15"
    base = dict(requested_target=date, prices=[{"date": date}], series={"cash": {}}, kind="current_capture")
    with pytest.raises(ValueError, match="时段"):
        model.attach(base, tmp_path / "unavailable", datetime.fromisoformat(date + "T" + at + "+08:00"))


def test_live_cannot_override_the_score_clock():
    at = datetime.fromisoformat("2026-12-15T18:30:00+08:00")
    snap = dict(
        requested_target="2026-12-15",
        series=dict.fromkeys(["cash", *model.rates.FIELDS]),
        kind="current_capture",
        collected_at=at.isoformat(),
        quality_decision=at.isoformat(),
    )
    with pytest.raises(ValueError, match="覆盖"):
        model.validate_snapshot(snap, "2026-12-15", at)


def test_missing_real_month_end_never_reconstructed(monkeypatch, tmp_path):
    file = tmp_path / "monthly.sqlite"
    from investment_assistant.storage import initialize

    initialize(file, symbol="518850")
    with sqlite3.connect(file) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS score_records(payload,record_kind,model_version,date,snapshot_id)")
        conn.execute("CREATE TABLE IF NOT EXISTS score_snapshots(id,payload)")
        conn.execute("CREATE TABLE model_activation(payload)")
        row = dict(model_version=model.VERSION, model_definition_id=digest(model.definition()),
                   formal_promotion=True, promotion_report_id="controlled")
        conn.execute("INSERT INTO model_activation VALUES (?)", (json.dumps(row),))
    monkeypatch.setattr("investment_assistant.x0599_runtime.model_path", lambda *a: file)
    assert model._origins(file, "2026-12-31", "2026-12-31T15:30:00+08:00") == {}
    with pytest.raises(ValueError, match="月末"):
        model._origins(file, "2027-01-04", "2027-01-04T15:30:00+08:00")


def test_no_blanket_approval_for_other_studies():
    raw = dict(passed=False, reasons=["under review"])
    assert consent.replacement({}, raw) is raw
    for version in (model.VERSION, old.VERSION):
        with pytest.raises(ValueError, match="专项批准"):
            consent.review(dict(asset=model.SYMBOL, model_version=version, exception_review={"sha256": consent.SCOPE}))
