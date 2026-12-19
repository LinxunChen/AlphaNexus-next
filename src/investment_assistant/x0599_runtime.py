"""563020 observation lifecycle; shared score persistence and continuous accounts."""

from __future__ import annotations

import json
import math
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from . import x0599_model
from .market_clock import calendar, sessions, timing
from .native_score_research import align_observations
from .observation_models import model_for_path, raw_scores
from .pipeline import digest
from .score_admission import bind_quality_origin, confirmed_input_issues, save_admission, score_eligible
from .scoring import SCORE_SCHEMA, public_score, read_scores, save_score
from .storage import connection, initialize, latest
from .tracking import advance_tracking, initialize_tracking, public_tracking, read_tracking

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = """CREATE TABLE IF NOT EXISTS model_input_checks(
 id TEXT PRIMARY KEY, target TEXT NOT NULL, checked_at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS model_activation(id TEXT PRIMARY KEY, activated_at TEXT NOT NULL, payload TEXT NOT NULL);"""


def model_path(primary, symbol="563020"):
    primary = Path(primary)
    if primary.exists():
        from .notification_store import model_routes
        registered = model_routes(primary).get(symbol)
        if registered:
            return registered
    return primary.parent / ("159209-pcdd-research-observation.sqlite" if symbol=="159209" else "563020-observation.sqlite" if symbol=="563020" else symbol+"-down-atan-mem3-observation.sqlite")


def read_observation(primary, now, *, friction=None, include_tracking=True, symbol="563020", expected_session=None):
    path = model_path(primary, symbol)
    empty = {
        "score": public_score({"records": [], "attempts": []}, symbol, now.date().isoformat(), now),
        "tracking": {"status": "not_started", "scenarios": [], "research_views": []},
        "checks": [],
        "status": "not_started",
    }
    if not path.exists():
        return empty
    with connection(path, readonly=True) as conn:
        scores = read_scores(conn, include_snapshots=False)
        saved = read_tracking(conn, include_inputs=False, friction=friction) if include_tracking else {}
        row = (
            conn.execute(
                "SELECT json_remove(payload,'$.protected') FROM model_input_checks WHERE checked_at<=? ORDER BY rowid DESC LIMIT 1",
                (now.isoformat(),),
            ).fetchone()
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_input_checks'").fetchone()
            else None
        )
    model = model_for_path(path,symbol=symbol)
    market = getattr(model,"MARKET","CN")
    calendar_error = None
    try:
        expected = expected_session or timing(now, getattr(model,"MARKET","CN"))["expected_session"]
    except ValueError as exc:
        expected = now.date().isoformat()
        calendar_error = str(exc)
    score = public_score(scores, symbol, expected, now)
    monitor = json.loads(row[0]) if row else {"checks": [], "status": "unchecked"}
    # Keep the last verified input checks for this exact score on transport-only
    # retries. The failed request and its timestamp stay on the refresh record.
    from .score_admission import refresh_transport
    if score.get('status') == 'current' and (score.get('refresh') or {}).get('status') == 'failed':
        failed = next((a for a in reversed(scores['attempts'])
                       if a['attempted_at'] == monitor.get('checked_at') and a['target'] == expected), None)
        proof = score.get('admission') or {}
        if failed and refresh_transport(failed['payload'].get('admission')) and proof.get('status') == 'passed':
            with connection(path, readonly=True) as conn:
                previous = conn.execute("""SELECT json_remove(m.payload,'$.protected') FROM model_input_checks m
                    JOIN score_attempts a ON a.target=m.target AND a.attempted_at=m.checked_at
                    WHERE m.target=? AND m.checked_at<=? AND a.status='complete'
                    AND json_extract(a.payload,'$.admission.id')=? ORDER BY m.rowid DESC LIMIT 1""",
                    (expected, now.isoformat(), proof['id'])).fetchone()
            if previous:
                monitor = json.loads(previous[0])
    monitor.pop("protected", None)
    with connection(path, readonly=True) as conn:
        version = (
            conn.execute("SELECT id FROM tracking_versions ORDER BY rowid DESC LIMIT 1").fetchone()
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='tracking_versions'").fetchone()
            else None
        )
        accounts = (
            [
                json.loads(r[0])
                for r in conn.execute(
                    "SELECT payload FROM tracking_accounts WHERE rowid IN (SELECT max(rowid) FROM tracking_accounts WHERE version=? GROUP BY friction,strategy)",
                    (version[0],),
                )
            ]
            if version
            else []
        )
        skipped = [
            json.loads(r[0]) for r in conn.execute(
                "SELECT payload FROM tracking_executions WHERE version=? AND rowid IN "
                "(SELECT max(rowid) FROM tracking_executions WHERE version=? GROUP BY friction,strategy)",
                (version[0], version[0]),
            ) if json.loads(r[0]).get("status") == "skipped"
        ] if version else []
    account_ok = len(accounts) == 9 and all(
        a["date"] == expected and a.get("gap") is None and a.get("nav") is not None for a in accounts
    )
    monitor["account_check"] = {
        "status": "pass" if account_ok else "action",
        "accounts": len(accounts),
        "target": expected,
        "last_dates": sorted({a["date"] for a in accounts}),
        "skipped_executions": [{"date": r["date"], "reason": r["reason"]} for r in skipped],
    }
    if not account_ok:
        monitor = {
            **monitor,
            "status": "issues",
            "reason": monitor.get("reason") or "该标的九个模拟账户尚未完成目标交易日估值",
        }
    if monitor.get("target") != expected:
        monitor = {**monitor, "status": "overdue"}
    if calendar_error:
        monitor = {**monitor, "status": "issues", "reason": market + "交易日历待核验：" + calendar_error}
        score = {**score, "status": "stale", "reason": monitor["reason"]}
    try:
        with connection(path, readonly=True) as conn:
            activation_valid(conn)
            verify_retained(conn)
    except (ValueError, OSError) as exc:
        monitor = {**monitor, "status": "issues", "reason": str(exc)}
        score = {**score, "status": "stale", "reason": str(exc)}
    if score.get('explanation'):
        with connection(path, readonly=True) as conn:
            if not score_eligible(conn, score['explanation'], now=now):
                monitor = {**monitor, 'status': 'issues', 'reason': monitor.get('reason') or '相关输入质量尚未正向核验恢复'}
                score = {**score, 'status': 'stale', 'reason': monitor['reason']}
    return {"score": score, "tracking": public_tracking(saved, now) if include_tracking else {}, **monitor}


