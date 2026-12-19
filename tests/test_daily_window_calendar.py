import json
import sqlite3
from datetime import UTC, datetime

import pytest

from investment_assistant import daily_health, inspection_recovery
from investment_assistant.daily_details import render_details


@pytest.mark.parametrize(("case", "label"), [
    ("summary", "异常"), ("full", "异常"), ("other_failure", "异常"),
    ("mixed_check", "异常"), ("wrong_score_day", "异常"), ("no_raw_proof", "异常"), ("recovered", "异常"),
])
def test_calendar_distinguishes_verified_display_gaps_from_acquisition_or_score_failures(monkeypatch, case, label):
    day, observation = "2026-12-02", "2026-12-01"
    target = "DX-Y.NYB"
    now = datetime(2026, 12, 3, 1, 30, tzinfo=UTC)
    windows = [
        {"key": f"window-{n}", "rule": "observation_window", "dataset": target, "status": "limit",
         "field": f"change:{n}", "impact": "展示/统计", "target": observation, "assets": ["518850"],
         "evaluated_in_run": True, "actual": {"periods": n, "status": "incomplete_history",
                                             "value": None, "missing_dates": ["2026-11-26"]}}
        for n in (5, 20)
    ]
    if case == "mixed_check":
        windows.append({**windows[0], "rule": "identity", "key": "wrong-identity", "status": "action",
                        "actual": {"reason": "标的不匹配"}})
    score_day = observation if case == "wrong_score_day" else day
    checks = [*windows, {"key": "score", "dataset": "518850:model", "rule": "current_score",
                         "assets": ["518850"], "evaluated_in_run": True, "status": "pass",
                         "target": score_day, "actual": {"date": score_day}}]
    if case != "no_raw_proof":
        checks.append({"key": "raw", "rule": "raw_catchup", "dataset": target, "evaluated_in_run": True,
                       "status": "pass", "target": observation, "expected": observation, "actual": observation})
    items = [{k: v for k, v in w.items() if k not in {"actual", "impact"}} for w in windows]
    frozen = {"status": "issues", "incidents": [{"scope": "today", "checks": items}],
              "cells": {"cn_indicators": {"state": "abnormal", "date": day, "checks": [c["key"] for c in items]}}}
    cell = {"state": "recovered" if case == "recovered" else "partial",
            "label": "已补齐" if case == "recovered" else "—",
            "components": [{"key": target, "state": "no_record"},
                           {"key": "DEXCHUS", "state": "failed" if case == "other_failure" else "publication_wait"}]}
    monkeypatch.setattr(inspection_recovery, "current_daily", lambda *_: frozen)
    monkeypatch.setattr(daily_health, "report_validity", lambda *_: ([], []))
    monkeypatch.setattr(daily_health, "read_update_calendar", lambda *_: [{"date": day, "cells": {"cn_indicators": cell}}])
    report = {"run_id": "daily", "finished_at": now.isoformat()}
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE runs(id,mode,status,started_at,finished_at)")
        conn.execute("CREATE TABLE quality_reports(run_id,payload)")
        conn.execute("INSERT INTO quality_reports VALUES('daily',?)", (json.dumps(checks),))
        conn.create_function("diagnostic_checks", 1, lambda raw: raw)
        if case == "full":
            report["checks"] = checks
        view = daily_health.read_daily_health(conn, now, {"US": {}, "CN": {}}, None, {"latest": report}, {})
    result = view["calendar"][0]["cells"]["cn_indicators"]
    assert result["label"] == label
    assert view["cells"]["cn_indicators"]["state"] == "abnormal" and view["incidents"] == frozen["incidents"]
    if case in {"summary", "full", "recovered"}:
        text = render_details(result)
        assert all(term in text for term in ("ICE美元指数", "11/26", "5 期", "20 期", "12/02 量化评分可用"))
    else:
        assert "display_window_proof" not in result
    if case == "mixed_check":
        assert "标的不匹配" in render_details(result)
