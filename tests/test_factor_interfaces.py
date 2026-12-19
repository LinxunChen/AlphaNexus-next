import json
from datetime import datetime
from pathlib import Path

import pytest

from investment_assistant import factor_ai_shadow as shadow
from investment_assistant import factor_catalog_values, factor_web, factor_weekly
from investment_assistant.market_notifications import session_brief_time

DAY = "2026-12-04"
APPROVED = datetime.fromisoformat("2026-12-06T10:30:00+08:00")
CUTOFF = session_brief_time("US", DAY)


def readings(db, symbol, session, cutoff, selected, **kwargs):
    assert symbol == "QQQM" and session == DAY
    assert all(r["use"] == "AI评分" for r in selected)
    return {
        r["field"]: {
            "source": r["source"],
            "source_version": r["source_version"],
            "status": "passed",
            "published_at": cutoff.isoformat(),
            "collected_at": cutoff.isoformat(),
            "observation_date": session,
            "value": 10,
            "unit": r["unit"],
            "revision": "123",
            "evidence": {"receipt": "retained"},
            "not_for_the_model": "private",
        }
        for r in selected
    } | {"unregistered": {"status": "passed", "value": 123}}


def test_independent_packet_allowlist_and_persistent_binding(tmp_path, monkeypatch):
    monkeypatch.setattr(factor_catalog_values, "read_ai_fields", readings)
    seen = []

    def judge(packet, cancel):
        seen.append(packet)
        assert "evidence" not in str(packet) and "private" not in str(packet)
        assert "unregistered" not in {r["id"] for r in packet["fields"]}
        return {"score": 5, "reason": "估值居中", "watch": "盈利变动", "evidence_ids": ["ndx_pe.value"]}

    for _ in range(2):
        loc, inp = shadow.record_shadow(
            tmp_path / "isolated.sqlite", tmp_path, "QQQM", DAY, CUTOFF, qualification_asof=APPROVED, judge=judge
        )
    assert len(seen) == 1 and inp["mode"] == "controlled_replay" and inp["outcome"] == "ready"
    assert inp["evidence"]["ndx_pe.value"] == {"receipt": "retained"}
    assert json.loads((loc / "judgment.json").read_bytes())["packet_sha256"] == inp["packet_sha256"]
    packed = {f["id"] for f in inp["packet"]["fields"]}
    assert packed.isdisjoint(inp["omitted"]) and packed | set(inp["omitted"]) == set(inp["expected"])
    with pytest.raises(ValueError, match="未传入"):
        shadow._judgment({"score": 7, "reason": "贵", "watch": "变动", "evidence_ids": ["invented"]}, seen[0])
    assert not (tmp_path / "isolated.sqlite").exists()


@pytest.mark.parametrize(
    "failed,change,blocked",
    [
        ("ndx_pe.value", {"collected_at": None}, True),
        ("ndx_pe.display_p5", {"observation_date": "2026-12-03"}, True),
        ("quote.close", {"value": 0}, True),
        ("drawdown_history.value", {"status": "insufficient"}, False),
    ],
)
def test_admission_is_scoped_to_required_fields(tmp_path, monkeypatch, failed, change, blocked):
    def impaired(*args, **kwargs):
        out = readings(*args, **kwargs)
        out[failed].update(change)
        return out

    monkeypatch.setattr(factor_catalog_values, "read_ai_fields", impaired)
    r = shadow.freeze_inputs(tmp_path / "none", "QQQM", DAY, CUTOFF, qualification_asof=APPROVED)
    assert (r["outcome"] == "blocked") == blocked and failed in r["omitted"]
    assert failed not in {f["id"] for f in r["packet"]["fields"]}


def test_historical_run_cannot_take_new_eligibility(tmp_path, monkeypatch):
    def unexpected(*args):
        pytest.fail("不应从未来的资格读取字段")

    monkeypatch.setattr(factor_catalog_values, "read_ai_fields", unexpected)
    r = shadow.freeze_inputs(tmp_path / "none", "QQQM", DAY, CUTOFF)
    assert r["outcome"] == "blocked" and r["mode"] == "shadow" and not r["packet"]["fields"]


