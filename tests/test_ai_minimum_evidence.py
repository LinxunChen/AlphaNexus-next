"""Evidence selection, fallback cutoffs and replay of old judgments (no model calls)."""
import json
from copy import deepcopy
from datetime import datetime, timedelta

import pytest

from investment_assistant import ai_evidence as evidence
from investment_assistant import ai_observation as service
from investment_assistant import ai_observation_store as jobs
from investment_assistant import factor_ai_shadow as shadow
from investment_assistant import scoring_input_guard as guard
from investment_assistant.ai_input_coverage import pending_qualifications
from investment_assistant.ai_observation_model import _metric
from investment_assistant.ai_score_brief import required_input_detail
from investment_assistant.factor_catalog import eligible_fields, fingerprint, load_catalog
from investment_assistant.market_notifications import score_deadline
from investment_assistant.pipeline import digest

AT = datetime.fromisoformat("2026-12-16T15:00:00+08:00")
DAY = "2026-12-16"
COUNTS = {"QQQM": 14, "BRK-B": 6, "159361": 7, "159209": 7, "563020": 9, "518850": 5}


def test_input_list_pins_each_source_without_feeding_the_catalog():
    policy = shadow._policy_at(AT)
    assert policy["version"] == evidence.VERSION
    assert not pending_qualifications(AT)
    assert {s: len(rules) for s, rules in policy["assets"].items()} == COUNTS
    catalog = load_catalog(AT)
    for symbol, rules in policy["assets"].items():
        grants = {q["key"]: q for q in eligible_fields(AT, symbol, "AI评分")}
        assert len(grants) > len(rules)
        for rule in rules:
            grant = grants[rule["qualification_id"]]
            assert all(rule[k] == grant[k] for k in ("field", "source", "source_version", "unit"))
            assert rule["role"] == grant["availability_policy"]["role"]
            linked = [item["id"] for item in catalog["levels"]["L2"] for variant in item["variants"]
                      if variant.get("qualification_id") == grant["key"]]
            assert linked == [grant["record_id"]]
            assert linked[0] in catalog["taxonomy"]["assignments"]
            if (symbol, rule["field"]) in {("BRK-B", "quote.close"), ("563020", "h30269_dy.value")}:
                assert catalog["links"][linked[0]]
    old = shadow._policy_at(AT - timedelta(days=1))
    assert "minimum_evidence" not in old and sum(map(len, old["assets"].values())) == 37
    broken = deepcopy(policy)
    broken["minimum_evidence"]["QQQM"]["fallback"].remove("quote.close")
    with pytest.raises(ValueError):
        evidence.validate(broken)


def choose(symbol, remove=(), *, inconsistent=None):
    policy = shadow._policy_at(AT)
    spec = policy["minimum_evidence"][symbol]
    fields = {r["field"]: dict(revision="1", observation_date=DAY, source="s", source_version="v")
              for r in policy["assets"][symbol] if r["field"] not in remove}
    proofs = {f: dict(publication_id=f.partition(".")[0]) for f in fields}
    if inconsistent:
        proofs[inconsistent]["publication_id"] = "other"
    route, missing = evidence.select(spec, fields, proofs, {})
    return route, missing, fields


@pytest.mark.parametrize("symbol", COUNTS)
def test_each_missing_field_changes_only_the_expected_route(symbol):
    spec = shadow._policy_at(AT)["minimum_evidence"][symbol]
    route, missing, fields = choose(symbol)
    assert route == "primary" and not missing and len(fields) == COUNTS[symbol]
    for key in fields:
        result, missing, kept = choose(symbol, {key})
        if key not in spec["primary"]:
            assert result == "primary" and not missing
        elif "fallback" in spec and key not in spec["fallback"]:
            assert result == "fallback" and not missing
        else:
            assert result == "insufficient" and key in missing
        assert key not in kept
    if "fallback" in spec:
        assert choose(symbol, {spec["primary"][-1], spec["fallback"][-1]})[0] == "insufficient"


