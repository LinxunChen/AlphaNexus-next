"""Dated cutoff, admission, and dispatch evidence for the 159209 brief review."""

import json
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path

from investment_assistant.dividend_quality_model import VERSION
from investment_assistant.notification_store import activate, state
from investment_assistant.pipeline import digest
from investment_assistant.score_admission import SCHEMA as ADMISSION_SCHEMA, make_admission
from investment_assistant.scoring import SCORE_SCHEMA
from investment_assistant.storage import connection, initialize


def stamp(day, hm):
    return datetime.fromisoformat(f"{day}T{hm}+08:00").astimezone(UTC)


def test_old_and_new_windows_count_real_eligible_scores_and_actual_regular_sends(tmp_path):
    review = run_path(str(Path(__file__).resolve().parents[1] / "scripts/review_dividend_brief.py"))["review"]
    primary, model = tmp_path / "runtime.sqlite", tmp_path / "model.sqlite"
    initialize(primary)
    initialize(model, symbol="159209")
    with connection(primary) as conn:
        conn.execute("CREATE TABLE observation_models(symbol TEXT PRIMARY KEY,path TEXT)")
        conn.execute("INSERT INTO observation_models VALUES (?,?)", ("159209", str(model)))
    with connection(model) as conn:
        conn.executescript(SCORE_SCHEMA)
        conn.execute(ADMISSION_SCHEMA)
        for day in ("2026-11-30", "2026-12-01"):
            observed = stamp(day, "18:55").isoformat()
            snapshot = dict(prices=[], requested_target=day)
            sid = digest(snapshot)
            record = dict(symbol="159209", date=day, model_version=VERSION, input_snapshot_id=sid, record_kind="original")
            rid = record["record_id"] = digest(record)
            admission = make_admission(day, VERSION, stamp(day, "18:55"), snapshot=snapshot, record_id=rid)
            conn.execute(
                "INSERT INTO score_records VALUES (?,?,?,?,?,?,?,?)",
                (rid, "159209", day, VERSION, "original", observed, sid, json.dumps(record)),
            )
            conn.execute("INSERT INTO score_snapshots VALUES (?,?,?)", (sid, observed, json.dumps(snapshot)))
            conn.execute(
                "INSERT INTO score_admissions VALUES (?,?,?,?,?,?,?)",
                (admission["id"], day, VERSION, observed, sid, rid, json.dumps(admission)),
            )
    activate(primary, stamp("2026-11-30", "17:00"))

    def send(message, session, received, status, scores, late=()):
        batch = dict(market="CN", session=session, evidence={"scores": scores}, late_scores=late)
        receipt = dict(checked_at=stamp(session, received).isoformat())
        with state(primary) as conn:
            conn.execute(
                "INSERT INTO messages VALUES (?,?,?,1,NULL,?,?)",
                (message, session, status, json.dumps({"batches": [batch]}), json.dumps(receipt)),
            )

    prior = dict(symbol="159209", target="2026-11-30", status="current", score=3.0)
    current = dict(symbol="159209", target="2026-12-01", status="current", score=4.0)
    send("old", "2026-11-30", "18:30:03", "accepted", [{**prior, "status": "missing", "score": None}])
    send("ambiguous", "2026-12-01", "19:04", "ambiguous", [current])
    send("new", "2026-12-01", "19:20", "accepted", [current, {**current, "score_kind": "ai"}], late=[prior])

    report = review(primary, "2026-11-30", stamp("2026-12-01", "19:10"))
    old, new = report["days"][:2]
    assert (old["policy_cutoff"], old["18:30"], old["19:30"]) == ("18:30", False, True)
    assert old["accepted_regular_without_current"] and not old["first_accepted_regular_with_current_at"]
    assert (new["policy_cutoff"], new["19:30"], new["state"]) == ("19:30", None, "window_open")
    assert new["ambiguous_cn_briefs"] == 1 and not new["first_accepted_regular_with_current_at"]
    assert report["policy_coverage"]["19:30"]["elapsed_sessions"] == 0

    report = review(primary, "2026-11-30", stamp("2026-12-01", "19:31"))
    old, new = report["days"][:2]
    assert not old["first_accepted_regular_with_current_at"]  # Its later supplement was a separate message.
    assert new["first_accepted_regular_with_current_at"].startswith("2026-12-01T19:20")
    assert len([x for x in new["delivery"] if x["message"] == "new"]) == 1
    assert report["coverage"]["19:30"] == {"current": 2, "elapsed_sessions": 2, "fraction": 1}
    assert report["policy_coverage"]["18:30"]["original_eligible_by_cutoff"] == 0
    assert report["policy_coverage"]["19:30"] == {
        "elapsed_sessions": 1,
        "original_eligible_by_cutoff": 1,
        "accepted_regular_with_current_as_of": 1,
        "accepted_regular_without_current_as_of": 0,
        "no_confirmed_regular_acceptance_as_of": 0,
    }
    changed_start = review(primary, "2026-12-01", stamp("2026-12-01", "19:31"))
    assert changed_start["total_return_kline_shadow_sessions"] == report["total_return_kline_shadow_sessions"]
    assert changed_start["total_return_kline_shadow_coverage"] == report["total_return_kline_shadow_coverage"]
    assert "19:30" not in report["total_return_kline_shadow_coverage"]["932315"]
