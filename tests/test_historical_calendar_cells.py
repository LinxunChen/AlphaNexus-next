import json
from datetime import datetime

import pytest

from investment_assistant import update_history
from investment_assistant.daily_details import apply_report_cells, attach_calendar_reports, render_details
from investment_assistant.quality_store import SCHEMA
from investment_assistant.storage import connection, initialize

DAY = "2026-12-02"
KEY = "DX-Y.NYB"
NOW = datetime.fromisoformat("2026-12-04T09:20:20+08:00")


@pytest.mark.parametrize("case", ["verified", "wrong_source", "other_period", "missing_point", "altered_raw",
                                  "other_report", "before_review", "wrong_target", "wrong_result", "later_receipt"])
def test_dxy_restoration_recomputes_only_registered_windows_from_the_dated_original(tmp_path, monkeypatch, case):
    import hashlib
    import sqlite3

    from investment_assistant import calendar_reviews
    from investment_assistant.dxy_quote_calendar import DXY_CHANGE_POLICY, dxy_change_days

    grid = dxy_change_days(DAY, 20)
    points = [{'date': day, 'value': 100 + i} for i, day in enumerate(grid)]
    points.append({'date': '2026-11-29', 'value': None})  # archived Sunday placeholder
    if case == 'missing_point':
        points[2]['value'] = None
    raw = json.dumps({'observations': points})
    source = {'publication_id': 9, 'dataset': KEY if case != 'wrong_source' else 'ndx_pb', 'run_id': 'source',
              'revision': 'source-revision', 'published_at': '2026-12-03T05:00:00+00:00',
              'publication_sha256': hashlib.sha256(raw.encode()).hexdigest()}
    conn = sqlite3.connect(':memory:')
    conn.executescript('''CREATE TABLE dashboard_publications(id INTEGER PRIMARY KEY,key,run_id,revision,published_at,payload);
        CREATE TABLE dashboard_runs(key,run_id,target);
        CREATE TABLE runs(id,status,revision,finished_at);''')
    conn.execute('INSERT INTO dashboard_publications VALUES(?,?,?,?,?,?)',
                 (9, source['dataset'], 'source', source['revision'], source['published_at'], raw + (' ' if case == 'altered_raw' else '')))
    conn.execute('INSERT INTO dashboard_runs VALUES(?,?,?)', (source['dataset'], 'source', DAY if case != 'wrong_target' else grid[-2]))
    conn.execute('INSERT INTO runs VALUES(?,?,?,?)', ('source', 'complete', source['revision'], source['published_at']))
    report = {'run_id': 'report', 'snapshot_sha256': 'report-sha', 'finished_at':
              '2026-12-03T04:00:00+00:00' if case == 'later_receipt' else '2026-12-03T06:00:00+00:00'}
    windows = {str(n): {'start_date': grid[-1-n], 'end_date': DAY, 'start_value': 120-n, 'end_value': 120,
                        'value': n, 'observations': n+1, 'excluded_dates': ['2026-11-26']} for n in (5, 20)}
    if case == 'wrong_result':
        windows['5']['value'] += 1
    entry = {'type': 'restored_quote_windows', 'day': DAY, 'calendar_policy': DXY_CHANGE_POLICY,
             'reviewed_at': '2026-12-04T13:00:00+00:00' if case == 'before_review' else '2026-12-04T00:00:00+00:00',
             'source_receipt': source, 'snapshot_sha256': 'wrong' if case == 'other_report' else report['snapshot_sha256'],
             'keys': ['w5', 'w20'], 'windows': windows}
    registry = tmp_path / 'reviews.json'
    registry.write_text(json.dumps({'report': {'cn_indicators': entry}}))
    monkeypatch.setattr(calendar_reviews, 'REGISTRY', registry)
    checks = [{'key': 'w' + str(n), 'field': 'change:' + str(n), 'rule': 'observation_window', 'status': 'limit',
               'target': DAY, 'evaluated_in_run': True} for n in (5,20)]
    if case == 'other_period':
        checks[0]['field'] = 'change:10'
    cell = {'display_window_proof': {KEY: {}}, 'detail_issues': [{'dataset': source['dataset'], 'checks': checks}]}
    proof = calendar_reviews.restored_quote_windows(conn, DAY, 'cn_indicators', cell, report, NOW)
    assert bool(proof) is (case == 'verified')
    if proof:
        assert proof['windows'] == windows
    conn.close()