def monitor(snapshot, target, now, factors=None, error=None, *, model=x0599_model, source_failure=None, score_only=False):
    from .input_failure import missing_failure
    blocked = missing_failure(source_failure, model.SYMBOL, target)
    missing = {r["series"] for r in source_failure["missing"]} if blocked else set()
    checks = []
    unit: str | None
    for key, label in model.DEPENDENCIES.items():
        if score_only and key in {"price", "cash"}:
            continue
        if key == "price":
            day = snapshot["prices"][-1]["date"] if snapshot and snapshot.get("prices") else None
            info = {"source_date": day, "latest_date": day, "lag_sessions": 0, "carry_sessions": 0}
            unit = "USD/share" if getattr(model,"MARKET","CN")=="US" else "CNY/share"
        else:
            item = (snapshot or {}).get("series", {}).get(key)
            try:
                info = (
                    model.raw_usage(item, target)
                    if item
                    else {"source_date": None, "latest_date": None, "lag_sessions": None, "carry_sessions": None}
                )
            except (ValueError, KeyError, TypeError):
                info = {"source_date": None, "latest_date": None, "lag_sessions": None, "carry_sessions": None}
            unit = item.get("unit") if item else None
        valid = info["source_date"] is not None and (key != "price" or info["latest_date"] == target)
        checks.append(
            {
                "key": key,
                "check_kind": "input",
                "label": label,
                "status": ("action" if key in missing else "unknown" if blocked and not valid
                           else "pass" if valid and (not error or blocked) else "action"),
                "unit": unit,
                "target": target,
                **info,
                "raw_current": info.get("latest_date") == target,
            }
        )
    for key in model.COEFFICIENTS:
        f = next((f for f in factors or [] if f["id"] == key), None)
        checks.append(
            {
                "key": key,
                "check_kind": "factor",
                "label": f["label"] if f else key,
                "target": target,
                "status": ("unknown" if blocked and f is None else
                           "pass" if f and math.isfinite(f["subscore"]) and not error else "action"),
                "value": f["subscore"] if f else None,
                "source_date": min((x["observation_date"] for x in f["inputs"]), default=None) if f else None,
                "latest_date": target if f else None,
                "lag_sessions": None,
                "carry_sessions": max((x["carry_sessions"] or 0 for x in f["inputs"]), default=0) if f else None,
            }
        )
    if blocked:
        for check in checks:
            if check['status'] != 'pass' and (check['check_kind'] == 'input' or check.get('value') is None):
                check['blocked_by'] = dict(symbol=model.SYMBOL, model_version=model.VERSION,
                                          target=target, source_failure=source_failure)
    return {
        "target": target,
        "symbol": model.SYMBOL,
        "model_version": model.VERSION,
        "checked_at": now.isoformat(),
        "status": "issues" if error or any(c["status"] != "pass" for c in checks) else "normal",
        "reason": error,
        "checks": checks,
        "next_due_at": timing(now, getattr(model,"MARKET","CN"))["next_due_at"],
        "historical_pit": "unverified",
    }


def check_revisions(previous, snapshot, conn=None, *, check_actions=False, review_open_precision=False):
    if not previous:
        return {}
    old = {r["date"]: r for r in previous["rows"]}
    current = {r["date"]: r for r in snapshot["prices"]}
    if set(old) - set(current):
        raise ValueError("原生历史行情被删除；暂停并保留账户")
    from decimal import Decimal

    from .revision_review import REVISION_BLOCK, UnreviewedPriceChange, approved_changes
    if (review_open_precision and snapshot.get('requested_target','') >= (
            '2026-12-14' if snapshot.get('symbol') == 'BRK-B' else '2026-12-15')
            and previous.get('symbol') in {'159361','563020','518850','BRK-B','159209'}):
        from .revision_review import account_differences
        if (any(not previous.get(k) or previous[k] != snapshot.get(k) for k in ('symbol','source','source_version'))
                or len(current) != len(snapshot['prices']) or any(
                type(r.get(k)) not in (int,float) or not np.isfinite(r[k]) or r[k] <= 0
                for r in current.values() for k in ('open','close','adj_close'))):
            raise ValueError('行情修订来源、日期或价格无效')
        return account_differences(previous, current)
    allowed = approved_changes(conn)
    # None of these score formulas uses the historical open. Account consumers check order dates separately.
    review_opens = (review_open_precision and previous.get('symbol') in {'159361','563020','518850','BRK-B','159209'}
                and all(previous.get(k) and previous[k] == snapshot.get(k) for k in ('symbol','source','source_version')))
    baselines = dict(previous.get("scoring_open_baseline", {}))
    restored = (snapshot.get('price_capture') or {}).get('recovered_open_baselines', {})
    if review_opens:
        for day, correction in restored.items():
            if (day in old and correction['open'] == old[day]['open']
                    and previous.get('open_correction_receipts', {}).get(day) != correction['event']):
                baselines.pop(day, None)
    if baselines and conn is not None and review_opens:
        # A model-level price refusal can precede a fresh quote (e.g. a direct Tiingo capture).
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_admissions'").fetchone():
            row = conn.execute('SELECT payload FROM score_admissions ORDER BY rowid DESC LIMIT 1').fetchone()
            pub = conn.execute('SELECT published_at FROM publications ORDER BY id DESC LIMIT 1').fetchone()
            if row and pub:
                decision = json.loads(row[0])
                cutoff = datetime.fromisoformat(decision['checked_at'])
                if (decision.get('status') == 'blocked' and decision['target'] <= snapshot['requested_target']
                        and snapshot.get('kind') == 'current_capture' and snapshot.get('collected_at')
                        and datetime.fromisoformat(snapshot['collected_at']) > cutoff
                        and len(decision.get('reasons', [])) == 1
                        and decision['reasons'][0]['reason'] == '当期暂停出分：' + REVISION_BLOCK
                        and decision.get('snapshot_id') and datetime.fromisoformat(pub[0]) <= cutoff):
                    baselines = {}
    ratios = []
    for d, r in old.items():
        if (check_actions or review_opens) and previous.get('symbol') == 'BRK-B' and any(
                r.get(field) != current[d].get(field) for field in ('dividend', 'split')):
            raise ValueError("伯克希尔历史公司行动发生修订，须独立审核")
        reference = baselines.get(d, r['open'])
        if reference == current[d]['open']:
            baselines.pop(d, None)
        elif review_opens:
            baselines[d] = reference
        precision_open = (review_opens and d < snapshot['requested_target'] and
                          abs(Decimal(str(reference)) - Decimal(str(current[d]['open']))) <= Decimal('0.000001'))
        if review_opens and d in baselines and not precision_open:
            raise UnreviewedPriceChange(REVISION_BLOCK)
        fields = ('close',) if precision_open else ('close', 'open')
        unreviewed = any(r[field] != current[d][field] and
            {'date': d, 'field': field, 'before': r[field], 'after': current[d][field]} not in allowed
            for field in fields)
        if unreviewed:
            raise UnreviewedPriceChange(REVISION_BLOCK)
        ratios.append(current[d]["adj_close"] / r["adj_close"])
    if ratios and not np.allclose(ratios, ratios[0], rtol=1e-10, atol=1e-12):
        raise ValueError("原生历史复权收益发生修订；暂停并保留账户")


    return baselines


