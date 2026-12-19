"""A missing current valuation cannot freeze a BRK-B AI packet before the US deadline."""

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from investment_assistant import factor_ai_shadow as shadow
from investment_assistant import factor_catalog as catalog
from investment_assistant import factor_catalog_values as values
from investment_assistant.dashboard_metrics import calendar_start
from investment_assistant.futu_opend import _normalize
from investment_assistant.market_clock import sessions
from investment_assistant.source_admission import admit

DAY = "2026-12-04"
PREVIOUS = "2026-12-03"
ASOF = datetime.fromisoformat("2026-12-06T10:30:00+08:00")
ARRIVAL = datetime.fromisoformat("2026-12-05T08:16:36+08:00")
DEADLINE = datetime.fromisoformat("2026-12-05T09:00:00+08:00")


def publish(db, day, stamp, *, drop_day=None, raw_digest=True, years=5, reported=None):
    stamp = catalog._timestamp(stamp)
    start = calendar_start(day, years)
    grid = [d for d in sessions(start, day, "US") if years != 10 or d > start]
    observations = [dict(time_str=d, value=1.6) for d in grid if d != drop_day]
    rank = reported
    if rank is None:
        rank = 100 / len(observations) if years == 10 else 50.0
    data = {
        "identity": [dict(code="US.BRK.B", stock_type="STOCK", stock_id=203520)],
        "snapshot": [
            dict(
                code="US.BRK.B",
                equity_valid=True,
                pb_ratio=1.6,
                last_price=160,
                net_asset_per_share=100,
                update_time=day + " 16:00:00",
            )
        ],
        "valuation": dict(
            valuation_type="PB",
            last_update_time=int(stamp.timestamp()),
            last_update_time_str=stamp.astimezone(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S"),
            trend=dict(current_value=1.6, valuation_percentile=rank, historical_items=observations),
        ),
    }
    calls = {
        name: dict(
            started_at=stamp.isoformat(),
            finished_at=stamp.isoformat(),
            sdk_return=0,
            raw_sha256=hashlib.sha256(json.dumps(v, ensure_ascii=False, allow_nan=False).encode()).hexdigest(),
        )
        for name, v in data.items()
    }
    if not raw_digest:
        calls["valuation"]["raw_sha256"] = "0" * 64
    p = _normalize({**data, "calls": calls, "sdk_version": "fixture"}, day, stamp)
    p.update(key="brkb_pb", target=day, revision=catalog.fingerprint(p), published_at=stamp.isoformat())
    p["source_admission"] = admit("dashboard/brkb_pb", p)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS dashboard_publications(id INTEGER PRIMARY KEY, key, published_at, revision, payload)"
        )
        conn.execute(
            "INSERT INTO dashboard_publications(key,published_at,revision,payload) VALUES (?,?,?,?)",
            ("brkb_pb", p["published_at"], p["revision"], json.dumps(p, ensure_ascii=False)),
        )


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    rules = catalog.eligible_fields(ASOF, "BRK-B", "AI评分")
    contract = shadow._policy_at(ASOF)["assets"]["BRK-B"]
    for spec in contract:
        if spec["field"] in shadow.BRK_VALUATION:
            rules.append(
                {
                    **spec,
                    "definition": "试验用 PB",
                    "key": spec["field"],
                    "card": "brkb_pb",
                    "subject": "BRK-B",
                    "use": "AI评分",
                    "asset": "BRK-B",
                    "method": "local_empirical",
                    "attribute": spec["field"].split(".")[1],
                    "window": {"status": "available"},
                }
            )
    monkeypatch.setattr(catalog, "eligible_fields", lambda *a: rules)
    monkeypatch.setattr(shadow, "eligible_fields", lambda *a: rules)
    read = values.read_ai_fields
    source_publication = values._publication
    price_rule = next(r for r in rules if r["field"] == "quote.close")

    def with_quote(conn, asset, key, cutoff, bindings):
        if key != "price:BRK-B":
            return source_publication(conn, asset, key, cutoff, bindings)
        saved = {
            "source": price_rule["source"],
            "source_version": price_rule["source_version"],
            "unit": price_rule["unit"],
            "rows": [{"date": DAY, "close": 100}],
        }
        return saved, {
            **{k: saved[k] for k in ("source", "source_version")},
            "collected_at": cutoff.isoformat(),
            "published_at": cutoff.isoformat(),
            "revision": "verified-quote",
            "evidence": {"publication_id": 100},
        }

    monkeypatch.setattr(values, "_publication", with_quote)
    real_fields = shadow.BRK_VALUATION | {"quote.close"}

    def read_mixed(db, asset, session, cutoff, requested, **kw):
        others = {
            r["field"]: {
                **r,
                "value": 1,
                "observation_date": DAY,
                "collected_at": cutoff.isoformat(),
                "published_at": cutoff.isoformat(),
                "status": "passed",
            }
            for r in requested
            if r["field"] not in real_fields
        }
        return others | read(db, asset, session, cutoff, [r for r in requested if r["field"] in real_fields], **kw)

    monkeypatch.setattr(values, "read_ai_fields", read_mixed)
    db = tmp_path / "test.sqlite"
    publish(db, PREVIOUS, ARRIVAL - timedelta(hours=2))
    return db


