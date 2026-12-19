"""Cooperating disk budgets and owned, recoverable working directories."""

import json
import os
import shutil
import sqlite3
import subprocess
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

RESERVE_BYTES = 5 * 1024**3
MONITOR_BYTES = 50_000_000_000
RESEARCH_FLOOR = 30_000_000_000
LARGE_JOB = 128 * 1024**2
SCHEMA = """CREATE TABLE IF NOT EXISTS jobs(
 id TEXT PRIMARY KEY, purpose TEXT NOT NULL, pid INTEGER NOT NULL, process_start TEXT NOT NULL,
 device INTEGER NOT NULL, remaining_bytes INTEGER NOT NULL, status TEXT NOT NULL,
 directory TEXT NOT NULL, created_at TEXT NOT NULL, finished_at TEXT);
 CREATE TABLE IF NOT EXISTS pins(owner TEXT PRIMARY KEY, manifest TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS capacity_daily(
 day TEXT PRIMARY KEY, sampled_at TEXT NOT NULL, free_bytes INTEGER NOT NULL,
 db_bytes INTEGER NOT NULL, reserved_bytes INTEGER NOT NULL);
"""


@contextmanager
def _connect(root):
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "catalog.sqlite", timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        with conn:
            yield conn
    finally:
        conn.close()


def _process_start(pid):
    result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def pin(root, owner, manifest):
    root = Path(root).resolve()
    manifest = Path(manifest).resolve(strict=True)
    with _connect(root) as conn:
        old = conn.execute("SELECT manifest FROM pins WHERE owner=?", (owner,)).fetchone()
        if old and old[0] != str(manifest):
            raise ValueError("evidence owner already points to another manifest")
        conn.execute("INSERT OR IGNORE INTO pins VALUES (?,?)", (owner, str(manifest)))


def inspection_headroom(root, purpose):
    """Protect the live ledger on the project store's device for the next inspection."""
    primary = root.parent / 'runtime.sqlite'
    if purpose == 'quality-inspection' or root.name != 'artifact-store' or not primary.is_file():
        return 0
    if primary.stat().st_dev != root.stat().st_dev:
        return 0
    from .artifact_snapshots import snapshot_image_count
    with closing(sqlite3.connect(primary.as_uri() + '?mode=ro', uri=True)) as conn:
        size = conn.execute('PRAGMA page_count').fetchone()[0] * conn.execute('PRAGMA page_size').fetchone()[0]
    return size * snapshot_image_count(primary.parent / 'quality-snapshots' / 'snapshot.sqlite')


def _sample(conn, root, free, reserved):
    primary = root.parent / "runtime.sqlite"
    if root.name == "artifact-store" and primary.is_file():
        now = datetime.now().astimezone()
        conn.execute("INSERT OR IGNORE INTO capacity_daily VALUES(?,?,?,?,?)",
                     (now.date().isoformat(), now.isoformat(), free, primary.stat().st_size, reserved))


def capacity(root, *, record=False):
    """Compare device space to the previous local day's first observed task."""
    root = Path(root).resolve()
    catalog = root / "catalog.sqlite"
    if not record and not catalog.exists():
        raise ValueError("no artifact catalog")
    context = _connect(root) if record else closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True))
    with context as conn:
        conn.row_factory = sqlite3.Row
        free = shutil.disk_usage(root).free
        reserved = conn.execute("SELECT coalesce(sum(remaining_bytes),0) FROM jobs "
                                "WHERE device=? AND status IN ('active','uncertain')", (root.stat().st_dev,)).fetchone()[0]
        if record:
            _sample(conn, root, free, reserved)
        prior = None
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='capacity_daily'").fetchone():
            prior = conn.execute("SELECT * FROM capacity_daily WHERE day < ? ORDER BY day DESC LIMIT 1",
                                 (datetime.now().astimezone().date().isoformat(),)).fetchone()
        image = inspection_headroom(root, "capacity")
        available = free - reserved
        return dict(free_bytes=free, reserved_bytes=reserved, inspection_bytes=image + RESERVE_BYTES,
                    research_budget=max(0, available - max(RESEARCH_FLOOR, image + RESERVE_BYTES)),
                    state="restricted" if available < RESEARCH_FLOOR else "watch" if available < MONITOR_BYTES else "normal",
                    prior_sample=dict(prior) if prior else None,
                    volume_growth_bytes=prior["free_bytes"] - free if prior else None)