def _regular_attempts(conn, target, symbol):
    return conn.execute("""SELECT count(*) OVER (),attempted_at FROM score_attempts WHERE target=?
        AND (? != '159209' OR json_extract(payload,'$.brief_slot') IS NULL)
        AND NOT (json_extract(payload,'$.source_failure.classification') IS 'source_cooldown'
            AND json_extract(payload,'$.source_failure.network_attempted') IS 0)
        ORDER BY id DESC LIMIT 1""", (target, symbol)).fetchone()


def _regular_retry_delay(attempts, symbol, failure):
    delay = timedelta(minutes=min(120, 10 * 2 ** min(attempts - 1, 4)))
    if failure.get('classification') == 'source_cooldown' and failure.get('retry_at'):
        return timedelta(0)
    if symbol == 'BRK-B':
        if failure.get('classification') == 'incomplete_bar':
            from .refresh_policy import MISSING_CLOSE_DELAY
            return max(delay, MISSING_CLOSE_DELAY)
    return delay


def reserved_berkshire_retry(primary, now, gate):
    from zoneinfo import ZoneInfo

    from .notification_repair import shared_budget_available
    from .notification_store import model_routes

    if gate is None:
        return None
    target = timing(now, "US")["expected_session"]
    ny = ZoneInfo('America/New_York')
    if now.astimezone(ny).date().isoformat() != target:
        return None
    path = model_routes(primary).get('BRK-B')
    if path is None or not path.exists():
        return None
    with connection(path, readonly=True) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'model_activation', 'score_records', 'score_attempts'} <= tables:
            return None
        active = conn.execute("SELECT json_extract(payload,'$.model_version') FROM model_activation ORDER BY rowid DESC LIMIT 1").fetchone()
        if not active or not active[0] or conn.execute("""SELECT 1 FROM score_records
                WHERE symbol='BRK-B' AND date=? AND model_version=? LIMIT 1""", (target, active[0])).fetchone():
            return None
        row = conn.execute("SELECT payload FROM score_attempts WHERE target=? ORDER BY id DESC LIMIT 1", (target,)).fetchone()
        last = json.loads(row[0]) if row else {}
        if last.get('status') != 'missing' or last.get('model_version') != active[0]:
            return None
        regular = _regular_attempts(conn, target, 'BRK-B')
    failure = last.get('source_failure', {})
    if failure.get('retryable') is not True or (regular and regular[0] >= 6):
        return None
    if (failure.get('classification') == 'source_cooldown' and failure.get('error_type') == 'YahooDeferred'
            and failure.get('retry_at')):
        eligible = datetime.fromisoformat(failure['retry_at'])
    elif (regular and failure.get('classification') == 'incomplete_bar' and failure.get('source') == 'yahoo'
            and failure.get('symbol') == 'BRK-B' and any(r.get('date') == target and
                {'close', 'adj_close'}.intersection(r.get('fields', [])) for r in failure.get('missing_values', []))):
        eligible = datetime.fromisoformat(regular[1]) + _regular_retry_delay(regular[0], 'BRK-B', failure)
    else:
        return None
    state = gate.status(now)
    if state.get('status') == 'unavailable':
        return None
    if state.get('status') in {'cooling', 'ready_to_retry'}:
        eligible = max(eligible, datetime.fromisoformat(state['retry_at']))
    if (max(eligible, now).astimezone(ny).date().isoformat() == target
            and shared_budget_available(primary, 'model:BRK-B', target)):
        return {'symbol': 'BRK-B', 'target': target, 'retry_at': eligible.isoformat()}
    return None


