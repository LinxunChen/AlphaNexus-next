"""Bounded, non-admitted same-day delivery observations for two CNY total-return indices."""

import hashlib
import json
import logging
import math
import os
import threading
import uuid
from datetime import UTC, date, datetime, time
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from .dashboard_sources import DashboardSources, _http_json
from .market_clock import calendar
from .source_errors import failure_detail

TZ = ZoneInfo("Asia/Shanghai")
MODELS = {"932315": "159209-PCDD-RESEARCH-OBS-v1", "000510": "A500-MARKET800-MIX-OBS-v1"}
SLOTS = ((1700, 1755), (1755, 1800), (1810, 1825), (1825, 1830), (2200, 2300))
# Nov 27 is a partial commissioning day. The first ten full sessions are Nov 30 to Dec 11.
PILOT_START, PILOT_END = "2026-11-27", "2026-12-11"
log = logging.getLogger(__name__)


def _point(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("invalid index close")
    return value


def _rows(rows, code, target):
    if not isinstance(rows, list) or len(rows) > 1:
        raise ValueError("unexpected one-session K-line response")
    if not rows:
        return None
    row = rows[0]
    stamp = datetime.fromisoformat(row["date"])
    if (
        row.get("stockCode", code) != code
        or str(row["date"])[:10] != target
        or (stamp.tzinfo and stamp.astimezone(TZ).date().isoformat() != target)
    ):
        raise ValueError("index identity or target changed")
    return _point(row["close"]) if row.get("close") is not None else None


def _save(path, entry):
    raw = json.dumps(entry, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    data = json.dumps({"entry": entry, "sha256": hashlib.sha256(raw).hexdigest()}, ensure_ascii=False)
    tmp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
    try:
        tmp.write_text(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _short_official(code, target):
    query = urlencode(
        dict(indexCode=code + "CNY010", startDate=target.replace("-", ""), endDate=target.replace("-", ""))
    )
    payload = _http_json("https://www.csindex.com.cn/csindex-home/perf/index-perf?" + query)
    rows = payload.get("data")
    if (
        str(payload.get("code")) != "200"
        or payload.get("success") is not True
        or not isinstance(rows, list)
        or len(rows) > 1
    ):
        raise ValueError("invalid official short-date reply")
    if not rows:
        return None
    row = rows[0]
    if row.get("indexCode") != code + "CNY010" or str(row["tradeDate"]) != target.replace("-", ""):
        raise ValueError("official index identity or target changed")
    return _point(row["close"]) if row.get("close") is not None else None


def _sample(path, lx, code, target, official_close, started):
    params = dict(stockCode=code, type="total_return", startDate=target, endDate=target)
    sample = dict(
        session=target,
        index_code=code + "CNY010",
        unit="CNY index points",
        api="cn/index/candlestick",
        parameters=params,
        started_at=started.isoformat(),
        official_value=official_close,
        official_observed_at=started.isoformat() if official_close is not None else None,
    )
    try:
        rows = lx._lixinger("cn/index/candlestick", params)
        sample["received_at"] = datetime.now(UTC).isoformat()
        sample["rows"] = [{k: r.get(k) for k in ("date", "close", "stockCode") if k in r} for r in rows]
        sample["value"] = _rows(rows, code, target)
        sample["state"] = "available" if sample["value"] is not None else "missing"
    except (OSError, TypeError, ValueError, KeyError, RuntimeError) as exc:
        sample.update(state="failed", received_at=datetime.now(UTC).isoformat(), failure=failure_detail(exc))
    # A500 may legitimately score from T-2 without today's official point. Compare a
    # single official bar here, off the scoring thread; never use this probe as model input.
    if official_close is None:
        try:
            sample["official_value"] = _short_official(code, target)
        except (OSError, TypeError, ValueError, KeyError, RuntimeError) as exc:
            sample["official_failure"] = failure_detail(exc)
        sample["official_observed_at"] = datetime.now(UTC).isoformat()
    sample["finished_at"] = datetime.now(UTC).isoformat()
    _save(path, sample)


def observe_close(cache, lx, code, target, *, official_close):
    """Only the normal model-input directory claims samples; source failures cannot block a score."""
    now = datetime.now(UTC)
    wall = now.astimezone(TZ)
    cache = Path(cache)
    if (
        code not in MODELS
        or cache.name != MODELS[code] + "-inputs"
        or wall.date().isoformat() != target
        or not PILOT_START <= target <= PILOT_END
    ):
        return
    hhmm = wall.hour * 100 + wall.minute
    slot = next((start for start, stop in SLOTS if start <= hhmm < stop), None)
    if slot is None:
        return
    directory = cache / "total-return-shadow" / target
    if (directory / f"{slot}.claim").is_file():
        return

    def run():
        try:
            directory.mkdir(parents=True, exist_ok=True)
            claim = directory / f"{slot}.claim"
            try:
                with claim.open("x") as f:
                    f.write(now.isoformat())
            except FileExistsError:
                return
            _sample(directory / f"{slot}.json", lx, code, target, official_close, now)
        except Exception as exc:
            log.warning("Index close observation %s %s: %s", code, target, type(exc).__name__)

    try:
        threading.Thread(target=run, daemon=True, name="cn-index-shadow-" + code).start()
    except RuntimeError as exc:
        log.warning("Index close observation unavailable: %s", type(exc).__name__)


def sample_due(primary, secrets_file, now):
    """Reuse the independent 10-second brief clock, including after an early successful score."""
    wall = now.astimezone(TZ)
    day = wall.date().isoformat()
    hhmm = wall.hour * 100 + wall.minute
    if not PILOT_START <= day <= PILOT_END or not any(a <= hhmm < b for a, b in SLOTS):
        return
    if not calendar("CN").is_session(day):
        return
    slot = next(a for a, b in SLOTS if a <= hhmm < b)
    for code, model in MODELS.items():
        cache = Path(primary).parent / (model + "-inputs")
        if cache.is_dir() and not (cache / "total-return-shadow" / day / f"{slot}.claim").exists():
            observe_close(cache, DashboardSources(cache, secrets_file=secrets_file), code, day, official_close=None)


def read_day(data_root, target, as_of):
    results = {}
    for code, model in MODELS.items():
        directory = Path(data_root) / (model + "-inputs") / "total-return-shadow" / target
        samples = []
        incomplete = []
        for claim in sorted(directory.glob("*.claim")):
            if datetime.fromisoformat(claim.read_text()) > as_of:
                continue
            path = claim.with_suffix(".json")
            if not path.exists():
                incomplete.append(claim.stem)
                continue
            doc = json.loads(path.read_bytes())
            sample = doc["entry"]
            raw = json.dumps(sample, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
            if (
                hashlib.sha256(raw).hexdigest() != doc["sha256"]
                or sample["session"] != target
                or sample["parameters"] != dict(stockCode=code, type="total_return", startDate=target, endDate=target)
                or sample["index_code"] != code + "CNY010"
            ):
                raise ValueError("影子对照留样指纹或指数身份错误")
            if datetime.fromisoformat(sample["finished_at"]) <= as_of:
                samples.append(sample)
            else:
                incomplete.append(claim.stem)
        samples.sort(key=lambda s: s["received_at"])
        first = next((s for s in samples if s["state"] == "available"), None)
        official = {s["official_value"] for s in samples if s.get("official_value") is not None}
        observed = {s["value"] for s in samples if s["state"] == "available"}
        comparison = (
            "unverified" if not official or not observed else "matched" if len(official | observed) == 1 else "conflict"
        )
        by_window = {}
        wall = as_of.astimezone(TZ)
        for start, stop in SLOTS:
            label = str(start)
            available = [
                s
                for s in samples
                if start <= int(datetime.fromisoformat(s["started_at"]).astimezone(TZ).strftime("%H%M")) < stop
            ]
            cutoff = datetime.fromisoformat(target).replace(tzinfo=TZ, hour=stop // 100, minute=stop % 100)
            by_window[label] = (
                available[0]["state"]
                if available
                else "incomplete"
                if label in incomplete
                else "no_sample"
                if wall >= cutoff
                else "before_cutoff"
            )
        cutoffs = {}
        for label, tm in (("18:00", time(18)), ("18:30", time(18, 30))):
            cutoff = datetime.combine(date.fromisoformat(target), tm, TZ)
            if cutoff > as_of:
                cutoffs[label] = "before_cutoff"
                continue
            before = [s for s in samples if datetime.fromisoformat(s["received_at"]) <= cutoff]
            cutoffs[label] = (
                "available"
                if any(s["state"] == "available" for s in before)
                else "missing"
                if any(s["state"] == "missing" for s in before)
                else "failed"
                if before
                else "no_sample"
            )
        results[code] = dict(
            samples=samples,
            incomplete_slots=incomplete,
            windows=by_window,
            comparison=comparison,
            cutoffs=cutoffs,
            first_valid_at=first["received_at"] if first else None,
        )
    return results


def summarize(days):
    """All elapsed pilot sessions count, even when the worker collected no evidence."""
    result: dict[str, dict] = {}
    for code in MODELS:
        entries = [day["total_return_kline_shadow"][code] for day in days]
        result[code] = {}
        for cutoff in ("18:00", "18:30"):
            elapsed = [e["cutoffs"][cutoff] for e in entries if e["cutoffs"][cutoff] != "before_cutoff"]
            result[code][cutoff] = dict(
                elapsed_sessions=len(elapsed),
                **{state: elapsed.count(state) for state in ("available", "missing", "failed", "no_sample")},
            )
        result[code]["same_session_close"] = {
            k: sum(e["comparison"] == k for e in entries if e["cutoffs"]["18:30"] != "before_cutoff")
            for k in ("matched", "conflict", "unverified")
        }
    return result
