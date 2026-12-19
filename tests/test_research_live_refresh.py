"""Weekly research must not mistake an unreleased model or a late recheck for a new signal."""

import copy
import json
import sqlite3
from datetime import datetime

import pytest

from investment_assistant import research_cycle as cycle
from investment_assistant import research_ledger as ledger
from investment_assistant import research_recovery as recovery
from investment_assistant import score_admission as admission
from investment_assistant.pipeline import digest


def test_schedule_change_keeps_historical_clock():
    assert ledger.scheduled_at("2026-12-09").strftime("%H:%M") == "10:30"
    assert ledger.scheduled_at("2026-12-16").strftime("%H:%M") == "21:30"
    assert ledger.scheduled_at("2027-01-06").hour == 21


def test_unverified_supplement_never_passes(tmp_path):
    now = datetime(2026, 12, 16, 21, 30, tzinfo=ledger.LOCAL)
    result = dict(
        week="2026-12-15",
        review="started",
        delivery="partial",
        errors=[],
        summaries=[dict(receipt_sha256="not-present")],
    )
    assert recovery.recover(tmp_path / "db", result, result["week"], now) is None
    assert not cycle.full_receipts(result, result["week"])


def test_different_route_before_registration_spends_nothing(monkeypatch):
    ex = cycle.experiments
    reg = dict(asset="QQQM", identity={"model_version": "live", "model_definition_id": "abc"})
    monkeypatch.setattr(ex, "registration", lambda *a, **k: reg)
    monkeypatch.setattr(ex, "_active_route", lambda *a: dict(reg["identity"], model_definition_id="different"))
    with pytest.raises(ValueError, match="切换"):
        ex.run(None, None, None, None, {})


def _receipt(late):
    date = "2026-12-14"
    when = "2026-12-15T10:01:00+08:00" if late else "2026-12-15T09:00:00+08:00"
    candidate = dict(
        symbol="QQQM",
        record_kind="original",
        date=date,
        model_version="v",
        model_definition_id="d",
        factors=[dict(name="rate", value=1)],
    )
    if not late:
        candidate.update(record_id="r")
    proof = dict(
        status="blocked" if late else "passed",
        candidate=candidate,
        unverified=[],
        decision_at=when,
        fields=[dict(field="rate", qualified=True, period=date, value=1, collected_at=when)],
        invalid=["rate"] if late else [],
        snapshot_sha256="f",
    )
    return dict(
        input_qualification=proof,
        target=date,
        model_version="v",
        status=proof["status"],
        snapshot_id="f",
        reasons=[dict(rule="required_inputs")] if late else [],
        record_id=None if late else "r",
        checked_at=when,
    )


@pytest.mark.parametrize(
    "change", ["none", "period", "value", "factor", "qualified", "identity", "conflict", "on_time", "missing"]
)
def test_late_checks_do_not_override_real_failures(change):
    old, late = _receipt(False), _receipt(True)
    proof = late["input_qualification"]
    if change in ("period", "value", "qualified"):
        proof["fields"][0][change] = False
    if change == "factor":
        proof["candidate"]["factors"][0]["value"] = 2
    if change == "identity":
        proof["candidate"]["model_definition_id"] = "new"
    if change == "conflict":
        late["reasons"].append({"rule": "conflicting_values"})
    if change == "on_time":
        proof["decision_at"] = old["checked_at"]
    if change == "missing":
        proof["fields"] = []
    with sqlite3.connect(":memory:") as c:
        c.execute("create table score_admissions(target text,payload text)")
        for item in [old, copy.deepcopy(_receipt(True)), late]:
            c.execute(
                "insert into score_admissions values (?,?)", (item["target"], json.dumps(dict(item, id=digest(item))))
            )
        current = admission.read_admission(c, old["target"], "v")
        assert (current["status"] == "passed") is (change == "none")


def test_candidate_validator_may_change_but_not_registered_terms(monkeypatch):
    from investment_assistant import research_factors as f
    from investment_assistant import source_admission

    old = dict(rule={"period": "2026-12-31"}, implementations={"capture": "old"})
    version = dict(id="v0", effective_from="2026-12-10")
    current = dict(id="v1", effective_from="2026-12-11")
    monkeypatch.setattr(f.cat, "releases", lambda: [version, current])
    monkeypatch.setattr(f.cat, "_part", lambda v, n: {"id": old})
    monkeypatch.setattr(source_admission, "implementation_hash", lambda ref: "new")
    plan = dict(old, implementations={"capture": "new", "extra": "new"})

    def check(value):
        return f.revalidate_implementation("id", f.cat.fingerprint(old), value, current)

    assert check(plan) == "v0"
    for invalid in [
        dict(plan, rule={"period": "2027-03-31"}),
        dict(plan, implementations={"other": "new"}),
        dict(plan, implementations={"capture": "mismatch"}),
    ]:
        with pytest.raises(ValueError):
            check(invalid)