def update_observation(primary, source, now, *, scheduled=True, clock=None, advance=True, observation_path=None,
                       symbol="563020", brief_slot=None):
    path = observation_path or model_path(primary, symbol)
    model = model_for_path(path, symbol=symbol)
    clock = clock or (lambda: datetime.now(UTC))
    if not path.exists():
        return {"status": "not_started"}
    target = timing(now, getattr(model,"MARKET","CN"))["expected_session"]
    tiingo_core = False
    if symbol == 'BRK-B':
        from .tiingo_sources import TiingoBerkshire
        tiingo_core = isinstance(source, TiingoBerkshire)
        if tiingo_core:
            from .us_core_schedule import core_target
            target = core_target(now)
    score_only = symbol == '159209' and callable(getattr(source, 'fetch_score', None))
    run_id = str(uuid.uuid4())
    with connection(path) as conn:
        if (
            not conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_activation'").fetchone()
            or not conn.execute("SELECT 1 FROM model_activation").fetchone()
        ):
            return {"status": "not_started"}
        conn.executescript(SCORE_SCHEMA + SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE runs SET status='interrupted' WHERE status='running' AND started_at<?",
            ((now - timedelta(minutes=10)).isoformat(),),
        )
        if conn.execute("SELECT 1 FROM runs WHERE status='running'").fetchone():
            return {"status": "busy", "target": target}
        if brief_slot is not None:
            if (scheduled or advance or symbol != '159209'
                    or not conn.execute("""SELECT 1 FROM dividend_brief_captures
                        WHERE target=? AND slot=? AND status='claimed'""", (target, brief_slot)).fetchone()):
                raise ValueError('截止前补查未绑定当前标的与交易日的运行记录')
        if tiingo_core and conn.execute("""SELECT 1 FROM score_records WHERE symbol=? AND date>?
                AND record_kind='original' AND model_version=? LIMIT 1""", (symbol, target, model.VERSION)).fetchone():
            return {'status': 'already_attempted', 'target': target, 'reason': 'newer score already recorded'}
        activation_valid(conn)
        verify_retained(conn)
        previous = conn.execute(
            "SELECT * FROM score_attempts WHERE target=? ORDER BY id DESC LIMIT 1", (target,)
        ).fetchone()
        if scheduled and previous:
            last = json.loads(previous["payload"])
            caught = last.get("input_refresh", {}).get("status") == "current"
            with connection(path, readonly=True) as audit_conn:
                quality_blocked = confirmed_input_issues(
                    audit_conn, symbol=symbol, now=now,
                    snapshot={'symbol': symbol, 'kind': 'current_capture', 'input_scope': 'score_only', 'series': {}} if score_only else None,
                )
            if (symbol == "159209" and last["status"] == "complete"
                    and last.get("input_refresh", {}).get("status") == "pending"
                    and not quality_blocked and last.get("record_id")):
                from .score_admission import admitted_original
                from .notification_repair import shared_budget_available
                record = admitted_original(conn, symbol, target, model.VERSION, now)
                if (record and record["record_id"] == last["record_id"]
                        and not shared_budget_available(primary, "model:" + symbol, target)):
                    return dict(status="already_attempted", target=target, record_id=record["record_id"],
                                input_refresh=last.get("input_refresh"), refresh_budget_exhausted=True)
            if last["status"] == "complete" and caught and not quality_blocked:
                result = {"status": "already_attempted", "target": target}
                # Reuse last capture only for pending-open handling; score is not fetched again.
                snapshot = last.get("capture_path")
                if snapshot and Path(snapshot).exists():
                    source.snapshot = json.loads(Path(snapshot).read_text())["snapshot"]
                return result
        if scheduled and symbol == 'BRK-B':
            from .notification_repair import shared_budget_available
            if not shared_budget_available(primary, 'model:' + symbol, target):
                return {'status': 'missing', 'target': target, 'reason': '本交易日采集预算已用完',
                        'budget_exhausted': True}
        if scheduled and previous:
            failure = last.get('source_failure', {})
            if failure.get('classification') in {'source_cooldown','rate_limit'} and failure.get('retry_at'):
                if now < datetime.fromisoformat(failure['retry_at']):
                    return {**last, 'status': 'missing', 'retry_at': failure['retry_at']}
            retryable_source = last.get('source_failure', {}).get('retryable') is True and last.get('source_failure', {}).get('classification') in {
                'missing_required_values', 'adopted_input_unavailable', 'transport', 'rate_limit',
                'source_cooldown', 'database_locked', 'daily_factor_dates', 'incomplete_bar'}
            # Brief captures carry their own slot and shared request budget. Their
            # results stay visible, but must not postpone ordinary evening recovery.
            regular = _regular_attempts(conn, target, symbol)
            first_regular_after_early = False
            if tiingo_core:
                from .refresh_policy import due_at
                from .us_core_schedule import early_berkshire_due
                due = due_at(target)
                if due is None:
                    return {'status': last['status'], 'target': target, 'reason': '无法核实目标日的美股收盘时间'}
                if now < due and not early_berkshire_due(conn, target, now, last):
                    return {'status': last['status'], 'target': target, 'reason': '等待下一次收盘行情检查'}
                first_regular_after_early = now >= due and not conn.execute("""SELECT 1 FROM runs
                    WHERE target=? AND mode LIKE '%-scheduled' AND started_at>=? LIMIT 1""",
                    (target, due.astimezone(UTC).isoformat())).fetchone()
            if regular and not first_regular_after_early:
                attempts, last_regular_at = regular
                delay = _regular_retry_delay(attempts, symbol, failure)
                if symbol != 'BRK-B' and target >= '2026-12-15' and last.get('status') == 'missing':
                    from .market_notifications import score_deadline
                    from .tracking import close_publication_after
                    checked = datetime.fromisoformat(last_regular_at)
                    if failure.get('classification') in {'daily_factor_dates', 'target_not_published'}:
                        if close_publication_after(conn, symbol, target, checked, now):
                            delay = timedelta(0)
                    elif failure.get('classification') == 'revision_confirmation':
                        delay = timedelta(minutes=10)
                    if failure.get('retryable') and now < score_deadline('CN', target):
                        # Keep the final in-budget attempt for the end of the window.
                        final_check = score_deadline('CN', target) - timedelta(minutes=10)
                        if checked < final_check:
                            delay = min(delay, final_check - checked)
                if (attempts >= 6 and (symbol == 'BRK-B' or not retryable_source)) or now - datetime.fromisoformat(last_regular_at) < delay:
                    return {
                        "status": last["status"] if last["status"] != "complete" else "already_attempted",
                        "target": target,
                        "reason": "本交易日有限重试等待或已耗尽",
                    }
        if scheduled and symbol != 'BRK-B' and target >= '2026-12-15':
            from .notification_repair import shared_budget_available
            if not shared_budget_available(primary, 'model:' + symbol, target):
                return {'status': 'missing', 'target': target, 'reason': '本交易日采集预算已用完',
                        'budget_exhausted': True}
        share_price = (scheduled and symbol == 'BRK-B' and hasattr(source, 'fetch_shared')
                       and not conn.execute("""SELECT 1 FROM score_records WHERE symbol=? AND date=?
                           AND model_version=? LIMIT 1""", (symbol, target, model.VERSION)).fetchone())
        conn.execute(
            "INSERT INTO runs(id,target,started_at,status,mode) VALUES (?,?,?,'running',?)",
            (run_id, target, now.isoformat(), model.VERSION + ("-scheduled" if scheduled else "-manual")),
        )
    snapshot = None
    factors = None
    result = {"status": "missing", "target": target, "symbol": model.SYMBOL, "model_version": model.VERSION, "reason": None}
    if brief_slot is not None:
        result['brief_slot'] = brief_slot
    try:
        if score_only:
            snapshot = source.fetch_score(target)
            if snapshot.get('input_scope') != 'score_only':
                raise ValueError('红利质量独立评分输入缺少用途标识')
        else:
            snapshot = source.fetch_shared(target) if share_price else source.fetch(target)
        observed = clock()
        model.validate_snapshot(snapshot, target, observed)
        from .source_admission import admit_model, recheck_all
        source_proofs = admit_model(snapshot)
        opening_baselines = {}
        if not score_only:
            from .revision_review import UnreviewedPriceChange, approve_unused_opens, automatic_review_enabled
            try:
                with connection(path, readonly=True) as conn:
                    opening_baselines = check_revisions(latest(conn), snapshot, conn, review_open_precision=True, check_actions=symbol == 'BRK-B' and automatic_review_enabled(path))
            except UnreviewedPriceChange:
                if symbol != 'BRK-B' or snapshot.get('kind') != 'current_capture':
                    raise
                result['price_revision_review_id'] = approve_unused_opens(
                    path, model, snapshot, now=observed, writer_id=run_id, source_proofs=source_proofs)
        factors = model.calculate(snapshot, target)
        with connection(path, readonly=True) as conn:
            issues = confirmed_input_issues(conn, snapshot=snapshot, symbol=symbol, now=observed, factors=factors)
        if issues:
            raise ValueError('相关输入质量尚未核验恢复：' + '; '.join(i['reason'] for i in issues))
        identity = {
            "symbol": model.SYMBOL,
            "date": target,
            "model_version": model.VERSION,
            "model_definition_id": digest(model.definition()),
            "record_kind": "controlled" if snapshot["kind"] == "controlled" else "original",
            "reference_contract": digest(model.definition()["mapping"]),
            "evaluation_version": "asset-score-evaluation-v1",
            "historical_pit": "unverified",
            "independent_evidence": "unverified",
            "formal_promotion": False,
        }
        if getattr(model, "STAGE", None):
            identity.update(stage=model.STAGE, qualification=model.STAGE, score_qualification="not_granted")
        from .observation_models import score_identity
        identity = score_identity(model, identity)
        from .score_refresh import unchanged_score
        from .scoring_input_guard import require_quant
        require_quant({**identity, 'factors': factors}, snapshot, observed)
        with connection(path, readonly=True) as conn:
            explanation = unchanged_score(conn, target, model.VERSION, snapshot)
        if explanation is None:
            explanation = save_score(path, identity, factors, snapshot, observed, writer_id=run_id,
                                     source_proofs=source_proofs, quality_checked=True, admission_event=run_id)
            with connection(path, readonly=True) as conn:
                row = conn.execute("""SELECT payload FROM score_admissions WHERE record_id=?
                    AND snapshot_id=? AND json_extract(payload,'$.event_id')=?""",
                    (explanation["record_id"], explanation["input_snapshot_id"], run_id)).fetchone()
                if not row:
                    raise ValueError("评分准入回执与本次运行不符")
                decision = json.loads(row[0])
        else:
            with connection(path, readonly=True) as conn:
                bound = json.loads(conn.execute("SELECT payload FROM score_snapshots WHERE id=?",
                                                (explanation["input_snapshot_id"],)).fetchone()[0])
            recheck_all(source_proofs)
            decision = save_admission(path, target, model.VERSION, observed, snapshot=bound,
                                      record_id=explanation["record_id"], writer_id=run_id, event_id=run_id)
        if not score_only:
            publication = {
                "symbol": model.SYMBOL,
                "history_start": getattr(model,"HISTORY_START","2023-12-14"),
                "rows": snapshot["prices"],
                "source": snapshot["source"],
                "source_version": snapshot["source_version"],
                "revision": digest(snapshot["prices"]),
                "source_admission": [proof for proof, _ in source_proofs],
            }
            corrected_opens = (snapshot.get('price_capture') or {}).get('recovered_open_baselines', {})
            if corrected_opens:
                publication['open_correction_receipts'] = {d:r['event'] for d,r in corrected_opens.items()}
            if opening_baselines:
                publication["scoring_open_baseline"] = opening_baselines
            with connection(path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                recheck_all(source_proofs)
                if result.get('price_revision_review_id'):
                    from .revision_review import publication_review
                    publication['price_revision_review'] = publication_review(conn, target, result['price_revision_review_id'])
                conn.execute(
                    "INSERT INTO publications(run_id,revision,published_at,payload) VALUES (?,?,?,?)",
                    (run_id, publication["revision"], observed.isoformat(), json.dumps(publication)),
                )
                recheck_all(source_proofs)
        raw_current = not snapshot.get("source_errors") and all(
            (snapshot['collection_freshness'][k]['collection_status'] == 'current'
             if k in snapshot.get('collection_freshness', {}) else
             model.raw_usage(snapshot["series"][k], target).get("latest_date") == target)
            for k in snapshot["series"])
        result.update(
            status="complete",
            score=explanation["score"],
            record_id=explanation["record_id"],
            qualification=getattr(model, "STAGE", "research_observation"),
            admission=decision,
            capture_path=snapshot.get("capture_path"),
            input_refresh={"status": "current" if raw_current else "pending", "checked_at": observed.isoformat()},
        )
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, OverflowError) as exc:
        result["reason"] = "当期暂停出分：" + str(exc)[:350]
        from .scoring_input_guard import InputQualificationError
        from .source_errors import failure_detail
        details = {} if isinstance(exc, InputQualificationError) else {'source_failure': failure_detail(exc)}
        result.update(details)
        retained_block = None
        if symbol == '159209' and details.get('source_failure'):
            from .dividend_index_verdicts import preserve_independent_block
            retained_block = preserve_independent_block(path, target, model.VERSION, details['source_failure'])
        result["admission"] = retained_block or save_admission(
            path,
            target,
            model.VERSION,
            clock(),
            snapshot=snapshot,
            input_qualification=getattr(exc, 'input_qualification', None),
            reasons=[{"rule": "required_inputs", "reason": result["reason"], **details}],
            writer_id=run_id, event_id=run_id,
        )
    stamp = clock()
    report = monitor(snapshot, target, stamp, factors, error=result["reason"], model=model, source_failure=result.get("source_failure"), score_only=score_only)
    with connection(path) as conn:
        from .quality import protection

        if symbol == "159209":
            from .dividend_index_verdicts import reconcile_scores
            reconcile_scores(conn, result, snapshot, stamp, run_id)
        report["protected"] = protection(conn)
        conn.execute(
            "INSERT INTO model_input_checks VALUES (?,?,?,?)",
            (digest(report), target, stamp.isoformat(), json.dumps(report, ensure_ascii=False)),
        )
        conn.execute(
            "INSERT INTO score_attempts(target,attempted_at,status,reason,payload) VALUES (?,?,?,?,?)",
            (target, stamp.isoformat(), result["status"], result["reason"], json.dumps(result, ensure_ascii=False)),
        )
        failure = result.get('source_failure', {})
        deferred = (failure.get('classification') == 'source_cooldown'
                    and failure.get('network_attempted') is False)
        run_status = 'deferred' if deferred else 'complete' if result['status'] == 'complete' else 'failed'
        conn.execute(
            "UPDATE runs SET finished_at=?,status=?,attempts=?,reason=? WHERE id=?",
            (stamp.isoformat(), run_status, 0 if deferred else 1, result["reason"], run_id),
        )
    if result["status"] == "complete" and advance:
        result["tracking"] = _advance_observation_accounts(path, source, model, clock(), scheduled, clock=clock, scored=True)
    return result


