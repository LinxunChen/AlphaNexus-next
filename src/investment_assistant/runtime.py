"""One worker process, persisted complete-chain ticks and honest recovery state."""

import fcntl
import json
import os
import sqlite3
import uuid
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .market_clock import sessions, timing
from .quality_store import input_fingerprint
from .storage import assert_symbol, connection

SCHEMA = """CREATE TABLE IF NOT EXISTS runtime_ticks(
 id TEXT PRIMARY KEY, pid INTEGER NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
 mode TEXT NOT NULL, status TEXT NOT NULL, target TEXT NOT NULL, payload TEXT)"""


def worker_lock(path: Path):
    handle = Path(str(path) + '.worker.lock').open('a')
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise RuntimeError('another AlphaNexus-next worker owns this runtime') from None
    # Liveness is separate from stage completion: a long deep inspection must
    # not look like a dead worker merely because its full tick has not finished.
    import threading
    def heartbeat():
        while not handle.closed:
            try:
                from .worker_liveness import publish_heartbeat
                publish_heartbeat(path, os.getpid(), datetime.now(UTC))
            except OSError:
                pass  # Keep the database heartbeat as an independent fallback.
            try:
                with connection(path) as conn:
                    conn.execute('PRAGMA busy_timeout=0')  # Heartbeats must never queue behind business writes.
                    conn.execute('CREATE TABLE IF NOT EXISTS runtime_liveness(pid INTEGER PRIMARY KEY,checked_at TEXT NOT NULL)')
                    conn.execute('INSERT OR REPLACE INTO runtime_liveness VALUES (?,?)', (os.getpid(), datetime.now(UTC).isoformat()))
            except (OSError, ValueError, sqlite3.Error):
                pass  # A failed write leaves evidence stale, never fakes health.
            threading.Event().wait(30)
    threading.Thread(target=heartbeat, daemon=True, name='runtime-heartbeat').start()
    return handle  # Keep the file description alive until process exit.


def start_tick(path, now, *, scheduled):
    tick_id = str(uuid.uuid4())
    targets = {}
    for market in ("CN", "US"):
        try:
            targets[market] = timing(now, market)["expected_session"]
        except ValueError:
            if now.tzinfo is None:
                raise
            targets[market] = None
    with connection(path) as conn:
        assert_symbol(conn, 'QQQM')
        conn.execute(SCHEMA)
        conn.execute('''CREATE TABLE IF NOT EXISTS runtime_gaps(
 id TEXT PRIMARY KEY, detected_at TEXT NOT NULL, payload TEXT NOT NULL)''')
        if scheduled:
            previous = conn.execute("SELECT * FROM runtime_ticks WHERE mode='scheduled' ORDER BY rowid DESC LIMIT 1").fetchone()
            if previous:
                last = datetime.fromisoformat(previous['finished_at'] or previous['started_at'])
                if now-last > timedelta(minutes=5):
                    old_targets = json.loads(previous['target'])
                    missing = {m: sessions(old_targets[m], targets[m], m)[1:-1] for m in targets if old_targets.get(m) and targets[m] and old_targets[m] <= targets[m]}
                    gap = {'id': tick_id, 'since': last.isoformat(), 'until': now.isoformat(),
                           'previous_targets': old_targets, 'resume_targets': targets, 'unobserved_targets': missing,
                           'cause': '未观察到运行；仅由记录不能区分睡眠、断电或进程退出'}
                    from .runtime_activity import inspection_activity
                    from .worker_liveness import continuous_activity
                    active = (previous['pid'] == os.getpid() and old_targets == targets
                              and not any(missing.values())
                              and continuous_activity(path, os.getpid(), last, now))
                    if not active and not inspection_activity(conn, gap, previous, os.getpid(), primary=path):
                        conn.execute('INSERT INTO runtime_gaps VALUES (?,?,?)', (tick_id, now.isoformat(), json.dumps(gap, ensure_ascii=False)))
            # The process-level lock proves an unfinished previous scheduled tick has stopped.
            conn.execute("UPDATE runtime_ticks SET status='interrupted' WHERE status='running' AND mode='scheduled'")
        conn.execute('INSERT INTO runtime_ticks VALUES (?,?,?,?,?,?,?,?)',
                     (tick_id, os.getpid(), now.isoformat(), None, 'scheduled' if scheduled else 'manual', 'running', json.dumps(targets), None))
    return tick_id