def test_wait_before_current_release_then_freeze_same_receipt(isolated, tmp_path):
    publish(isolated, DAY, ARRIVAL)

    def forbidden(*args):
        pytest.fail("等待时不得调用模型")

    where, waiting = shadow.record_shadow(
        isolated, tmp_path, "BRK-B", DAY, ARRIVAL - timedelta(microseconds=1), qualification_asof=ASOF, judge=forbidden
    )
    assert waiting["outcome"] == "waiting" and waiting["packet"]["fields"] == []
    assert (where / "waiting.json").is_file() and not (where / "inputs.json").exists()
    for at in (ARRIVAL, DEADLINE):
        r = shadow.freeze_inputs(isolated, "BRK-B", DAY, at, qualification_asof=ASOF)
        assert r["outcome"] == "ready" and len(r["packet"]["fields"]) == 5
        pair = [v for v in r["packet"]["fields"] if v["id"] in shadow.BRK_VALUATION]
        assert len(pair) == 2 and {v["observation_date"] for v in pair} == {DAY}
        assert {r["evidence"][v["id"]]["publication_id"] for v in pair} == {2}


def test_target_receipt_after_cutoff_cannot_unblock(isolated):
    publish(isolated, DAY, DEADLINE + timedelta(microseconds=1))
    r = shadow.freeze_inputs(isolated, "BRK-B", DAY, DEADLINE, qualification_asof=ASOF)
    assert r["outcome"] == "blocked" and set(r["missing_required"]) == shadow.BRK_VALUATION
    with pytest.raises(ValueError, match="原定简报时点"):
        shadow.freeze_inputs(isolated, "BRK-B", DAY, DEADLINE + timedelta(seconds=1), qualification_asof=ASOF)


def test_no_publication_yet_waits_only_until_deadline(isolated):
    with sqlite3.connect(isolated) as conn:
        conn.execute("DELETE FROM dashboard_publications")
    early = shadow.freeze_inputs(isolated, "BRK-B", DAY, ARRIVAL, qualification_asof=ASOF)
    end = shadow.freeze_inputs(isolated, "BRK-B", DAY, DEADLINE, qualification_asof=ASOF)
    assert early["outcome"] == "waiting" and not early["packet"]["fields"]
    assert end["outcome"] == "blocked" and set(end["missing_required"]) == shadow.BRK_VALUATION


@pytest.mark.parametrize(
    ("day", "price", "raw_error", "outcome"),
    [
        (PREVIOUS, 100, False, "waiting"),
        ("2026-12-07", 100, False, "blocked"),
        (PREVIOUS, -1, False, "blocked"),
        (PREVIOUS, 100, True, "blocked"),
    ],
)
def test_wait_for_previous_verified_close_with_pending_pb(isolated, monkeypatch, day, price, raw_error, outcome):
    publish(isolated, DAY, ARRIVAL)
    read_publication = values._publication

    def arrive(conn, asset, key, cutoff, bindings):
        saved, info = read_publication(conn, asset, key, cutoff, bindings)
        if key == "price:BRK-B" and cutoff < ARRIVAL:
            if raw_error:
                raise values.WitnessError("failed", "reproducibility", "损坏的行情回执")
            saved["rows"] = [{"date": day, "close": price}]
        return saved, info

    monkeypatch.setattr(values, "_publication", arrive)
    early = shadow.freeze_inputs(isolated, "BRK-B", DAY, ARRIVAL - timedelta(microseconds=1), qualification_asof=ASOF)
    assert early["outcome"] == outcome
    assert set(early["missing_required"]) == shadow.BRK_VALUATION | {"quote.close"}
    assert not (set(early["missing_required"]) & {r["id"] for r in early["packet"]["fields"]})
    resumed = shadow.freeze_inputs(isolated, "BRK-B", DAY, ARRIVAL, qualification_asof=ASOF)
    assert resumed["outcome"] == "ready" and len(resumed["packet"]["fields"]) == 5


