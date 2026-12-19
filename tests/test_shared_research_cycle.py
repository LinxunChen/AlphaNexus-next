"""The human and scheduled adapters share the experiment and the archive, not weekly slots."""

import sqlite3
from datetime import datetime, timedelta

import pytest

from investment_assistant import research_cycle as cycle, research_ledger as l
from investment_assistant import research_experiments as ex

NOW = datetime(2026, 12, 16, 22, tzinfo=l.LOCAL)


def registration(asset, name, n, origin="manual"):
    return dict(
        asset=asset,
        batch=name,
        origin=origin,
        family="window",
        evidence_key="same",
        authorization="user-scope",
        cases=[dict(id=name, change={"window": n}, hypothesis="local")],
    )


def test_independent_weekly_shared_cumulative(tmp_path):
    with l.ledger(tmp_path, write=True) as c:
        l.reserve(c, NOW, registration("a", "a", 2))
        assert l.status(c, NOW)["budget"] == {}
        with pytest.raises(sqlite3.IntegrityError):
            l.reserve(c, NOW, registration("a", "a1", 2, "auto"))
        with pytest.raises(ValueError, match="累计"):
            l.reserve(c, NOW, registration("a", "a2", 7, "auto"), limit=1)
        for asset in ["b", "c"]:
            l.reserve(c, NOW, registration(asset, asset, 3, "auto"))
        l.reserve(c, NOW, registration("d", "d", 4))
        with pytest.raises(ValueError, match="本周"):
            l.reserve(c, NOW, registration("e", "e", 5, "auto"))
        assert l.status(c, NOW)["budget"] == dict(b=1, c=1)
        cycle.verify(c)


def test_handoff_controls_and_replay(tmp_path, monkeypatch):
    runs = []

    def execute(c, home, db, t, reg):
        runs.append(reg["batch"])
        l.event(c, "batch", reg["batch"], {"ok": True}, t)

    monkeypatch.setattr(ex, "execute", execute)
    with l.ledger(tmp_path, write=True) as c:
        for name in "abc":
            l.reserve(c, NOW, registration(name, name, 1))

        def set_state(value):
            cycle.process(
                c,
                tmp_path,
                tmp_path,
                None,
                NOW,
                False,
                "control",
                dict(batch="a", state=value, reason="test"),
                manual=True,
            )
            c.commit()

        for hold in ["paused", "needs_user", "unsupported"]:
            set_state(hold)
            result = cycle.resume(c, tmp_path, None, NOW, False)
            assert result["remaining"] == ["a"]
        assert runs == ["b", "c"]
        set_state("allowed")
        assert cycle.resume(c, tmp_path, None, NOW, False)["remaining"] == ["a"]
        assert not cycle.resume(c, tmp_path, None, NOW + timedelta(days=7), False)["remaining"]
        assert runs == ["b", "c", "a"]
        assert not l.status(c, NOW)["budget"]
        assert not l.status(c, NOW + timedelta(days=7))["budget"]
        assert not cycle.resume(c, tmp_path, None, NOW + timedelta(days=7), False)["remaining"]


def test_skill_snapshot_new_and_frozen(tmp_path):
    from investment_assistant import research_workflow as shared

    root = tmp_path / "project"
    for name in shared.GUIDES:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("old")
    first = shared.freeze_guides(root, tmp_path)
    (root / shared.GUIDES[0]).write_text("new")
    second = shared.freeze_guides(root, tmp_path)
    assert first != second
    assert cycle.checked(tmp_path, first[0]).read_text() == "old"
    assert cycle.checked(tmp_path, second[0]).read_text() == "new"
    assert second == shared.freeze_guides(root, tmp_path)


def test_legacy_observe_does_not_open_any_ledger(tmp_path):
    result = cycle.dispatch(tmp_path, tmp_path, None, "observe", {}, live=True)
    assert result["status"] == "retired" and not result["collected"]
    assert not list(tmp_path.iterdir())


