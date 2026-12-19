import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant.asset_catalog import DATASETS, LIXINGER_INDEX_FIELDS
from investment_assistant.dashboard_store import SCHEMA
from investment_assistant.incident_history import apply_source_notices
from investment_assistant.issue_group_presentation import render_groups
from investment_assistant.source_notices import read_source_notices
from investment_assistant.storage import initialize

A, B = "ndx_pe", "ndx_pb"
CN = "a500_pe"
EXPIRED = {
    "source": "lixinger",
    "http_status": 403,
    "classification": "permission",
    "stage": "http",
    "retryable": False,
    "provider_code": 0,
    "provider_reason": "expired",
}
UNKNOWN = {
    "source": "lixinger",
    "http_status": 403,
    "classification": "permission",
    "stage": "http",
    "retryable": False,
}


class Journal:
    def __init__(self, tmp_path):
        self.path = tmp_path / "runtime.sqlite"
        initialize(self.path)
        self.conn = sqlite3.connect(self.path)
        for sql in SCHEMA:
            self.conn.execute(sql)
        self.n = 0

    def line(
        self, key, day, *, after=None, raw=None, failure=None, target=None, mode="dashboard_scheduled", damaged=None
    ):
        self.n += 1
        run = str(self.n)
        target = target or day
        at = datetime.fromisoformat(after or day + "T23:30:00+00:00") + timedelta(seconds=self.n)
        stamp = at.astimezone(UTC).isoformat()
        self.conn.execute(
            "insert into runs(id,target,started_at,finished_at,status,mode) values(?,?,?,?,?,?)",
            (run, target, stamp, stamp, "failed" if failure else "complete", mode),
        )
        self.conn.execute(
            "insert into dashboard_runs values(?,?,?,?)", (run, key, target, json.dumps([{"source_failure": failure}]))
        )
        if not failure:
            dates = raw or [day]
            rows = [{"date": d, "value": 24.0 + j} for j, d in enumerate(dates)]
            metric = LIXINGER_INDEX_FIELDS[key]
            pre = metric.split(".")[0]
            subject = DATASETS[key]["subject"]
            point = {"stockCode": subject, "date": day, metric: rows[-1]["value"]}
            stats = {}
            for y in ("5", "10"):
                m = f"{pre}.y{y}.mcw.cvpos"
                point[m] = 0.1
                stats[y] = {
                    "metric": m,
                    "date": day,
                    "subject": subject,
                    "source": "lixinger",
                    "window": "y" + y,
                    "raw_value": 0.1,
                    "value": 10.0,
                    "current_value": point[metric],
                }
            if damaged == "stat":
                point[f"{pre}.y10.mcw.cvpos"] = 0.8
            payload = {
                "key": key,
                "source": "lixinger",
                "subject": subject,
                "source_metric": metric,
                "source_url": "https://open.lixinger.com/api/" + DATASETS[key]["market"].lower() + "/index/fundamental",
                "observations": rows,
                "raw_response": {"data": [{"date": r["date"], "stockCode": subject, metric: r["value"]} for r in rows]},
                "provider_percentiles": stats,
                "provider_percentile_response": {"data": [point]},
            }
            if damaged == "raw":
                payload["raw_response"]["data"][0][metric] = 999.0
            self.conn.execute(
                "insert into dashboard_publications(key,run_id,revision,published_at,payload) values(?,?,?,?,?)",
                (key, run, run, stamp, json.dumps(payload)),
            )
        self.conn.commit()
        return at

    def notices(self, stamp, market="US", since=None):
        return read_source_notices(self.path, stamp, market=market, since=since)


@pytest.fixture
def journal(tmp_path):
    store = Journal(tmp_path)
    yield store
    store.conn.close()


@pytest.mark.parametrize('case', ['same_day', 'new_day', 'revised', 'permission', 'missing_percentile', 'different_run'])
def test_repeated_read_needs_matching_publication_and_transport_receipt(journal, case):
    from investment_assistant.source_notices import verify_repeated_index_reads

    j = journal
    day = '2026-12-08'
    j.line(CN, day, damaged='stat' if case == 'missing_percentile' else None)
    j.conn.execute("""UPDATE dashboard_publications SET payload=json_set(payload,'$.source_admission.binding',?)""",
                   ('dashboard/' + CN,))
    target = '2026-12-09' if case == 'new_day' else day
    timeout = dict(classification='transport', retryable=True, error_type='TimeoutError')
    at = j.line(CN, target, failure=EXPIRED if case == 'permission' else timeout)
    if case == 'revised':
        at = j.line(CN, day, damaged='raw')
    group = dict(kind='collection', source='lixinger', history_pending=True, datasets=[CN],
                 pending_targets=[target], retry_runs=['3' if case == 'different_run' else '2'])
    verify_repeated_index_reads(j.conn, [group], at)
    assert group['history_pending'] is (case != 'same_day')
    if case == 'same_day':
        assert group['verified_retry_publication']['publication_id'] == 1