def test_natural_acceptance_requires_accepted_original_and_exact_timely_supplement(monkeypatch, tmp_path):
    import runpy
    from pathlib import Path

    verify = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/check_research_acceptance.py"))[
        "verified_handoff"
    ]
    week = "2026-12-15"
    at = datetime(2026, 12, 16, 21, 30, tzinfo=ledger.LOCAL)
    report = dict(
        week=week,
        delivery="partial",
        review="started",
        errors=[],
        summaries=[dict(state="accepted", receipt_sha256="r")],
    )
    extra = dict(week=week, original="r", checked_at=at.isoformat())
    frozen = dict(verified=True, receipts=["r"], supplement=cycle.fingerprint(extra))

    def accept(db, summary, now, *, seal):
        assert not seal and now == at
        return extra

    monkeypatch.setattr(recovery, "accept", accept)
    assert verify(tmp_path, report, week, frozen, at)
    for change in [dict(supplement=None), dict(receipts=["z"]), dict(supplement="other"), dict(verified=False)]:
        assert not verify(tmp_path, report, week, dict(frozen, **change), at)
    assert not verify(tmp_path, dict(report, errors=["bad"]), week, frozen, at)
    report["summaries"][0]["state"] = "pending"
    assert not verify(tmp_path, report, week, frozen, at)


@pytest.mark.parametrize("conflicting", [False, True])
def test_qqqm_public_view_and_schedule_use_effective_admission(conflicting, monkeypatch):
    from investment_assistant import scoring, us_core_schedule

    saved = {"records": [], "attempts": []}
    old, late = _receipt(False), _receipt(True)
    if conflicting:
        late["input_qualification"]["fields"][0]["value"] = 3
    now = datetime.fromisoformat(late["checked_at"])
    day = old["target"]
    rec = dict(old["input_qualification"]["candidate"], input_snapshot_id="f", score=5)
    saved["records"].append(dict(**rec, observed_at=old["checked_at"], payload=rec))
    monkeypatch.setattr(scoring, "summary", lambda *_: "")
    monkeypatch.setattr(scoring, "change_explanation", lambda *_: dict(status="unavailable", reason=""))
    with sqlite3.connect(":memory:") as c:
        c.execute("create table score_admissions(target text,payload text)")
        c.execute("create table score_records(id,snapshot_id,symbol,date,model_version,record_kind)")
        c.execute("insert into score_records values('r','f','QQQM',?,'v','original')", (day,))
        for item in [old, _receipt(True), late]:
            checked = dict(item, id=digest(item))
            c.execute("insert into score_admissions values (?,?)", (day, json.dumps(checked)))
            saved["attempts"].append(
                dict(
                    target=day,
                    attempted_at=item["checked_at"],
                    payload=dict(admission=checked),
                    status="complete" if item is old else "blocked",
                    reason=None,
                )
            )
        view = scoring.public_score(saved, "QQQM", day, now)
        assert (view["status"] == "current") is (not conflicting)
        assert us_core_schedule.current_original(c, "QQQM", day) is (not conflicting)


def test_historical_pauses_bind_omitted_metadata_to_the_original_ecb_receipt(monkeypatch):
    from investment_assistant import factor_production as fp, gold_ai_dollar as gold

    frozen = "2026-12-09T10:00:00+00:00"
    queued = "2026-12-09T10:00:47+00:00"
    receipt = dict(
        frozen_at=frozen,
        outcome="used",
        value=0.01,
        source="ecb",
        source_version="v",
        revision="original",
        observation_date="2026-12-08",
        start_date="2026-09-07",
        collected_at="2026-12-09T00:00:00+00:00",
    )
    monkeypatch.setattr(gold, "load_decision", lambda *args: receipt)
    metadata = dict(factor_inputs={gold.FIELD: dict(receipt, frozen_at=queued)})
    projected = dict(symbol="518850", session="2026-12-09", as_of=frozen, metrics=[gold.metric(None)])
    historical = dict(projected, metrics=[dict(gold.metric(receipt), value=None, status="missing")])
    checked = dict(status="blocked", catalog_version="2026-12-08.gold-ice-ai-retired", used=[])

    def replay(original=historical, meta=metadata, proof=checked):
        return fp._historical_pause(None, original, meta, projected, proof, queued)

    assert replay() == (historical, dict(checked, snapshot_sha256=digest(historical)))
    for change in (dict(revision="other"), dict(date="2026-12-09"), dict(value=1)):
        assert replay(dict(historical, metrics=[dict(historical["metrics"][0], **change)]))[0] == projected
    assert replay(meta={})[0] == projected
    assert replay(proof=dict(checked, status="passed"))[0] == projected
    assert replay(proof=dict(checked, catalog_version="another"))[0] == projected


def test_historical_calculation_checks_wrapper_and_entire_registered_pair(monkeypatch):
    from investment_assistant import factor_catalog_values as rules, source_admission as origin

    name = "gold_ai_treasury_regular_v1"
    entry = "factor_catalog_values.py:read_ai_fields"
    original = {entry: "reader", "formula": "old"}
    current = {entry: "wrapper", "formula": "new"}
    pair = [rules.catalog.fingerprint(original), rules.catalog.fingerprint(dict(original, formula="new"))]
    latest = dict(id="latest", files={"calculation_replay_compatibility": True})
    then = dict(id="old")
    monkeypatch.setattr(rules.catalog, "releases", lambda: [then, latest])
    monkeypatch.setattr(
        rules.catalog,
        "_part",
        lambda rel, key: {name: current if rel is latest else original}
        if key == "calculations"
        else {"families": {name: [pair]}},
    )
    code = dict(current, **{"factor_catalog_regular.py:read_ai_fields": "reader"})
    monkeypatch.setattr(origin, "implementation_hash", code.__getitem__)
    assert rules._verify_calculation(then, name) == pair[0]
    for key in code:
        before = code[key]
        code[key] = "tampered"
        with pytest.raises(rules.WitnessError):
            rules._verify_calculation(then, name)
        code[key] = before
