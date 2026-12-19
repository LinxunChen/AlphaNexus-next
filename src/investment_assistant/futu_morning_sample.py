"""Bounded pre-brief Futu single-day quote captures, independent of model and account inputs."""

import fcntl
import hashlib
import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from .futu_quote_fallback import PURPOSE, REGISTER, admitted, deadline_for, session_cutoff, verified_quote
from .futu_us_prices import CODES, capture_daily
from .market_clock import timing
from .source_errors import failure_detail


def _write(path, record, *, exclusive=False):
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(record, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
            if exclusive:
                os.link(temporary, path)
            else:
                os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _archive(path, session):
    archive = path.parent / "qualification" / path.stem / (session + ".json")
    archive.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(path, archive)
    except FileExistsError:
        return archive.read_bytes() == path.read_bytes()
    return True


def _can_retry(path, previous, session):
    if previous.get("symbol") != path.stem or previous.get("purpose") != "qualification":
        return False
    try:
        prior = date.fromisoformat(previous["session"])
        if prior.isoformat() != previous["session"] or prior >= date.fromisoformat(session):
            return False
    except (KeyError, ValueError, TypeError):
        return False
    if previous.get("state") not in {"failed", "arrived_after_deadline", "attempted"}:
        return False
    detail = previous.get("detail", {})
    if not isinstance(detail, dict):
        return False
    if detail.get("classification") in {"permission", "credential_unavailable"}:
        # A gateway rejection can have several causes. Only a repair acknowledgement for this receipt reopens it.
        marker = path.with_name(path.stem + ".qualification-retry.sha256")
        expected = hashlib.sha256(path.read_bytes()).hexdigest() + "\n"
        return marker.is_file() and not marker.is_symlink() and marker.read_bytes() == expected.encode("ascii")
    return True


def collect_morning_samples(directory, now, capture=capture_daily, *, stale=None, clock=lambda: datetime.now(UTC)):
    """Reserve at most one early qualification request per symbol and trading session."""
    market = timing(now, "US")
    session = market["closed_session"]
    deadline = deadline_for(session)
    midnight = session_cutoff(session)
    if not market["eligible"] or market["expected_session"] != session or now >= midnight:
        return {}
    directory = Path(directory) / "futu-morning-samples"
    if now >= deadline and not directory.is_dir():
        return {}
    directory.mkdir(parents=True, exist_ok=True)
    register = json.loads(REGISTER.read_text())["assets"]
    results: dict = {}
    with (directory / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return results
        for symbol in CODES:
            if register[symbol]["history_kline_access"] != "verified":
                continue
            path = directory / (symbol + ".json")
            try:
                previous = json.loads(path.read_bytes()) if path.exists() else None
            except (ValueError, OSError):
                continue
            if previous is not None and not isinstance(previous, dict):
                continue
            rule = register[symbol][PURPOSE]
            pinned = rule.get("morning_sample_sha256") or rule.get("status") == "admitted"
            qualification = not pinned and (previous is None or _can_retry(path, previous, session))
            if qualification:
                if now >= deadline or (directory / "qualification" / symbol / (session + ".json")).exists():
                    continue
            else:
                if (previous is None or not admitted(symbol, now, directory) or stale is None
                        or previous.get("session") == session or not stale(symbol, session)):
                    continue
                path = directory / "quotes" / symbol / (session + ".json")
                path.parent.mkdir(parents=True, exist_ok=True)
            started = clock()
            if started < now or started >= (deadline if qualification else midnight):
                continue
            claim = {"symbol": symbol, "session": session, "started_at": started.isoformat(),
                     "deadline": deadline.isoformat(), "state": "attempted",
                     "purpose": "qualification" if qualification else "dashboard_quote"}
            replacing = qualification and previous is not None
            if replacing and previous is not None and not _archive(path, previous["session"]):
                continue
            try:
                _write(path, claim, exclusive=not replacing)
            except FileExistsError:
                continue
            result = dict(claim)
            try:
                receipt = capture(symbol, session, session, adjustment="none", evidence_dir=directory / "raw")
                stamp = datetime.fromisoformat(receipt["collected_at"])
                if stamp.utcoffset() is None or not started <= stamp <= clock():
                    raise ValueError("Invalid observation time")
                result.update(capture=receipt, captured_at=stamp.isoformat())
                result["late_for_brief"] = stamp >= deadline
                if qualification and stamp >= deadline:
                    result["state"] = "arrived_after_deadline"
                else:
                    verified_quote(result, symbol, session, directory)
                    result["state"] = "observed"
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, OverflowError) as exc:
                result.update(state="failed", detail=failure_detail(exc))
            result["completed_at"] = clock().isoformat()
            _write(path, result)
            if qualification and result["state"] != "observed":
                _archive(path, session)
            results[symbol] = result["state"]
    return results