def test_review_keeps_week_and_requires_closeout(tmp_path, monkeypatch):
    key = l.week(NOW)
    q = dict(verified=True)
    monkeypatch.setattr(cycle, "quality", lambda *_: q)
    with l.ledger(tmp_path, write=True) as c:
        l.event(c, "plan", key, dict(available=["a"], quality=q, factors=dict(focus={"factor": ["f"]})), NOW)
        l.event(c, "screen", "f", dict(week=key), NOW)
        reg = registration("a", "batch", 2)
        c.commit()
        l.reserve(c, NOW, reg)
        cycle.shared.record_executor(c, reg, NOW, False)
        monkeypatch.setattr(ex, "pending", lambda c: [])
        chart = tmp_path / "chart"
        chart.write_bytes(b"fixture")
        ref = cycle.reference(chart)

        def close(name):
            l.event(c, "trial", name, dict(asset="a", state="无效", batch="batch", chart=ref, receipt=ref), NOW)
            return dict(
                trial=name,
                asset="a",
                conclusion="negative",
                finding="flat",
                next_steps="stop",
                restart_conditions="new data",
            )

        request = close("batch")
        with pytest.raises(ValueError, match="审图"):
            cycle.review(c, tmp_path, None, NOW, True)
        with pytest.raises(ValueError, match="审阅"):
            cycle.shared.closeout(c, tmp_path, request, NOW)
        request.update(chart=ref, visual_review="one band")
        cycle.shared.control(c, dict(batch="batch", state="paused", reason="test"), NOW)
        assert cycle.shared.unfinished(c)["batch"]["hold"] == "paused"
        with pytest.raises(ValueError, match="paused"):
            cycle.process(c, tmp_path, tmp_path, None, NOW, True, "closeout", request)
        cycle.shared.control(c, dict(batch="batch", state="allowed", reason="user"), NOW)
        first = cycle.process(c, tmp_path, tmp_path, None, NOW, True, "closeout", request)
        assert not cycle.shared.unfinished(c)
        last = cycle.shared.closeout(c, tmp_path, dict(close("second"), chart=ref, visual_review="one band"), NOW)
        assert first == cycle.shared.closeout(c, tmp_path, request, NOW)
        summary = cycle.shared.summary(c, "a")
        assert summary["latest"]["a"] == last
        assert summary["executors"]["batch"]["actor"] == "auto"
        assert summary["intake"]["batch"]["origin"] == "manual"
        receipt = cycle.review(c, tmp_path, None, NOW, True)["review"]
        assert l.latest(c, "review", key) == receipt
        saved = cycle.read(cycle.checked(tmp_path, receipt))
        assert saved["week"] == key and saved["reviewed"] == 1


def test_scheduled_cannot_choose_manual(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_THREAD_ID", "scheduled")
    (tmp_path / "sqlite").mkdir()
    with sqlite3.connect(tmp_path / "sqlite/codex.db") as c:
        c.execute("CREATE TABLE automation_runs(thread_id)")
        c.execute("INSERT INTO automation_runs VALUES ('scheduled')")
    with pytest.raises(ValueError, match="自动额度"):
        cycle.shared.ensure_manual()
    monkeypatch.setenv("CODEX_THREAD_ID", "personal")
    cycle.shared.ensure_manual()
    with pytest.raises(ValueError, match="授权"):
        cycle.shared.manual_plan(None, None, None, None, NOW, {"asset": "BRK-B"})


def test_original_receipt_requires_matching_snapshot_and_record(tmp_path, monkeypatch):
    import json
    from investment_assistant import factor_production, storage
    from investment_assistant.pipeline import digest
    from investment_assistant.score_study_evidence import observation

    db = tmp_path / "observed.sqlite"
    identity = dict(model_definition_id="definition", model_version="candidate")
    study = dict(asset="BRK-B", market="US", **identity)
    day = "2025-04-01"
    snapshot = {"fixture": True}
    record = dict(
        symbol=study["asset"], date=day, record_kind="original", input_snapshot_id=digest(snapshot), score=5, **identity
    )
    record["record_id"] = digest(record)
    at = "2025-04-02T00:00:00+00:00"
    with sqlite3.connect(db) as c:
        c.execute(f"PRAGMA application_id={storage.APPLICATION_ID}")
        c.execute("CREATE TABLE score_snapshots(id, payload, collected_at)")
        c.execute(
            "CREATE TABLE score_records(id, payload, symbol, date, model_version, record_kind, snapshot_id, observed_at)"
        )
        c.execute("INSERT INTO score_snapshots VALUES(?,?,?)", (digest(snapshot), json.dumps(snapshot), at))
        c.execute(
            "INSERT INTO score_records VALUES(?,?,?,?,?,?,?,?)",
            (
                record["record_id"],
                json.dumps(record),
                study["asset"],
                day,
                study["model_version"],
                "original",
                digest(snapshot),
                at,
            ),
        )
    monkeypatch.setattr(factor_production, "_active_route", lambda *a: dict(path=db, **identity))
    source = tmp_path / "proof.json"
    cycle.write_new(source, dict(study, records=[dict(date=day, record_id=record["record_id"])]))

    def check():
        return observation(tmp_path, dict(cycle.reference(source), detail="fake"), study, db, dict(sha256="native"))

    assert "1 个交易日" in check()["detail"]
    with sqlite3.connect(db) as c:
        c.execute("UPDATE score_snapshots SET payload='{}'")
    with pytest.raises(ValueError, match="快照"):
        check()
