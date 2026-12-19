"""A new workspace must remain usable after its first research registration."""

import sqlite3
from datetime import UTC, datetime

import pytest

from investment_assistant import research_ledger as ledger
from investment_assistant import research_experiments as experiments


def test_personal_initializations_are_not_completed_experiments(tmp_path, monkeypatch):
    import json

    now = datetime.now(UTC)
    (tmp_path / "data/personal").mkdir(parents=True)
    (tmp_path / "data/personal/installed.json").write_text("{}")
    root = tmp_path / "research/assets"
    root.mkdir(parents=True)
    entries = []
    for asset in experiments.ASSETS:
        home = root / asset
        home.mkdir()
        entries.append(
            dict(
                product_asset=asset,
                research_asset=asset,
                profile=str((home / "profile.json").relative_to(tmp_path)),
                current=str((home / "current.json").relative_to(tmp_path)),
            )
        )
        (home / "current.json").write_text("{}")
        (home / "lessons.jsonl").write_text("")
        (home / "profile.json").write_text('{"default_max_rounds":3,"maximum_factors":5}')
    (root / "index.json").write_text(json.dumps(dict(assets=entries)))
    monkeypatch.setattr(experiments, "_active_route", lambda *a: dict(model_version="demo", model_definition_id="d"))
    with ledger.ledger(tmp_path, write=True) as c:
        for _ in range(2):
            assert set(experiments.universe(c, tmp_path, None, now)) == experiments.ASSETS
            assert not ledger.status(c, now)["history"]
        assert len(ledger.items(c, "history")) == 6
        ledger.event(c, "history", "legacy", {"asset": "QQQM", "batch": "real"}, now)
        assert ledger.status(c, now)["history"] == {"real": 1}
        ledger.event(c, "history", "damaged", {"asset": "QQQM"}, now)
        with pytest.raises((ValueError, KeyError)):
            ledger.status(c, now)


def test_missing_personal_history_batch_does_not_hide_bad_record():
    with sqlite3.connect(":memory:") as c:
        c.row_factory = sqlite3.Row
        c.executescript(ledger.DDL)
        now = datetime.now(UTC)
        ledger.event(
            c,
            "history",
            "personal-QQQM",
            dict(asset="QQQM", value={"scope": "personal_initialization", "identity": {}, "previous_experiments": 2}),
            now,
        )
        with pytest.raises((ValueError, KeyError)):
            ledger.status(c, now)


def test_manual_waiting_does_not_issue_a_plan_or_hide_bad_proof(tmp_path, monkeypatch):
    from investment_assistant import personal_panels, research_workflow

    (tmp_path / "data/personal").mkdir(parents=True)
    (tmp_path / "data/personal/installed.json").write_text("{}")
    monkeypatch.setattr(experiments, "universe", lambda *args: {"QQQM": {}})
    request = dict(asset="QQQM", authorization="检查计划")
    with ledger.ledger(tmp_path, write=True) as c:

        def plan(reason):
            def blocked(*args):
                raise ValueError(reason)

            monkeypatch.setattr(personal_panels, "refresh", blocked)
            return research_workflow.manual_plan(c, tmp_path, tmp_path, None, datetime.now(UTC), request)

        assert plan("2026-12-18 尚无同版可用原分")["state"] == "waiting"
        assert not ledger.latest(c, "manual_plan", "QQQM")
        with pytest.raises(ValueError, match="账户输入不符"):
            plan("账户输入不符")
