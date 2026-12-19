import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from investment_assistant import factor_catalog as catalog
from investment_assistant import factor_catalog_review as review
from investment_assistant import factor_catalog_values as values
from investment_assistant.source_admission import _hash

ASOF = datetime.fromisoformat("2026-12-06T09:00:00+08:00")
PAST = datetime.fromisoformat("2026-12-05T09:00:00+08:00")


def test_gold_ai_ice_retirement_rejects_saved_qualification_keys(tmp_path):
    effective = datetime.fromisoformat("2026-12-08T14:12:00+08:00")
    previous = catalog.eligible_fields(effective - timedelta(microseconds=1), "518850", "AI评分")
    current = catalog.eligible_fields(effective, "518850", "AI评分")
    fields = {"DX-Y.NYB.value", "DX-Y.NYB.change1"}
    retired = [rule for rule in previous if rule["field"] in fields]
    assert {rule["field"] for rule in retired} == fields
    assert current == [rule for rule in previous if rule["field"] not in fields]
    assert any(rule["field"] == "ECB_FIXED6_CHANGE" for rule in current)
    replay = values.read_ai_fields(tmp_path / "no-market-data.sqlite", "518850", "2026-12-08", effective, retired)
    for field in fields:
        assert replay[field]["status"] == "failed"
        assert "无此标的、用途和来源版本的有效资格" in replay[field]["reason"]


def test_dated_identity_does_not_grant_earlier_eligibility():
    assert catalog.load_catalog(PAST)["version"] is None
    now = catalog.load_catalog(ASOF)
    assert [len(now["levels"][k]) for k in ("L1", "L2", "L3")] == [2310, 101, 121]
    rules = catalog._part(catalog.releases()[0], "qualifications")
    assert len(rules) == len({r["key"] for r in rules}) == 117
    assert len({r["record_id"] for r in rules}) == 101
    assert all(r["asset"] == "QQQM" and r["use"] == "AI评分" for r in catalog.eligible_fields(ASOF, "QQQM", "AI评分"))
    assert not catalog.eligible_fields(PAST, "QQQM", "AI评分")
    assert not catalog.eligible_fields(ASOF, "QQQM", "仪表盘")


def test_full_denominator_and_source_reconciliation(tmp_path, monkeypatch):
    version = catalog.releases()[0]
    frozen = catalog.freeze_catalog(tmp_path / "missing.sqlite", ASOF)
    part = frozen["releases"][0]
    origin = catalog._part(version, "origins")
    fields = set(origin["registrations"])
    assert fields == {k.removeprefix("registration/") for k in part["planned"]["L1"] if k.startswith("registration/")}
    assert len(part["planned"]["L2"]) == 117
    assert all(not rows for rows in part["sessions"].values())
    del part["live"]["bindings"]["dashboard/ndx_pe"]
    actual = {r["id"]: r for r in catalog._compare_l1(version, part)}
    assert actual["source/dashboard/ndx_pe"]["status"] == "failed"
    classified = [r for r in actual.values() if r.get("source_pending")]
    assert classified and all(x["status"] == "passed" and x["missing_dimensions"] for x in classified)


