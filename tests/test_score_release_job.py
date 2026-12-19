"""A local launch must not depend on a queued conversation or reapply a route."""

import fcntl
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import score_release_job as job  # noqa: E402

NOW = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
WINDOW = dict(start=NOW.isoformat(), deadline=(NOW + timedelta(minutes=120)).isoformat(), attempts=3, retry_seconds=60)


def test_waiting_source_does_not_delay_another_release(tmp_path):
    calls = []
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()

    def work(stage):
        calls.append(stage)
        return "ok"

    assert job.step(first, WINDOW, NOW, lambda _: "retry") == "waiting"
    assert job.step(first, WINDOW, NOW, work) == "waiting"
    for state in ("prepare", "apply", "verify", "complete", "complete"):
        assert job.step(second, WINDOW, NOW, work) == state
    assert calls == ["collect", "prepare", "apply", "verify"]
    assert job.step(first, WINDOW, NOW + timedelta(minutes=1), work) == "prepare"


def test_locks_restart_and_uncertain_commit(tmp_path):
    with (tmp_path / "job.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert job.step(tmp_path, WINDOW, NOW, pytest.fail) == "busy"
    for state in ("prepare", "apply"):
        assert job.step(tmp_path, WINDOW, NOW, lambda _: "ok") == state
    with pytest.raises(SystemExit):
        job.step(tmp_path, WINDOW, NOW, lambda _: sys.exit(1))
    assert job.step(tmp_path, WINDOW, NOW, pytest.fail) == "verify"
    assert (
        job.step(tmp_path, WINDOW, NOW, lambda stage: "ok" if stage == "verify" else pytest.fail(stage)) == "complete"
    )


def test_deadline_attempt_limit_and_no_unbounded_retry(tmp_path):
    assert job.step(tmp_path, WINDOW, NOW - timedelta(seconds=10), pytest.fail) == "waiting"
    for i, expected in enumerate(("waiting", "waiting", "exhausted")):
        assert job.step(tmp_path, WINDOW, NOW + timedelta(minutes=i), lambda _: "retry") == expected
    assert job.step(tmp_path, WINDOW, NOW + timedelta(minutes=3), pytest.fail) == "exhausted"
    other = tmp_path / "late"
    other.mkdir()
    assert job.step(other, WINDOW, NOW + timedelta(minutes=120), pytest.fail) == "expired"
    assert job.step(other, WINDOW, NOW, pytest.fail) == "expired"


def test_changed_plan_is_rejected_before_work(tmp_path):
    path = tmp_path / "order.json"
    path.write_text(json.dumps(WINDOW))
    fingerprint = job.sha(path)
    path.write_text("{}")
    with pytest.raises(ValueError):
        job.read_plan(path, fingerprint)