@pytest.mark.parametrize("kw", [{"drop_day": "2026-11-30"}, {"raw_digest": False}])
def test_bad_five_year_window_or_raw_response_cannot_enter_packet(isolated, kw):
    publish(isolated, DAY, ARRIVAL, **kw)
    r = shadow.freeze_inputs(isolated, "BRK-B", DAY, DEADLINE, qualification_asof=ASOF)
    assert r["outcome"] == "blocked" and set(r["missing_required"]) == shadow.BRK_VALUATION
    assert not ({v["id"] for v in r["packet"]["fields"]} & shadow.BRK_VALUATION)


def published_pair():
    release = next(v for v in catalog.releases() if v["id"] == "2026-12-06.3")
    at = datetime.fromisoformat(release["effective_from"])
    return at, [q for q in catalog.eligible_fields(at, "BRK-B", "AI评分") if q["field"] in shadow.BRK_VALUATION]


def test_pair_only_granted_at_issue_for_registered_asset_source_and_use():
    from investment_assistant.factor_candidate import check_fields

    at, rules = published_pair()
    assert len(rules) == 2
    fields = [
        {k: q[k] for k in ("field", "source", "source_version")} | {"qualification_id": q["key"], "role": "required"}
        for q in rules
    ]
    assert len(check_fields("BRK-B", "AI评分", fields, at)["fields"]) == 2
    old = at - timedelta(microseconds=1)
    for asset, use, when, requested in (
        ("BRK-B", "AI评分", old, fields),
        ("BRK-B", "量化评分", at, fields),
        ("QQQM", "AI评分", at, fields),
        ("BRK-B", "AI评分", at, fields[:1]),
        ("BRK-B", "AI评分", at, [fields[0], {**fields[1], "role": "optional"}]),
        ("BRK-B", "AI评分", at, [fields[0], {**fields[1], "field": "brkb_pb.display_p10"}]),
        ("BRK-B", "AI评分", at, [fields[0], {**fields[1], "qualification_id": fields[0]["qualification_id"]}]),
    ):
        with pytest.raises(ValueError):
            check_fields(asset, use, requested, when)
    assert shadow._policy_at(at)["version"] != shadow._policy_at(old)["version"]
    assert {
        r.get("qualification_id")
        for r in shadow._policy_at(at)["assets"]["BRK-B"]
        if r["field"] in shadow.BRK_VALUATION
    } == {q["key"] for q in rules}


def test_published_pair_alone_partial_window_and_late_cutoff(tmp_path):
    at, rules = published_pair()
    partial, good = tmp_path / "partial", tmp_path / "good"
    publish(partial, DAY, ARRIVAL, drop_day=PREVIOUS)
    publish(good, DAY, ARRIVAL)

    def read(db, requested, cutoff=DEADLINE):
        return values.read_ai_fields(db, "BRK-B", DAY, cutoff, requested, qualification_asof=at)

    assert all(r["status"] == "passed" for r in read(good, rules).values())
    for witnesses in [
        read(partial, rules),
        read(good, rules[:1]),
        read(good, rules[1:]),
        read(good, rules, DEADLINE + timedelta(seconds=1)),
    ]:
        assert witnesses and all(r["status"] == "failed" and "value" not in r for r in witnesses.values())