def test_web_versioned_data_and_no_review(tmp_path):
    def get(route, query=None, at=APPROVED):
        status, body, _ = factor_web.response(tmp_path / "none", route, {"scope": ["baseline"], **(query or {})}, at)
        return status, body.decode()

    status, body = get("/api/factor-library")
    cat = json.loads(body)
    assert status == 200 and [r["count"] for r in cat["levels"]] == [2310, 101, 121]
    status, body = get("/api/factor-library", at=CUTOFF)
    assert status == 200 and json.loads(body)["version"] is None
    status, body = get("/factor-review")
    assert status == 200 and "尚无三层周检记录" in body
    status, body = get("/api/factor-library", {"view": ["catalog"]})
    items = json.loads(body)["levels"]["L2"]
    assert all("variants" not in i for i in items)
    params = {"view": ["field"], "tier": ["L2"], "id": [items[0]["id"]], "version": [cat["version"]]}
    status, body = get("/api/factor-library", params)
    assert status == 200 and json.loads(body)["variants"]
    assert get("/api/factor-library", params | {"version": ["expired"]})[0] == 409


def test_web_quality_notes_match_dated_catalogue_input_and_do_not_grant_eligibility(tmp_path, monkeypatch):
    params = {"view": ["catalog"], "scope": ["baseline"]}

    def catalog():
        status, body, _ = factor_web.response(tmp_path / "none", "/api/factor-library", params, APPROVED)
        assert status == 200
        return json.loads(body)

    monkeypatch.setattr(factor_web, "DIRECTORY", tmp_path)
    original = catalog()
    item = next(r for r in original["levels"]["L3"] if r["assets"] == ["518850"] and "DFII10.value" in r["fields"])
    detail_params = {"scope": ["baseline"], "view": ["field"], "tier": ["L3"], "id": [item["id"]], "version": [original["version"]]}
    _, body, _ = factor_web.response(tmp_path / "none", "/api/factor-library", detail_params, APPROVED)
    variant = json.loads(body)["variants"][0]
    row = dict(
        id=item["id"],
        asset="518850",
        field=variant["field"],
        source_version=variant["version"],
        use="AI评分",
        disposition="eligible",
        label="有条件可入",
        reason="已核原件",
        condition="按境内截止时点",
    )
    current = {"as_of": "2026-12-06", "catalog_version": original["version"], "items": [row]}
    stale = [
        {"id": original["levels"]["L1"][0]["id"]},
        {"field": "DFII10.change1"},
        {"use": "量化评分"},
        {"asset": "QQQM"},
        {"source_version": "other"},
    ]
    files = {
        "20261206": current
        | {"items": [row, None, {"id": row["id"]}, row | {"disposition": "invalid"}] + [row | bad for bad in stale]},
        "20261207": current | {"as_of": "2026-12-07"},
        "20261206b": current | {"catalog_version": "other"},
    }
    for name, note in files.items():
        (tmp_path / f"production-gap-review-{name}.json").write_text(json.dumps(note))
    (tmp_path / "production-gap-review-20261208.json").write_text("{")
    result = catalog()
    assert result["field_reviews"] == {item["id"]: [row | {"as_of": "2026-12-06"}]}
    assert result["qualified_uses"] == original["qualified_uses"]
    assert result["qualified_uses"][item["id"]] == {"AI评分": False}


def test_current_qualification_can_reference_a_historical_input_with_a_stricter_clock():
    previous = dict(
        field="pb", subject="BRK-B", source="富途", version="v1", uses="AI评分", unit="倍",
        definition="市净率", clock="仪表盘可见时",
    )
    admitted = previous | {"clock": "次日九点已收齐", "historical_field_id": "original"}

    def check(target_id="original", assets=("BRK-B",), **changes):
        catalog = {"levels": {
            "L2": [{"assets": ["BRK-B"], "variants": [admitted]}],
            "L3": [{"id": target_id, "assets": list(assets), "variants": [previous | changes]}],
        }}
        return factor_web._catalog_uses(catalog)[target_id][changes.get("uses", "AI评分")]

    assert check()
    assert not check(target_id="another")
    assert not check(assets=("QQQM",))
    assert not check(version="v2")
    assert not check(uses="量化评分")


def test_weekly_drilldown_shows_fields_and_partial_without_details(tmp_path, monkeypatch):
    item = {
        "id": "result1",
        "symbol": "QQQM",
        "session": DAY,
        "consumer": "AI评分",
        "model_version": "v1",
        "status": "failed",
        "reason": "计划外字段",
        "evidence": {
            "outcome": "scored",
            "score": 5,
            "fields_seen": [{"field": "<unknown>", "value": 0, "qualified": False}],
            "outside_field_contract": ["<unknown>"],
        },
    }
    receipt = {
        "run_id": "r1",
        "week": DAY,
        "as_of": APPROVED.isoformat(),
        "execution_status": "partial",
        "coverage": {},
    }
    params = {"level": ["L3"], "item": ["result1"], "run_id": ["r1"]}
    monkeypatch.setattr(factor_weekly, "read_latest_factor_review", lambda *_, detail, run_id: receipt)
    assert "未取得逐项证据" in factor_web._review(Path(tmp_path), params)[1].decode()
    receipt["items"] = {"L3": [item]}
    status, body = factor_web._review(Path(tmp_path), params)
    assert status == 200 and "未准入" in body.decode() and "<unknown>" not in body.decode()
    assert factor_web._review(Path(tmp_path), params | {"run_id": ["other"]})[0] == 409