class _TrackingSource:
    def __init__(self, source, path=None):
        self.source, self.path = source, path

    def fetch(self, start, end):
        value = self.source.tracking(start, end)
        if self.path:
            with connection(self.path, readonly=True) as conn:
                from .revision_review import automatic_review_enabled
                previous = latest(conn)
                checked = {**value, 'prices': value['rows'], 'requested_target': end}
                baselines = check_revisions(previous, checked, conn, review_open_precision=True,
                                check_actions=value.get('symbol') == 'BRK-B' and automatic_review_enabled(self.path))
                if baselines:
                    from .revision_review import account_revision_issue
                    if account_revision_issue(conn, dict(value, scoring_open_baseline=baselines)):
                        raise ValueError("修订涉及已有成交、分红拆股或未结算订单，暂停账户推进")
        return value


def _advance_observation_accounts(path, source, model, now, scheduled, *, clock=None, scored=False):
    # A price read can also fail before the account writer is claimed (lock,
    # quality check) or while its checkpoint is being verified.
    independent = model.SYMBOL == '159209' and callable(getattr(source, 'fetch_score', None))
    try:
        account = advance_tracking(
            path, _TrackingSource(source, path), now, symbol=model.SYMBOL,
            model_version=model.VERSION, model_definition_id=digest(model.definition()),
            scheduled=scheduled, clock=clock if independent else None,
        )
        if account.get('status') == 'complete' or (scored and account.get('status') == 'already_recorded'):
            retain_checkpoint(path, clock() if clock else now)
        return account
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error) as exc:
        if not independent and not scored:
            raise
        return {'status': 'failed', 'reason': str(exc)[:350]}


