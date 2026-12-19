"""A dated failure and the actual later acquisition remain separately auditable."""

import json
from datetime import datetime, timedelta

from bs4 import BeautifulSoup

from investment_assistant.asset_catalog import DATASETS
from investment_assistant.daily_presentation import render_daily
from investment_assistant.dashboard_store import SCHEMA
from investment_assistant.quality_store import SCHEMA as QUALITY_SCHEMA
from investment_assistant.source_admission import _hash
from investment_assistant.storage import connection, initialize
from investment_assistant.update_history import read_update_calendar


def test_backfill_checks_source_rows_values_time_and_admission(tmp_path):
    path = tmp_path / "runtime.sqlite"
    initialize(path)
    old, later = "2026-11-25", "2026-12-01"
    failed_at = "2026-11-26T08:00:00+00:00"
    stamp = datetime.fromisoformat("2026-12-02T14:00:00+00:00")
    with connection(path) as db:
        for ddl in SCHEMA:
            db.execute(ddl)
        db.executescript(QUALITY_SCHEMA)

        def execute(key, target, when, identity, payload=None, damage=None, selected=None):
            mode = "dashboard_scheduled"
            db.execute(
                "INSERT INTO runs(id,target,started_at,finished_at,status,mode,reason) VALUES(?,?,?,?,?,?,?)",
                (
                    identity,
                    target,
                    when,
                    when,
                    "complete" if payload else "failed",
                    mode,
                    None if payload else "HTTP 403",
                ),
            )
            attempt = {"status": "complete", "payload": payload} if payload else {"status": "failed"}
            db.execute(
                "INSERT INTO dashboard_runs(run_id,key,target,attempt_log) VALUES(?,?,?,?)",
                (identity, key, target, json.dumps([attempt])),
            )
            if payload:
                body = {**payload, "key": key, "target": target, "run_id": identity}
                if selected is not None:
                    body["observations"] = [{"date": old, "value": selected}, body["observations"][-1]]
                body["source_admission"] = {
                    "binding": "dashboard/" + key,
                    "payload_sha256": "bad" if damage else _hash(body),
                }
                db.execute(
                    "INSERT INTO dashboard_publications(key,run_id,revision,published_at,payload) VALUES(?,?,?,?,?)",
                    (key, identity, identity, when, json.dumps(body)),
                )

        for key in ("ndx_pe", "ndx_pb", "brkb_pb"):
            execute(key, old, failed_at, "failed-" + key)

        def payload(key, metric, day, value):
            subject = DATASETS[key]["subject"]
            rows = [{"date": d, "value": v} for d, v in [(day, value), (later, value + 1)]]
            return {
                "source": "lixinger",
                "subject": subject,
                "source_metric": metric,
                "observations": rows,
                "raw_response": {"data": [{"stockCode": subject, "date": r["date"], metric: r["value"]} for r in rows]},
            }

        bad = payload("ndx_pe", "pe_ttm.mcw", old, 26.0)
        bad["raw_response"]["data"][0]["stockCode"] = "another"
        execute("ndx_pe", later, stamp.isoformat(), "wrong-subject", bad)
        mismatch = payload("ndx_pe", "pe_ttm.mcw", old, 26.0)
        execute("ndx_pe", later, (stamp + timedelta(seconds=1)).isoformat(), "wrong-local", mismatch, selected=99.0)
        execute("ndx_pe", later, (stamp + timedelta(seconds=2)).isoformat(), "wrong-seal", mismatch, damage=True)
        execute(
            "ndx_pe",
            later,
            (stamp + timedelta(seconds=3)).isoformat(),
            "missing-date",
            payload("ndx_pe", "pe_ttm.mcw", "2026-11-24", 26.0),
        )
        execute("ndx_pe", later, (stamp + timedelta(seconds=5)).isoformat(), "actual-pe", mismatch)
        execute(
            "ndx_pb",
            later,
            (stamp + timedelta(seconds=10)).isoformat(),
            "actual-pb",
            payload("ndx_pb", "pb.mcw", old, 8.0),
        )

        def state(after):
            at = stamp + timedelta(seconds=after)
            row = next(r for r in read_update_calendar(db, at) if r["date"] == old)
            return row, {f["key"]: f for f in row["cells"]["us_indicators"]["components"]}

        row, fields = state(4)
        assert fields["ndx_pe"]["state"] == "failed"
        row, fields = state(7)
        assert fields["ndx_pb"]["state"] == "failed" and fields["brkb_pb"]["state"] == "failed"
        assert fields["ndx_pe"]["state"] == "recovered" and fields["ndx_pe"]["run_id"] == "actual-pe"
        assert (
            fields["ndx_pe"]["timeliness"] == "later"
            and fields["ndx_pe"]["recovery"]["failed_run_id"] == "failed-ndx_pe"
        )
        assert fields["ndx_pe"]["execution_target"] == later and fields["ndx_pe"]["recovery"]["value"] == 26.0
        row, fields = state(12)
        assert fields["ndx_pb"]["state"] == "recovered" and row["cells"]["us_indicators"]["state"] == "abnormal"
        assert fields["brkb_pb"]["state"] == "failed"
        panel = BeautifulSoup(render_daily({"calendar": [row], "markets": []}), "html.parser")
        checks = panel.select_one("#update-evidence-" + old)
        assert "正式发布" in checks.get_text() and old in checks.get_text() and "理杏仁" in checks.get_text()
        assert checks.select_one(".daily-detail-recovery") and checks.select_one(".daily-detail-problem")
        # A failed later check cannot erase the first completion, including when dates
        # for the two markets differ in the later report.
        for name, status, seconds in [("complete-check", "complete", 5), ("failed-check", "failed", 10)]:
            checked = (stamp + timedelta(seconds=seconds)).isoformat()
            report = {
                "execution_status": status,
                "targets": {"US": {"expected_session": old}, "CN": {"expected_session": later}},
            }
            db.execute(
                "INSERT INTO quality_reports VALUES(?,?,?,?,?,?)",
                (name, "light", old, checked, "sha", json.dumps(report)),
            )
        row, _ = state(7)
        assert row["inspection"]["run_id"] == "complete-check" and "previous_complete" not in row["inspection"]
        row, _ = state(12)
        assert (
            row["inspection"]["run_id"] == "failed-check"
            and row["inspection"]["previous_complete"]["run_id"] == "complete-check"
        )
        page = BeautifulSoup(render_daily({"calendar": [row], "markets": []}), "html.parser")
        assert page.find("a", href="/?tab=data&report=complete-check") and page.find(
            "a", href="/?tab=data&report=failed-check"
        )