class CapacityError(OSError):
    def __init__(self, free, required):
        self.free_bytes = free
        self.required_bytes = required
        super().__init__(28, f"insufficient storage budget: free={free}, required={required}")


class WorkingJob:
    def __init__(self, root, key, directory, reserve_bytes):
        self.root, self.key, self.directory, self.reserve_bytes = root, key, directory, reserve_bytes

    def checkpoint(self, remaining_bytes):
        if type(remaining_bytes) is not int or remaining_bytes < 0:
            raise ValueError("nonnegative remaining budget required")
        with _connect(self.root) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT device,status,remaining_bytes FROM jobs WHERE id=?", (self.key,)).fetchone()
            if not row or row["status"] != "active":
                raise ValueError("working job no longer active")
            others = conn.execute("SELECT coalesce(sum(remaining_bytes),0) FROM jobs WHERE device=? AND status IN ('active','uncertain') AND id!=?",
                                  (row["device"], self.key)).fetchone()[0]
            free = shutil.disk_usage(self.root).free
            required = remaining_bytes + others + self.reserve_bytes
            if free < required:
                raise CapacityError(free, required)
            # Every chunk still checks ownership, live free space and other
            # reservations under the same lock. Coalesce only decreases. A
            # competing job always sees an upper bound, even after a crash.
            released = row["remaining_bytes"] - remaining_bytes
            if released < 0 or released >= 64 * 1024**2 or remaining_bytes == 0 and released:
                conn.execute("UPDATE jobs SET remaining_bytes=? WHERE id=?", (remaining_bytes, self.key))


@contextmanager
def job(root, purpose, estimated_bytes, *, reserve_bytes=None, failure_policy="keep"):
    root = Path(root).resolve()
    reserve_bytes = RESERVE_BYTES if reserve_bytes is None else reserve_bytes
    if type(estimated_bytes) is not int or estimated_bytes < 0 or type(reserve_bytes) is not int or reserve_bytes < 0:
        raise ValueError("explicit nonnegative disk budget required")
    if failure_policy not in {"keep", "summary"}:
        raise ValueError("unknown working-copy failure policy")
    key, pid = uuid.uuid4().hex, os.getpid()
    directory = root / "work" / key
    with _connect(root) as conn:
        conn.execute("BEGIN IMMEDIATE")
        device = root.stat().st_dev
        reserved = conn.execute("SELECT coalesce(sum(remaining_bytes),0) FROM jobs WHERE device=? AND status IN ('active','uncertain')",
                                (device,)).fetchone()[0]
        free = shutil.disk_usage(root).free
        _sample(conn, root, free, reserved)
        image_bytes = inspection_headroom(root, purpose)
        if image_bytes:
            reserve_bytes = max(RESERVE_BYTES, reserve_bytes) + image_bytes
            if (estimated_bytes >= LARGE_JOB and
                    (purpose.startswith(("research-", "static-", "quarter-"))
                     or purpose in {"score-validation", "release-rehearsal"})):
                reserve_bytes = max(reserve_bytes, RESEARCH_FLOOR)
        required = estimated_bytes + reserved + reserve_bytes
        if free < required:
            raise CapacityError(free, required)
        conn.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?, ?,?,NULL)",
                     (key, purpose, pid, _process_start(pid), device, estimated_bytes, "active", str(directory), datetime.now(UTC).isoformat()))
        directory.mkdir(parents=True, exist_ok=False)
        (directory / ".owner.json").write_text(json.dumps(dict(id=key, pid=pid)))
    work = WorkingJob(root, key, directory, reserve_bytes)
    try:
        yield work
    except BaseException as exc:
        with _connect(root) as conn:
            pinned = conn.execute("SELECT 1 FROM pins WHERE manifest=? OR manifest LIKE ?",
                                  (str(directory), str(directory) + os.sep + "%")).fetchone()
            if failure_policy == "summary" and not pinned and not directory.is_symlink():
                owner = json.loads((directory / ".owner.json").read_text())
                if owner == dict(id=key, pid=pid):
                    # Only regenerated work is released; immutable source objects
                    # stay intact. Retain a bounded failure receipt, not another DB.
                    shutil.rmtree(directory)
                    directory.mkdir()
                    (directory / ".owner.json").write_text(json.dumps(owner))
                    (directory / "failure.json").write_text(json.dumps(dict(
                        purpose=purpose, exception=type(exc).__name__, regenerated_work_released=True)))
            conn.execute("UPDATE jobs SET status='failed',remaining_bytes=0,finished_at=? WHERE id=?",
                         (datetime.now(UTC).isoformat(), key))
        raise  # Failed materialization/verification remains available for diagnosis.
    else:
        # Only this owned, unpublished directory is eligible for automatic cleanup.
        with _connect(root) as conn:
            conn.execute("BEGIN IMMEDIATE")
            referenced = conn.execute("SELECT 1 FROM pins WHERE manifest=? OR manifest LIKE ?",
                                      (str(directory), str(directory) + os.sep + "%")).fetchone()
            owner = json.loads((directory / ".owner.json").read_text())
            if referenced or owner != dict(id=key, pid=pid) or directory.is_symlink():
                conn.execute("UPDATE jobs SET status='uncertain' WHERE id=?", (key,))
                conn.commit()
                raise ValueError("working directory ownership or evidence dependency changed")
            shutil.rmtree(directory)
            conn.execute("UPDATE jobs SET status='complete',remaining_bytes=0,finished_at=? WHERE id=?",
                         (datetime.now(UTC).isoformat(), key))