def run_observation(primary, source, now, *, scheduled=True, symbol="563020"):
    """Keep account opening polls independent of whether today's score is done."""
    path = model_path(primary, symbol)
    model = model_for_path(path, symbol=symbol)
    if path.exists():
        with connection(path, readonly=True) as conn:
            active = conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_activation'").fetchone()
        if active:
            from .score_notifications import activate
            bind_quality_origin(path, primary, symbol)
            activate(path, now, symbol=symbol)
            from .score_history import initialize_history
            initialize_history(path, now)
    result = update_observation(primary, source, now, scheduled=scheduled, symbol=symbol)
    if (
        result["status"] in {"already_attempted", "missing"}
        and not any(word in (result.get("reason") or "") for word in ["修订", "保护", "定义发生变化", "实现变化"])
    ):
        result["tracking"] = _advance_observation_accounts(path, source, model, now, scheduled)
    return result


def build_seed(snapshot, *, model=x0599_model):
    """Own-price history only; reconstruct all nine states before the live boundary."""
    from .frozen_inputs import ResearchInputs
    from .tracking_research import history_accounts

    prices = pd.DataFrame(snapshot["prices"]).set_index("date")
    prices.index = pd.DatetimeIndex(prices.index)
    if getattr(model,"SEED_EXCLUDE_LATEST",False):
        prices=prices.iloc[:-1]
    market=getattr(model,"MARKET","CN")
    days = prices.index[prices.index >= pd.Timestamp(getattr(model,"TRACKING_START","2025-01-02"))]
    target = str(days[-1].date())
    cal = calendar(market)
    months = days.to_period("M")
    starts = np.flatnonzero(np.r_[True, months[1:] != months[:-1]])
    ends = np.r_[starts[1:] - 1, len(days) - 1]
    signals = [str(cal.previous_session(days[i]).date()) for i in starts]
    mapped = model.frames(snapshot).reindex(pd.DatetimeIndex(signals))
    scores = raw_scores(model, mapped).clip(0, 10).to_numpy()
    cash = snapshot["series"]["cash"]
    values = pd.Series({r["date"]: r["value"] for r in cash["observations"]}, dtype=float)
    values.index = pd.DatetimeIndex(values.index)
    grid = pd.DatetimeIndex(sessions(str(values.index[0].date()), target, market))
    rates = align_observations(values, grid, lag=2, carry=5).value.reindex(days).to_numpy()
    gaps = (
        np.diff(np.r_[np.datetime64(signals[0]), days.to_numpy(dtype="datetime64[D]")])
        .astype("timedelta64[D]")
        .astype(int)
    )
    factors = 1 + rates / 100 * gaps / 365
    factors[0] = 1.0
    if not np.isfinite(scores).all() or not np.isfinite(factors).all():
        raise ValueError("原生历史评分或现金不足，禁止填默认种子")
    own = prices.reindex(days)
    inputs = ResearchInputs(
        dates=days.strftime("%Y-%m-%d").to_numpy(),
        decision_dates=np.asarray(signals),
        opens=own.adj_open.to_numpy(),
        closes=own.adj_close.to_numpy(),
        cash_daily_factor=factors,
        execution_indices=starts,
        month_end_indices=ends,
        factors=np.empty(0),
        current_scores=np.empty(0),
        market=market,
        stages=(),
    )
    scenarios, errors = history_accounts(inputs, scores)
    return {
        "symbol": model.SYMBOL,
        "market": market,
        "currency": getattr(model,"CURRENCY","CNY"),
        "cash_label": "美元现金DFF参考" if market=="US" else "人民币现金Shibor3M参考",
        "model_version": model.VERSION,
        "model_definition_id": digest(model.definition()),
        "start": getattr(model,"TRACKING_START","2025-01-02"),
        "boundary": target,
        "initial_capital": 100.0,
        "record_kind": "controlled_history" if snapshot["kind"] == "controlled" else "historical_rebuild",
        "price_anchor": {"date": target, "adj_close": float(own.adj_close.iloc[-1])},
        "scenarios": scenarios,
        "research_views": [],
        "history_inputs": snapshot,
        "history_snapshot_id": digest(snapshot),
        "history_account_parity": errors,
        "historical_pit": "unverified",
        "independent_evidence": "unverified",
        "formal_promotion": False,
    }