def test_cutoff_receipt_tamper_source_and_controlled_replay(tmp_path, monkeypatch):
    r = next(q for q in catalog.eligible_fields(ASOF, "QQQM", "AI评分") if q["field"] == "quote.close")
    db = tmp_path / "main.sqlite"
    binding = "price/QQQM/tiingo"
    semantic = "test-semantic"
    monkeypatch.setattr(values, "_bindings", lambda _: {binding: {"semantic_id": semantic}})

    def admit(b, p):
        return {"semantic_id": semantic, "binding": b, "payload_sha256": _hash(p), "contract_sha256": "one"}

    monkeypatch.setattr(values, "admit", admit)

    def material(day, close, collected):
        return dict(
            symbol="QQQM",
            source=r["source"],
            source_version=r["source_version"],
            unit=r["unit"],
            rows=[dict(date=day, close=close, adj_close=close)],
            collected_at=collected,
            revision=str(close),
        )

    def insert(c, stamp, p, tamper=False):
        proof = admit(binding, p)
        if tamper:
            p["rows"][0]["close"] = 999
        c.execute(
            "INSERT INTO publications(published_at,payload,revision) VALUES(?,?,?)",
            (stamp, json.dumps(dict(p, source_admission=proof)), p["revision"]),
        )

    early = "2026-12-05T08:55:00+08:00"
    late = "2026-12-05T09:01:00+08:00"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE publications(id INTEGER PRIMARY KEY,published_at TEXT,payload TEXT,revision TEXT)")
        insert(conn, early, material("2026-12-04", 10, early))
        insert(conn, late, material("2026-12-04", 11, late))

    def read(**kwargs):
        return values.read_ai_fields(db, "QQQM", "2026-12-04", PAST, [r], **kwargs)[r["field"]]

    assert read()["status"] == "failed"
    good = read(qualification_asof=ASOF)
    assert good["value"] == 10 and good["controlled_replay"] and good["observation_date"] == "2026-12-04"
    with sqlite3.connect(db) as conn:
        insert(conn, "2026-12-05T08:59:00+08:00", material("2026-12-04", 12, early), True)
    broken = read(qualification_asof=ASOF)
    assert broken["status"] == "failed" and broken["dimensions"]["reproducibility"] == "failed"


def test_single_bad_dimension_and_dormant_qualification(tmp_path, monkeypatch):
    version = catalog.releases()[0]
    rule = next(r for r in catalog._part(version, "qualifications") if r.get("card") == "quote")
    schedule = {
        "sessions": {rule["asset"]: [{"session": "2026-12-07", "deadlines": {"AI评分": "2026-12-07T18:00:00+08:00"}}]},
        "planned": {"L2": [rule["key"]]},
    }
    dims = dict.fromkeys(catalog.DIMENSIONS, "passed") | {"timeliness": "failed"}
    monkeypatch.setattr(
        values, "read_ai_fields", lambda *args: {rule["field"]: dict(status="failed", dimensions=dims, reason="迟到")}
    )
    row = values.weekly_evidence(tmp_path / "x", version, [rule], schedule, ASOF)[0]
    assert row["status"] == "failed" and row["dimensions"] == dims and row["qualification_id"] == rule["key"]
    assert row["evidence"]["sessions"][0]["session"] == "2026-12-07"
    schedule["sessions"][rule["asset"]] = []
    assert values.weekly_evidence(tmp_path / "x", version, [rule], schedule, ASOF)[0]["status"] == "not_applicable"


def test_incremental_promotion_retains_evidence_and_rechecks_expiry(tmp_path, monkeypatch):
    version = dict(id="v1", files={"candidates": {}, "qualifications": {}})
    v = {
        "registration_id": "a",
        "field": "x",
        "subject": "asset",
        "source": "source",
        "version": "one",
        "scope": "AI在用待补证",
    }
    v2 = dict(v, registration_id="b", field="y", scope="限原研究样本", source="原始数据源待核")
    cat = {
        "levels": {"L1": [{"id": "catalog", "assets": ["QQQM"], "variants": [v, v2]}]},
        "taxonomy": {"assignments": {"catalog": ["other"]}},
    }
    origins = {"registrations": {"a": ["catalog", "QQQM", "x", "one", []], "b": ["catalog", "QQQM", "y", "one", []]}}
    proposal = {"expires_at": "2026-12-03T00:00:00+08:00"}
    parts = {"catalog": cat, "qualifications": [], "origins": origins, "candidates": {"a": proposal}}
    monkeypatch.setattr(catalog, "_release", lambda _: version)
    monkeypatch.setattr(catalog, "_part", lambda v, k: parts[k])
    monkeypatch.setattr(catalog, "_changed_inputs", lambda o: {})
    monkeypatch.setattr(catalog, "_live_declarations", lambda o: {})
    monkeypatch.setattr(
        review, "_proposal_witness", lambda *a: [{"dimensions": dict.fromkeys(catalog.DIMENSIONS, "passed")}]
    )
    db, ledger = tmp_path / "primary", tmp_path / "review.sqlite"
    first = review.review_candidates(db, ledger, "2026-12-01")
    assert first["activities"] == {"首次审查": 2} and first["states"]["三维合格，待发布资格版本"] == 1
    second = review.review_candidates(db, ledger, "2026-12-02")
    assert second["activities"] == {"沿用有效结论": 2}
    third = review.review_candidates(db, ledger, "2026-12-03")
    assert third["activities"] == {"沿用有效结论": 1, "到期重审": 1}
    assert third["states"]["候选证据不足"] == 1
    assert not db.exists()
    assert sqlite3.connect(ledger).execute("SELECT count(*) FROM factor_review_items").fetchone()[0] == 6


