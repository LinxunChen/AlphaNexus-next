import json
import sqlite3
from copy import deepcopy

import pytest

from investment_assistant import factor_catalog as catalog
from investment_assistant.factor_weekly_qualifications import audit_qualifications


@pytest.fixture
def audit(monkeypatch):
    version = {"id": "catalog-1"}
    rule = dict(key="q", asset="159209", use="量化评分", field="index_total", source_version="v1", record_id="field")
    variant = dict(field=rule["field"], qualification_id="q", version="v1", uses=rule["use"])
    entry = dict(id="field", assets=["159209"], variants=[variant], uses=[rule["use"]])
    monkeypatch.setattr(catalog, "releases", lambda: [version])
    parts = {"catalog": {"levels": {"L2": [entry]}}, "qualifications": [rule]}
    monkeypatch.setattr(catalog, "_part", lambda release, name: parts[name])
    day = "2026-12-09"
    cutoff = day + "T18:00:00+08:00"
    deadlines = {rule["use"]: cutoff, "量化延时上限": day + "T20:00:00+08:00"}
    schedules = [{"session": day, "deadlines": deadlines}]
    frozen = {"releases": [{"id": version["id"], "sessions": {"159209": schedules}}]}
    dimensions = dict.fromkeys(catalog.DIMENSIONS, "passed")
    receipt = dict(session=day, cutoff=cutoff, collected_at=cutoff, status="passed", dimensions=dict(dimensions),
                   record_id="r", admission_id="a", snapshot_id="s", reason="按原件复算",
                   recomputed=dict(inputs_match=True, score_matches=True, factors_match=True))
    row = dict(id="catalog-1/q", status="passed", reason="各日全部通过", dimensions=dimensions,
               evidence={"sessions": [receipt]})
    return lambda: audit_qualifications(frozen, [row])[0], row, receipt, variant, schedules


def test_quant_replay_checks_consumed_values_even_when_result_matches(audit):
    run, row, day, _, _ = audit
    assert run() == row
    day["recomputed"]["inputs_match"] = False
    assert run()["status"] == "failed"
    assert run()["evidence"]["sessions"][0]["dimensions"]["reproducibility"] == "failed"
    del day["recomputed"]["inputs_match"]
    assert run()["status"] == "insufficient"


def test_account_for_every_due_date_and_retain_another_failure(audit):
    run, row, first, _, schedule = audit
    second = "2026-12-10"
    schedule.append(dict(session=second, deadlines={"量化评分": second + "T18:00:00+08:00"}))
    first["recomputed"]["score_matches"] = False
    out = run()
    assert out["status"] == "unchecked"
    assert [(r["session"], r["status"]) for r in out["evidence"]["sessions"]] == [
        ("2026-12-09", "failed"), ("2026-12-10", "unchecked")]
    del schedule[-1]
    row["evidence"]["sessions"].append(deepcopy(first))
    assert run()["status"] == "failed" and "重复" in run()["reason"]


def test_cutoff_and_scope_are_independently_bound(audit):
    run, _, day, variant, _ = audit
    day["collected_at"] = "2026-12-09T18:00:00.000001+08:00"
    assert run()["dimensions"]["timeliness"] == "failed"
    day["conditional_deadline"] = "2026-12-09T20:00:00+08:00"
    assert run()["status"] == "failed"
    day["conditional_receipt"] = {"batch_id": "original", "until": day["conditional_deadline"]}
    assert run()["status"] == "passed"
    variant["version"] = "other"
    assert run()["status"] == "failed" and "来源版本" in run()["reason"]


def test_failed_or_missing_dimension_cannot_be_aggregated_as_pass(audit):
    run, _, day, _, _ = audit
    del day["dimensions"]["accuracy"]
    assert run()["status"] == "insufficient"
    day.update(status="failed", reason="实际到达超时")
    day["dimensions"]["timeliness"] = "failed"
    assert run()["status"] == "failed" and "超时" in run()["reason"]


