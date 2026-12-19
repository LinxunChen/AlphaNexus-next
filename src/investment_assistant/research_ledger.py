"""Append-only handoff between the scheduled reviewer, researcher and observer."""

import fcntl
import json
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .factor_catalog import fingerprint

LOCAL = ZoneInfo("Asia/Shanghai")
DDL = """
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY, category TEXT NOT NULL, identity TEXT NOT NULL,
 at TEXT NOT NULL, payload TEXT NOT NULL, digest TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS event_lookup ON events(category,identity,seq);
CREATE VIEW IF NOT EXISTS latest AS SELECT * FROM events WHERE seq IN
 (SELECT max(seq) FROM events GROUP BY category,identity);
CREATE TABLE IF NOT EXISTS trials(
 id TEXT PRIMARY KEY, week TEXT NOT NULL, asset TEXT NOT NULL, family TEXT NOT NULL,
 batch TEXT NOT NULL, formula TEXT NOT NULL, evidence TEXT NOT NULL, plan TEXT NOT NULL,
 UNIQUE(asset,formula,evidence));
"""


def week(now):
    day = now.astimezone(LOCAL).date()
    return (day - timedelta(days=(day.weekday() - 2) % 7)).isoformat()


def scheduled_at(key):
    # Preserve the earlier shift when verifying historical weeks.
    hour = 21 if key >= "2026-12-16" else 10
    return datetime.fromisoformat(key).replace(tzinfo=LOCAL, hour=hour, minute=30)


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False)


@contextmanager
def ledger(home, *, write=False, timeout=5):
    path = Path(home).resolve() / "ledger.sqlite"
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
    with closing(
        sqlite3.connect(path.as_uri() + ("?mode=rwc" if write else "?mode=ro"), uri=True, timeout=timeout)
    ) as c:
        c.row_factory = sqlite3.Row
        if write:
            c.executescript(DDL)
        with c:
            yield c


@contextmanager
def claim(home, name="research"):
    path = Path(home)
    path.mkdir(parents=True, exist_ok=True)
    with (path / (name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def read(row):
    value = json.loads(row["payload"])
    if fingerprint(value) != row["digest"]:
        raise ValueError("研究台账内容与指纹不一致")
    return value


def latest(c, category, key):
    row = c.execute(
        "SELECT payload,digest FROM events WHERE category=? AND identity=? ORDER BY seq DESC LIMIT 1", (category, key)
    ).fetchone()
    return read(row) if row else None


def items(c, category):
    return {
        row["identity"]: read(row)
        for row in c.execute("SELECT * FROM latest WHERE category=? ORDER BY seq", (category,))
    }


def event(c, category, key, value, now):
    if latest(c, category, key) != value:
        c.execute(
            "INSERT INTO events(category,identity,at,payload,digest) VALUES(?,?,?,?,?)",
            (category, key, now.astimezone(UTC).isoformat(), encode(value), fingerprint(value)),
        )


# Existing trials pre-date manual intake and are scheduled trials.
AUTOMATIC = "coalesce(json_extract(plan,'$.origin'),'auto')='auto'"


def budget(c, period):
    return Counter(
        dict(c.execute(f"SELECT asset,count(*) FROM trials WHERE week=? AND {AUTOMATIC} GROUP BY asset", (period,)))
    )


def participants(c, period):
    return set(budget(c, period)) | {r["asset"] for r in items(c, "participation").values() if r["week"] == period}


def participate(c, asset, now):
    period = week(now)
    taken = participants(c, period)
    if asset not in taken and len(taken) >= 2:
        return False
    event(c, "participation", period + "-" + asset, dict(week=period, asset=asset), now)
    return True


def experiment_batches(c):
    """Personal installation events are citations, never charged experiments."""
    for key, record in items(c, "history").items():
        value = record.get("value")
        if (key == "personal-" + record.get("asset", "") and isinstance(value, dict)
                and value.get("scope") == "personal_initialization"
                and value.get("previous_experiments") == 0 and "batch" not in record
                and set(value.get("identity", {})) == {"model_version", "model_definition_id"}):
            continue
        yield record["batch"]


def status(c, now):
    tasks = items(c, "task")
    return dict(
        week=week(now),
        tasks=Counter(v["state"] for v in tasks.values()),
        history=Counter(experiment_batches(c)),
        research=Counter(v["state"] for v in items(c, "trial").values()),
        budget=dict(budget(c, week(now))),
        automatic_assets=sorted(participants(c, week(now))),
        handoff=items(c, "control"),
        evaluations=items(c, "evaluation"),
        closeouts=items(c, "closeout"),
        runs=items(c, "run"),
        candidates=items(c, "candidate"),
        decisions=items(c, "decision"),
    )


def reserve(c, now, plan, *, limit=3):
    """Commit the charge before fitting. No directory, trial name or seed can reset it."""
    c.execute("BEGIN IMMEDIATE")
    try:
        period = week(now)
        asset, family = plan["asset"], plan["family"]
        batch = plan["batch"]
        manual = plan.get("origin") == "manual"
        if manual and not plan.get("authorization"):
            raise ValueError("手工研究缺少本次授权范围")
        if not manual and (not participate(c, asset, now) or budget(c, period)[asset] + len(plan["cases"]) > 3):
            raise ValueError("超出本周两个标的或每标的三个实验的上限")
        past = list(c.execute("SELECT DISTINCT batch FROM trials WHERE asset=? AND family=?", (asset, family)))
        historic = {
            (h["batch"], h["original"]["round"])
            for h in items(c, "history").values()
            if h["asset"] == asset and family in h.get("change", {})
        }
        if batch not in {p[0] for p in past} and len(past) + len(historic) >= (limit if manual else min(3, limit)):
            raise ValueError("同一研究方向已用完累计轮次")
        for case in plan["cases"]:
            key = case["id"]
            formula = fingerprint(case["change"])
            evidence = plan.get("case_evidence", {}).get(key, plan["evidence_key"])
            if not case.get("hypothesis") or len(case["change"]) != 1:
                raise ValueError("缺少单项假设")
            c.execute(
                "INSERT INTO trials VALUES(?,?,?,?,?,?,?,?)",
                (key, period, asset, family, batch, formula, evidence, encode(plan)),
            )
            event(c, "trial", key, dict(asset=asset, batch=batch, state="reserved", hypothesis=case["hypothesis"]), now)
        event(
            c,
            "intake",
            batch,
            dict(
                asset=asset,
                origin=plan.get("origin", "auto"),
                week=period,
                authorization=plan.get("authorization"),
                plan=fingerprint(plan),
            ),
            now,
        )
        c.commit()
    except BaseException:
        c.rollback()
        raise