def test_one_session_allowed_then_two_distinct_due_sessions_rechecked(journal):
    j = journal
    j.line(A, "2026-11-24")
    for hour in (6, 8):
        # Thanksgiving. The Nov 25 US session is still within the one-session allowance.
        at = j.line(A, "2026-11-25", after=f"2026-11-26T{hour:02}:00:00+00:00", failure=UNKNOWN)
    assert j.notices(at)[0]["stage"] == "observed"
    a = j.line(A, "2026-11-27", failure=UNKNOWN)
    assert j.notices(a)[0]["stage"] == "observed"
    b = j.line(A, "2026-11-27", failure=UNKNOWN)
    i = j.notices(b)[0]
    assert i["stage"] == "brief" and i["missing_dates"][A] == ["2026-11-25", "2026-11-27"]
    for _ in range(3):
        t = j.line(A, "2026-11-27", failure=UNKNOWN)
    assert j.notices(t)[0]["transitions"] == i["transitions"]
    for _ in range(2):
        t = j.line(A, "2026-11-30", after="2026-12-01T04:00:00+00:00", failure=UNKNOWN)
    assert j.notices(t)[0]["stage"] == "persistent"
    t = j.line(A, "2026-11-30", after="2026-12-01T05:00:00+00:00", failure=EXPIRED)
    issue = j.notices(t)[0]
    assert issue["generation"] == i["generation"] and [e["stage"] for e in issue["transitions"]] == [
        "observed",
        "brief",
        "persistent",
        "action",
    ]
    assert issue["title"] == "理杏仁美股指数需续期" and "请续订" in issue["action"]
    # State at the earlier cutoff cannot import the later refusal.
    assert j.notices(b)[0]["stage"] == "brief"


def test_only_exact_fields_true_source_days_and_statistics_can_close_scope(journal):
    j = journal
    for key in (A, B, CN):
        j.line(key, "2026-11-24")
    for key in (A, B):
        t = j.line(key, "2026-11-27", failure=EXPIRED)
    active = j.notices(t)[0]
    assert active["open_fields"] == sorted([A, B]) and not j.notices(t, market="CN")
    assert "理杏仁" in render_groups(apply_source_notices([], [active]))
    four = ["2026-11-25", "2026-11-27", "2026-11-30", "2026-12-01"]
    now = "2026-12-02T10:00:00+00:00"
    for damaged in ["stat", "raw"]:
        t = j.line(B, "2026-12-01", after=now, raw=four, damaged=damaged)
        assert B in j.notices(t)[0]["open_fields"]
    t = j.line(B, "2026-12-01", after=now, raw=four[1:])
    missing = j.notices(t)[0]
    assert missing["recovery_evidence"][B]["missing_dates"] == four[:1]
    t = j.line(B, "2026-12-01", after=now, raw=four)
    part = j.notices(t)[0]
    assert part["stage"] == "partial" and part["open_fields"] == [A] and part["recovered_fields"] == [B]
    t = j.line(A, "2026-12-01", after=now, raw=four)
    done = j.notices(t)[0]
    assert done["stage"] == "recovered" and done["generation"] == active["generation"]
    assert [x["stage"] for x in done["transitions"]] == ["action", "partial", "recovered"]
    assert apply_source_notices([], [done]) == []
    assert j.notices(t + timedelta(days=8)) == []
    assert j.notices(t + timedelta(days=8), since=active_time(active))[0]["stage"] == "recovered"


def active_time(n):
    return datetime.fromisoformat(n["first_seen"])


def test_ordinary_http_error_and_retained_or_local_work_do_not_request_renewal(journal):
    j = journal
    j.line(A, "2026-11-24")
    t = j.line(A, "2026-11-25", after="2026-11-26T04:00:00+00:00", failure=UNKNOWN)
    assert j.notices(t)[0]["stage"] == "observed"
    t = j.line(A, "2026-11-27", failure=EXPIRED, mode="dashboard_retained")
    assert j.notices(t)[0]["stage"] == "observed"
    t = j.line(A, "2026-11-27", failure={**EXPIRED, "source": "other"})
    assert j.notices(t)[0]["stage"] == "observed"
    t = j.line(CN, "2026-11-24")
    t = j.line(CN, "2026-11-25", failure=EXPIRED)
    assert j.notices(t, market="CN")[0]["scope"] == "cn/index/fundamental"


