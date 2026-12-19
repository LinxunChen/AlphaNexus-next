"""Display-only acquisitions share the price writer lease and publish atomically."""

import json
import math
import re
import sqlite3
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from .asset_catalog import DATASETS, LIXINGER_INDEX_FIELDS
from .dashboard_metrics import calendar_start, expected_dates
from .dashboard_schedule import observation_date, refresh_due, valid_statistic
from .display_source_admission import admit, recheck
from .market_clock import calendar, sessions, timing
from .pipeline import digest
from .refresh_policy import CHECK_HOURS, due_at
from .source_admission import SourceAdmissionError
from .source_calendars import FRED_SERIES, dxy_expected_day, fred_coverage, source_target
from .source_release import read_release_checks, with_release_check
from .storage import assert_symbol, connection
from .technical import coverage
from .yahoo_cooldown import YahooDeferred

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS dashboard_runs (
        run_id TEXT PRIMARY KEY, key TEXT NOT NULL, target TEXT NOT NULL,
        attempt_log TEXT NOT NULL DEFAULT '[]')""",
    """CREATE TABLE IF NOT EXISTS dashboard_publications (
        id INTEGER PRIMARY KEY, key TEXT NOT NULL, run_id TEXT NOT NULL UNIQUE,
        revision TEXT NOT NULL, published_at TEXT NOT NULL, payload TEXT NOT NULL)""",
)


def read_dashboard(conn, *, include_history: bool = False, keys=None) -> dict:
    """Read committed publications only; legacy databases remain untouched."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='dashboard_runs' AND type='table'").fetchone():
        return {"publications": {}, "runs": [], "history": []}
    publications = {}
    history = []
    selected = tuple(keys) if keys is not None else None
    if selected == ():
        return {'publications': {}, 'runs': [], 'history': []}
    restriction = ' WHERE key IN (' + ','.join('?' for _ in selected) + ')' if selected is not None else ''
    publication_sql = "SELECT payload FROM dashboard_publications ORDER BY id" if include_history else """
        SELECT payload FROM dashboard_publications WHERE id IN (
            SELECT max(id) FROM dashboard_publications GROUP BY key) ORDER BY id"""
    if selected is not None:
        publication_sql = ("SELECT payload FROM dashboard_publications" + restriction + " ORDER BY id" if include_history else
                           "SELECT payload FROM dashboard_publications WHERE id IN (SELECT max(id) FROM dashboard_publications" + restriction + " GROUP BY key) ORDER BY id")
    for row in conn.execute(publication_sql, selected or ()):
        payload = json.loads(row["payload"])
        publications[payload["key"]] = payload
        if include_history:
            history.append(payload)
    runs = []
    log_field = "d.attempt_log" if include_history else "'[]' AS attempt_log"
    run_restriction = restriction.replace('WHERE key', 'WHERE d.key')
    for row in conn.execute(f"""SELECT r.*,d.key,{log_field},d.run_id FROM dashboard_runs d
                                 JOIN runs r ON r.id=d.run_id {run_restriction} ORDER BY d.rowid""", selected or ()):
        value = dict(row)
        value["attempt_log"] = json.loads(value["attempt_log"])
        runs.append(value)
    if not include_history:
        releases = read_release_checks(conn)
        publications = {key: with_release_check(item, key, releases) for key, item in publications.items()}
    return {"publications": publications, "runs": runs, "history": history}


