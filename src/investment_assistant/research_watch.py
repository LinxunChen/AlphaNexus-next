"""Check a due weekly run or unresolved interruption without starting an idle research process."""

import fcntl
import json
import logging
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import research_ledger as l
from . import weekly_runtime


def run_sequence(c, key):
    return c.execute("SELECT max(seq) FROM events WHERE category='run' AND identity=?", (key,)).fetchone()[0]


def due(home, now):
    key = l.week(now)
    at = l.scheduled_at(key) + timedelta(minutes=30)
    if now < at or key < json.loads((home / "enabled.json").read_bytes())["first"]:
        return False
    if not (home / "ledger.sqlite").exists():
        return True
    with l.ledger(home, timeout=0) as c:
        last = l.latest(c, "supervision", "latest")
        if last and last["finished"] and last.get("run_seq") != run_sequence(c, key):
            return True
    if not last or last.get("week") != key:
        return True
    return not last["finished"] and datetime.fromisoformat(last["at"]) + timedelta(hours=1) <= now


def launch(db, now):
    home = Path(db).resolve().parent / "local-artifacts/research-cycle"
    from .personal_services import activation
    if not (home / "enabled.json").is_file() or not (weekly_runtime.managed(db) or activation(db)):
        return
    try:
        if not due(home, now):
            return
    except (sqlite3.Error, KeyError, TypeError) as exc:
        logging.getLogger(__name__).warning("研究监督状态读取失败 (%s)", type(exc).__name__)
        return
    with (home / "observer.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        subprocess.Popen(
            [sys.executable, "-B", "-m", __name__, str(lock.fileno())],
            cwd=weekly_runtime.ROOT,
            env={
                "PYTHONPATH": str(weekly_runtime.ROOT / "src"),
                "HOME": str(Path.home()),
                "PATH": "/usr/bin:/bin",
                "OPENBLAS_NUM_THREADS": "1",
                "VECLIB_MAXIMUM_THREADS": "1",
            },
            pass_fds=(lock.fileno(),),
            stdin=subprocess.DEVNULL,
        )


def run(now):
    from . import research_cycle as cycle

    home, db = cycle.HOME, cycle.DB
    if not due(home, now):
        return
    with l.ledger(home, write=True) as c:
        key = l.week(now)
        last = l.latest(c, "supervision", "latest") or {}
        result = cycle.watch(c, home, db, now, True)
        c.commit()
        sequence = run_sequence(c, key)
        run = l.latest(c, "run", key) or {}
        settled = run.get("state") in ("complete", "waiting")
        if result["pending"] and not settled and key in result["gaps"]:
            with l.claim(home):
                result["pending"] = cycle.resume(c, home, db, now, True)["remaining"]
        stalled = any(
            datetime.fromisoformat(v["found"]) + timedelta(days=1) <= now and not v.get("resolved")
            for v in l.items(c, "gap").values()
        )
        if stalled != last.get("stalled", False):
            cycle.delivery.publish_case(
                db,
                now,
                "research-delay",
                "持续研究",
                "v1",
                "联合研究已延误超过一天，后台不能代做研究判断。",
                "请在 Codex 核查项目定时任务和研究台账。",
                closed=not stalled,
            )
        l.event(
            c,
            "supervision",
            "latest",
            dict(
                at=now.isoformat(),
                week=key,
                run_seq=sequence,
                stalled=stalled,
                finished=settled and not result["gaps"],
                **result,
            ),
            now,
        )


if __name__ == "__main__":
    os.nice(15)
    with os.fdopen(int(sys.argv[1]), "a"):
        try:
            run(datetime.now(UTC))
        except BlockingIOError:
            pass
        except Exception as exc:
            logging.getLogger(__name__).warning("研究任务监督异常 (%s)", type(exc).__name__)
            raise SystemExit(1) from None
