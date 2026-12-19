"""Admission candidates are an offline review, never an alternate source of score inputs."""

import hashlib
import sqlite3
from copy import deepcopy
from datetime import timedelta

import pytest

from investment_assistant import factor_candidate
from investment_assistant import factor_candidate_evidence as evidence
from investment_assistant import factor_catalog as catalog
from investment_assistant.market_clock import sessions
from investment_assistant.market_notifications import session_brief_time


@pytest.fixture
def frozen():
    version = next(v for v in reversed(catalog.releases()) if v["id"].startswith("2026-12-13.l1-forward-review"))
    plans = catalog._part(version, "candidates")
    entries = {
        v["registration_id"]: (plan, i, v)
        for i in catalog._part(version, "catalog")["levels"]["L1"]
        for v in i["variants"]
        if (plan := plans.get(v["registration_id"]))
    }
    assert len(plans) == len(entries) == 5
    return version, entries


@pytest.fixture
def reviewed(frozen):
    # Keep historical registration tests on their original catalog. Live replays
    # must use the version that signs the current receipt and filing readers.
    version = next(v for v in catalog.releases() if v["id"] == "2026-12-15.feature-timing")
    plans = catalog._part(version, "candidates")
    return version, {key: (plans[key], item, variant) for key, (_, item, variant) in frozen[1].items()}


def candidate(frozen, key):
    return next(x for x in frozen[1].values() if x[0]["rule"]["field"].endswith(key))


def test_five_candidates_cannot_enter_scores(frozen):
    version, entries = frozen
    t = catalog._timestamp(version["effective_from"])
    original = next(v for v in catalog.releases() if v["id"] == "2026-12-12.implementation-review")
    assert version["files"]["qualifications"] == original["files"]["qualifications"]
    for tier in ["L2", "L3"]:
        assert catalog._part(version, "catalog")["levels"][tier] == catalog._part(original, "catalog")["levels"][tier]
    for rid, (plan, item, variant) in entries.items():
        evidence.check_plan(plan, item, variant, version)
        rule = plan["rule"]
        assert catalog._part(version, "origins")["registrations"][rid][:4] == [
            item["id"],
            rule["asset"],
            rule["field"],
            rule["source_version"],
        ]
        with pytest.raises(ValueError, match="未获"):
            factor_candidate.check_fields(
                rule["asset"], rule["use"], [dict(rule, qualification_id=rule["key"], role="optional")], t
            )


def test_forward_evidence_has_no_backdating_or_implicit_scope_change(frozen):
    version = frozen[0]
    plan, item, variant = candidate(frozen, "pb/local_p5")
    backdated = dict(plan, validation_start="2026-12-10", registered_at="2026-12-09T08:00:00+08:00")
    with pytest.raises(ValueError, match="预登记"):
        evidence.check_plan(backdated, item, variant, version)
    for changed in ({"asset": "159361"}, {"years": 10}, {"unit": "ratio"}, {"use": "量化评分"}):
        with pytest.raises(ValueError):
            evidence.check_plan(dict(plan, rule={**plan["rule"], **changed}), item, variant, version)


def test_screening_retains_individual_rows_and_groups_dual_directions():
    raw = dict(asset=["QQQM"], subject="QQQM", source="Tiingo", source_version="v", state="研究候选")
    items = [(key, None, dict(raw, registration=key, catalog_id=key, field="x::" + key)) for key in ("low", "high")]
    summary = evidence.screening(items, [], {})
    assert summary["research_groups"] == 1 and summary["unreviewed_features"] == 2
    assert summary["groups"] == {"可继续筛选": 2}
    items[0][2]["asset"] = ["QQQ"]
    summary = evidence.screening(items, [{"asset": "QQQM", "field": "x::high"}], {})
    assert summary["unreviewed_features"] == 0 and len(summary["groups"]) == 2


def series(day="2026-12-14"):
    dates = sessions("2016-12-01", day, "CN")
    rows = [dict(date=d, value=float(1 + i % 4)) for i, d in enumerate(dates)]
    rows[-1]["value"] = 2.0
    return dict(
        observations=rows,
        source="lixinger",
        source_version="cn/index/fundamental;pb.mcw;v2-provider-percentiles",
        subject="H30269",
        unit="times",
        source_metric="pb.mcw",
    )