def test_market_close_feed_requires_rechecked_sessions_and_actual_same_fund_close_and_factor(journal, monkeypatch):
    from investment_assistant import source_notices
    from investment_assistant.cn_prices import fetch_cn_prices
    from investment_assistant.market_clock import sessions

    j = journal
    key = "price:159209"
    asset = next(a for a in source_notices.ASSETS if a["symbol"] == "159209") | {"history_start": "2026-11-24"}
    monkeypatch.setattr(source_notices, "ASSETS", [asset])

    def put(day, damage=False):
        at = j.line(A, day)
        run = str(j.n)

        def records(api, params, fields):
            names = fields.split(",")
            values = [
                ["159209.SZ", d.replace("-", ""), 1.2 if api == "fund_daily" else 1.0]
                for d in sessions("2026-11-24", day, "CN")
            ]
            return {"code": 0, "data": {"fields": names, "items": values}}

        payload = fetch_cn_prices(asset, day, records)
        payload.update(source="tushare", symbol="159209", target=day, source_admission={"binding": "dashboard/" + key})
        if damage:
            payload["rows"][1]["close"] = 99
        j.conn.execute("update dashboard_runs set key=? where run_id=?", (key, run))
        j.conn.execute(
            "update dashboard_publications set key=?,payload=? where run_id=?", (key, json.dumps(payload), run)
        )
        j.conn.commit()
        return at

    put("2026-11-24")
    failure = {"source": "tushare", "http_status": 503, "classification": "http", "retryable": True}
    for day, stage in [("2026-11-25", "brief"), ("2026-11-26", "persistent")]:
        for _ in range(2):
            at = j.line(key, day, failure=failure)
        notice = j.notices(at, "CN")[0]
        assert (notice["source"], notice["stage"]) == ("tushare", stage)
    at = put("2026-11-27", damage=True)
    assert j.notices(at, "CN")[0]["stage"] == "persistent"
    at = put("2026-11-27")
    recovered = j.notices(at, "CN")[0]
    assert recovered["stage"] == "recovered" and recovered["recovery_evidence"][key]["complete"]


def test_long_active_generation_and_new_issue_after_recovery(journal):
    j = journal
    j.line(A, "2026-11-24")
    at = j.line(A, "2026-11-27", failure=EXPIRED)
    generation = j.notices(at)[0]["generation"]
    t = at + timedelta(days=25)
    past = j.notices(t, since=t - timedelta(days=1))
    assert past[0]["generation"] == generation and past[0]["stage"] == "action"
    t = j.line(A, "2026-11-27", raw=["2026-11-25", "2026-11-27"])
    newer = j.line(A, "2026-11-30", failure=EXPIRED)
    assert [(n["stage"], n["generation"] == generation) for n in j.notices(newer)] == [
        ("recovered", True),
        ("action", False),
    ]


def _series_pub(j, key, after, target, source, rows, **extra):
    stamp = j.line(A, target, after=after)
    record = {
        "key": key,
        "subject": key,
        "source": source,
        "calendar": DATASETS[key]["calendar"],
        "observations": [{"date": day, "value": value} for day, value in rows],
        **extra,
    }
    j.conn.execute("update dashboard_runs set key=? where run_id=?", (key, str(j.n)))
    j.conn.execute(
        "update dashboard_publications set key=?, payload=? where run_id=?", (key, json.dumps(record), str(j.n))
    )
    j.conn.commit()
    return stamp