def test_weekly_review_verifies_actual_pair_against_original_window_and_revision(tmp_path):
    from investment_assistant.factor_production import _qualifications
    from investment_assistant.factor_production_inputs import assess_fields

    db = tmp_path / "good"
    publish(db, DAY, ARRIVAL)
    at, rules = published_pair()
    witnesses = values.read_ai_fields(db, "BRK-B", DAY, DEADLINE, rules, qualification_asof=at)
    fields = [
        {**witnesses[r["field"]], "kind": "AI输入", "field": r["field"], "subject": "BRK-B", "status": "current"}
        for r in rules
    ]
    frozen_rules = _qualifications(at, "BRK-B", "AI评分")
    assert assess_fields(fields, frozen_rules, True, witnesses) == ([], [])
    assert assess_fields(fields, frozen_rules, True) == ([], sorted(shadow.BRK_VALUATION))
    assert assess_fields(fields[:1], frozen_rules, True, witnesses) == ([fields[0]["field"]], [])
    for changed in [
        {"revision": "other"},
        {"observation_date": PREVIOUS},
        {"value": -1},
        {"window": {**fields[1]["window"], "samples": 1}},
    ]:
        mixed = [dict(fields[0]), {**fields[1], **changed}]
        assert assess_fields(mixed, frozen_rules, True, witnesses) == (sorted(shadow.BRK_VALUATION), [])


TEN_YEAR = "brkb_pb.display_p10"


def published_ten_year():
    release = next(v for v in catalog.releases() if "brk_ten_year_evidence" in v["files"])
    at = datetime.fromisoformat(release["effective_from"])
    rules = [q for q in catalog.eligible_fields(at, "BRK-B", "AI评分") if q["card"] == "brkb_pb"]
    return at, rules


@pytest.mark.parametrize(
    "changes,expected",
    [({}, "passed"), ({"drop_day": "2020-05-04"}, "failed"), ({"reported": 50.0}, "failed"),
     ({"reported": "NaN"}, "failed")],
)
def test_ten_year_uses_vendor_value_only_and_omits_only_optional_on_failure(tmp_path, changes, expected):
    at, rules = published_ten_year()
    db = tmp_path / "receipt.sqlite"
    publish(db, DAY, ARRIVAL, years=10, **changes)
    observed = values.read_ai_fields(db, "BRK-B", DAY, DEADLINE, rules, qualification_asof=at)
    assert all(observed[k]["status"] == "passed" for k in shadow.BRK_VALUATION)
    ten = observed[TEN_YEAR]
    assert ten["status"] == expected
    if expected == "passed":
        assert ten["window"] == {
            "start": "2016-12-05", "end": DAY, "samples": 2514,
            "years": 10, "method": "provider_precomputed", "status": "available",
        }
        assert ten["value"] == 100 / 2514
        assert ten["evidence"]["publication_id"] == observed["brkb_pb.value"]["evidence"]["publication_id"]
    else:
        assert "value" not in ten


def test_ten_year_qualification_scope_and_role():
    from investment_assistant.factor_candidate import check_fields

    at, rules = published_ten_year()
    assert len(rules) == 3
    fields = [
        {k: q[k] for k in ("field", "source", "source_version")} |
        {"qualification_id": q["key"], "role": "optional" if q["field"] == TEN_YEAR else "required"}
        for q in rules
    ]
    optional = next(f for f in fields if f["field"] == TEN_YEAR)
    assert len(check_fields("BRK-B", "AI评分", fields, at)["fields"]) == 3
    assert not {q["field"] for q in catalog.eligible_fields(at - timedelta(microseconds=1), "BRK-B", "AI评分")} & {TEN_YEAR}
    for bad in ([optional], [f | {"role": "required"} for f in fields]):
        with pytest.raises(ValueError):
            check_fields("BRK-B", "AI评分", bad, at)
    for asset,use in (("QQQM", "AI评分"), ("BRK-B", "量化评分")):
        with pytest.raises(ValueError):
            check_fields(asset, use, fields, at)


@pytest.mark.parametrize("change", [{"revision": "other"}, {"evidence": {"publication_id": 999}},
                                     {"observation_date": PREVIOUS}])