def test_holiday_placeholder_ties_and_no_vendor_fallback(frozen):
    plan, _, _ = candidate(frozen, "pb/local_p5")
    raw = series()
    rows = raw["observations"]
    assert not any(t["date"] == "2022-04-05" for t in rows)
    raw["provider_percentiles"] = {"5": {"value": 98.4}}
    rows.append({"date": "2022-04-05", "value": None})
    rows.sort(key=lambda t: t["date"])
    w = evidence.local_window(raw, plan["rule"], "2026-12-14")
    assert 49 < w["value"] < 51
    assert w["samples"] == len(sessions("2021-12-14", "2026-12-14", "CN"))
    next(t for t in rows if t["date"] == "2022-04-05")["value"] = 1.0
    with pytest.raises(ValueError, match="日期错位"):
        evidence.local_window(raw, plan["rule"], "2026-12-14")


@pytest.mark.parametrize(
    "problem", ["gap", "duplicate", "null", "nan", "late", "unit", "subject", "source_version", "source_metric"]
)
def test_bad_inputs_block_even_with_vendor_values(frozen, problem):
    plan, _, _ = candidate(frozen, "pb/local_p5")
    raw = series()
    rows = raw["observations"]
    raw["provider_percentiles"] = {"5": {"value": 75}}
    if problem == "gap":
        rows.pop(-5)
    elif problem == "duplicate":
        rows.insert(-2, rows[-2])
    elif problem == "null":
        rows[-2]["value"] = None
    elif problem == "nan":
        rows[-1]["value"] = float("nan")
    elif problem == "late":
        rows.pop()
    else:
        raw[problem] = "wrong"
    with pytest.raises(ValueError):
        evidence.local_window(raw, plan["rule"], "2026-12-14")


def test_natural_days_shared_proof_cannot_hide_revisions(tmp_path, monkeypatch, frozen):
    db = tmp_path / "local.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE dashboard_publications(id INTEGER PRIMARY KEY, key, published_at, revision, payload)")
        c.execute("INSERT INTO dashboard_publications VALUES(1, 'h30269_pb', '2026-12-14T09:00:00Z', 'a', '{}')")
    v = frozen[0]
    five = candidate(frozen, "pb/local_p5")
    ten = candidate(frozen, "pb/local_p10")
    instant = session_brief_time("CN", "2026-12-14")

    def replay(row, asset, key, cutoff, bindings):
        return series(), dict(
            collected_at=row["published_at"],
            published_at=row["published_at"],
            evidence=dict(publication_id=row["id"], payload_sha256="a" * 64),
        )

    monkeypatch.setattr(evidence.receipts, "_replay_publication", replay)
    b = evidence.EvidenceBatch(db, v, instant - timedelta(microseconds=1))
    assert not b.review(*five, [])["evidence"] and not b.counts
    b = evidence.EvidenceBatch(db, v, instant)
    first = b.review(*five, [])
    assert first["progress"]["passed"] == 1 and len(first["progress"]["pending"]) == 19
    assert first["state"] == "候选补证进行中" and first["eligible"] is False
    assert b.review(*ten, [])["progress"]["passed"] == 1
    assert b.counts == {"read": 1, "replayed": 1, "computed": 2}
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO dashboard_publications VALUES(2,'h30269_pb','2026-12-14T10:00:00.000001Z','b','{}')")
    b = evidence.EvidenceBatch(db, v, instant)
    assert b.review(*five, first["evidence"])["evidence"] == first["evidence"]
    assert b.counts == {"read": 1, "reused": 1}
    with sqlite3.connect(db) as c:
        c.execute("UPDATE dashboard_publications SET payload='[1]' WHERE id=1")
    for full in (False, True):
        b = evidence.EvidenceBatch(db, v, instant, full=full)
        changed = b.review(*five, first["evidence"])
        assert changed["progress"]["failed"] == ["2026-12-14"]
        assert "修订" in changed["evidence"][0]["reason"]


def test_all_due_dates_required_and_no_automatic_grant(frozen, tmp_path, monkeypatch):
    plan, item, variant = candidate(frozen, "dy/local_p10")
    b = evidence.EvidenceBatch(tmp_path / "none", frozen[0], session_brief_time("CN", plan["validation_end"]))
    monkeypatch.setattr(b, "daily", lambda r, d, p: dict(date=d, dimensions=evidence.PASS))
    out = b.review(plan, item, variant, [])
    assert out["progress"]["passed"] == 20 and out["state"] == "三维合格，待发布资格版本" and not out["eligible"]
    short = deepcopy(plan)
    short["sessions"].pop(2)
    with pytest.raises(ValueError, match="日历"):
        b.review(short, item, variant, [])
    with pytest.raises(ValueError, match="到期"):
        evidence.EvidenceBatch(tmp_path / "none", frozen[0], catalog._timestamp(plan["expires_at"])).review(
            plan, item, variant, []
        )
    with pytest.raises(ValueError, match="实现"):
        b.review(dict(plan, implementations={"dashboard_metrics.py:percentile": "f" * 64}), item, variant, [])


