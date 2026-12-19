import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant.interrupted_tick import _ledger
from investment_assistant.pipeline import digest
from investment_assistant.tracking import FRICTIONS, STRATEGIES


@pytest.mark.parametrize(
    "case",
    [
        "complete",
        "reviewed_pause",
        "missing_close",
        "late_close",
        "account_gap",
        "late_score",
        "changed_score",
        "new_admission",
        "missing_score",
        "unreviewed_pause",
    ],
)
def test_recovery_requires_the_same_committed_business_records(case):
    day = "2026-12-11"
    before = datetime(2026, 12, 12, 4, 57, tzinfo=UTC)
    after = before + timedelta(minutes=10)
    late = before + timedelta(minutes=1)
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE tracking_accounts(friction,strategy,payload,version,date);
            CREATE TABLE tracking_versions(id,payload);
            CREATE TABLE score_admissions(target,payload);
            CREATE TABLE score_records(id,record_kind,observed_at,payload,symbol,date,model_version);
        """)
        db.execute(
            "INSERT INTO tracking_versions VALUES('track',?)", (json.dumps(dict(model_version="v", symbol="asset")),)
        )
        for fee in FRICTIONS:
            for strategy in STRATEGIES:
                first = (fee, strategy) == (FRICTIONS[0], STRATEGIES[0])
                if first and case == "missing_close":
                    continue
                a = dict(
                    date=day,
                    tracking_id="track",
                    model_version="v",
                    phase="simulated",
                    gap="missing price" if first and case == "account_gap" else None,
                    observed_at=(late if first and case == "late_close" else before).isoformat(),
                )
                db.execute(
                    "INSERT INTO tracking_accounts VALUES(?,?,?,?,?)", (fee, strategy, json.dumps(a), "track", day)
                )
        pause = case in {"reviewed_pause", "unreviewed_pause"}
        score = dict(symbol="asset", date=day, model_version="v", record_kind="original", score=6)
        score["record_id"] = digest(score)
        if not pause and case != "missing_score":
            db.execute(
                "INSERT INTO score_records VALUES(?,?,?,?,?,?,?)",
                (
                    score["record_id"],
                    "original",
                    (late if case == "late_score" else before).isoformat(),
                    json.dumps(dict(score, score=7) if case == "changed_score" else score),
                    "asset",
                    day,
                    "v",
                ),
            )
        admission = dict(
            model_version="v",
            target=day,
            checked_at=before.isoformat(),
            record_id=None if pause else score["record_id"],
            status="blocked" if pause else "passed",
        )
        admission["id"] = digest(admission)
        db.execute("INSERT INTO score_admissions VALUES(?,?)", (day, json.dumps(admission)))
        if case == "new_admission":
            later = dict(admission, checked_at=late.isoformat())
            later["id"] = digest({k: v for k, v in later.items() if k != "id"})
            db.execute("INSERT INTO score_admissions VALUES(?,?)", (day, json.dumps(later)))
        reviewed = admission["id"] if case == "reviewed_pause" else None
        receipt = _ledger(db, "asset", day, "track", before, after, reviewed)
        if case in {"complete", "reviewed_pause"}:
            assert receipt["account_closes"] == 9
            assert receipt["score_record_ids"] == ([] if pause else [score["record_id"]])
        else:
            assert receipt is None