def test_do_not_mix_observations_or_count_an_unpaired_number():
    route, _, kept = choose("QQQM", inconsistent="ndx_pe.display_p5")
    assert route == "fallback" and "ndx_pe.value" not in kept
    assert choose("BRK-B", inconsistent="brkb_pb.display_p5")[0] == "insufficient"
    assert choose("159209", {"932315_dy.display_p5"})[0] == "insufficient"
    assert choose("563020", inconsistent="h30269_dy.display_p10")[0] == "primary"
    assert choose("QQQM", {"VXNCLS.value"})[2].get("VXNCLS.display_p5") is None


@pytest.mark.parametrize(("market", "symbol", "time"), [("US", "QQQM", "08:50"), ("CN", "159361", "17:45")])
@pytest.mark.parametrize("next_route", ["primary", "fallback", "insufficient"])
def test_one_frozen_job_across_retries_and_cutoffs(tmp_path, monkeypatch, market, symbol, time, next_route):
    primary = tmp_path / "isolated.sqlite"
    prepare = evidence.preparation_time(market, DAY)
    deadline = score_deadline(market, DAY)
    assert prepare.strftime("%H:%M") == time
    assert deadline.strftime("%H:%M") == ("09:30" if market == "US" else "19:30")
    current = "fallback"
    checks = []

    class Identity:
        model, effort, skill_version, skill_text = "test", "test", "v", "X"

    def reader(db, at, sym):
        checks.append(at)
        return dict(symbol=sym, market_timing=dict(expected_session=DAY), data_status="current",
                    quote=dict(date=DAY, close=1), dashboard=[], technical=[])

    def qualify(db, snapshot):
        ok = current != "insufficient"
        return snapshot, dict(status="passed" if ok else "blocked", selection=current, omitted={},
                              input_contract=evidence.VERSION, rules_sha256="rules",
                              missing_required=[] if ok else ["quote.close"])

    monkeypatch.setattr(guard, "qualify_ai", qualify)

    def capture(at):
        service.capture_sessions(primary, at, reader=reader, model_factory=Identity, only_symbol=symbol)

    capture(prepare - timedelta(minutes=30))
    assert not jobs.has_session(primary, symbol, DAY)
    current = next_route
    freeze = prepare - timedelta(seconds=1) if current == "primary" else prepare
    capture(freeze)
    assert jobs.has_session(primary, symbol, DAY) == (current != "insufficient")
    capture(deadline + timedelta(seconds=1))
    capture(deadline + timedelta(minutes=2))
    with jobs._db(primary) as db:
        rows = db.execute("select state,metadata,attempts from judgments").fetchall()
        first = db.execute("select payload from input_qualification_checks order by rowid limit 1").fetchone()
    assert "备用数据" in required_input_detail(json.loads(first[0])["proof"])
    assert len(rows) == 1 and rows[0]["attempts"] == 0
    assert rows[0]["state"] == ("failed" if current == "insufficient" else "pending")
    assert json.loads(rows[0]["metadata"])["input_qualification"]["selection"] == current
    assert max(checks) == (deadline if current == "insufficient" else freeze)


def test_change_calculation_and_interval_are_preserved():
    change = dict(value=-3, status="available", unit="bp", start_date="2026-11-16", end_date=DAY, method="20期")
    item = dict(date=DAY, status="current", changes={"20": change}, value=2, unit="%")
    row = _metric("T10YIE", "通胀预期", "macro", "T10YIE", item, DAY, AT)
    assert row["changes"]["20"] == change


def test_version_includes_new_policy_only_for_new_judgments():
    meta = dict(model="model", effort="effort", skill_version="skill")
    old = digest(["dashboard-ai-observation", "model", "effort", "skill", "USD", None])
    assert evidence.judgment_version(meta, "USD", None) == old
    proof = dict(input_contract=evidence.VERSION, rules_sha256=fingerprint(shadow._policy_at(AT)))
    meta["input_qualification"] = proof
    new = evidence.judgment_version(meta, "USD", None)
    proof["rules_sha256"] = "different"
    assert old != new != evidence.judgment_version(meta, "USD", None)