def inspect_jobs(root):
    """Age or a dead PID never authorizes deleting old work."""
    root = Path(root).resolve()
    with _connect(root) as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM jobs ORDER BY created_at")]
    for row in rows:
        row["owner_alive"] = row["status"] != "complete" and bool(row["process_start"] and _process_start(row["pid"]) == row["process_start"])
        row["requires_review"] = row["status"] in {"failed", "uncertain"} or row["status"] == "active" and not row["owner_alive"]
    return rows


def budgeted_research(function):
    """Preflight finite input/output space; callers keep their financial budgets unchanged."""
    from functools import wraps

    @wraps(function)
    def wrapped(*args, **kwargs):
        from .artifact_store import store_root

        target = Path(args[1] if function.__name__ == "freeze" else args[0]).resolve()
        source = Path(args[0]).resolve()
        if source.is_file():
            plan = json.loads(source.read_text())
            size = source.stat().st_size
            for case in plan.get("cases", []):
                path = (source.parent / case["plan"]).resolve()
                raw = json.loads(path.read_text())
                size += sum((path.parent / item["path"]).resolve().stat().st_size
                            for item in raw.get("inputs", {}).values())
            if isinstance(plan.get("algorithm_review"), dict):
                evidence = (source.parent / plan["algorithm_review"]["path"]).resolve()
                size += sum(p.stat().st_size for p in evidence.parent.rglob("*") if p.is_file())
            multiplier = max(2, 2 * len(plan.get("candidates", [])))
        else:
            size = sum(p.stat().st_size for p in source.rglob("*") if p.is_file())
            plan_path = source / "registration.json"
            plan = json.loads(plan_path.read_text()) if plan_path.exists() else {}
            multiplier = max(2, 2 * len(plan.get("candidates", [])))
        estimate = 16 * 1024**2 + size * multiplier
        with job(store_root(target), "research-" + function.__name__, estimate):
            return function(*args, **kwargs)

    return wrapped


def budgeted_registration(function):
    from functools import wraps

    @wraps(function)
    def wrapped(asset, plan_path, directory, root=None):
        from . import score_research_workflow as workflow
        from .artifact_store import store_root

        plan = json.loads(Path(plan_path).read_text())
        root = workflow.ASSETS if root is None else root
        if function.__module__.endswith("score_research_workflow") and plan.get("evaluation_kind") == "long_horizon":
            return function(asset, plan_path, directory, root)
        profile = workflow.read(workflow.asset_directory(asset, root) / "profile.json")
        if plan.get("evaluation_kind") == "long_horizon":
            from .long_horizon_research import _bundle_files, _resolve

            bundle, files = _bundle_files(_resolve(plan["bundle"]))
            count = len(bundle.get("candidates", []))
            paths = files.values()
        else:
            paths = workflow.input_files(profile)
            count = len(plan.get("candidates", []))
        estimate = 32 * 1024**2 + sum(Path(p).stat().st_size for p in paths if Path(p).is_file()) * max(2, 2 * count)
        with job(store_root(directory), "research-register", estimate):
            return function(asset, plan_path, directory, root)

    return wrapped
