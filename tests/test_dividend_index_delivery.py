import json
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant.dividend_index import DividendIndex
from investment_assistant.dividend_index_verdicts import reconcile_scores, unresolved
from investment_assistant.explanation import additive_explanation
from investment_assistant.pipeline import digest
from investment_assistant.score_admission import make_admission, persist_admission, read_admission
from investment_assistant.score_refresh import data_revision
from investment_assistant.scoring import SCORE_SCHEMA
from investment_assistant.source_errors import SourceReadError
from investment_assistant.storage import connection, initialize

DAYS = ["2026-11-19", "2026-11-20", "2026-11-23"]
TARGET = DAYS[-1]
NOW = datetime(2026, 11, 23, 10, tzinfo=UTC)
VERSION = "159209-PCDD-RESEARCH-OBS-v1"


def row(d, value):
    return dict(tradeDate=d.replace("-", ""), indexCode=DividendIndex.code, close=value)


def capture(primary=(70.0, 80.0, None), current=(80.0, 85.0)):
    official = dict(
        index_code=DividendIndex.code,
        start=DAYS[1],
        target=TARGET,
        response=dict(
            code=200, success=True, data=[row(d, v) for d, v in zip(DAYS[1:], current, strict=False) if v is not None]
        ),
    )
    return dict(
        index=[dict(date=d, stockCode="932315", r_cp=v) for d, v in zip(DAYS, primary, strict=False)],
        official_index=official,
    )


def resolve(macro, previous=None):
    return DividendIndex.resolve(macro, DAYS, {DAYS[0]: 70.0, "2026-11-24": 91.0}, previous or {})


def test_fallback_then_exact_match_excludes_future_and_does_not_change_score_revision():
    values, first = resolve(capture())
    values2, later = resolve(capture(primary=(70, 80, 85)), values)
    assert values == values2 == dict(zip(DAYS, [70.0, 80.0, 85.0], strict=False))
    assert all(type(v) is float for v in [*values.values(), *values2.values()])
    assert first["status"] == "fallback" and first["lixinger_dates_pending"] == [TARGET]
    assert later["status"] == "matched" and later["lixinger_dates_pending"] == []

    def snap(vals, result):
        return {
            "series": {
                "index_total": {
                    "source_version": DividendIndex.version,
                    "index_delivery": result,
                    "observations": [dict(date=d, value=v) for d, v in vals.items()],
                }
            }
        }

    assert data_revision(snap(values, first)) == data_revision(snap(values2, later))


def test_empty_primary_uses_full_independently_anchored_official_series():
    m = capture()
    m["index"] = []
    m["official_index"]["start"] = DAYS[0]
    m["official_index"]["response"]["data"].insert(0, row(DAYS[0], 70))
    values, result = resolve(m)
    assert values[TARGET] == 85 and result["lixinger_dates_pending"] == DAYS
    m["official_index"]["response"]["data"].pop(0)
    with pytest.raises(SourceReadError) as missing:
        resolve(m)
    assert missing.value.evidence["missing"][0]["dates"] == [DAYS[0]]


def test_primary_only_and_both_missing_have_distinct_evidence():
    m = capture(primary=(70.0, 80.0, 85.0), current=())
    m["official_index"].update(failure={"classification": "transport", "retryable": True})
    assert resolve(m)[1]["csindex_dates_pending"] == [TARGET]
    m["index"][-1]["r_cp"] = None
    with pytest.raises(SourceReadError) as failed:
        resolve(m)
    assert failed.value.evidence["index_delivery"]["status"] == "source_unavailable"
    ordinary = capture(current=(80.0, None))
    with pytest.raises(SourceReadError) as missing:
        resolve(ordinary)
    assert missing.value.evidence["missing"] == [dict(series="index_total", field="r_cp", dates=[TARGET])]
    assert missing.value.evidence["index_delivery"]["status"] == "both_missing"