def test_freeze_ten_year_mismatch_preserves_required_pair(tmp_path, monkeypatch, change):
    at, _ = published_ten_year()
    def independent_read(_db, _asset, session, cutoff, selected, **kwargs):
        return {
            r["field"]: dict(status="passed", source=r["source"], source_version=r["source_version"],
                             unit=r["unit"], value=1, observation_date=session, published_at=cutoff.isoformat(),
                             collected_at=cutoff.isoformat(), revision="same", evidence={"publication_id": 2})
            | (change if r["field"] == TEN_YEAR else {})
            for r in selected
        }
    monkeypatch.setattr(values, "read_ai_fields", independent_read)
    record = shadow.freeze_inputs(tmp_path / "empty", "BRK-B", DAY, DEADLINE, qualification_asof=at)
    assert record["outcome"] == "ready"
    assert set(record["omitted"]) == {TEN_YEAR}
    assert shadow.BRK_VALUATION <= {r["id"] for r in record["packet"]["fields"]}


def test_ten_year_rejects_changed_window_or_retained_statistic(tmp_path):
    db = tmp_path / "source"
    publish(db, DAY, ARRIVAL, years=10)
    with sqlite3.connect(db) as conn:
        (raw,) = conn.execute("SELECT payload FROM dashboard_publications").fetchone()
    saved = json.loads(raw)
    for updates in [
        {"source_window": saved["source_window"] | {"as_of": "2026-12-05"}},
        {"source_window": saved["source_window"] | {"lower_bound_exclusive": "2016-12-05"}},
        {"retained_statistics": {"windows": ["10"]}},
        {"transport": "cloud"},
    ]:
        with pytest.raises(values.WitnessError):
            values._brk_ten_year_percentile(saved | updates, DAY)


def test_ten_year_lost_optional_evidence_does_not_disable_pair(tmp_path, monkeypatch):
    import shutil

    at, _ = published_ten_year()
    version = catalog._release(at)
    directory = tmp_path / "catalog"
    directory.mkdir()
    for name in {"versions.json"} | {f["path"] for f in version["files"].values()}:
        shutil.copyfile(catalog.DIRECTORY / name, directory / name)
    monkeypatch.setattr(catalog, "DIRECTORY", directory)
    (directory / version["files"]["brk_ten_year_evidence"]["path"]).write_text("{}")
    available = {q["field"] for q in catalog.eligible_fields(at, "BRK-B", "AI评分")}
    assert TEN_YEAR not in available
    assert shadow.BRK_VALUATION <= available


@pytest.mark.parametrize("missing", [False, True])
def test_invalid_signed_pair_evidence_removes_both_grants_and_fails_weekly_even_without_due_days(
    tmp_path, monkeypatch, missing
):
    import shutil

    from investment_assistant.factor_candidate import check_fields

    at, rules = published_pair()
    release = catalog._release(at)
    before = catalog.eligible_fields(at, "BRK-B", "AI评分")
    directory = tmp_path / "factor-library"
    directory.mkdir()
    names = {"versions.json"} | {f["path"] for f in release["files"].values()}
    for name in names:
        shutil.copyfile(catalog.DIRECTORY / name, directory / name)
    monkeypatch.setattr(catalog, "DIRECTORY", directory)
    evidence = directory / release["files"]["brk_pair_evidence"]["path"]
    if missing:
        evidence.unlink()
    else:
        evidence.write_text("{}")
    after = catalog.eligible_fields(at, "BRK-B", "AI评分")
    assert {q["field"] for q in before} - {q["field"] for q in after} == shadow.BRK_VALUATION
    fields = [
        dict(
            field=r["field"],
            source=r["source"],
            source_version=r["source_version"],
            qualification_id=r["key"],
            role="required",
        )
        for r in rules
    ]
    with pytest.raises(ValueError, match="未获"):
        check_fields("BRK-B", "AI评分", fields, at)
    planned = {"planned": {"L2": [r["key"] for r in rules]}, "sessions": {"BRK-B": []}}
    for schedule in ([], [{"session": "2026-12-07", "deadlines": {"AI评分": "2026-12-08T09:00:00+08:00"}}]):
        planned["sessions"]["BRK-B"] = schedule
        results = values.weekly_evidence(tmp_path / "unused", release, rules, planned, at)
        assert all(
            row["status"] == row["dimensions"]["reproducibility"] == "failed" and "准入回执" in row["reason"]
            for row in results
        )
