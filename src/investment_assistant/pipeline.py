"""Bounded collection and reconciliation; readers see only committed batches."""

import hashlib
import json
import math
import sqlite3
import time
import uuid
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from .market_clock import sessions, timing
from .price_revisions import assess_prices
from .refresh_policy import CHECK_HOURS, MISSING_CLOSE_DELAY, us_price_slot
from .source_admission import SourceAdmissionError, admit, recheck
from .storage import assert_symbol, connection, latest
from .technical import coverage
from .yahoo_cooldown import YahooDeferred

HISTORY_START = "2020-10-13"
RESEARCH_PRICE_FIELDS = ("close", "adj_close", "open", "adj_open", "dividend", "split")


class PriceSource(Protocol):
    name: str
    version: str

    def fetch(self, start: str, end: str) -> list[dict[str, Any]]: ...


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def raw_evidence(value: Any) -> Any:
    """Preserve rejected nonfinite fields explicitly; never repair their values."""
    if isinstance(value, float) and not math.isfinite(value):
        return {"$nonfinite": "NaN" if math.isnan(value) else "+Infinity" if value > 0 else "-Infinity"}
    if isinstance(value, list):
        return [raw_evidence(item) for item in value]
    if isinstance(value, dict):
        return {key: raw_evidence(item) for key, item in value.items()}
    return value


def validate(rows: list[dict[str, Any]], start: str, end: str, *, research_prices: bool = False) -> None:
    if not rows:
        raise ValueError("source returned no prices")
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("date"), str) for row in rows):
        raise ValueError("invalid price rows")
    days = sessions(start, end)
    dates = [row["date"] for row in rows]
    if len(dates) != len(set(dates)):
        raise ValueError("duplicate source dates")
    if dates != sorted(dates) or any(day not in days for day in dates):
        raise ValueError("invalid, future or non-session date")
    for row in rows:
        for field in ("close", "adj_close"):
            value = row.get(field)
            if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"invalid {field} at {row['date']}")
        for field in ("open", "adj_open", "dividend", "split"):
            if research_prices or field in row:
                value = row.get(field)
                if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
                    raise ValueError(f"invalid {field} at {row['date']}")
                if value < 0 or (field in {"open", "adj_open"} and value == 0):
                    raise ValueError(f"invalid {field} at {row['date']}")
        available = row.get("source_available_at")
        if available is not None:
            stamp = datetime.fromisoformat(available)
            if stamp.tzinfo is None:
                raise ValueError("source availability must be timezone aware")


def _price_schedule_history(conn, target, now, gate):
    runs = [dict(r) for r in conn.execute("""SELECT r.started_at,r.reason,
        s.slot,s.borrowed_for,s.failure,s.retry_at FROM runs r
        LEFT JOIN us_price_rechecks s ON s.run_id=r.id WHERE r.target=? AND r.mode='scheduled'
        AND NOT(r.status='deferred' AND r.attempts=0) ORDER BY r.started_at,r.rowid""", (target,))]
    legacy_retry_at = None
    if runs and runs[-1]['slot'] is None:
        last = runs[-1]
        if 'YFRateLimitError' in (last['reason'] or ''):
            last['failure'] = 'rate_limit'
            prior = gate.status(now) if gate else {}
            if prior.get('limited_scope') == 'history:QQQM':
                legacy_retry_at = prior.get('retry_at')
        elif last['reason'] == 'Yahoo行情含无效价格；保留原响应，等待后续计划重试':
            bad_close = conn.execute("""SELECT 1 FROM raw_batches b JOIN runs r ON r.id=b.run_id
                WHERE r.target=? AND r.started_at=? AND json_extract(b.payload,'$[#-1].date')=?
                AND (json_type(b.payload,'$[#-1].close')='object'
                     OR json_type(b.payload,'$[#-1].adj_close')='object') LIMIT 1""",
                (target, last['started_at'], target)).fetchone()
            if bad_close:
                last['failure'] = 'missing_daily_close'
    return runs, legacy_retry_at