@pytest.mark.parametrize("case", ["verified", "current", "extra_failure", "pending", "changed_original",
                                  "changed_recheck", "other_day", "before_review", "damaged_run", "missing_original",
                                  "malformed_registration", "malformed_original"])
def test_registered_recheck_keeps_both_bound_reports_and_never_hides_new_errors(tmp_path, monkeypatch, case):
    from investment_assistant import calendar_reviews
    from investment_assistant.pipeline import digest

    path = tmp_path / 'runtime.sqlite'
    initialize(path)
    original = "2026-12-02T09:00:00+00:00"
    recheck = "2026-12-03T06:00:00+00:00"
    reviewed = "2026-12-04T01:00:00+00:00"
    day = DAY if case != 'other_day' else '2026-12-01'
    entry = {'day': DAY, 'reviewed_at': reviewed, 'keys': ['field'], 'explanation': '当日原件已核验，次日复查受限。'}
    cell = {'state': 'normal', 'label': '正常', 'components': []}
    with connection(path) as conn:
        conn.executescript(SCHEMA)
        for role, stamp, status in [('original', original, 'pass'), ('recheck', recheck, 'action')]:
            record(conn, role, stamp, 'complete', (DAY, True), (DAY, True),
                   damaged=(role == 'original' and case == 'damaged_run'))
            check = {'key': 'field', 'dataset': 'brkb_pb', 'field': 'provider_percentile:10', 'rule': 'numeric_verification',
                     'status': status, 'evaluated_in_run': True, 'target': DAY, 'actual': {'reason': '窗口已滚动'}}
            entry[role] = {'run_id': role, 'snapshot_sha256': 'a' * 64, 'fields_sha256': digest([check])}
            if case == 'changed_' + role:
                check['actual'] = {'reason': '本期原值发生修订'}
            conn.execute("UPDATE quality_reports SET payload=json_set(payload,'$.checks',json(?)) WHERE run_id=?",
                         (json.dumps([check]), role))
        if case == 'missing_original':
            conn.execute("DELETE FROM quality_reports WHERE run_id='original'")
        if case == 'malformed_original':
            conn.execute("UPDATE quality_reports SET payload='broken' WHERE run_id='original'")
        if case == 'malformed_registration':
            entry['reviewed_at'] = 'broken'
        registry = tmp_path / 'reviews.json'
        registry.write_text(json.dumps({'recheck': {'us_indicators': entry}}))
        monkeypatch.setattr(calendar_reviews, 'REGISTRY', registry)
        checks = [check] + ([{**check, 'key': 'new'}] if case == 'extra_failure' else [])
        daily = {'calendar': [{'date': day, 'cells': {'us_indicators': cell}}],
                 'cells': {'us_indicators': {'state': 'abnormal', 'date': day, 'checks': [c['key'] for c in checks]}},
                 'incidents': [{'scope': 'today', 'checks': checks}]}
        report = {'run_id': 'recheck', 'finished_at': recheck, 'checks': checks}
        now = datetime.fromisoformat(recheck) if case == 'before_review' else NOW
        apply_report_cells(conn, daily, report, historical=case != 'current', pending=case == 'pending', as_of=now)
    if case == 'verified':
        assert cell['label'] == '异常' and cell['reviewed_recheck']['original_run'] == 'original'
        html = render_details(cell)
        assert '原检查通过于' in html and '次日复查受限' in html and '窗口已滚动' in html
    else:
        assert cell['label'] == '异常'
        assert 'reviewed_recheck' not in cell