def test_fred_known_publisher_observations_are_rechecked_by_release_date_and_require_real_values(journal):
    from investment_assistant.quality_store import SCHEMA as quality_schema
    from investment_assistant.source_release import _seal

    j = journal
    j.conn.executescript(quality_schema)
    key = "DFII10"
    old = "2026-11-23"
    day1, day2 = "2026-11-24", "2026-11-25"

    def evidence(day, next_day, stamp):
        receipt = dict(
            status="verified",
            series_id=key,
            last_observation_date=day,
            last_value=2.0,
            next_release_date=next_day,
            checked_at=stamp,
            provider_updated_at=stamp,
            raw_sha256="a" * 64,
            url="https://fred.stlouisfed.org/series/" + key,
        )
        return {**receipt, "evidence_id": _seal(receipt)}

    def recheck(day, next_day, stamp, repeat=None):
        e = repeat or evidence(day, next_day, stamp)
        payload = {"release_checks": {key: {"status": "verified", "checked_at": e["checked_at"], "evidence": e}}}
        j.conn.execute(
            "insert into quality_reports values(?,?,?,?,?,?)", (stamp, "light", day, stamp, "r", json.dumps(payload))
        )
        j.conn.commit()
        return e, datetime.fromisoformat(stamp)

    _series_pub(j, key, old + "T23:31:00+00:00", old, "fred", [(old, 1.0)])
    _, stamp = recheck(old, day1, "2026-11-24T09:00:00+00:00")
    assert j.notices(stamp) == []
    e, stamp = recheck(day1, day2, "2026-11-25T08:00:00+00:00")
    _, stamp = recheck(day1, day2, "2026-11-25T08:15:00+00:00", repeat=e)
    assert j.notices(stamp) == []
    _, stamp = recheck(day1, day2, "2026-11-25T09:00:00+00:00")
    assert j.notices(stamp)[0]["stage"] == "brief"
    for hour in (8, 9):
        _, stamp = recheck(day2, "2026-11-27", f"2026-11-26T{hour:02}:00:00+00:00")
    assert j.notices(stamp)[0]["stage"] == "persistent"
    for wrong in (True, False):
        at = "2026-11-26T11:00:00+00:00"
        stamp = _series_pub(
            j,
            key,
            at,
            day2,
            "fred",
            [(old, 1.0), (day1, 8.0 if wrong else 2.0), (day2, 2.0)],
            raw_sha256="d" * 64,
            source_receipt={"series_id": key, "raw_sha256": "d" * 64},
            release_evidence=evidence(day2, "2026-11-27", at),
        )
        note = j.notices(stamp)[0]
        assert note["stage"] == ("persistent" if wrong else "recovered")


def test_fred_verified_late_requires_actual_post_deadline_checks_and_h10_allowance(journal):
    from investment_assistant.source_notice_releases import _fred_fact
    from investment_assistant.source_release import _seal

    def fact(key, last, promised, stamp):
        body = dict(
            status="verified",
            series_id=key,
            last_observation_date=last,
            last_value=12.0,
            next_release_date=promised,
            checked_at=stamp,
            raw_sha256="f" * 64,
            url="https://fred.stlouisfed.org/series/" + key,
        )
        return _fred_fact(key, {**body, "evidence_id": _seal(body)}, datetime.fromisoformat(stamp), last)

    assert fact("VXNCLS", "2026-11-24", "2026-11-27", "2026-11-27T23:10:00+00:00") is None
    proof = fact("VXNCLS", "2026-11-24", "2026-11-27", "2026-11-28T10:00:00+00:00")
    assert proof["due"] == "2026-11-27" and proof["points"] == {}
    assert fact("DEXCHUS", "2026-11-24", "2026-11-25", "2026-11-27T23:10:00+00:00") is None


def test_dxy_no_claim_from_missing_holiday_or_live_bar_and_only_raw_closed_bars_can_recover(journal):
    key = "DX-Y.NYB"
    j = journal
    old, d1, d2 = "2026-11-25", "2026-11-27", "2026-11-30"

    def publish(after, day, actual, projected):
        raw = {
            "chart": {
                "result": [
                    {
                        "meta": {"symbol": key, "currency": "USD", "exchangeTimezoneName": "America/New_York"},
                        "timestamp": [int(datetime.fromisoformat(d + "T15:00:00+00:00").timestamp()) for d in actual],
                        "indicators": {"quote": [{"close": [101.0 for d in actual]}]},
                    }
                ]
            }
        }
        return _series_pub(j, key, after, day, "yahoo-chart", [(d, 101.0) for d in projected], raw_response=raw)

    for hour in (6, 7):
        # Thanksgiving morning in New York, no confirmed Thanksgiving observation.
        stamp = publish(f"2026-11-27T{hour:02}:01:00+00:00", d1, [old, d1], [old])
        assert j.notices(stamp, "CN") == []
    for hour in (6, 7):
        stamp = publish(f"2026-11-28T{hour:02}:01:00+00:00", d1, [old, d1], [old])
    assert j.notices(stamp, "CN")[0]["stage"] == "brief"
    for hour in (6, 7):
        stamp = publish(f"2026-12-01T{hour:02}:01:00+00:00", d2, [old, d1, d2], [old])
    assert j.notices(stamp, "CN")[0]["stage"] == "persistent"
    stamp = publish("2026-12-01T08:01:00+00:00", d2, [old, d1, d2], [old, d2])
    assert j.notices(stamp, "CN")[0]["stage"] == "persistent"
    stamp = publish("2026-12-01T09:01:00+00:00", d2, [old, d1, d2], [old, d1, d2])
    end = j.notices(stamp, "CN")[0]
    assert end["stage"] == "recovered" and end["recovery_evidence"][key]["required_dates"] == [d1, d2]


    assert end["market"] == "CN" and end["source_market"] == "US" and not j.notices(stamp, "US")