def finish_tick(path, tick_id, now, result):
    # Complete-chain status is intentionally stricter than the existing QQQM daily_status.
    from .runtime_health import budget_exhausted

    display = result.get('dashboard', {})
    complete = (result.get('daily_status') == 'complete' and display.get('status') == 'complete'
                and result.get('tracking', {}).get('status') in {'complete', 'already_recorded'})
    for symbol in ('563020','518850','BRK-B','159361','159209'):
        model = result.get(symbol, {})
        complete = complete and not budget_exhausted(model) and model.get('status', 'not_started') in {'not_started', 'complete', 'already_attempted'} and model.get('tracking', {}).get('status', 'already_recorded') in {'complete', 'already_recorded'}
    complete = complete and not any(q.get('execution_status') in {'failed', 'partial'} for q in result.get('quality', []))
    with connection(path) as conn:
        from .diagnostic_store import encode

        if complete:
            row = conn.execute("SELECT target FROM runtime_ticks WHERE id=?", (tick_id,)).fetchone()
            complete = bool(row and all(json.loads(row[0]).get(m) for m in ("US", "CN")))
        result['runtime_status'] = 'complete' if complete else 'degraded'

        conn.execute("UPDATE runtime_ticks SET finished_at=?,status=?,payload=? WHERE id=? AND status='running'",
                     (now.isoformat(), result['runtime_status'], encode(conn, json.dumps(result, ensure_ascii=False, allow_nan=False)), tick_id))


def read_runtime(conn, now, *, include_payloads=True):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_ticks'").fetchone():
        return {'status': 'unverified', 'health_status': 'unverified', 'reviewed_gaps': [], 'latest': None, 'history': []}
    fields = '*' if include_payloads else 'id,pid,started_at,finished_at,mode,status,target,NULL AS payload'
    rows = [dict(r) for r in conn.execute(f'SELECT {fields} FROM runtime_ticks ORDER BY rowid DESC LIMIT 30')]
    for row in rows:
        row['target'] = json.loads(row['target'])
        row['payload'] = json.loads(row['payload']) if row['payload'] else None
    latest = next((r for r in rows if r['mode'] == 'scheduled'), None)
    payload = 'payload' if include_payloads else 'NULL AS payload'
    completed = conn.execute(f"SELECT {payload},id,target,started_at,finished_at FROM runtime_ticks WHERE mode='scheduled' AND status='complete' ORDER BY rowid DESC LIMIT 1").fetchone()
    gaps = [json.loads(r[0]) for r in conn.execute('SELECT payload FROM runtime_gaps ORDER BY rowid DESC LIMIT 30')] if conn.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_gaps'").fetchone() else []
    progress = None
    if latest and conn.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_progress'").fetchone():
        row = conn.execute('SELECT checked_at,stage FROM runtime_progress WHERE tick_id=?', (latest['id'],)).fetchone()
        progress = dict(row) if row else None
    last_seen = (progress or {}).get('checked_at') if latest and latest['status'] == 'running' else None
    heartbeat = None
    if latest and latest['status'] == 'running' and conn.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_liveness'").fetchone():
        row = conn.execute('SELECT checked_at FROM runtime_liveness WHERE pid=?', (latest['pid'],)).fetchone()
        heartbeat = row[0] if row else None
        from .worker_liveness import independent_heartbeat
        database = next((r[2] for r in conn.execute('PRAGMA database_list') if r[1] == 'main'), None)
        independent = independent_heartbeat(database, latest['pid'], now) if database else None
        heartbeat = max(filter(None, (heartbeat, independent)), default=None)
        if heartbeat and latest['started_at'] <= heartbeat <= now.isoformat():
            last_seen = max(last_seen or latest['started_at'], heartbeat)
    stale = latest is None or now-datetime.fromisoformat(last_seen or latest['finished_at'] or latest['started_at']) > timedelta(minutes=10)
    finished = next((r for r in rows if r['mode'] == 'scheduled' and r['finished_at']), None)
    from .runtime_health import live_health
    status = 'overdue' if stale or latest is None else latest['status']
    health, reviews = live_health(conn, status, latest, finished, now)
    if status in ('complete', 'degraded') and (reviews or health == 'abnormal'):
        status = health
    return {'heartbeat_at': heartbeat, 'progress': progress, 'last_finished': finished, 'status': status,
            'health_status': health, 'reviewed_gaps': reviews, 'latest': latest, 'history': rows, 'gaps': gaps,
            'last_complete': {'id': completed['id'], 'target': json.loads(completed['target']),
                              'started_at': completed['started_at'], 'finished_at': completed['finished_at'], 'result': json.loads(completed['payload']) if completed['payload'] else None} if completed else None,
            'note': '完整链路状态和各数据日期分别判断；没有运行记录的睡眠/停机时段不算已执行。'}


def weekly_due(now):
    local = now.astimezone(ZoneInfo('Asia/Shanghai'))
    day = local.date() - timedelta(days=(local.weekday()-1) % 7)
    due = datetime.combine(day, time(10, 30), local.tzinfo)
    return due if due <= local else due - timedelta(days=7)