def activation_valid(conn):
    """Algorithm and parity evidence must stay bound to the reviewed activation."""
    row = conn.execute("SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1").fetchone()
    if not row:
        raise ValueError("研究观察模型尚未完成准入")
    admission = json.loads(row[0])
    from .research_observation import verify_active
    verify_active(admission)
    from .observation_models import model_for_version
    model = model_for_version(admission["model_version"])
    if admission["model_definition_id"] != digest(model.definition()):
        raise ValueError("研究观察模型定义发生变化，须重新准入")
    from .native_score_research import sha

    if sha(Path(admission["parity_path"])) != admission["parity_sha256"]:
        raise ValueError("研究观察模型一致性验收证据变化")
    code = admission['code_sha256']
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_implementation_reviews'").fetchone():
        review = conn.execute("SELECT payload FROM model_implementation_reviews ORDER BY rowid DESC LIMIT 1").fetchone()
        if review:
            reviewed = json.loads(review[0])
            if reviewed['activation_id'] != digest(admission) or reviewed['model_definition_id'] != digest(model.definition()):
                raise ValueError('实现核验未绑定原模型准入')
            if sha(Path(reviewed['parity_path'])) != reviewed['parity_sha256']:
                raise ValueError('实现核验证据变化')
            if 'source_contract_sha256' in reviewed:
                from .source_admission import review_contract_matches
                if not review_contract_matches(reviewed, model.SYMBOL):
                    raise ValueError('来源准入合同变化，须重新核验兼容性')
            code = reviewed['code_sha256']
    for name, h in code.items():
        if sha(ROOT / "src/investment_assistant" / name) != h:
            raise ValueError("研究观察模型计算实现变化，须重新核验：" + name)
    return admission


def activate_observation(primary, snapshot, parity_path, now, *, model=x0599_model, observation_path=None, register=True):
    from .native_score_research import sha

    proof = json.loads(Path(parity_path).read_text())
    from .research_observation import activation_fields
    stage_fields = activation_fields(proof, model, now)
    if model.VERSION == "563020-SG041-v1" and not (
        proof.get("features") == 2 and proof.get("feature_days", 0) >= 424
        and proof.get("accounts") == 9 and proof.get("daily_path_parity")
        and proof.get("frozen_research_parity") and proof.get("score_quality_v2") == "passed"
    ):
        raise ValueError("SG041须完成全历史、九账户和分数质量验收")
    if model.SYMBOL=="518850" and not (proof.get("features")==1 and proof.get("feature_days",0)>=1394 and proof.get("accounts")==9 and proof.get("daily_path_parity") and proof.get("frozen_research_parity") and proof.get("score_quality_v2")=="passed"):
        raise ValueError("黄金须完成全原生、九账户和分数质量验收")
    if proof["status"] != "passed" or proof["model_definition_id"] != digest(model.definition()):
        raise ValueError("研究观察模型研究线上一致性验收尚未通过")
    model.validate_snapshot(snapshot, timing(now, getattr(model,"MARKET","CN"))["expected_session"], now)
    if proof["current_capture_sha256"] != digest(snapshot):
        raise ValueError("当前输入与一致性验收快照不匹配")
    symbol=model.SYMBOL
    path = observation_path or model_path(primary, symbol)
    if path.exists():
        with connection(path, readonly=True) as existing:
            if existing.execute("SELECT 1 FROM sqlite_master WHERE name='model_activation'").fetchone():
                old = existing.execute("SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1").fetchone()
                if old and json.loads(old[0])["model_version"] != model.VERSION:
                    raise ValueError("模型变更必须使用新的观察库，保留旧模型及账户")
    initialize(path, symbol=symbol)
    bind_quality_origin(path, primary, symbol)
    seed = build_seed(snapshot, model=model)
    seed.update(stage_fields)
    initialized = initialize_tracking(path, seed, now, tracking_version=model.VERSION)
    if initialized["status"] not in {"initialized", "already_initialized"}:
        raise ValueError("模拟账户初始化未完成")
    admission = {
        **stage_fields,
        "status": "passed",
        "qualification": "research_observation",
        "symbol": model.SYMBOL,
        "model_version": model.VERSION,
        "model_definition_id": digest(model.definition()),
        "parity_path": str(Path(parity_path).resolve()),
        "parity_sha256": sha(parity_path),
        "activated_at": now.isoformat(),
        "tracking": initialized,
        "code_sha256": {
            name: sha(ROOT / "src/investment_assistant" / name)
            for name in [
                "x0599_model.py",
                "sg041_model.py",
                "observation_models.py",
                "gold_model.py",
                "cn_open_quote.py",
                "storage.py",
                "diagnostic_store.py",
                "x0599_runtime.py",
                "x0599_sources.py",
                "score_history.py",
                "score_admission.py",
                "bounded_dividend_research.py",
                "dividend_structural_features.py",
                "native_score_research.py",
                "scoring.py",
                "explanation.py",
                "tracking.py",
                "tracking_research.py",
                "replay.py",
            ] + (["brkb_x_model.py","brkb_x_sources.py","fixed_score_meaning.py"] if symbol=="BRK-B" else [])
              + (["brkb_calibrated_model.py", "fixed_score_shape.py", "score_meaning_v2.py"] if model.VERSION=="BRK-B-X-CAL-v2" else [])
              + (["score_meaning_v2.py", *model.CODE_DEPENDENCIES] if model.VERSION == "BRK-B-X-CAL-v3" else [])
              + (["research_observation.py", *getattr(model, "CODE_DEPENDENCIES",
                  ["a500_model.py", "a500_sources.py", "realized_income_features.py"])] if stage_fields else [])
        },
        "historical_pit": "unverified",
        "independent_evidence": "unverified",
        "formal_promotion": False,
    }
    with connection(path) as conn:
        from .quality import protection

        admission["protected"] = protection(conn)
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO model_activation VALUES (?,?,?)",
            (digest(admission), now.isoformat(), json.dumps(admission)),
        )
    if register:
        register_observation(primary, path)
    return admission


