"""Resume a claimed historical comparison exclusively from its own persisted responses."""

import fcntl
import gzip
import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .pipeline import digest
from .quality_rereads import VERSION, WINDOW_SECONDS, _write


def lock_path(db, run_id):
    return Path(db).parent / "quality-rereads" / ("execution-" + run_id + ".lock")


def original_writer(db, writer, *, preserve=False):
    """Retain the original lease once, before refreshing it for an offline reconstruction."""
    path = lock_path(db, writer["id"]).with_suffix(".json")
    if not path.exists():
        if preserve:
            _write(path, dict(writer))
        return dict(writer)
    if path.is_symlink():
        raise ValueError("原认领回执路径不合法")
    saved = json.loads(path.read_bytes())
    if (
        saved["id"] != writer["id"]
        or saved["target"] != writer["target"]
        or saved["status"] not in {"running", "interrupted", "failed"}
        or datetime.fromisoformat(saved["started_at"]) > datetime.fromisoformat(writer["started_at"])
    ):
        raise ValueError("原认领回执与运行不符")
    return saved


@contextmanager
def execution_lock(db, run_id):
    path = lock_path(db, run_id)
    path.parent.mkdir(exist_ok=True)
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def resume_ready(db, writer, progress, now):
    if writer["status"] not in {"running", "interrupted", "failed"}:
        return False
    marker = lock_path(db, writer["id"])
    if marker.exists():
        # All new claimants hold this lock across fetch, comparison, and commit.
        with marker.open("r") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True
    # The pre-lock implementation registered its snapshot process in the project
    # artifact catalog. Its lease can be reaped while the process is still alive.
    if not progress:
        return False
    from .artifact_jobs import _process_start
    from .artifact_store import store_root

    catalog = store_root(db) / "catalog.sqlite"
    try:
        with sqlite3.connect(catalog.resolve().as_uri() + "?mode=ro", uri=True) as jobs:
            owners = jobs.execute(
                """SELECT DISTINCT pid,process_start FROM jobs WHERE purpose='quality-inspection'
                AND created_at>=? AND created_at<=?""",
                (writer["started_at"], progress["changed_at"]),
            ).fetchall()
        if len(owners) != 1 or not owners[0][1]:
            return False
        pid, original_start = owners[0]
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        current_start = _process_start(pid)
        return bool(current_start and current_start != original_start)
    except (OSError, sqlite3.Error):
        return False


def checkpoint_round(db, request, start, *, since, now):
    directory = Path(db).parent / "quality-rereads"
    window = int(start.timestamp()) // WINDOW_SECONDS
    matches = []
    for path in directory.glob("round-*.json"):
        try:
            row = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(row, dict) or row.get("window") != window:
            continue
        context = digest([row["implementation"], row["round_id"]])
        if path.name != "round-" + digest([row["implementation"], window]) + ".json":
            continue
        states = {}
        for key, basis in request["comparison_bases"].items():
            location = directory / digest([VERSION, context, key, basis, window])
            if not (location / "state.json").is_file():
                break
            receipt = json.loads((location / "state.json").read_bytes())
            accepted = [
                a
                for a in receipt["attempts"]
                if a["status"] == "received" and a["counted"] is True and a["run_id"] == request["attempt_id"]
            ]
            if (
                receipt.get("source_run_id") != request["attempt_id"]
                or len(accepted) != 1
                or receipt.get("state") not in {"verified", "rejected", "received"}
                or [receipt.get(k) for k in ("version", "context", "key", "basis", "window")]
                != [VERSION, context, key, basis, window]
                or accepted[0]["finished_at"] != receipt["received_at"]
                or not max(start, since)
                <= datetime.fromisoformat(accepted[0]["started_at"])
                <= datetime.fromisoformat(receipt["received_at"])
                <= now
            ):
                break
            states[key] = (location, receipt)
        if len(states) == len(request["comparison_bases"]):
            matches.append((row, context, states))
    if len(matches) != 1:
        raise ValueError("同一认领的完整独立回源回执缺失或不唯一")
    return matches[0]


class SavedResponses:
    """Never invoke the supplied fetch function or change the source checkpoint."""

    def __init__(self, context, states):
        self.context, self.states = context, states
        self.receipts = {}

    def fetch(self, key, basis, _fetch):
        location, original = self.states[key]
        name = original["payload_file"]
        if (
            basis != original["basis"]
            or Path(name).name != name
            or not name.endswith(".json.gz")
            or (location / name).is_symlink()
        ):
            raise ValueError("原回源请求范围或文件不合格")
        raw = (location / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != original["payload_file_sha256"]:
            raise ValueError("原始响应文件指纹不匹配")
        payload = json.loads(gzip.decompress(raw))
        if digest(payload) != original["payload_sha256"]:
            raise ValueError("原始响应正文指纹不匹配")
        self.receipts[key] = {
            **original,
            "mode": "checkpoint_replay",
            "original_state": original["state"],
            "attempts_this_run": 0,
        }
        return payload

    def acknowledge(self, key, *, accepted):
        if key in self.receipts:
            result = "verified" if accepted else "rejected"
            original = self.receipts[key]["original_state"]
            if original != "received" and original != result:
                raise ValueError("重建比较结论与原有回源回执不一致")
            self.receipts[key]["state"] = result