@pytest.mark.parametrize(
    "bad",
    [
        "object",
        "weekend",
        "after",
        "duplicate",
        "negative",
        "nan",
        "empty",
        "unanchored",
        "revision",
        "previous",
        "prefix",
    ],
)
def test_a_response_cannot_impersonate_an_admitted_value(bad):
    macro = capture()
    data = macro["official_index"]["response"]["data"]
    if bad == "object":
        data[-1]["indexCode"] = "932315"
    if bad == "weekend":
        data[-1]["tradeDate"] = "20261122"
    if bad == "after":
        data[-1]["tradeDate"] = "20261124"
    if bad == "duplicate":
        data.append(dict(data[-1]))
    if bad == "negative":
        data[-1]["close"] = -5
    if bad == "nan":
        data[-1]["close"] = float("nan")
    if bad == "empty":
        macro["official_index"]["response"] = {"data": []}
    if bad == "unanchored":
        del data[0]
    if bad == "revision":
        data[0]["close"] = 81
    if bad == "prefix":
        macro["index"][0]["r_cp"] = 71
    prev = {TARGET: 86} if bad == "previous" else {}
    with pytest.raises((SourceReadError, ValueError)) as caught:
        resolve(macro, prev)
    if bad in ("revision", "previous", "prefix"):
        assert caught.value.evidence["classification"] == "source_value_conflict"


def test_previous_release_day_and_pending_dates_determine_one_bounded_request(monkeypatch):
    seen = []

    def fake(start, end):
        seen.append((start, end))
        return {"code": 200, "success": True, "data": []}

    monkeypatch.setattr(DividendIndex, "query", fake)
    m = capture()
    DividendIndex.capture(m["index"], TARGET, DAYS, [])
    DividendIndex.capture(m["index"], TARGET, DAYS, [DAYS[1]])
    assert seen == [(DAYS[1], TARGET), (DAYS[0], TARGET)]


def test_bound_conflict_and_later_agreement_protect_the_originals(tmp_path):
    from investment_assistant.score_admission import SCHEMA

    path = tmp_path / "model.sqlite"
    initialize(path, symbol="159209")
    expected = {}
    with connection(path) as conn:
        conn.executescript(SCORE_SCHEMA + SCHEMA)
        conn.execute(
            "INSERT INTO runs(id,target,started_at,status,mode) VALUES (?,?,?,'running','test')",
            ("writer", TARGET, NOW.isoformat()),
        )
        for i, day in enumerate(DAYS):
            points = dict(zip(DAYS[: i + 1], [100, 80, 85][: i + 1], strict=False))
            s = {"series": {"index_total": {"observations": [dict(date=d, value=v) for d, v in points.items()]}}}
            sid = digest(s)
            r = additive_explanation(dict(input_snapshot_id=sid), [dict(id="drawdown", coefficient=0.5, subscore=5)])
            rid = r["record_id"]
            expected[day] = (rid, sid)
            conn.execute("INSERT INTO score_snapshots VALUES(?,?,?)", (sid, NOW.isoformat(), json.dumps(s)))
            conn.execute(
                "INSERT INTO score_records VALUES(?,?,?,?,?,?,?,?)",
                (rid, "159209", day, VERSION, "original", NOW.isoformat(), sid, json.dumps(r)),
            )
            persist_admission(conn, make_admission(day, VERSION, NOW, snapshot=s, record_id=rid))
        failure = {
            "classification": "source_value_conflict",
            "conflicts": {DAYS[1]: {"csindex": 80, "lixinger": 81, "previous": 80}},
        }
        result = dict(status="missing", target=TARGET, model_version=VERSION, source_failure=failure)
        reconcile_scores(conn, result, None, NOW + timedelta(minutes=1), "writer")
        blocked = unresolved(conn, TARGET)
        assert [(r["target"], r["record_id"], r["snapshot_id"]) for r in blocked] == [(DAYS[1], *expected[DAYS[1]])]
        assert read_admission(conn, TARGET, VERSION)["status"] == "passed"
        result.update(status="complete", source_failure=None)
        for fresh, expected_status in [({}, "blocked"), ({DAYS[1]: 81}, "blocked"), ({DAYS[1]: 80}, "passed")]:
            reconcile_scores(
                conn,
                result,
                {"index_delivery": dict(matched_values=fresh, capture={"sha256": "witness"})},
                NOW + timedelta(minutes=2),
                "writer",
            )
            assert read_admission(conn, DAYS[1], VERSION)["status"] == expected_status
        assert conn.execute("SELECT count(*) FROM score_records").fetchone()[0] == 3