def test_equity_waits_for_first_session_and_requires_matching_original(tmp_path, monkeypatch, reviewed):
    from investment_assistant import dashboard_sources
    from investment_assistant.brkb_calibrated_model import SOURCE_CACHE_KEY

    frozen = reviewed
    plan, item, variant = candidate(frozen, "parent_equity_usd")
    db = tmp_path / "primary"
    sha = hashlib.sha256(b"test filing").hexdigest()
    p = tmp_path / (SOURCE_CACHE_KEY + "-inputs") / (sha + ".html")
    p.parent.mkdir()
    p.write_bytes(b"test filing")
    t = "2027-03-02T00:00:00Z"
    row = dict(
        accession="0001193125-27-123456",
        report_date="2026-12-31",
        filed="2027-02-26",
        form="10-K",
        url="https://www.sec.gov/Archives/edgar/data/1067983/000119312527123456/value.htm",
        release_date="2027-02-26",
        effective_date="2027-02-27",
        share_date="2026-12-31",
        raw_sha256=sha,
        parent_equity_usd=3002,
        class_a_shares=1,
        class_b_shares=1,
        equivalent_b_shares=1501,
        book_value_per_b_share=2,
    )
    check = dict(
        status="passed",
        latest_accession=row["accession"],
        latest_report_date=row["report_date"],
        checked_at=t,
        originals=[dict(accession=row["accession"], sec_sha256=sha)],
    )
    series = dict(
        source=plan["rule"]["source"],
        source_version=plan["rule"]["source_version"],
        reports=[row],
        collected_at=t,
        verification=check,
    )
    rec = dict(
        snapshot=dict(series=dict(financials=series)), evidence=dict(collected_at=t, snapshot_id="x", admission_id="y")
    )
    calls = []

    def receive(db, asset, day, cutoff):
        calls.append(day)
        return rec

    monkeypatch.setattr(evidence.values, "_quant_receipt", receive)
    monkeypatch.setattr(dashboard_sources, "berkshire_filing", lambda raw, filing: row.copy())
    monkeypatch.setattr(evidence, "discover_filing", lambda *a: None)
    deadline = session_brief_time("US", "2027-03-01")
    b = evidence.EvidenceBatch(db, frozen[0], deadline)
    assert b.review(plan, item, variant, [])["progress"]["pending"] == ["2026-12-31"] and not calls
    with pytest.raises(ValueError, match="到期缺报"):
        evidence.EvidenceBatch(db, frozen[0], session_brief_time("US", plan["validation_end"])).review(
            plan, item, variant, []
        )
    monkeypatch.setattr(evidence, "discover_filing", lambda *a: row)
    assert b.review(plan, item, variant, [])["progress"]["passed"] == 1 and calls == ["2027-03-01"]
    series["collected_at"] = "2027-03-02T01:00:00.000001Z"
    with pytest.raises(ValueError, match="超时"):
        b.review(plan, item, variant, [])
    series["collected_at"] = t
    check["amendments"] = [dict(report_date=row["report_date"])]
    with pytest.raises(ValueError, match="修订"):
        b.review(plan, item, variant, [])
    check.pop("amendments")
    series["reports"].append(row.copy())
    with pytest.raises(ValueError, match="重述"):
        b.review(plan, item, variant, [])
    series["reports"].pop()
    p.write_bytes(b"changed")
    with pytest.raises(ValueError, match="指纹"):
        b.review(plan, item, variant, [])


@pytest.mark.parametrize("changed", ["market_clock.py:sessions", "market_clock.py:calendar"])
def test_replay_rejects_other_implementations(frozen, tmp_path, monkeypatch, changed):
    plan = candidate(frozen, "pb/local_p5")
    batch = evidence.EvidenceBatch(tmp_path / "none.db", frozen[0], session_brief_time("CN", "2026-12-14"))
    original = evidence.implementation_hash
    monkeypatch.setattr(evidence, "implementation_hash", lambda ref: "0" * 64 if ref == changed else original(ref))
    with pytest.raises(ValueError, match="候选核验实现已变化"):
        batch.review(*plan, [])
