from datetime import datetime, timedelta
from pathlib import Path

import pytest

from investment_assistant import factor_parallel as parallel
from investment_assistant.storage import initialize


def at(when):
    return datetime.fromisoformat(when + "+08:00")


def test_only_due_markets_can_be_read_and_finished_scope_is_reusable(tmp_path, monkeypatch):
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    out = tmp_path / "isolated"
    morning = at("2026-12-04T08:59:59")
    early = parallel.run_one(db, out, morning, busy=lambda: False)
    assert early["expected"] == early["checked"] == 0 and len(early["not_due"]) == 6
    cutoff = at("2026-12-04T10:30:00")
    partial_market = parallel.run_one(db, out, cutoff, busy=lambda: False)
    assert partial_market["expected"] == partial_market["checked"] == 2
    assert {r["session"] for r in partial_market["assets"]} == {"2026-12-03"}
    assert {r["symbol"] for r in partial_market["assets"]} == {"QQQM", "BRK-B"}
    assert all(r["shadow_judgment"] == "not_requested" and r["l2_ai"] == "blocked" for r in partial_market["assets"])
    path = Path(partial_market["directory"]) / "comparison.json"
    before = path.read_bytes()
    monkeypatch.setattr(parallel, "record_shadow", lambda *a, **kw: pytest.fail("重跑不应重新冻结已归档输入"))
    assert parallel.run_one(db, out, cutoff, busy=lambda: False) == partial_market
    assert path.read_bytes() == before
    assert not Path(str(db) + ".ai-observations.sqlite").exists()


def test_pause_and_business_preemption_resume_remaining_symbol(tmp_path, monkeypatch):
    db = tmp_path / "primary.sqlite"
    initialize(db)
    out = tmp_path / "reports"
    flag = out / "factor-parallel" / "PAUSED"
    flag.parent.mkdir(parents=True)
    flag.touch()
    cutoff = at("2026-12-04T18:30:00")
    assert parallel.run_one(db, out, cutoff, busy=lambda: False)["status"] == "yielded"
    flag.unlink()
    touched = []
    real = parallel.record_shadow

    def first(*args, **kwargs):
        touched.append(args[2])
        return real(*args, **kwargs)

    monkeypatch.setattr(parallel, "record_shadow", first)
    paused = parallel.run_one(db, out, cutoff, busy=lambda: len(touched) == 1)
    assert paused["status"] == "yielded" and len(touched) == 1
    done = parallel.run_one(db, out, cutoff, busy=lambda: False)
    assert done["checked"] == done["expected"] == 6
    assert len(touched) == len(set(touched)) == 6
    for r in done["assets"]:
        one = parallel._read(Path(done["directory"]) / (r["symbol"] + ".json"))
        assert one["production"][parallel.AI]["evidence"]["outcome"] == "missing"
        assert set(one["input_comparison"]) >= {"same", "only_legacy", "only_l2"}
        assert one["shadow_judgment"] == "not_requested"


def test_error_is_scoped_to_symbol_and_tampered_archive_never_reports_completion(tmp_path, monkeypatch):
    db = tmp_path / "primary.sqlite"
    initialize(db)
    out = tmp_path / "audit"
    cutoff = at("2026-12-04T10:30:00")
    real = parallel.record_shadow

    def broken(*args, **kwargs):
        if args[2] == "QQQM":
            raise OSError("isolated archive temporarily unavailable")
        return real(*args, **kwargs)

    monkeypatch.setattr(parallel, "record_shadow", broken)
    partial = parallel.run_one(db, out, cutoff, busy=lambda: False)
    assert partial["status"] == "partial" and set(partial["errors"]) == {"QQQM"} and partial["checked"] == 1
    monkeypatch.setattr(parallel, "record_shadow", real)
    completed = parallel.run_one(db, out, cutoff, busy=lambda: False)
    assert completed["status"] == "complete" and completed["checked"] == 2
    record = parallel._read(Path(completed["directory"]) / "QQQM.json")
    (Path(completed["directory"]) / record["l2_packet"]["inputs"]).write_text("{}")
    partial = parallel.run_one(db, out, cutoff, busy=lambda: False)
    assert partial["status"] == "partial" and partial["checked"] == 1
    with pytest.raises(ValueError, match="未来"):
        parallel.run_one(db, out, cutoff + timedelta(days=1), now=cutoff, busy=lambda: False)