def test_futu_clock_classification_requires_same_numeric_original(tmp_path, monkeypatch):
    from investment_assistant import futu_opend
    from investment_assistant.factor_weekly_qualifications import _check_day
    from investment_assistant.source_admission import _hash

    session = "2026-12-08"
    latest = {"date": session, "value": 1.611}
    quote = {"update_time": session + " 15:59:59", "pb_ratio": latest["value"]}
    trend = {"current_value": latest["value"], "historical_items": [{"time_str": session}]}
    receipt = {"observation_close_utc": session + "T21:00:00Z", "sdk_version": "fixture", "calls": {}}
    saved = dict(collected_at="2026-12-09T00:17:37+00:00", source_receipt=receipt, observations=[latest],
                 provider_response={"identity": {"data": {"basic_list": []}},
                                    "snapshot": {"data": {"snapshot_list": [quote]}},
                                    "valuation": {"data": {"trend": trend}}})
    monkeypatch.setattr(futu_opend, "_normalize", lambda *_: dict(
        source_receipt=receipt, observations=[latest], provider_updated_at=saved["collected_at"]))
    db = tmp_path / "raw.sqlite"
    rule = {"asset": "BRK-B", "source": "futu"}
    why = "富途已发布原值与目标日原件不符"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE dashboard_publications(id, key, revision, payload)")
        for i, original in enumerate((1.611, 1.612)):
            trend["current_value"] = original
            conn.execute("INSERT INTO dashboard_publications VALUES(?,?,?,?)",
                         (i, "brkb_pb", str(i), json.dumps(saved)))
            conn.commit()
            day = dict(session=session, status="failed", reason=why, dimensions={"accuracy": "failed"},
                       revision=str(i), evidence={"publication_id": i, "payload_sha256": _hash(saved)})
            checked = _check_day(day, rule, {}, db, {})
            assert checked["status"] == "failed"
            if i == 0:
                assert checked["dimensions"]["timeliness"] == "failed"
                assert checked["clock_evidence"]["pb"] == 1.611 and checked["original_reason"] == why
            else:
                assert checked == day


def test_underlying_impact_requires_one_card_for_that_same_use(monkeypatch):
    rule = dict(key="under", record_id="record", asset="QQQM", use="AI评分", field="underlying",
                source_version="old", dependency_type="underlying")
    card = dict(rule, key="q1", field="pb.display_p10", source="vendor", source_version="v2",
                dependency_type=None, card="pb")
    other = dict(card, key="q2", asset="563020")
    rules = [rule, card, other]
    item = {"id": "record", "assets": ["QQQM"], "uses": ["AI评分"],
            "variants": [{"qualification_id": "under", "field": "underlying", "version": "old"}]}
    parts = {"catalog": {"levels": {"L2": [item]}}, "qualifications": rules}
    monkeypatch.setattr(catalog, "releases", lambda: [{"id": "v"}])
    monkeypatch.setattr(catalog, "_part", lambda version, name: parts[name])
    frozen = {"releases": [{"id": "v", "sessions": {"QQQM": []}}]}
    rows = [{"id": "v/under", "status": "not_applicable", "reason": "未到期"}]
    assert audit_qualifications(frozen, rows)[0]["production_binding"] == {
        "field": "pb.display_p10", "source": "vendor", "source_version": "v2"}
    rules.append(dict(card, key="q3", field="pb.display_p5"))
    assert audit_qualifications(frozen, rows)[0]["production_binding"] is None


def test_signed_baseline_extension_must_preserve_all_three_original_witnesses(monkeypatch):
    from investment_assistant.factor_weekly_qualifications import _baseline_extension

    releases = {v["id"]: v for v in catalog.releases()}
    version = releases["2026-12-09.brk-close"]
    rule = next(r for r in catalog._part(version, "qualifications") if r["field"] == "brkb_pb.value")
    assert _baseline_extension(rule, version, releases)["supplement_sha256"] == rule["evidence_sha256"]
    swapped = [*reversed(rule["baseline_dimensions"][:3]), *rule["baseline_dimensions"][3:]]
    assert _baseline_extension(dict(rule, baseline_dimensions=swapped), version, releases) is None
    assert _baseline_extension(dict(rule, evidence_sha256="damaged"), version, releases) is None
    original = catalog._part
    def modified(release, name):
        body = original(release, name)
        return {**body, "previous_evidence": []} if name == "brk_close_evidence" else body
    monkeypatch.setattr(catalog, "_part", modified)
    assert _baseline_extension(rule, version, releases) is None