def record(conn, name, stamp, status, cn, us, *, damaged=False):
    snapshot = "a" * 64
    issue = {
        "key": "window",
        "dataset": KEY,
        "field": "change:5",
        "rule": "observation_window",
        "status": "limit",
        "evaluated_in_run": True,
        "target": DAY,
        "source": "yahoo-chart",
    }
    window = {
        **issue,
        "impact": "展示/统计",
        "actual": {"status": "incomplete_history", "value": None, "missing_dates": ["2026-11-26"], "periods": 5},
    }
    checks = [
        window,
        {
            "key": "score",
            "dataset": "518850:model",
            "rule": "current_score",
            "status": "pass",
            "target": DAY,
            "assets": ["518850"],
            "actual": {"date": DAY},
            "evaluated_in_run": True,
        },
        {
            "key": "raw",
            "dataset": KEY,
            "rule": "raw_catchup",
            "status": "pass",
            "target": DAY,
            "actual": DAY,
            "expected": DAY,
            "evaluated_in_run": True,
        },
    ]
    frozen = {
        "run_id": name,
        "snapshot_sha256": snapshot,
        "checked_at": stamp,
        "incidents": [{"scope": "today", "checks": [issue]}],
        "cells": {"cn_indicators": {"state": "abnormal", "date": cn[0], "checks": ["window"]}},
    }
    payload = {
        "run_id": name,
        "started_at": stamp,
        "finished_at": stamp,
        "snapshot_sha256": snapshot,
        "targets": {k: {"expected_session": v[0], "eligible": v[1]} for k, v in [("CN", cn), ("US", us)]},
        "checks": checks,
        "execution_status": status,
        "daily_health": frozen,
    }
    conn.execute(
        "INSERT INTO runs(id,mode,target,started_at,finished_at,status,revision) VALUES(?,?,?,?,?,?,?)",
        (name, "quality_light", DAY, stamp, stamp, status, "bad" if damaged else snapshot),
    )
    conn.execute(
        "INSERT INTO quality_reports VALUES (?,?,?,?,?,?)", (name, "light", DAY, stamp, snapshot, json.dumps(payload))
    )


@pytest.mark.parametrize("damaged", [False, True])
def test_previous_market_day_keeps_its_own_report_and_failed_recheck(tmp_path, damaged):
    path = tmp_path / "runtime.sqlite"
    initialize(path)
    with connection(path) as conn:
        conn.executescript(SCHEMA)
        record(conn, "cn", "2026-12-03T04:20:00+00:00", "complete", (DAY, True), (DAY, True), damaged=damaged)
        record(conn, "other-market", "2026-12-03T07:20:00+00:00", "complete", (DAY, False), (DAY, True))
        record(conn, "failed", "2026-12-03T08:00:00+00:00", "failed", (DAY, False), (DAY, True))
        record(conn, "future", "2026-12-04T05:20:00+00:00", "complete", (DAY, True), (DAY, True))
    with connection(path, readonly=True) as conn:
        row = next(r for r in update_history.read_update_calendar(conn, NOW) if r["date"] == DAY)
        assert row["inspection"]["market_reports"] == {"CN": "cn", "US": "other-market"}
        assert row["inspection"]["execution_label"] == "完成后复查失败"
        assert row["inspection"]["label"] == "12-03 16:00"
        assert row["inspection"]["previous_complete"]["run_id"] == "other-market"
        cell = {"state": "normal", "label": "正常", "components": [{"key": KEY, "state": "updated"}]}
        row["cells"] = {"cn_indicators": cell}
        daily = {"run_id": "current", "cells": {"cn_indicators": {"date": "2026-12-03"}}, "calendar": [row]}
        attach_calendar_reports(conn, daily, {"run_id": "current"}, NOW)
        if damaged:
            assert cell["label"] == "异常" and "display_window_proof" not in cell
        else:
            assert cell["label"] == "异常" and cell["report_id"] == "cn"
            assert "11/26" in render_details(cell) and "变化无法计算" in render_details(cell)
            cell.update(state="recovered", label="已补齐")
            attach_calendar_reports(conn, daily, {"run_id": "current"}, NOW)
            assert cell["label"] == "异常" and cell["detail_issues"][0]["report_id"] == "cn"

            # During the next session's pre-window report, expected_session can
            # still refer to yesterday while checks already consume newer rows.
            cell.update(state="normal", label="正常")
            daily["cells"]["cn_indicators"] = {"date": DAY, "state": "normal"}
            live = {"run_id": "other-market", "targets": {"CN": {"eligible": False}, "US": {"eligible": True}}}
            attach_calendar_reports(conn, daily, live, NOW)
            assert cell["label"] == "异常" and cell["report_id"] == "cn"
            only_current = {
                "date": DAY,
                "cells": {"cn_indicators": {"state": "normal", "label": "正常"}},
                "inspection": {},
            }
            attach_calendar_reports(conn, {**daily, "calendar": [only_current]}, live, NOW)
            assert only_current["cells"]["cn_indicators"]["label"] == "正常"