def reserved_qqqm_retry(path, now, gate):
    """Keep an eligible before-midnight price retry ahead of a long scheduled deep check."""
    if gate is None:
        return None
    state = gate.status(now)
    if state.get('status') == 'unavailable':
        return None
    target = timing(now)['expected_session']
    with connection(path, readonly=True) as conn:
        # The ordinary worker evaluates price collection first and initializes its schedule.
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='us_price_rechecks'").fetchone():
            return None
        published = conn.execute("""SELECT json_extract(payload,'$.rows[#-1].date')
            FROM publications ORDER BY id DESC LIMIT 1""").fetchone()
        if published and published[0] == target:
            return None
        runs, legacy_retry_at = _price_schedule_history(conn, target, now, gate)
    if not runs:
        return None
    last = runs[-1]
    if (last['failure'] == 'rate_limit' and state.get('limited_scope') == 'history:QQQM'
            and state.get('retry_at') and (last['retry_at'] or legacy_retry_at)):
        eligible = datetime.fromisoformat(last['retry_at'] or legacy_retry_at)
    elif last['failure'] == 'missing_daily_close':
        eligible = datetime.fromisoformat(last['started_at']) + MISSING_CLOSE_DELAY
    else:
        return None
    if state.get('status') in {'cooling', 'ready_to_retry'}:
        eligible = max(eligible, datetime.fromisoformat(state['retry_at']))
    slot = us_price_slot(target, max(now, eligible), runs, pending=True, legacy_retry_at=legacy_retry_at)
    if slot is None or slot[1] != last['failure']:
        return None
    from .notification_repair import shared_budget_available
    if shared_budget_available(path, 'price:QQQM', target):
        return {'symbol': 'QQQM', 'target': target, 'retry_at': eligible.isoformat()}
    return None


