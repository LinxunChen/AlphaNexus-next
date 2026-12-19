"""Independent, bounded recovery for a missing 518850 Treasury publication."""

import argparse
import fcntl
import gzip
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, time
from pathlib import Path

from . import gold_treasury as gold
from . import treasury_real_yield as treasury
from .feature_timing import LOCAL, instant
from .gold_dollar_basket_capture import ROOT, canonical, persist, put_once
from .market_clock import sessions

SLOTS = (time(8, 15), time(13), time(16, 35), time(17, 40), time(18, 40), time(19, 10))


def read_packets(store, start, end):
    folder = Path(store) / "receipts"
    # Include the preceding CN session on US holidays.
    for directory in folder.iterdir() if folder.exists() else ():
        if not start.astimezone(LOCAL).date().isoformat() <= directory.name <= end.astimezone(LOCAL).date().isoformat():
            continue
        for path in directory.glob("*.json"):
            name, _, sha = path.stem.rpartition("-")
            clock = datetime.strptime(name, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=UTC)
            if not start <= clock <= end:
                continue
            raw = path.read_bytes()
            meta = json.loads(raw)
            if (
                hashlib.sha256(raw).hexdigest() != sha
                or instant(meta["received_at"]) != clock
                or meta["day"] != directory.name
                or meta["version"] != gold.VERSION
            ):
                raise ValueError("利率补收凭证损坏")
            if meta["status"] == "failed":
                continue
            digest = meta["original"]
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                raise ValueError("财政部原件指纹不合法")
            body = gzip.decompress((Path(store) / "originals" / (digest + ".gz")).read_bytes())
            if hashlib.sha256(body).hexdigest() != digest:
                raise ValueError("财政部原件指纹不符")
            doc = json.loads(body)
            if (
                meta["target"] != doc["treasury_target"]
                or meta["target"] != gold.rate_day(meta["day"])
                or not instant(meta["started_at"]) <= instant(doc["collected_at"]) <= clock
            ):
                raise ValueError("补收任务时间或目标不匹配")
            yield doc, dict(publication_id=sha, revision=digest, visible_at=meta["received_at"])


def capture(store, day, *, clock=lambda: datetime.now(UTC), read=treasury.read_official):
    start = clock()
    local = start.astimezone(LOCAL)
    if local.date().isoformat() != day or not sessions(day, day, "CN") or not SLOTS[0] <= local.time() < time(19, 30):
        raise ValueError("不在黄金利率补收窗口")
    target = gold.rate_day(day)
    receipt = dict(version=gold.VERSION, day=day, target=target, started_at=start.isoformat())
    try:
        doc = treasury.capture_treasury(read, target, store / "years", clock)
        gold.decode(doc)
        body = canonical(doc)
        sha = hashlib.sha256(body).hexdigest()
        put_once(store / "originals" / (sha + ".gz"), gzip.compress(body, mtime=0))
        received = clock()
        if not start <= instant(doc["collected_at"]) <= received:
            raise ValueError("补收时钟异常")
        status = "available" if doc["treasury_receipt"]["effective_date"] == target else "pending"
        return persist(store, dict(receipt, received_at=received.isoformat(), original=sha, status=status))
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, IndexError) as exc:
        persist(
            store,
            dict(
                receipt,
                received_at=clock().isoformat(),
                status="failed",
                error=type(exc).__name__,
                http_status=getattr(exc, "code", None),
                auth_required=False,
            ),
        )
        raise


def due(db, now, store):
    local = instant(now).astimezone(LOCAL)
    day = local.date().isoformat()
    if local.time() < SLOTS[0] or local.time() >= time(19, 30) or not sessions(day, day, "CN"):
        return "outside_window"
    slot = max(t for t in SLOTS if t <= local.time())
    folder = store / "receipts" / day
    last = max(folder.glob("*.json"), default=None)
    if last and instant(json.loads(last.read_bytes())["started_at"]) >= datetime.combine(local.date(), slot, LOCAL):
        return "already_attempted"
    try:
        gold.choose(gold.packets(db, day, local, store=store), day, local)
    except gold.MissingPeriod:
        return "due"
    return "current"


def start_if_due(db, now):
    store = gold.store_for(db)
    status = due(db, now, store)
    if status != "due":
        return status
    store.mkdir(parents=True, exist_ok=True)
    with (store / "capture.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "running"
        status = due(db, now, store)
        if status != "due":
            return status
        subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-m",
                __spec__.name,
                "--store",
                str(store),
                "--day",
                now.astimezone(LOCAL).date().isoformat(),
            ],
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            cwd=ROOT,
            pass_fds=(lock.fileno(),),
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    return "started"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--day", required=True)
    args = parser.parse_args()
    capture(args.store, args.day)