def test_dxy_waits_for_the_native_window_and_discloses_internal_gaps():
    before = update_history._component(KEY, "2026-12-03", [], {KEY: "2026-10-01"}, NOW.replace(hour=8, minute=29))
    assert before["state"] == "waiting_window"
    assert datetime.fromisoformat(before["planned_at"]).astimezone(NOW.tzinfo).strftime("%m-%d %H:%M") == "12-04 08:30"
    after = update_history._component(KEY, "2026-12-03", [], {KEY: "2026-10-01"}, NOW.replace(hour=14))
    assert after["state"] == "no_record"
    day = "2026-12-03"
    cell = {"state": "waiting", "label": "待发布", "components": [before]}
    verified = {
        "field": "change:5",
        "dataset": KEY,
        "missing_dates": ["2026-11-26"],
        "start_date": "2026-11-25",
        "end_date": "2026-12-02",
    }
    frozen = {
        "cells": {"cn_indicators": {"date": day, "state": "normal"}},
        "incidents": [],
        "calendar": [{"date": day, "cells": {"cn_indicators": cell}}],
        "available_display_windows": [verified],
    }
    apply_report_cells(None, frozen, {"run_id": "new"})
    text = render_details(cell)
    assert "11/26" in text and "两端原值计算" in text and "无法计算" not in text and cell["label"] == "待发布"


@pytest.mark.parametrize("case", ["internal", "endpoint", "unverified"])
def test_frozen_daily_keeps_observation_period_and_distinguishes_actual_endpoint(case):
    from investment_assistant.daily_details import _reason
    from investment_assistant.daily_health import build_daily_health
    from investment_assistant.market_clock import timing
    from investment_assistant.quality import Audit

    day = "2026-12-03"
    actual = {
        "method": "calendar_endpoints",
        "start_date": "2026-11-25",
        "end_date": "2026-12-02",
        "periods": 5,
        "status": "available",
        "missing_dates": ["2026-11-26"],
        "missing_endpoint_dates": [],
        "value": 1.2,
    }
    if case == "endpoint":
        actual.update(
            status="incomplete_history",
            value=None,
            missing_dates=["2026-11-25", "2026-11-26"],
            missing_endpoint_dates=["2026-11-25"],
        )
    if case == "unverified":
        actual.update(status="unavailable", value=None, missing_dates=[])
    audit = Audit(day)
    audit.add(
        KEY,
        "change:5",
        "observation_window",
        "limit",
        actual,
        assets=["518850"],
        source="yahoo-chart",
        impact="展示/统计",
        period="2026-12-02",
    )
    report = {
        "run_id": "endpoints",
        "snapshot_sha256": "s",
        "finished_at": NOW.isoformat(),
        "checks": audit.checks,
        "targets": {m: timing(NOW, m) for m in ("CN", "US")},
    }
    daily = build_daily_health(True, report)
    if case == "internal":
        assert daily["available_display_windows"][0]["missing_dates"] == ["2026-11-26"]
        assert daily["available_display_windows"][0]["value"] == 1.2 and not daily["incidents"]
    else:
        check = daily["incidents"][0]["checks"][0]
        assert check["window_gap_kind"] == case and check["window_unavailable"] is True
        text = _reason([check])
        assert ("期初 11/25" if case == "endpoint" else "收盘口径待核实") in text
        assert "11/26" not in text