def test_formal_release_matches_real_frozen_fields(tmp_path):
    import sqlite3

    from investment_assistant.factor_candidate import check_fields, release_evidence
    from investment_assistant.factor_catalog import eligible_fields
    from investment_assistant.storage import initialize

    identity = {"asset": "QQQM", "model_version": "preview", "model_definition_id": "frozen-id", "target": DAY}
    q = next(q for q in eligible_fields(APPROVED, "QQQM", "量化评分") if q["field"] == "adj_close")
    rule = {k: q[k] for k in ("field", "source", "source_version")} | {"role": "required", "qualification_id": q["key"]}
    package = {"factor_inputs": [rule]}
    record = dict(
        model_definition_id="frozen-id",
        date=DAY,
        model_version="preview",
        symbol="QQQM",
        factors=[
            dict(
                id="placeholder",
                components=[dict(id="unlisted", subscore=4)],
                inputs=[dict(series_id="adj_close", value=100, observation_date=DAY)],
            )
        ],
    )
    db = tmp_path / "isolated.sqlite"
    initialize(db)
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE score_records(symbol,date,model_version,record_kind,snapshot_id,payload)")
        con.execute("CREATE TABLE score_snapshots(id,payload)")
        con.execute("INSERT INTO score_records VALUES ('QQQM',?,'preview','original',1,?)", (DAY, json.dumps(record)))
        con.execute("INSERT INTO score_snapshots VALUES (1,?)", (json.dumps({"series": {"adj_close": rule}}),))
    with pytest.raises(ValueError, match="实取字段"):
        release_evidence(identity, package, db, APPROVED)
    with pytest.raises(ValueError, match="未获"):
        check_fields("QQQM", "AI评分", [rule], APPROVED)
    with pytest.raises(ValueError, match="清单"):
        release_evidence(identity, {}, db, APPROVED)
    assert release_evidence(identity, {}, db, CUTOFF) is None
    feature = next(q for q in eligible_fields(APPROVED, "QQQM", "量化评分") if q["field"] == "drawdown252")
    declared = {k: feature[k] for k in ("field", "source", "source_version")} | {
        "role": "required",
        "qualification_id": feature["key"],
    }
    identity["model_version"] = record["model_version"] = feature["source_version"]
    record["factors"][0]["components"][0]["id"] = feature["field"]
    with sqlite3.connect(db) as con:
        con.execute("UPDATE score_records SET model_version=?,payload=?", (record["model_version"], json.dumps(record)))
        con.execute(
            "UPDATE score_snapshots SET payload=?",
            (json.dumps({"price_source": rule["source"], "price_source_version": rule["source_version"]}),),
        )
    with pytest.raises(ValueError, match="另一模型"):
        release_evidence(identity, {"factor_inputs": [rule, declared]}, db, APPROVED)
    identity["model_definition_id"] = record["model_definition_id"] = feature["definition_id"]
    with sqlite3.connect(db) as con:
        con.execute("UPDATE score_records SET payload=?", (json.dumps(record),))
    receipt = release_evidence(identity, {"factor_inputs": [rule, declared]}, db, APPROVED)
    assert len(receipt["fields"]) == 2 and not receipt["omitted_optional"]


def test_release_admits_distinct_raw_and_computed_fields_with_same_name():
    from investment_assistant.factor_candidate import check_fields
    from investment_assistant.factor_catalog import eligible_fields

    ppi = [q for q in eligible_fields(APPROVED, "159209", "量化评分") if q["field"] == "ppi"]
    claims = [
        {k: q[k] for k in ("field", "source", "source_version")} | {"qualification_id": q["key"], "role": "required"}
        for q in ppi
    ]
    receipt = check_fields("159209", "量化评分", claims, APPROVED)
    assert len({q["source"] for q in receipt["fields"]}) == 2
    with pytest.raises(ValueError, match="重复"):
        check_fields("159209", "量化评分", claims + claims, APPROVED)