def collect(
    path: Path,
    source: PriceSource,
    now: datetime,
    *,
    history_start: str = HISTORY_START,
    symbol: str = "QQQM",
    scheduled: bool = False,
    pause=time.sleep,
) -> dict[str, Any]:
    clock = timing(now)
    tiingo_core = symbol == 'QQQM' and source.name == 'tiingo'
    if tiingo_core:
        from .us_core_schedule import core_target, tiingo_price_slot
        target = core_target(now)
    else:
        target = clock["expected_session"]
    run_id = str(uuid.uuid4())
    with connection(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert_symbol(conn, symbol)
        if getattr(source, "symbol", symbol) != symbol:
            raise ValueError("price source symbol mismatch")
        # A terminated writer cannot permanently lock subsequent sessions.
        cutoff = (now - timedelta(minutes=10)).isoformat()
        conn.execute(
            "UPDATE runs SET status='interrupted',reason='writer lease expired' WHERE status='running' AND started_at<?",
            (cutoff,),
        )
        previous = latest(conn)
        if previous and previous["rows"][-1]["date"] > target:
            return {"status": "already_attempted", "target": target, "reason": "newer price already published"}
        # Full initial acquisition; incremental overlap; weekly reconciliation and
        # any overlap revision trigger a full same-source adjusted-history fetch.
        full = (
            previous is None
            or previous["source"] != source.name
            or previous["source_version"] != source.version
            or previous["history_start"] != history_start
            or (symbol == "QQQ" and not previous["coverage"]["complete"])
        )
        trigger = "initial" if previous is None else "source_history_or_gap" if full else "incremental"
        if previous and datetime.fromisoformat(previous["reconciled_at"]) <= now - timedelta(days=7):
            full = True
            trigger = "weekly"
        if getattr(source, "full_history", False):
            full = True
        start = (
            history_start
            if full
            else max(
                history_start,
                (datetime.fromisoformat(previous["rows"][-1]["date"]) - timedelta(days=10)).date().isoformat(),
            )
        )
        pending = previous is None or previous["rows"][-1]["date"] != target
        slot = None
        if scheduled and symbol == 'QQQM':
            from .notification_repair import shared_budget_available
            if not shared_budget_available(path, 'price:QQQM', target):
                return {'status': 'already_attempted', 'target': target}
            conn.execute("""CREATE TABLE IF NOT EXISTS us_price_rechecks(
                run_id TEXT PRIMARY KEY, slot INTEGER NOT NULL, borrowed_for TEXT, failure TEXT, retry_at TEXT)""")
            runs, legacy_retry_at = _price_schedule_history(conn, target, now, getattr(source, 'yahoo_cooldown', None))
            slot = (tiingo_price_slot(target, now, runs, pending=pending) if tiingo_core else
                    us_price_slot(target, now, runs, pending=pending, legacy_retry_at=legacy_retry_at))
            if slot is None:
                return {"status": "already_attempted", "target": target}
        elif scheduled and conn.execute(
                "SELECT 1 FROM runs WHERE target=? AND mode='scheduled' AND NOT(status='deferred' AND attempts=0)",
                (target,)).fetchone():
            return {"status": "already_attempted", "target": target}

        # Manual, weekly, final revision and overlap rereads must go to the source.
        fetch_shared = None
        if slot is not None and slot[0] < len(CHECK_HOURS) and pending and trigger in {'initial', 'incremental'}:
            fetch_shared = getattr(source, 'fetch_shared', None)
        if fetch_shared is not None and hasattr(source, 'fetch_shared_range') and trigger == 'incremental':
            from .tracking import pending_close_history_start
            try:
                account_start = pending_close_history_start(conn, symbol, target, now)
            except (sqlite3.Error, KeyError, TypeError, ValueError):
                # An unavailable account ledger must not delay its independent score.
                account_start = None
                from .yahoo_evidence import record_event
                cooldown = getattr(source, 'yahoo_cooldown', None)
                if cooldown is not None:
                    record_event(cooldown.directory, symbol, target, 'range_plan_unavailable')
            if account_start and account_start < start:
                fetch_shared = partial(source.fetch_shared_range, combined_start=account_start)
        try:
            if fetch_shared is not None and hasattr(source, 'check_history_ready'):
                source.check_history_ready(start, target)
            elif hasattr(source, 'check_ready'):
                source.check_ready()
        except YahooDeferred as exc:
            return exc.result(target=target, attempts=0)
        try:
            conn.execute(
                "INSERT INTO runs(id,target,started_at,status,mode) VALUES (?,?,?,'running',?)",
                (run_id, target, now.isoformat(), "scheduled" if scheduled else "manual"),
            )
            if slot is not None:
                conn.execute("INSERT INTO us_price_rechecks(run_id,slot,borrowed_for) VALUES (?,?,?)",
                             (run_id, *slot))
        except sqlite3.IntegrityError:
            return {"status": "busy", "target": target}
    error = None
    source_failure = None
    for attempt in range(1, 4):
        try:
            rows = fetch_shared(start, target) if fetch_shared is not None and attempt == 1 else source.fetch(start, target)
            captured = raw_evidence(rows)
            acquired = datetime.now(UTC).isoformat()
            with connection(path) as conn:
                cursor = conn.execute(
                    "INSERT INTO raw_batches(run_id,collected_at,source,source_version,start,end,payload,digest) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        run_id,
                        acquired,
                        source.name,
                        source.version,
                        start,
                        target,
                        json.dumps(captured, allow_nan=False),
                        digest(captured),
                    ),
                )
                raw_id = cursor.lastrowid
            validate(rows, start, target, research_prices=symbol == "QQQ")
            if rows[-1]["date"] != target:
                raise ValueError(f"source stale: expected {target}, received {rows[-1]['date']}")
            if not full:
                old = {row["date"]: row for row in previous["rows"]}
                revised = any(
                    row["date"] in old
                    and any(row[field] != old[row["date"]][field] for field in (
                        RESEARCH_PRICE_FIELDS if symbol == "QQQ"
                        else ("close", "adj_close")
                    ))
                    for row in rows
                )
                revised = revised or bool(set(sessions(start, target)) - {row["date"] for row in rows})
                if revised:
                    start, full = history_start, True
                    trigger = "overlap_revision_or_gap"
                    rows = source.fetch(start, target)
                    captured = raw_evidence(rows)
                    acquired = datetime.now(UTC).isoformat()
                    with connection(path) as conn:
                        cursor = conn.execute(
                            "INSERT INTO raw_batches(run_id,collected_at,source,source_version,start,end,payload,digest) VALUES (?,?,?,?,?,?,?,?)",
                            (
                                run_id,
                                acquired,
                                source.name,
                                source.version,
                                start,
                                target,
                                json.dumps(captured, allow_nan=False),
                                digest(captured),
                            ),
                        )
                        raw_id = cursor.lastrowid
                    validate(rows, start, target, research_prices=symbol == "QQQ")
                else:
                    old.update({row["date"]: row for row in rows})
                    rows = sorted(old.values(), key=lambda row: row["date"])
            if rows[-1]["date"] != target:
                raise ValueError("full reconciliation did not reach target")
            cov = coverage(rows, history_start, target)
            # Quality is per consumer: incomplete history remains visible, but
            # individual rolling indicators independently check their windows.
            revision = digest({"rows": rows, "source": source.name, "version": source.version})
            payload = {
                "symbol": symbol,
                "market": "US",
                "currency": "USD",
                "unit": "USD/share",
                "rows": rows,
                "coverage": cov,
                "history_start": history_start,
                "source": source.name,
                "source_version": source.version,
                "revision": revision,
                "collected_at": acquired,
                "reconciled_at": acquired if full else previous["reconciled_at"],
                "quality": "complete" if cov["complete"] else "gaps",
                "run_id": run_id,
            }
            if receipt := getattr(source, 'source_receipt', None):
                payload['source_receipt'] = receipt
            payload['revision_assessment'] = assess_prices(previous, payload)
            if symbol == "QQQ":
                old = {row["date"]: row for row in previous["rows"]} if previous else {}
                new = {row["date"]: row for row in rows}
                fields = RESEARCH_PRICE_FIELDS
                payload["reconciliation"] = {
                    "mode": "full" if full else "incremental", "trigger": trigger,
                    "previous_revision": previous["revision"] if previous else None,
                    "checked_fields": list(fields),
                    "changed_sessions": sorted(day for day in old.keys() & new.keys()
                                               if any(old[day][field] != new[day][field] for field in fields)),
                    "removed_sessions": sorted(old.keys() - new.keys()),
                    "added_sessions": sorted(new.keys() - old.keys()),
                }
            source_proof = admit("price/" + symbol, payload)
            admitted_payload = dict(payload)
            with connection(path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                active = conn.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
                if active["status"] != "running":
                    raise ValueError("writer lease no longer active")
                recheck(source_proof, payload)
                payload['source_admission'] = source_proof
                for row in rows:
                    observation_id = digest({"row": row, "source": source.name, "version": source.version})
                    conn.execute(
                        "INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (
                            observation_id,
                            row["date"],
                            row["close"],
                            row["adj_close"],
                            source.name,
                            source.version,
                            row.get("source_available_at"),
                            acquired,
                            "valid_price",
                            raw_id,
                        ),
                    )
                conn.execute(
                    "INSERT INTO publications(run_id,revision,published_at,payload) VALUES (?,?,?,?)",
                    (run_id, revision, acquired, json.dumps(payload, allow_nan=False)),
                )
                conn.execute(
                    "UPDATE runs SET status='complete',finished_at=?,attempts=?,revision=? WHERE id=?",
                    (datetime.now(UTC).isoformat(), attempt, revision, run_id),
                )
                recheck(source_proof, admitted_payload)
            return {"status": "complete", "run_id": run_id, "revision": revision, "coverage": cov, "attempts": attempt}
        except YahooDeferred as exc:
            attempts = attempt if exc.network_attempted else attempt - 1
            # An overlap fetch may have succeeded before a full-history reread
            # encountered a provider-wide cooldown. It still spent a request.
            with connection(path) as conn:
                attempted = bool(conn.execute('SELECT 1 FROM raw_batches WHERE run_id=?', (run_id,)).fetchone())
                attempts = max(attempts, 1 if attempted else 0)
                if slot is not None and exc.network_attempted:
                    conn.execute("UPDATE us_price_rechecks SET failure='rate_limit',retry_at=? WHERE run_id=?",
                                 (exc.retry_at, run_id))
                status = 'failed' if attempts else 'deferred'
                conn.execute("UPDATE runs SET status=?,finished_at=?,attempts=?,reason=? WHERE id=?",
                             (status, datetime.now(UTC).isoformat(), attempts, str(exc), run_id))
            return exc.result(status=status, target=target, run_id=run_id, attempts=attempts)
        except (OSError, ValueError, RuntimeError) as exc:
            from .source_errors import failure_detail
            source_failure = failure_detail(exc)
            if source_failure.get('classification') == 'incomplete_price_bar' and hasattr(exc, 'raw_rows'):
                captured = raw_evidence(exc.raw_rows)
                with connection(path) as conn:
                    conn.execute('INSERT INTO raw_batches(run_id,collected_at,source,source_version,start,end,payload,digest) VALUES (?,?,?,?,?,?,?,?)',
                                 (run_id, datetime.now(UTC).isoformat(), source.name, source.version, start, target,
                                  json.dumps(captured, allow_nan=False), digest(captured)))
            error = str(exc)
            with connection(path) as conn:
                conn.execute("UPDATE runs SET attempts=?,reason=? WHERE id=?", (attempt, error, run_id))
            if isinstance(exc, SourceAdmissionError) or source_failure.get("immediate_retry") is False:
                break
            if attempt < 3:
                pause(2 ** (attempt - 1))
    with connection(path) as conn:
        conn.execute(
            "UPDATE runs SET status='failed',finished_at=?,reason=? WHERE id=?",
            (datetime.now(UTC).isoformat(), error, run_id),
        )
        missing_tiingo_close = source_failure is not None and source_failure.get('source') == 'tiingo' and source_failure.get('classification') == 'target_not_published'
        incomplete_bar = (source_failure is not None and source_failure.get('classification') == 'incomplete_price_bar'
                          and any(r.get('date') == target and {'close', 'adj_close'}.intersection(r.get('fields', []))
                                  for r in source_failure.get('invalid', [])))
        if slot is not None and (missing_tiingo_close or incomplete_bar):
            conn.execute("UPDATE us_price_rechecks SET failure='missing_daily_close' WHERE run_id=?", (run_id,))
    return {"status": "failed", "run_id": run_id, "attempts": attempt, "reason": error, "source_failure": source_failure}