def deep_baseline_status(path, now):
    """Presence gate only; the audit still validates every input and calculation.

    Waiting does not create an audit attempt or make an external request. Daily
    checks continue to expose an unavailable current score in the meantime.
    """
    from .asset_catalog import ASSETS
    from .qqqm_models import active_version

    primary = Path(path)
    as_of = now.astimezone(UTC).isoformat()
    missing = []
    consumers: list[tuple[str, str | None, str | None]] = [('QQQM', str(primary), 'US')]
    with connection(primary, readonly=True) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='observation_models'").fetchone():
            for row in conn.execute('SELECT symbol,path FROM observation_models'):
                market = next((a['market'] for a in ASSETS if a['symbol'] == row['symbol']), None)
                consumers.append((row['symbol'], row['path'], market))
    for symbol, database, market in consumers:
        target, version, record = None, None, None
        problem = None
        try:
            if market is None or database is None:
                raise ValueError('consumer identity or path unavailable')
            target = timing(now, market)['expected_session']
            with connection(Path(database), readonly=True) as conn:
                if symbol == 'QQQM':
                    version = active_version(conn, now.astimezone(UTC)) or 'QQQM-R006-v1'
                elif conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_activation'").fetchone():
                    activation = conn.execute('SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1').fetchone()
                    version = json.loads(activation[0])['model_version'] if activation else None
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name IN ('score_records','score_snapshots')")}
                if version and len(tables) == 2:
                    record = conn.execute('''SELECT r.id FROM score_records r JOIN score_snapshots s ON s.id=r.snapshot_id
                        WHERE r.symbol=? AND r.date=? AND r.model_version=? AND r.record_kind IN ('original','recomputed')
                        AND julianday(r.observed_at)<=julianday(?) AND julianday(s.collected_at)<=julianday(?)
                        ORDER BY r.rowid DESC LIMIT 1''', (symbol, target, version, as_of, as_of)).fetchone()
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            problem = type(exc).__name__
        if not record:
            missing.append({'symbol': symbol, 'target': target, 'model_version': version,
                            'reason': '基准身份、日历或存储不可读；轻检继续，深检待核验' if problem else '当期评分及绑定输入快照尚未保存，等待可比较基准',
                            'error_type': problem})
    return {'ready': not missing, 'missing': missing}


def deep_can_start(path, now):
    # Allow one hour for the first comparison baseline; then inspect all available
    # consumers and explicitly report missing ones instead of starving the week.
    return deep_baseline_status(path, now)['ready'] or now - weekly_due(now) >= timedelta(hours=1)


def mark_progress(path, tick_id, now, stage):
    with connection(path) as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS runtime_progress(tick_id TEXT PRIMARY KEY,checked_at TEXT,stage TEXT)')
        conn.execute('INSERT OR REPLACE INTO runtime_progress VALUES (?,?,?)', (tick_id, now.isoformat(), stage))


def quality_due(path, now):
    from .quality import EFFECT_MONITOR_VERSION, SCORE_QUALITY_MONITOR_VERSION, VERSION
    with connection(path, readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
            return ['light', 'deep'] if deep_can_start(path, now) else ['light']
        latest = {}
        for row in conn.execute('SELECT mode,payload FROM quality_reports WHERE rowid IN (SELECT max(rowid) FROM quality_reports GROUP BY mode)'):
            latest[row['mode']] = json.loads(row['payload'])
        fingerprint = input_fingerprint(conn)
        from .inspection_failure import retry_basis, retry_wait
        failure_basis = retry_basis(conn) if any(r.get('execution_status') == 'failed' for r in latest.values()) else None
        from .quality_store import deep_followup
        progress = deep_followup(conn, latest.get('deep'), include_pending=True, as_of=now) or {}
        deep_completed = bool(progress.get('resolved_checks'))
        from .quality_permission_followup import recovery_request
        deep = latest.get('deep')
        restored = (deep and datetime.fromisoformat(deep['started_at']) >= weekly_due(now)
                    and recovery_request(conn, deep, progress.get('pending_checks', []), now, weekly_due(now).date().isoformat()))
        weekly_attempts = conn.execute("SELECT count(*) FROM quality_reports WHERE mode='deep' AND finished_at>=?", (weekly_due(now).astimezone(UTC).isoformat(),)).fetchone()[0]
    due = []
    light = latest.get('light')
    recheck = (light or {}).get('release_recheck_at')
    expires = ((light or {}).get('daily_health') or {}).get('valid_until')
    if (restored or not light or light.get('version') != VERSION
            or light.get('score_quality_monitor_version') != SCORE_QUALITY_MONITOR_VERSION
            or light.get('score_effect_monitor_version') != EFFECT_MONITOR_VERSION
            or light.get('input_fingerprint') != fingerprint
            or now-datetime.fromisoformat(light['finished_at']) >= timedelta(hours=6)
            or (expires and now >= datetime.fromisoformat(expires))
            or (recheck and now >= datetime.fromisoformat(recheck))):
        due.append('light')
    deep = latest.get('deep')
    if not deep or datetime.fromisoformat(deep['started_at']) < weekly_due(now):
        if deep_can_start(path, now):
            due.append('deep')
    elif not restored and not deep_completed and deep['execution_status'] != 'complete' and weekly_attempts < 3 and now-datetime.fromisoformat(deep['finished_at']) >= timedelta(hours=1):
        if deep_can_start(path, now):
            due.append('deep')
    return [mode for mode in due if not failure_basis or not retry_wait(latest.get(mode, {}), failure_basis, now)]
