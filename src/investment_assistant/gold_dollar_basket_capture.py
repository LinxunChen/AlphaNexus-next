"""Isolated, append-only capture of the source versions used by the gold dollar basket."""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from . import gold_dollar_basket as fx
from .fred_api import NoRedirect, _api_key
from .market_clock import sessions

ROOT = Path(__file__).resolve().parents[2]


def canonical(obj):
    return (json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def put_once(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(raw)
        temp = Path(handle.name)
    try:
        try:
            os.link(temp, path)
        except FileExistsError:
            if raw != path.read_bytes():
                raise ValueError("不可变收件文件内容冲突") from None
    finally:
        temp.unlink(missing_ok=True)


def downloaded(url, params):
    # Never include a URL carrying a FRED credential in an exception or in the receipt.
    target = url
    if params is not None:
        target += "?" + urlencode(dict(params, api_key=_api_key()))
    try:
        req = Request(target, headers={"User-Agent": "AlphaNexus H10 published source verification"})
        with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=12) as resp:
            raw = resp.read(2_000_001)
            if resp.status != 200 or len(raw) > 2_000_000 or not raw:
                raise ValueError("官方汇率响应状态或长度不符")
    except HTTPError as exc:
        raise ValueError(f"官方汇率 {url.split('/')[2]} HTTP {exc.code}") from None
    except (TimeoutError, URLError, OSError) as exc:
        raise RuntimeError(f"官方汇率 {url.split('/')[2]} 连接失败 {type(exc).__name__}") from None
    return raw, datetime.now(UTC)


def queries(day):
    current, old = fx.source_dates(day)
    releases = [fx.due_release(d) for d in (current, old)]
    for r in dict.fromkeys(releases):
        yield dict(source="Board H.10", release=r.isoformat(), url=fx.BASE + r.strftime("%Y%m%d") + "/")
    for key in fx.WEIGHTS:
        yield dict(
            source="ALFRED",
            url=fx.FRED,
            params=dict(
                series_id=key,
                units="lin",
                file_type="json",
                observation_start=(old - timedelta(days=30)).isoformat(),
                observation_end=(current - timedelta(days=1)).isoformat(),
                realtime_start=(old - timedelta(days=1)).isoformat(),
                realtime_end=(current - timedelta(days=1)).isoformat(),
                output_type=1,
                limit=100000,
                sort_order="asc",
            ),
        )


def persist(store, receipt):
    raw = canonical(receipt)
    label = datetime.fromisoformat(receipt["received_at"]).astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    digest = hashlib.sha256(raw).hexdigest()
    dest = store / "receipts" / receipt["day"] / (label + "-" + digest + ".json")
    put_once(dest, raw)
    return dest


def capture(store, day, *, fetch=downloaded, clock=lambda: datetime.now(UTC)):
    started = clock()
    target = date.fromisoformat(day)
    release = fx.due_release(target)
    if started.astimezone(fx.NY).date() < target - timedelta(days=1) or started < datetime.combine(
        release, time(16, 15), fx.NY
    ):
        raise ValueError("本次评分的美元数据尚未到官方发布时间")
    if started > datetime.combine(target, time(15), fx.CN):
        raise ValueError("已过评分截止，禁止向该评分日补记准点包")
    store = Path(store)

    def collect(q):
        raw, received = fetch(q["url"], q.get("params"))
        if received.utcoffset() is None or received < started or received > clock():
            raise ValueError("官方原件的实收时间不符")
        checksum = hashlib.sha256(raw).hexdigest()
        put_once(store / "originals" / (checksum + ".gz"), gzip.compress(raw, mtime=0))
        return dict(**q, received_at=received.astimezone(UTC).isoformat(), sha256=checksum, bytes=len(raw))

    receipt = dict(version=fx.VERSION, day=day, started_at=started.isoformat())
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            receipt["inputs"] = list(pool.map(collect, queries(day)))
        receipt["received_at"] = clock().isoformat()
        cutoff = min(datetime.fromisoformat(receipt["received_at"]), datetime.combine(target, time(15), fx.CN))
        fx.decode(store, receipt, day, cutoff)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError) as exc:
        persist(
            store,
            dict(
                version=fx.VERSION,
                day=day,
                status="blocked",
                started_at=started.isoformat(),
                received_at=clock().isoformat(),
                reason=f"{type(exc).__name__}: {str(exc)[:180]}",
            ),
        )
        raise
    return persist(store, receipt)


def start_if_due(db, now):
    return start_standby_if_due(fx.default_store(db), now, __spec__.name)


def start_standby_if_due(store, now, module):
    """Start an explicitly initialized, isolated receiver after primary worker work."""
    if not (store / "receipts").is_dir():
        return "not_enabled"
    cn = now.astimezone(fx.CN)
    if not time(8) <= cn.time() < time(15):
        return "outside_window"
    day = cn.date().isoformat()
    if not sessions(day, day, "CN"):
        return "market_closed"
    # Require a receipt from this CN day, even when the weekly report is unchanged.
    folder = store / "receipts" / day
    for path in sorted(folder.glob("*.json"), reverse=True)[:1]:
        receipt = json.loads(path.read_bytes())
        stamp = datetime.fromisoformat(receipt["received_at"])
        if stamp.astimezone(fx.CN).date() == cn.date() and (
            receipt.get("status") != "blocked" or now - stamp < timedelta(minutes=30)
        ):
            return "already_attempted"
    # Hand the lease directly to the child, including across concurrent worker ticks.
    lock = (store / "capture.lock").open("ab")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "running"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
        subprocess.Popen(
            [sys.executable, "-m", module, "--store", str(store), "--day", day],
            env=env,
            cwd=ROOT,
            pass_fds=(lock.fileno(),),
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    finally:
        lock.close()
    return "started"


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--store", type=Path, required=True)
    cli.add_argument("--day", required=True)
    args = cli.parse_args()
    print(capture(args.store, args.day))