def _safe(value: Any, source) -> Any:
    """Keep source data, never provider credentials or credential-bearing URLs."""
    if isinstance(value, dict):
        return {key: "[redacted]" if re.search(r"token|secret|password|authorization|api.?key", str(key), re.I)
                else _safe(item, source) for key, item in value.items()}
    if isinstance(value, list):
        return [_safe(item, source) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        for name in ("token", "_token", "api_key"):
            secret = getattr(source, name, None)
            if isinstance(secret, str) and secret:
                value = value.replace(secret, "[redacted]")
        value = re.sub(r"(?i)((?:token|api[_-]?key|secret|password)=)[^&\s]+", r"\1[redacted]", value)
        return re.sub(r"(?i)(bearer\s+)\S+", r"\1[redacted]", value)
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return f"<{type(value).__name__}>"


def _aware(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an aware timestamp")
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError(f"{field} must be timezone aware")
    return stamp


def _validate(payload: dict, metadata: dict, target: str, now: datetime) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("source returned invalid dataset")
    for field in ("kind", "market", "subject", "unit", "symbol", "currency", "calendar"):
        expected = metadata.get(field, metadata["market"] if field == "calendar" else None)
        actual = payload.get(field)
        if payload.get("kind") == "price":
            actual = actual or (payload.get("symbol") if field == "subject" else
                                f"{payload.get('currency')}/share" if field == "unit" else actual)
        if expected is not None and actual != expected:
            raise ValueError(f"dataset {field} mismatch: expected {expected}")
    for field in ("source", "source_version", "source_url", "definition_url", "terms"):
        if not isinstance(payload.get(field), str) or not payload[field].strip():
            raise ValueError(f"missing source metadata: {field}")
    acquired = _aware(payload.get("collected_at"), "collected_at")
    if acquired > max(now, datetime.now(UTC)) + timedelta(minutes=1):
        raise ValueError("future collection timestamp")
    zone = UTC if metadata.get("calendar") == "TIINGO_FX_DAILY" else calendar(metadata["market"]).tz
    collected_day = acquired.astimezone(zone).date().isoformat()
    available = payload.get("source_available_at")
    if available is not None and _aware(available, "source_available_at") > acquired:
        raise ValueError("source availability after collection")
    start = payload.get("history_start")
    if not isinstance(start, str) or date.fromisoformat(start).isoformat() != start or start > target:
        raise ValueError("invalid history start")
    price = payload.get("kind") == "price"
    if payload.get("kind") not in {"price", "series"}:
        raise ValueError("unknown dataset kind")
    if price and metadata.get("history_start") != start:
        raise ValueError("price own-history start mismatch")
    rows = payload.get("rows" if price else "observations")
    if not isinstance(rows, list) or not rows:
        raise ValueError("source returned no observations")
    dates = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("date"), str):
            raise ValueError("invalid observation row")
        day = row["date"]
        if date.fromisoformat(day).isoformat() != day or not start <= day <= min(target, collected_day):
            raise ValueError("invalid, future or out-of-history observation date")
        dates.append(day)
        for field in ("close", "adj_close") if price else ("value",):
            value = row.get(field)
            if value is None and not price and field in row:
                continue
            if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
                raise ValueError(f"invalid {field} at {day}")
            if price and value <= 0:
                raise ValueError(f"nonpositive {field} at {day}")
        available = row.get("source_available_at")
        if available is not None and _aware(available, "source_available_at") > acquired:
            raise ValueError("observation availability after collection")
    if dates != sorted(set(dates)):
        raise ValueError("duplicate or unordered observation dates")
    if price:
        expected = sessions(start, target, metadata["market"])
        if set(dates) - set(expected):
            raise ValueError("price has non-session observations")
        return coverage(rows, start, target, metadata["market"])
    if not isinstance(payload.get("calendar"), str) or not payload["calendar"]:
        raise ValueError("missing source calendar")
    null_dates = [row["date"] for row in rows if row["value"] is None]
    if payload.get("source") == "fred" and payload.get("subject") in FRED_SERIES:
        return {**fred_coverage(payload), "null_dates": null_dates, "valid_rows": len(rows) - len(null_dates),
                "target": target, "current": rows[-1]["date"] == target and rows[-1]["value"] is not None,
                "current_date": next((row["date"] for row in reversed(rows) if row["value"] is not None), None)}
    expected = expected_dates(start, target, payload["calendar"])
    if payload.get('source') == 'us-treasury' and payload.get('subject') == 'DFII10':
        from .treasury_real_yield import quote_grid
        expected = quote_grid(start, target, rows)
    if payload["calendar"] in {"US", "CN"}:
        valid_dates = {row["date"] for row in rows if row["value"] is not None}
        if valid_dates - set(expected):
            raise ValueError("exchange-calendar series has non-session observations")
    missing = sorted(set(expected) - {row["date"] for row in rows if row["value"] is not None})
    if payload["calendar"] == "ICE_DXY_WEEKDAYS":
        if any(not dxy_expected_day(date.fromisoformat(row['date'])) and row['value'] is not None for row in rows):
            raise ValueError('ICE index close falls outside its verified calendar')
        excluded = [day for day in null_dates if not dxy_expected_day(date.fromisoformat(day))]
        return {"start": dates[0], "end": dates[-1], "expected_start": start,
                "rows": len(rows), "valid_rows": len(rows) - len(null_dates), "null_dates": null_dates,
                "calendar": payload["calendar"], "complete": not missing,
                "status": "available" if not missing else "unknown_calendar", "expected_rows": len(expected),
                "excluded_non_observation_dates": excluded, "missing_dates": missing,
                "reason": None if not missing else "工作日缺值可能含例行休市，完整ICE休市日历尚未全部核验；近期完整网格独立计算。",
                "target": target, "current": dates[-1] == target and rows[-1]["value"] is not None,
                "current_date": next((row["date"] for row in reversed(rows) if row["value"] is not None), None)}
    excluded = sorted(set(null_dates) - set(expected)) if payload["calendar"] in {"US", "CN"} else []
    return {"start": dates[0], "end": dates[-1], "expected_start": start,
            "rows": len(rows), "valid_rows": len(rows) - len(null_dates), "null_dates": null_dates,
            "calendar": payload["calendar"], "complete": bool(expected) and not missing and not (set(null_dates) - set(excluded)),
            "excluded_non_observation_dates": excluded,
            "expected_rows": len(expected) if expected else None, "missing_dates": missing,
            "current_date": next((row["date"] for row in reversed(rows) if row["value"] is not None), None),
            "target": target, "current": dates[-1] == target and rows[-1]["value"] is not None}


def _active(conn, run_id: str, lease_started: float | None = None) -> None:
    row = conn.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None or row["status"] != "running":
        raise ValueError("dashboard writer lease no longer active")
    if lease_started is not None and time.monotonic() - lease_started >= 600:
        raise ValueError("dashboard acquisition exceeded the 10 minute writer lease")


def _retain_evidence(raw: dict, previous: dict | None, key: str, target: str) -> dict:
    """A later intraday snapshot must not erase an observed closed-day statistic."""
    if key == "CFETS_USDCNY_1630":
        from .cfets_usdcny import retain
        return retain(raw, previous)
    if not previous or any(raw.get(f) != previous.get(f) for f in ("source", "source_version", "subject", "unit")):
        return raw
    raw = dict(raw)
    if key in LIXINGER_INDEX_FIELDS and raw.get("source") == "lixinger":
        # Only dates newly due since a verified publication can open a backfill.
        # Carry unresolved dates across a restart even when the newest value has arrived.
        last_good = observation_date(previous)
        through = min(target, observation_date(raw) or target)
        required = set(previous.get("pending_recovery_dates", ()))
        if last_good and last_good < through:
            required.update(d for d in sessions(last_good, through, DATASETS[key]["market"]) if d > last_good)
        if required:
            remote = {r["date"][:10]: r.get(LIXINGER_INDEX_FIELDS[key])
                      for r in (raw.get("raw_response") or {}).get("data", [])
                      if r.get("stockCode") == raw.get("subject") and isinstance(r.get("date"), str)}
            checked = {r["date"] for r in raw.get("observations", [])
                       if r.get("value") is not None and r["value"] == remote.get(r["date"])}
            if required - checked:
                raw["pending_recovery_dates"] = sorted(required - checked)
    if raw.get("source") == "futu":
        # The vendor's rolling history moves during the next session. Keep
        # previously observed same-source rows needed for the target's window.
        floor = (date.fromisoformat(calendar_start(target, 10)) - timedelta(days=10)).isoformat()
        prefix = [r for r in previous["observations"] if floor <= r["date"] < raw["history_start"]]
        if prefix:
            raw.update(observations=prefix + raw["observations"], history_start=prefix[0]["date"],
                       historical_prefix_revision=previous["revision"], historical_prefix_rows=len(prefix))
    if key == "brkb_pb" and raw.get("close_evidence"):
        # Under the close-based check the ten-year number must belong to this exact Futu response.
        return raw
    if raw.get("source") in {"lixinger", "futu"} and DATASETS[key].get("group") == "valuation":
        statistics = dict(raw.get("provider_percentiles", {}))
        retained = []
        evidence = {}
        for years, item in previous.get("provider_percentiles", {}).items():
            if not valid_statistic(statistics.get(years), raw, key, years) and valid_statistic(item, raw, key, years):
                statistics[years] = item
                retained.append(years)
                evidence[years] = previous.get("retained_statistics", {}).get("evidence", {}).get(years) or {
                    "from_revision": previous["revision"], "collected_at": previous["collected_at"]}
        if retained:
            original = min(evidence.values(), key=lambda item: _aware(item["collected_at"], "statistic capture"))
            raw.update(provider_percentiles=statistics, retained_statistics={"windows": retained,
                       **original, "evidence": evidence,
                       "reason": "保留同对象、同观察日和同点位已取得的供应商分位；本次来源回复另存，不用盘中统计覆盖收盘统计。"})
    return raw


def pending_berkshire_history(path, target, now):
    """Only the outstanding regular dashboard update can share the model's request."""
    from .notification_repair import shared_budget_available
    key = 'price:BRK-B'
    due = due_at(target)
    if not due or not due <= now < due + timedelta(hours=CHECK_HOURS[-1]):
        return False
    if not shared_budget_available(path, key, target):
        return False
    with connection(path, readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='dashboard_runs'").fetchone():
            return True
        row = conn.execute("SELECT payload FROM dashboard_publications WHERE key=? ORDER BY id DESC LIMIT 1",
                           (key,)).fetchone()
        previous = json.loads(row[0]) if row else None
        if observation_date(previous or {}) == target:
            return False
        runs = _scheduled_dashboard_checks(conn, key, target)
    return refresh_due(key, target, now, runs, previous)


def _scheduled_dashboard_checks(conn, key, target):
    return [dict(r) for r in conn.execute(
        """SELECT r.started_at FROM dashboard_runs d JOIN runs r ON r.id=d.run_id
           WHERE d.key=? AND d.target=? AND r.mode='dashboard_scheduled'
           AND NOT(r.status='deferred' AND r.attempts=0)""", (key, target))]


def _collect_key(path: Path, source, key: str, metadata: dict, now: datetime, scheduled: bool, pause, *, confirmed_close=None) -> dict:
    registered = DATASETS[key]
    try:
        from .treasury_real_yield import real_yield_target
        if key == 'TIINGO_USDCNY_DAILY':
            from .tiingo_fx import target_day
            target = target_day(now)
        else:
            target = real_yield_target(now) if key == 'DFII10' else source_target(now, registered['calendar']) if registered.get("calendar") in {"US_FED", "ICE_DXY_WEEKDAYS"} else timing(now, registered["market"])["expected_session"]
    except (ValueError, KeyError) as exc:
        return {"status": "failed", "key": key, "target": None, "attempts": 0,
                "reason": f"market calendar unavailable: {_safe(str(exc), source)}"}
    if key == "CFETS_USDCNY_1630":
        from .cfets_usdcny import enabled, target_session
        if not registered['assets'] or not enabled():
            return {"status":"not_connected", "target":None, "key":key, "attempts":0,
                    "reason":"交易中心在岸16:30收盘数据未获准自动采集"}
        target = target_session(now)
    if confirmed_close is not None:
        from .us_core_schedule import core_target
        if not scheduled or key != 'price:BRK-B' or confirmed_close != core_target(now):
            raise ValueError("invalid retained US dashboard target")
        target = confirmed_close
    if scheduled and registered['market'] == 'CN' and registered['kind'] == 'price' and hasattr(source, 'for_scheduled_cn_funds'):
        source = source.for_scheduled_cn_funds()
    run_id = str(uuid.uuid4())
    mode = "dashboard_scheduled" if scheduled else "dashboard_manual"
    with connection(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert_symbol(conn, "QQQM")
        has_dashboard = conn.execute("SELECT 1 FROM sqlite_master WHERE name='dashboard_runs' AND type='table'").fetchone()
        previous_row = conn.execute("SELECT payload FROM dashboard_publications WHERE key=? ORDER BY id DESC LIMIT 1",
                                    (key,)).fetchone() if has_dashboard else None
        previous = json.loads(previous_row["payload"]) if previous_row else None
        can_share = (scheduled and key == 'price:BRK-B' and observation_date(previous or {}) != target
                     and hasattr(source, 'for_shared_history'))
        if can_share:
            original_due = due_at(target)
            can_share = original_due is not None and now < original_due + timedelta(hours=CHECK_HOURS[-1])
        retained = source.for_retained_price(key, target, now) if can_share and hasattr(source, 'for_retained_price') else None
        if confirmed_close is not None:
            if observation_date(previous or {}) == target:
                status = 'revision_blocked' if previous and previous.get('revision_assessment', {}).get('blocked') else 'current'
                return {"status": status, "key": key, "target": target}
            retained = source
        if scheduled and key == 'price:BRK-B' and (observation_date(previous or {}) or '') > target:
            return {"status": "already_attempted", "key": key, "target": target}
        local_only = retained is not None
        if not local_only and conn.execute("SELECT 1 FROM sqlite_master WHERE name='endpoint_backoff'").fetchone():
            wait = conn.execute('SELECT max(until_at) FROM endpoint_backoff WHERE dataset=? AND julianday(until_at)>julianday(?)',
                                (key,now.isoformat())).fetchone()[0]
            if wait:
                return dict(status='deferred',key=key,target=target,attempts=0,retry_at=wait)
        if local_only:
            source = retained
            mode = 'dashboard_retained'
        elif scheduled:
            from .notification_repair import shared_budget_available
            if not shared_budget_available(path, key, target):
                return {'status': 'already_attempted', 'target': target, 'key': key}
            attempted = _scheduled_dashboard_checks(conn, key, target) if has_dashboard else []
            if not attempted and has_dashboard and key == 'price:BRK-B' and observation_date(previous or {}) == target:
                local_publication = conn.execute("""SELECT r.started_at FROM dashboard_runs d JOIN runs r ON r.id=d.run_id
                    WHERE d.key=? AND d.target=? AND r.mode='dashboard_retained' AND r.status='complete'
                    ORDER BY r.rowid DESC LIMIT 1""", (key, target)).fetchone()
                if local_publication:
                    # Only anchor a first cached publication; never charge it against the five source checks.
                    attempted = [dict(local_publication)]
            schedule_input = previous
            if (attempted and len(attempted) < 1 + len(CHECK_HOURS) and previous
                    and previous.get('source') == 'fred' and key != 'DFII10'
                    and (observation_date(previous) or '') < target):
                schedule_input = with_release_check(previous, key, read_release_checks(conn))
            if not refresh_due(key, target, now, attempted, schedule_input):
                return {"status": "already_attempted", "target": target, "key": key}
        if can_share and not local_only:
            source = source.for_shared_history()
        try:
            if can_share and not local_only:
                source.check_shared_ready(key, target)
            elif not local_only and hasattr(source, 'check_ready'):
                source.check_ready(key)
        except YahooDeferred as exc:
            return exc.result(key=key, target=target, attempts=0)
        active = conn.execute("SELECT id,started_at FROM runs WHERE status='running'").fetchone()
        if active and _aware(active["started_at"], "writer start") < now - timedelta(minutes=10):
            conn.execute("UPDATE runs SET status='interrupted',reason='writer lease expired' WHERE id=?", (active["id"],))
        try:
            conn.execute("INSERT INTO runs(id,target,started_at,status,mode) VALUES (?,?,?,'running',?)",
                         (run_id, target, now.isoformat(), mode))
        except sqlite3.IntegrityError:
            return {"status": "busy", "target": target, "key": key}
        for statement in SCHEMA:
            conn.execute(statement)
        conn.execute("INSERT INTO dashboard_runs(run_id,key,target) VALUES (?,?,?)", (run_id, key, target))
    log: list[dict] = []
    error = None
    lease_started = time.monotonic()
    for attempt in range(1, 4):
        request_attempts = 0 if local_only else attempt
        raw = None
        original_reply = None
        try:
            for field in ("kind", "market", "subject", "unit", "symbol", "currency", "history_start", "calendar"):
                expected = registered.get(field, registered["market"] if field == "calendar" else None)
                if field in metadata and metadata[field] != expected:
                    raise ValueError(f"source metadata disagrees with registered {field}")
            if attempt == 2 and log:
                from .source_outages import probe_previous
                if probe_previous(source,key,target,previous,log[-1].get('source_failure',{}),attempt):
                    log.append(dict(attempt=attempt,status='historical_probe_ok'))
                    pause(2 ** (attempt-1))
                    continue
            raw = source.fetch(key, target)
            original_reply = _safe(raw, source)
            cov = _validate(raw, registered, target, now)
            admit('dashboard/' + key, original_reply)
            if previous and (observation_date(raw) or "") < (observation_date(previous) or ""):
                raise ValueError("source observation regressed; retained last published date")
            raw = _retain_evidence(raw, previous, key, target)
            cov = _validate(raw, registered, target, now)
            payload = _safe(raw, source)
            revision = digest({field: value for field, value in payload.items()
                               if field not in {"collected_at", "source_available_at"}})
            if payload.get('kind') == 'price':
                from .price_revisions import assess_prices
                payload['revision_assessment'] = assess_prices(previous, payload)
            payload.update(key=key, target=target, run_id=run_id, revision=revision,
                           previous_revision=previous["revision"] if previous else None,
                           published_at=payload["collected_at"], coverage=cov,
                           quality="complete" if cov["complete"] else cov.get("status", "gaps"))
            log.append({"attempt": request_attempts, "status": "complete", "payload": original_reply})
            source_proof = admit('dashboard/' + key, payload)
            admitted_payload = dict(payload)
            with connection(path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                _active(conn, run_id, lease_started)
                if local_only:
                    source.confirm_retained_price()
                if key == 'TIINGO_USDCNY_DAILY':
                    # The source has no publication timestamp. Preserve both the actual
                    # network receipt and the time this version entered the local ledger.
                    payload['published_at'] = datetime.now(UTC).isoformat()
                    source_proof = admit('dashboard/' + key, payload)
                    admitted_payload = dict(payload)
                recheck(source_proof, payload)
                payload['source_admission'] = source_proof
                conn.execute("INSERT INTO dashboard_publications(key,run_id,revision,published_at,payload) VALUES (?,?,?,?,?)",
                             (key, run_id, revision, payload["published_at"], json.dumps(payload, allow_nan=False)))
                conn.execute("UPDATE dashboard_runs SET attempt_log=? WHERE run_id=?", (json.dumps(log, allow_nan=False), run_id))
                conn.execute("UPDATE runs SET status='complete',finished_at=?,attempts=?,revision=?,reason=NULL WHERE id=?",
                             (payload["published_at"], request_attempts, revision, run_id))
                recheck(source_proof, admitted_payload)
                if not local_only:
                    from .source_outages import accepted_read
                    accepted_read(conn,key,payload)
                    from .source_vintages import dashboard_receipt
                    dashboard_receipt(conn,key,payload)
            return {"status": "complete", "key": key, "target": target, "run_id": run_id,
                    "revision": revision, "attempts": request_attempts, "coverage": cov}
        except YahooDeferred as exc:
            attempts = attempt if exc.network_attempted else attempt - 1
            status = 'failed' if attempts else 'deferred'
            log.append({'attempt': attempt, 'status': status, 'reason': str(exc), 'retry_at': exc.retry_at})
            with connection(path) as conn:
                conn.execute('BEGIN IMMEDIATE')
                try:
                    _active(conn, run_id)
                except ValueError:
                    return {'status': 'interrupted', 'key': key, 'target': target, 'run_id': run_id,
                            'attempts': attempts, 'reason': 'dashboard writer lease no longer active'}
                conn.execute('UPDATE dashboard_runs SET attempt_log=? WHERE run_id=?', (json.dumps(log), run_id))
                conn.execute('UPDATE runs SET status=?,finished_at=?,attempts=?,reason=? WHERE id=?',
                             (status, datetime.now(UTC).isoformat(), attempts, str(exc), run_id))
            return exc.result(status=status, key=key, target=target, run_id=run_id, attempts=attempts)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
            from .source_errors import failure_detail
            failure = _safe(failure_detail(exc), source)
            stop = (local_only or isinstance(exc, SourceAdmissionError) or failure.get('immediate_retry') is False
                    or failure.get('classification') in {
                'permission', 'provider_rejected', 'credential_unavailable', 'local_file_unavailable', 'rate_limit', 'invalid_json'})
            deferred = (failure.get('classification') == 'source_cooldown' and failure.get('network_attempted') is False
                        and attempt == 1)
            if deferred:
                request_attempts = 0
                stop = True
            from .source_outages import failure_kind
            kind = failure_kind(failure)
            if kind == 'refused' or kind and attempt >= 2 and log and failure_kind(log[-1].get('source_failure',{})):
                stop = True
            error = _safe(str(exc), source)
            log.append({"attempt": request_attempts, "status": "deferred" if deferred else "failed", "reason": error,
                        "source_failure": failure, "payload": original_reply})
            with connection(path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    _active(conn, run_id)
                except ValueError:
                    return {"status": "interrupted", "key": key, "target": target, "run_id": run_id,
                            "attempts": request_attempts, "reason": "dashboard writer lease no longer active"}
                conn.execute("UPDATE dashboard_runs SET attempt_log=? WHERE run_id=?", (json.dumps(log, allow_nan=False), run_id))
                conn.execute("UPDATE runs SET attempts=?,reason=? WHERE id=?", (request_attempts, error, run_id))
                from .source_outages import failed_read
                if not local_only and not deferred:
                    failed_read(conn,key,target,digest([run_id,attempt]),datetime.now(UTC).isoformat(),failure,previous)
                if time.monotonic() - lease_started >= 600:
                    conn.execute("UPDATE runs SET status='interrupted',finished_at=? WHERE id=?", (datetime.now(UTC).isoformat(), run_id))
                    return {"status": "interrupted", "key": key, "target": target, "run_id": run_id,
                            "attempts": request_attempts, "reason": error}
                if attempt == 3 or stop:
                    state = 'deferred' if deferred else 'failed'
                    conn.execute("UPDATE runs SET status=?,finished_at=? WHERE id=?", (state, datetime.now(UTC).isoformat(), run_id))
            if deferred:
                return {'status':'deferred', 'key':key, 'target':target, 'run_id':run_id, 'attempts':0, 'reason':error,
                        'retry_at':failure.get('retry_at')}
            if stop:
                break
            if attempt < 3:
                pause(2 ** (attempt - 1))
    result = {"status": "failed", "key": key, "target": target, "run_id": run_id, "attempts": request_attempts, "reason": error}
    if (failure.get('classification') == 'source_target_mismatch' and failure.get('target') == target
            and isinstance(failure.get('date'), str) and failure['date'] < target):
        result['source_observed_date'] = failure['date']
    return result


def update_dashboard(path: Path, source, now: datetime, *, scheduled: bool = True, keys=None, pause=None) -> dict:
    """A finite per-dataset attempt never blocks unrelated display or score inputs."""
    if now.tzinfo is None:
        raise ValueError("dashboard collection time must be timezone aware")
    selected = ([key for key in source.datasets if DATASETS.get(key, {}).get("assets")]
                if keys is None else list(dict.fromkeys(keys)))
    results = {}
    batch_started = time.monotonic()
    for key in selected:
        if key not in source.datasets or key not in DATASETS:
            raise ValueError(f"unknown dashboard dataset: {key}")
        # Advance each independent lease and target from the supplied clock
        # origin by elapsed time; later keys cannot inherit an expired lease.
        key_now = now + timedelta(seconds=max(0.0, time.monotonic() - batch_started))
        results[key] = _collect_key(path, source, key, source.datasets[key], key_now, scheduled, pause or time.sleep)
    statuses = {row["status"] for row in results.values()}
    status = "failed" if statuses & {"failed", "interrupted"} else "busy" if "busy" in statuses else "deferred" if 'deferred' in statuses else "complete"
    return {"status": status, "results": results}