def register_observation(primary, path, *, now=None):
    # The only routing mutation happens after the prepared model is complete.
    with connection(path, readonly=True) as prepared:
        admission = activation_valid(prepared)
        verify_retained(prepared)
        symbol=admission["symbol"]
        model=model_for_path(path,symbol=symbol)
        if admission.get("stage") or admission["model_version"] in {"563020-SG041-v1", "518850-DOWN-ATAN-MEM3-v1", "BRK-B-X-v1", "BRK-B-X-CAL-v2", "BRK-B-X-CAL-v3"}:
            if not prepared.execute("SELECT 1 FROM sqlite_master WHERE name='score_attempts'").fetchone():
                raise ValueError("新模型当前评分未完成，禁止切换")
            last = prepared.execute("SELECT payload FROM score_attempts ORDER BY id DESC LIMIT 1").fetchone()
            attempt = json.loads(last[0]) if last else {}
            expected = timing(now or datetime.now(UTC), getattr(model,"MARKET","CN"))["expected_session"]
            record = prepared.execute("SELECT payload FROM score_records ORDER BY rowid DESC LIMIT 1").fetchone()
            value = json.loads(record[0]) if record else {}
            if (attempt.get("status") != "complete" or attempt.get("target") != expected
                    or value.get("model_version") != admission["model_version"]
                    or not score_eligible(prepared, value, now=now)):
                raise ValueError("新模型当前评分未完成，禁止切换")
            accounts = prepared.execute("SELECT count(*) FROM tracking_accounts WHERE date=?", (expected,)).fetchone()[0]
            if accounts != 9:
                raise ValueError("新模型九个账户未完成当前估值，禁止切换")
            if not prepared.execute("SELECT 1 FROM score_history_archives").fetchone():
                raise ValueError("新模型评分历史尚未建立")
    with connection(primary) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS observation_models(symbol TEXT PRIMARY KEY,path TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS observation_model_history(symbol TEXT NOT NULL,path TEXT NOT NULL,registered_at TEXT NOT NULL,PRIMARY KEY(symbol,path))")
        old = conn.execute("SELECT path FROM observation_models WHERE symbol=?", (symbol,)).fetchone()
        for value in ([old[0]] if old else []) + [str(path.resolve())]:
            conn.execute("INSERT OR IGNORE INTO observation_model_history VALUES (?,?,?)", (symbol, value, admission["activated_at"]))
        conn.execute("INSERT INTO observation_models VALUES (?,?) ON CONFLICT(symbol) DO UPDATE SET path=excluded.path", (symbol, str(path.resolve())))


def verify_retained(conn):
    """Never replace earlier protected hashes with a modified historical value."""
    from .retained_index import accepted
    if accepted(conn):
        return
    row = (
        conn.execute("SELECT payload FROM model_input_checks ORDER BY rowid DESC LIMIT 1").fetchone()
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_input_checks'").fetchone()
        else None
    )
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_integrity'").fetchone():
        checkpoint = conn.execute("SELECT payload FROM model_integrity ORDER BY rowid DESC LIMIT 1").fetchone()
        if checkpoint:
            row = checkpoint
    if not row:
        row = conn.execute("SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1").fetchone()
    protected = json.loads(row[0]).get("protected", {}) if row else {}
    for table, saved in protected.items():
        if table not in {
            "observations",
            "publications",
            "raw_batches",
            "score_records",
            "score_snapshots",
            "score_history_archives",
            "tracking_versions",
            "tracking_inputs",
            "tracking_accounts",
            "tracking_decisions",
            "tracking_executions",
            "tracking_events",
        }:
            continue
        current = {str(r[0]): digest(tuple(r)[1:]) for r in conn.execute(f"SELECT rowid,* FROM {table}")}
        if any(current.get(k) != h for k, h in saved.items()):
            raise ValueError("原始观察/账户保护失败：" + table)


def retain_checkpoint(path, now):
    from .quality import protection

    with connection(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        verify_retained(conn)
        protected = protection(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS model_integrity(id TEXT PRIMARY KEY,checked_at TEXT NOT NULL,payload TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO model_integrity VALUES (?,?,?)",
            (digest(protected), now.isoformat(), json.dumps({"protected": protected})),
        )


def attest_implementation(primary, parity_path, now, *, symbol="563020"):
    """Explicit reviewed repair, keeping original activation/observations/accounts."""
    model=model_for_path(model_path(primary,symbol),symbol=symbol)
    from .native_score_research import sha
    proof = json.loads(Path(parity_path).read_text())
    if (proof.get('status') != 'passed' or proof.get('model_definition_id') != digest(model.definition())
            or not proof.get('original_records_preserved') or not proof.get('daily_path_parity')):
        raise ValueError('实现修复须先完成公式/逐日路径与旧记录保护核验')
    path = model_path(primary, symbol)
    with connection(path) as conn:
        verify_retained(conn)
        old = json.loads(conn.execute('SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1').fetchone()[0])
        names = set(old['code_sha256']) | {'retained_index.py', 'read_index.py', 'source_issues.py', 'web_read_cache.py', 'input_failure.py', 'source_errors.py', 'score_admission.py', 'score_notifications.py', 'x0599_sources.py', 'x0599_runtime.py', 'source_admission.py', 'score_refresh.py', 'diagnostic_store.py', 'revision_review.py', 'opening_schedule.py'}
        names.update({'feature_timing.py', 'source_vintages.py', 'market_notifications.py',
                      'scoring_input_guard.py', 'factor_catalog.py', 'factor_production_inputs.py',
                      'factor_ai_shadow.py', 'factor_catalog_values.py'})
        if symbol == '159209':
            names.update(model.CODE_DEPENDENCIES)
        from .source_admission import load_contract, model_contract_fingerprint
        source_contract_sha256 = load_contract()[1]
        if 'source_contract_sha256' in proof:
            if proof['source_contract_sha256'] != source_contract_sha256:
                raise ValueError('实现核验未绑定当前来源合同')
            if any(proof.get('code_sha256', {}).get(n) != sha(ROOT/'src/investment_assistant'/n) for n in names):
                raise ValueError('实现核验未绑定当前计算及来源门禁代码')
        value = {'activation_id': digest(old), 'model_definition_id': digest(model.definition()),
                 'parity_path': str(Path(parity_path).resolve()), 'parity_sha256': sha(Path(parity_path)),
                 'source_contract_sha256': source_contract_sha256,
                 'source_contract_scope_sha256': model_contract_fingerprint(symbol),
                 'code_sha256': {n: sha(ROOT/'src/investment_assistant'/n) for n in sorted(names)}, 'reviewed_at': now.isoformat()}
        conn.execute('CREATE TABLE IF NOT EXISTS model_implementation_reviews(id TEXT PRIMARY KEY,reviewed_at TEXT,payload TEXT NOT NULL)')
        conn.execute('INSERT OR IGNORE INTO model_implementation_reviews VALUES (?,?,?)',
                     (digest(value), now.isoformat(), json.dumps(value)))
    bind_quality_origin(path, primary, symbol)
    return value