def test_advancing_last_date_keeps_original_generation_until_internal_missing_date_arrives(journal):
    from investment_assistant.market_clock import sessions

    j = journal
    start = "2026-11-24"
    first_missing = "2026-11-25"
    j.line(A, start)
    first = j.line(A, "2026-11-27", failure=EXPIRED)
    generation = j.notices(first)[0]["generation"]
    dates = sessions("2026-11-27", "2026-12-22", "US")
    for day in dates:
        stamp = j.line(A, day, raw=[d for d in dates if d <= day])
        j.conn.execute(
            "update dashboard_publications set payload=json_set(payload,'$.pending_recovery_dates',json(?)) where run_id=?",
            (json.dumps([first_missing]), str(j.n)),
        )
        j.conn.commit()
    past = j.notices(stamp, since=stamp - timedelta(days=2))[0]
    assert past["generation"] == generation and past["missing_dates"][A] == [first_missing]
    assert first_missing in past["summary"] and "已有" in past["summary"]
    stamp = j.line(A, dates[-1], raw=[first_missing, *dates])
    assert j.notices(stamp, since=stamp - timedelta(days=2))[0]["stage"] == "recovered"


def test_entitlement_cannot_claim_renewal(journal):
    j = journal
    j.line(A, "2026-11-24")
    at = j.line(A, "2026-11-25", failure={**EXPIRED, "provider_reason": "entitlement"})
    issue = j.notices(at)[0]
    assert "理杏仁美股指数权限需核对" == issue["title"] and "续订" not in issue["action"]


def test_first_ever_typed_refusal_surfaces_without_publication_or_report(journal):
    at = journal.line(A, "2026-11-25", failure=EXPIRED)
    issue = journal.notices(at)[0]
    assert issue["stage"] == "action" and issue["last_good"][A] == ""
    assert issue["transitions"][0]["http_status"] == 403
    assert "缺少已核验的最近发布" in issue["summary"]


@pytest.mark.parametrize(
    "key,source,market,http,code",
    [("price:159209", "tushare", "CN", 200, -2001), ("price:BRK-B", "tiingo", "US", 403, None)],
)
def test_admitted_price_source_explicit_permission_and_transport_are_distinct(journal, key, source, market, http, code):
    failure = dict(
        source=source,
        http_status=http,
        provider_code=code,
        classification="permission",
        retryable=False,
        stage="provider" if code else "http",
    )
    at = journal.line(key, "2026-11-27", failure=failure)
    issue = journal.notices(at, market)[0]
    assert source.lower() in issue["title"].lower()
    if code:
        assert issue["stage"] == "action" and "权限" in issue["action"] and "续订" not in issue["action"]
    else:
        assert issue["stage"] == "observed" and not issue["action"]


def test_retired_gold_source_is_only_scanned_for_historical_cutoffs(journal, monkeypatch):
    from investment_assistant import source_notices

    calls = []
    monkeypatch.setattr(source_notices, "release_receipts", lambda conn, start, end, keys: calls.append(set(keys)) or [])
    first = journal.line("TIINGO_USDCNY_DAILY", "2026-12-05", failure=UNKNOWN)
    journal.notices(first - timedelta(seconds=1))
    journal.notices(first)
    assert "DEXCHUS" in calls[0]
    assert "DEXCHUS" not in calls[1] and "DFII10" in calls[1]


def test_permission_failure_survives_missing_calendar(journal, monkeypatch):
    from investment_assistant import source_notices

    def unavailable(*args):
        raise ValueError("calendar missing")

    journal.line(CN, "2026-11-24")
    stamp = journal.line(CN, "2026-11-25", failure=EXPIRED)
    monkeypatch.setattr(source_notices, "timing", unavailable)
    notice, = journal.notices(stamp, market="CN")
    assert notice["stage"] == "action"
    assert notice["failure_evidence"][CN]["provider_reason"] == "expired"
