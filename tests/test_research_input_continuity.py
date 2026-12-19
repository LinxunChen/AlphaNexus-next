import json
import sqlite3
from datetime import datetime

import pytest

from investment_assistant.dashboard_schedule import refresh_due
from investment_assistant.pipeline import digest
from investment_assistant.storage import initialize
from investment_assistant.research_panels import market_bridges


def test_standby_uses_existing_slot_before_freeze():
    day = "2026-12-15"

    def due(key, hm, *runs):
        def at(t):
            return datetime.fromisoformat(f"{day}T{t}:00+08:00")
        return refresh_due(key, day, at(hm), [dict(started_at=at(t).isoformat()) for t in runs], None)

    for key in ("h30269_pb", "h30269_dy"):
        assert not due(key, "17:49", "17:02")
        assert due(key, "17:50", "17:02")
        assert not due(key, "17:59", "17:02", "17:50")
        assert due(key, "18:00", "17:02", "17:50")
        assert not due(key, "23:00", "17:02", "17:50", "18:00")
        assert due(key, "23:00", "17:02", "18:00")
        assert not due(key, "18:01", "17:00", "17:01", "17:02", "17:03", "17:04")
    assert not due("932315_pb", "17:51", "17:02")


@pytest.mark.parametrize("case", ["ok", "tampered", "wrong", "gap", "unit", "future", "duplicate", "stuck", "price"])
def test_bridge_requires_exact_market_receipts(tmp_path, case):
    db = tmp_path / "ledger.sqlite"
    now = datetime.fromisoformat("2026-12-16T12:00:00+08:00")
    stamp = "2026-12-15T08:00:00+08:00"
    rows = [dict(date=d, adj_open=22, adj_close=23) for d in ("2026-12-10", "2026-12-11", "2026-12-14")]
    head = dict(symbol="QQQM", source="tiingo", source_version="adjusted", collected_at=stamp)
    tape = dict(head, rows=[dict(rows[-1])])
    if case == "gap":
        rows.pop(1)
    if case == "stuck":
        rows = rows[-1:]
    if case == "price":
        rows[-1]["adj_open"] = 21
    if case == "unit":
        head["source_version"] = "raw"
    prior = dict(head, rows=rows)
    key = "bad" if case == "tampered" else digest(prior)
    initialize(db)
    with sqlite3.connect(db) as c:
        c.executescript("""
            CREATE TABLE tracking_accounts(date, strategy, friction, version, payload);
            CREATE TABLE tracking_versions(id, payload);
            CREATE TABLE tracking_inputs(id, observed_at, payload);
        """)
        c.execute("INSERT INTO tracking_inputs VALUES(?,?,?)",
                  (key, "2026-12-17T00:00:00Z" if case == "future" else stamp, json.dumps(prior)))
        for ver in range(2 if case == "duplicate" else 1):
            c.execute("INSERT INTO tracking_versions VALUES(?,?)", (ver, json.dumps(
                dict(symbol="BRK-B" if case == "wrong" else "QQQM", market="US"))))
            c.execute("INSERT INTO tracking_accounts VALUES('2026-12-14','model',.0005,?,?)",
                      (ver, json.dumps(dict(input_id=key))))
    state = dict(path=db, market="US", tape=tape)
    if case == "ok":
        assert market_bridges(state, "2026-12-11", now)[0]["tape"] == prior
    else:
        with pytest.raises(ValueError):
            market_bridges(state, "2026-12-11", now)


@pytest.mark.parametrize("case", ["passed", "wrong_snapshot", "blocked", "other_version"])
def test_revision_status_is_bound_to_the_actual_revision(monkeypatch, case):
    from investment_assistant import score_presentation as view

    monkeypatch.setattr(view, "factor_cards", lambda *args: "")
    stamp = "2026-12-16T19:26:00+08:00"
    rev = dict(score=3.78, observed_at=stamp, model_version="v3", date=stamp[:10], record_id="b", input_snapshot_id="s")
    admission = dict(model_version="v2" if case == "other_version" else "v3", target=stamp[:10],
                     record_id="b", snapshot_id="other" if case == "wrong_snapshot" else "s",
                     status="blocked" if case == "blocked" else "passed")
    score = dict(value=3.74, model_version="v3", date=rev["date"], latest_revision=rev, admission=admission,
                 refresh=dict(checked_at=stamp, status="current"))
    html = view.refresh_details(score)
    assert ("仅对应重算记录" in html) == (case == "passed")
    assert "3.7400" in html and "3.7800" in html and "<details" in html and " open" not in html
