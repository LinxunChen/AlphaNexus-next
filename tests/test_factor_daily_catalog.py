import json
from datetime import datetime, timedelta

from investment_assistant import ai_observation_store as jobs
from investment_assistant.factor_web import response
from investment_assistant.storage import initialize


def read(db, now, view="catalog", **query):
    params = {k: [v] for k, v in {"view": view, **query}.items()}
    status, body, _ = response(db, "/api/factor-library", params, now)
    return status, json.loads(body)


def test_daily_catalog_tracks_receipts_and_keeps_outside_inputs(tmp_path):
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    day = "2026-12-08"
    frozen = datetime.fromisoformat(day + "T17:00:00+08:00")
    status, initial = read(db, frozen)
    assert status == 200 and not initial["levels"]["L3"]
    assert initial["production"]["days"] == {"CN": day, "US": "2026-12-07"}

    # A real reply from the legacy entry point, with the correct field name but a different source version.
    snapshot = dict(
        symbol="159209",
        session=day,
        as_of=frozen.isoformat(),
        metrics=[],
        quote=dict(close=7, date=day, source="tushare", source_version="another-version"),
    )
    assert jobs.enqueue(db, "159209", day, snapshot, {"model": "legacy"}, frozen)
    job = jobs.claim_next(db, frozen)
    assert jobs.finish(db, job, {"score": None}, frozen + timedelta(minutes=1))
    assert not read(db, frozen)[1]["levels"]["L3"]
    now = frozen + timedelta(minutes=2)
    _, cat = read(db, now)
    (entry,) = cat["levels"]["L3"]
    assert (entry["fields"], entry["assets"], entry["uses"]) == (["quote.close"], ["159209"], ["AI评分"])
    assert cat["qualification_states"][entry["id"]] == {"AI评分": "资格外实用"}
    assert cat["taxonomy"]["assignments"][entry["id"]] == ["unresolved", "unknown"]
    assert any(run["asset"] == "159209" and run["status"] == "依据不足留空" for run in cat["production"]["runs"])
    _, summary = read(db, now, "summary")
    assert summary["levels"][2]["count"] == 1
    assert summary["projection_id"] == cat["projection_id"] != initial["projection_id"]
    detail = dict(tier="L3", id=entry["id"], version=cat["version"])
    assert read(db, now, "field", projection=initial["projection_id"], **detail)[0] == 409
    _, field = read(db, now, "field", projection=cat["projection_id"], **detail)
    (variant,) = field["variants"]
    assert variant["record_id"] and variant["snapshot_id"] and variant["asof"] == day
    assert variant["version"] == "another-version" and variant["check"] == "资格外实用"
    assert read(db, now, scope="baseline")[1]["counts"]["L3"] == 121


def test_missing_runs_do_not_pull_next_days_admissions_or_old_inputs(tmp_path):
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    _, weekend = read(db, datetime.fromisoformat("2026-12-12T17:00:00+08:00"))
    assert weekend["production"]["days"] == {"CN": "2026-12-11", "US": "2026-12-11"}
    assert weekend["counts"]["L2"] == 106 and weekend["counts"]["L3"] == 0
    assert len(weekend["production"]["runs"]) == 12
    assert not any(r["assets"] == ["159361"] and "market800_pb" in r["fields"] for r in weekend["levels"]["L2"])


def test_wrong_window_and_missing_evidence_are_distinct(tmp_path):
    from investment_assistant.factor_catalog import eligible_fields

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    day = "2026-12-08"
    frozen = datetime.fromisoformat(day + "T17:00:00+08:00")
    rules = {r["field"]: r for r in eligible_fields(frozen, "159209", "AI评分")}
    price, pb = rules["quote.close"], rules["932315_pb.display_p5"]
    snapshot = dict(
        symbol="159209",
        session=day,
        as_of=frozen.isoformat(),
        quote=dict(date=day, close=3, source=price["source"], source_version=price["source_version"]),
        metrics=[
            dict(
                key="932315_pb",
                subject=pb["subject"],
                date=day,
                source=pb["source"],
                source_version=pb["source_version"],
                percentile=dict(
                    years=5, value=30, method="different-method", end=day, actual_start="2021-12-08", status="available"
                ),
            )
        ],
    )
    jobs.enqueue(db, "159209", day, snapshot, {"model": "legacy"}, frozen)
    job = jobs.claim_next(db, frozen)
    jobs.finish(db, job, {"score": 5}, frozen + timedelta(minutes=1))
    _, result = read(db, frozen + timedelta(minutes=2))
    states = {
        entry["fields"][0]: result["qualification_states"][entry["id"]]["AI评分"] for entry in result["levels"]["L3"]
    }
    assert states == {"quote.close": "资格证据不足", "932315_pb.display_p5": "资格外实用"}
    assert result["production"]["outside"] == result["production"]["unverified"] == 1
