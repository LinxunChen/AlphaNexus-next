from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant import ai_model_packet
from investment_assistant import ai_observation_model as model
from investment_assistant import ai_observation_store as store
from investment_assistant.pipeline import digest
from investment_assistant.storage import initialize


def observation():
    return {
        "symbol": "159361",
        "session": "2026-12-11",
        "as_of": "2026-12-11T10:00:00+00:00",
        "quote": {
            "close": 1.1,
            "date": "2026-12-11",
            "previous_change_percent": 1.5,
            "previous_change_date": "2026-12-10",
            "previous_change_source": "source",
        },
        "metrics": [
            {
                "group": "technical",
                "key": "drawdown_previous",
                "value": None,
                "status": "missing",
                "peak_date": "2026-01-01",
                "trough_date": "2026-02-01",
                "recovery_date": "2026-03-01",
            },
            {
                "group": "valuation",
                "key": "a500_pb",
                "date": "2026-12-11",
                "status": "missing",
                "value": None,
                "samples": 999,
                "publication_lag_sessions": 1,
                "freshness": {"lag": 0, "publication_state": "current"},
                "other_window": {"years": 5, "value": 73.2, "unit": "%"},
                "percentile": {"years": 10, "value": 18.2, "unit": "%"},
            },
        ],
    }


def proof(snapshot):
    return dict(
        status="passed",
        missing_required=[],
        snapshot_sha256=digest(snapshot),
        used=["a500_pb.display_p5", "quote.close"],
    )


def test_wire_packet_contains_only_selected_field_and_its_own_context():
    raw = observation()
    original = deepcopy(raw)
    packet = ai_model_packet.build(raw, proof(raw))
    assert raw == original
    assert packet["quote"] == {"close": 1.1, "date": "2026-12-11"}
    assert packet["metrics"] == [
        {
            "group": "valuation",
            "key": "a500_pb",
            "date": "2026-12-11",
            "other_window": {"years": 5, "value": 73.2, "unit": "%"},
        }
    ]
    assert model.DashboardAIObservation(skill_text="test").packet(packet) == packet
    saved = ai_model_packet.receipt(packet)
    assert ai_model_packet.verify(raw, proof(raw), saved) == packet
    altered = {**packet, "metrics": raw["metrics"]}
    with pytest.raises(ValueError, match="发送包"):
        ai_model_packet.verify(raw, proof(raw), ai_model_packet.receipt(altered))
    with pytest.raises(ValueError, match="准入清单"):
        ai_model_packet.build(raw, {**proof(raw), "used": ["missing.value", "quote.close"]})


def test_omitted_gold_ecb_is_audited_locally_and_never_enters_model_or_schema():
    from investment_assistant import gold_ai_dollar

    raw = observation() | {"symbol": "518850", "metrics": [gold_ai_dollar.metric(None)]}
    qualification = proof(raw) | {"used": ["quote.close"]}
    packet = ai_model_packet.build(raw, qualification)
    assert packet["metrics"] == []
    assert model.DashboardAIObservation(skill_text="test").packet(packet) == packet
    schema = model._gold_response_schema(packet, [])
    refs = schema["properties"]["judgment"]["anyOf"][0]["properties"]["evidence_ids"]
    assert refs["maxItems"] == 0
    blank = {"score": None, "reason": "依据不足", "watch": "等待合格指标", "evidence_ids": []}
    assert model.validate_judgment(blank, packet) == blank
    with pytest.raises(ValueError):
        model.validate_judgment(dict(blank, evidence_ids=[gold_ai_dollar.FIELD]), packet)
    with pytest.raises(ValueError):
        model.validate_judgment(dict(blank, score=5), packet)
    with pytest.raises(ValueError, match="ECB"):
        model._blind_packet(packet)  # Historic gold snapshots still require their local decision.


def test_saving_needs_the_same_lease_and_a_durably_bound_packet(tmp_path, monkeypatch):
    from investment_assistant import scoring_input_guard

    primary = tmp_path / "primary.sqlite"
    initialize(primary)
    now = datetime(2026, 12, 11, 10, tzinfo=UTC)
    raw = observation()
    qualified = proof(raw)
    monkeypatch.setattr(scoring_input_guard, "require_ai", lambda *args: qualified)
    store.enqueue(primary, "159361", "2026-12-11", raw, {"input_qualification": qualified}, now)
    old = store.claim_next(primary, now)
    packet = ai_model_packet.build(raw, qualified)
    result = dict(score=None, reason="依据不足", watch="等待证据", evidence_ids=["a500_pb"])
    # A fabricated in-memory receipt cannot stand in for the one attached before sending.
    forged = {**old, "metadata": {**old["metadata"], "model_input": ai_model_packet.receipt(packet)}}
    assert not store.finish(primary, forged, result, now)
    stale = {**old, "metadata": dict(old["metadata"])}
    assert store.bind_model_input(primary, old, packet, now)
    assert not store.bind_model_input(primary, stale, {**packet, "metrics": []}, now)
    later = now + timedelta(seconds=store.LEASE_SECONDS + 1)
    current = store.claim_next(primary, later)
    assert not store.bind_model_input(primary, old, packet, later)
    with pytest.raises(ValueError, match="重试"):
        store.bind_model_input(primary, current, {**packet, "metrics": []}, later)
    assert store.bind_model_input(primary, current, packet, later)
    assert store.finish(primary, current, result, later)