def test_unregistered_source_publishing_between_valid_rows_is_detected(tmp_path):
    db = tmp_path / "primary.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE publications(published_at TEXT,payload TEXT)")
        conn.execute("CREATE TABLE dashboard_publications(key TEXT,published_at TEXT,payload TEXT)")
        for h, source in ((1, "dashboard/ndx_pe"), (2, "outsider"), (3, "dashboard/ndx_pe")):
            conn.execute(
                "INSERT INTO dashboard_publications VALUES(?,?,?)",
                (
                    "ndx_pe",
                    f"2026-12-06T0{h}:00:00+08:00",
                    json.dumps({"source_admission": {"binding": source}, "source_version": "version"}),
                ),
            )
    inventory = values.source_inventory(db, catalog.releases()[0], ASOF)
    assert inventory["status"] == "failed" and inventory["unregistered"][0]["binding"] == "outsider"


def test_formula_fingerprint_changed_and_eligibility_expired(monkeypatch):
    from investment_assistant import source_admission

    release = catalog.releases()[0]
    assert values._verify_calculation(release, "technical")
    monkeypatch.setattr(source_admission, "implementation_hash", lambda ref: "changed")
    with pytest.raises(values.WitnessError, match="实现与资格版本不符"):
        values._verify_calculation(release, "technical")
    assert catalog.active_qualification({}, ASOF)
    assert not catalog.active_qualification({"evidence_expires_at": ASOF.isoformat()}, ASOF)
    fresh = catalog.eligible_fields(ASOF, "QQQM", "AI评分")
    name = fresh[0]["field"]
    fresh[0]["field"] = "mutated"
    assert catalog.eligible_fields(ASOF, "QQQM", "AI评分")[0]["field"] == name


def test_same_identity_with_different_definitions(tmp_path, monkeypatch):
    v = {
        "registration_id": "a",
        "field": "x",
        "subject": "fund",
        "version": "v",
        "source": "source",
        "study": "model",
        "scope": "research",
        "definition": "yuan",
    }
    other = dict(v, registration_id="b", definition="percent")
    a = {"id": "i", "assets": ["QQQM"], "variants": [v, other]}
    origin = {
        "input_files": [],
        "bindings": {},
        "profiles": {},
        "navigators": {},
        "registrations": {"a": ["i", "QQQM", "x", "v", []], "b": ["i", "QQQM", "x", "v", []]},
    }
    cat = {"levels": {"L1": [a]}, "taxonomy": {"topics": [], "assignments": {"i": ["economy"]}}}
    monkeypatch.setattr(catalog, "_part", lambda version, k: origin if k == "origins" else cat)
    part = {
        "planned": {"L1": ["registration/a", "registration/b"]},
        "live": dict(bindings={}, profiles={}, navigators={}, errors={}),
    }
    rows = catalog._compare_l1({"id": "v"}, part)
    assert all(r["status"] == "failed" and "不同定义" in r["reason"] for r in rows)