@pytest.mark.parametrize(
    "other, expected",
    [("scheduled", True), ("past", False), ("no_time", False), ("false_time", False), ("failed", False)],
)
def test_other_sources_before_release_do_not_veto_a_proven_window_limit(other, expected):
    from investment_assistant.daily_details import _display_window_proof
    from investment_assistant.refresh_policy import due_at

    day = "2026-12-04"
    now = datetime.fromisoformat("2026-12-04T22:21:00+08:00")
    planned = due_at(day, "US", native_source=True, source_calendar="US_FED").isoformat()
    components = [{"key": KEY, "state": "updated"}]
    for k in ["DEXCHUS", "DFII10"]:
        components.append({"key": k, "state": "waiting_window", "target": day, "planned_at": planned})
    if other == "past":
        now = datetime.fromisoformat("2026-12-05T09:16:00+08:00")
    if other == "no_time":
        components[-1].pop("planned_at")
    if other == "false_time":
        components[-1]["planned_at"] = "2026-12-05T11:00:00+08:00"
    if other == "failed":
        components[-1]["state"] = "failed"
    cell = {"state": "waiting", "components": components}
    evidence = [
        {
            "dataset": KEY,
            "rule": "observation_window",
            "status": "limit",
            "impact": "展示/统计",
            "evaluated_in_run": True,
            "target": "2026-12-03",
            "actual": {"status": "incomplete_history", "value": None, "missing_dates": ["2026-11-26"]},
        }
    ]
    supporting = [
        {
            "dataset": KEY,
            "rule": "raw_catchup",
            "status": "pass",
            "evaluated_in_run": True,
            "target": "2026-12-03",
            "expected": "2026-12-03",
            "actual": "2026-12-03",
        },
        {
            "dataset": "518850:model",
            "rule": "current_score",
            "status": "pass",
            "evaluated_in_run": True,
            "target": day,
            "actual": {"date": day},
            "assets": ["518850"],
        },
    ]
    assert bool(_display_window_proof(cell, evidence, supporting, day, "CN", now)) is expected


@pytest.mark.parametrize('case', ['complete', 'early', 'wrong-date', 'different-check', 'broken-seal', 'pending'])
def test_historical_late_release_needs_every_failed_check_and_a_dated_receipt(tmp_path, case):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.dashboard_store import SCHEMA as DASHBOARD_SCHEMA
    from investment_assistant.source_admission import _hash

    db = tmp_path / 'runtime.sqlite'
    initialize(db)
    key = 'VXNCLS'
    day = '2026-12-04'
    checked = '2026-12-07T17:19:20+00:00'
    received = '2026-12-08T00:15:14+00:00' if case != 'early' else checked
    receipt_day = '2026-12-07' if case == 'wrong-date' else day
    report = {'run_id': 'inspection', 'finished_at': checked}
    raw = {'source': 'fred', 'subject': DATASETS[key]['subject'], 'observations': [{'date': receipt_day, 'value': 30.33}]}
    with connection(db) as conn:
        for statement in DASHBOARD_SCHEMA:
            conn.execute(statement)
        body = {**raw, 'key': key, 'run_id': 'catchup'}
        body['source_admission'] = {'binding': 'dashboard/' + key,
                                    'payload_sha256': 'broken' if case == 'broken-seal' else _hash(body)}
        conn.execute('INSERT INTO dashboard_publications VALUES(1,?,?,?,?,?)',
                     (key, 'catchup', 'r1', received, json.dumps(body)))
        conn.execute('INSERT INTO dashboard_runs VALUES(?,?,?,?)',
                     ('catchup', key, receipt_day, json.dumps([{'status': 'complete', 'payload': raw}])))
        checks = [{'key': rule, 'rule': rule, 'dataset': key, 'source': 'fred', 'status': 'action', 'target': day,
                   'field': field, 'actual': actual, 'expected': expected, 'evaluated_in_run': case != 'pending'}
                  for rule, field, actual, expected in [('raw_catchup', 'observation_date', '2026-12-03', day),
                                                         ('display_eligibility', 'value', 'stale', 'current')]]
        if case == 'different-check':
            checks.append({**checks[0], 'key': 'accuracy', 'rule': 'numeric_verification'})
        cell = {'state': 'normal', 'label': '正常', 'components': [
            {'key': key, 'source': 'fred', 'state': 'updated', 'target': day, 'actual_date': receipt_day,
             'raw_current': True, 'completed_at': received, 'run_id': 'catchup', 'publication_id': 1}]}
        daily = {'incidents': [{'scope': 'today', 'checks': checks}],
                 'cells': {'us_indicators': {'date': day, 'state': 'abnormal', 'checks': [x['key'] for x in checks]}},
                 'calendar': [{'date': day, 'cells': {'us_indicators': cell}}]}
        apply_report_cells(conn, daily, {**report, 'checks': checks}, historical=True,
                           as_of=datetime.fromisoformat(received))
    assert cell['label'] == ('已补齐' if case == 'complete' else '异常')
    assert cell['report_id'] == 'inspection'
    if case == 'complete':
        assert '30.33' in render_details(cell) and '已补齐' in render_details(cell)