def test_a_known_conflict_survives_an_unbound_retry_and_a_single_source(tmp_path):
    from investment_assistant.dividend_index_verdicts import disputed_dates
    from investment_assistant.score_admission import SCHEMA

    path = tmp_path / "model.sqlite"
    initialize(path, symbol="159209")
    with connection(path) as conn:
        conn.executescript(SCORE_SCHEMA + SCHEMA)
        # Before an original even exists the conflict must not disappear across retries.
        failure = dict(classification="source_value_conflict", conflicts={TARGET: dict(lixinger=85, csindex=84)})
        conn.execute(
            "INSERT INTO score_attempts(target,attempted_at,status,payload) VALUES(?,?,'missing',?)",
            (TARGET, NOW.isoformat(), json.dumps(dict(source_failure=failure))),
        )
        assert disputed_dates(conn, TARGET) == [TARGET]
    _, _, disputed = DividendIndex.previous(path, TARGET)
    for primary, official in [((70.0, 80.0, 85.0), (80.0, None)), ((70.0, 80.0, None), (80.0, 85.0))]:
        m = capture(primary, official)
        m["official_index"]["disputed_dates"] = disputed
        with pytest.raises(SourceReadError) as waiting:
            resolve(m)
        assert waiting.value.evidence["classification"] == "index_conflict_pending"
    m = capture(primary=(70.0, 80.0, 85.0))
    m["official_index"]["disputed_dates"] = disputed
    assert resolve(m)[1]["reconciled_index_dates"] == [TARGET]
    with connection(path) as conn:
        conn.execute(
            "INSERT INTO score_attempts(target,attempted_at,status,payload) VALUES(?,?,'complete',?)",
            (TARGET, NOW.isoformat(), json.dumps(dict(reconciled_index_dates=disputed))),
        )
        assert disputed_dates(conn, TARGET) == []


def test_independent_block_remains_after_later_conflict_and_agreement(tmp_path):
    from investment_assistant.dividend_index_verdicts import preserve_independent_block
    from investment_assistant.score_admission import SCHEMA

    path = tmp_path / "model.sqlite"
    initialize(path, symbol="159209")
    with connection(path) as conn:
        conn.executescript(SCORE_SCHEMA + SCHEMA)
        conn.execute(
            "INSERT INTO runs(id,target,started_at,status,mode) VALUES (?,?,?,'running','test')",
            ("writer", TARGET, NOW.isoformat()),
        )
        d = DAYS[1]
        original = {"symbol": "159209", "series": {"index_total": {"observations": [dict(date=d, value=80)]}}}
        sid = digest(original)
        rid = "original"
        conn.execute("INSERT INTO score_snapshots VALUES(?,?,?)", (sid, NOW.isoformat(), json.dumps(original)))
        conn.execute(
            "INSERT INTO score_records VALUES(?,?,?,?,?,?,?,?)",
            (rid, "159209", d, VERSION, "original", NOW.isoformat(), sid, json.dumps(dict(input_snapshot_id=sid))),
        )
        persist_admission(conn, make_admission(d, VERSION, NOW, snapshot=original, record_id=rid))
        independent = make_admission(
            d,
            VERSION,
            NOW + timedelta(minutes=1),
            reasons=[dict(rule="required_inputs", source_failure={"classification": "permission"})],
        )
        persist_admission(conn, independent)
        failure = dict(
            classification="source_value_conflict", conflicts={d: dict(csindex=80, lixinger=81, previous=80)}
        )
        result = dict(status="missing", target=TARGET, model_version=VERSION, source_failure=failure)
        reconcile_scores(conn, result, None, NOW + timedelta(minutes=2), "writer")
        reconcile_scores(
            conn,
            {**result, "status": "complete", "source_failure": None},
            {"index_delivery": dict(matched_values={d: 80}, capture={"sha256": "evidence"})},
            NOW + timedelta(minutes=3),
            "writer",
        )
        assert read_admission(conn, d, VERSION) == independent
    assert preserve_independent_block(path, d, VERSION, failure) == independent


def test_official_null_and_timestamp_shift_cannot_impersonate_the_target():
    m = capture(primary=(70.0, 80.0, 85.0))
    m["official_index"]["response"]["data"][-1]["close"] = None
    assert resolve(m)[1]["status"] == "primary"
    m["index"][-1]["date"] = "2026-11-23T23:59:00Z"
    with pytest.raises(ValueError, match="时区"):
        resolve(m)
