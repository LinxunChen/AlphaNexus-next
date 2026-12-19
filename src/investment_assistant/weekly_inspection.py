"""Run bounded program inspections for the current weekly review; never dispatch messages."""
import json
import sqlite3
import time
import uuid
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .asset_catalog import ASSETS, DATASETS
from .inspection_failure import snapshot_space
from .quality_store import deep_followup
from .runtime import quality_due, weekly_due
from .storage import connection


class UnclaimedWriterBusy(Exception):
    """Only the pre-claim writer transaction timed out. No source or run was started."""


def _attempt_id(week, mode):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f'alphanexus-next/weekly-inspection/{week}/{mode}'))


def _runs_since(conn, due):
    return conn.execute("""SELECT id,status FROM runs WHERE mode='quality_deep'
        AND julianday(started_at)>=julianday(?) ORDER BY rowid DESC""", (due.isoformat(),)).fetchall()


def check_claim(conn, request, now, *, owns_lock=False):
    """Repeat eligibility checks inside the transaction that acquires the business writer."""
    due = weekly_due(now)
    if due.date().isoformat() != request['week']:
        return 'week_changed'
    resume = request.get('resume_claim')
    if conn.execute("SELECT 1 FROM runs WHERE status='running' AND id!=? LIMIT 1",
                    (resume['id'] if resume else '',)).fetchone():
        return 'writer_busy'
    if not resume and conn.execute("SELECT 1 FROM runs WHERE id=?", (request['attempt_id'],)).fetchone():
        return 'attempt_already_recorded'
    runs = _runs_since(conn, due)
    if (runs[0]['id'] if runs else None) != request['base_run_id']:
        return 'deep_changed'
    if request['mode'] == 'deep' and len(runs) >= 3:
        return 'deep_budget_exhausted'
    if request.get('recovered_publications'):
        # Reconfirm the source evidence and the unclaimed key set with the writer lock.
        from .quality_permission_followup import recovery_request
        row = conn.execute("SELECT payload FROM quality_reports WHERE run_id=?", (request['base_run_id'],)).fetchone()
        report = json.loads(row[0]) if row else {}
        pending = [{'key':c['key']} for c in report.get('checks', []) if c['dataset'] in request['reread_keys']]
        eligible = recovery_request(conn, report, pending, now, request['week'],
                                    owned_id=request['attempt_id'] if owns_lock and resume else None)
        if not eligible or any(request.get(k) != v for k,v in eligible.items()):
            return 'historical_followup_changed'
    return None


def _followup_keys(conn, report, pending, now):
    """Map only unresolved external comparisons with an available, comparable baseline."""
    from .market_clock import timing

    checks = {c['key']: c for c in report['checks'] if c.get('evaluated_in_run', True)}
    markets = {asset['symbol']: asset['market'] for asset in ASSETS}
    from .dashboard_store import read_dashboard
    from .quality import reread_basis
    from .quality_rereads import MAX_ATTEMPTS, WINDOW_SECONDS
    from .storage import latest

    datasets = {item['dataset'] for item in pending}
    saved = read_dashboard(conn, keys=datasets.intersection(DATASETS))['publications']
    if 'price:QQQM' in datasets:
        saved['price:QQQM'] = latest(conn)
    keys = set()
    for item in pending:
        check = checks[item['key']]
        if check['rule'] != 'source_reread' or check['status'] != 'unknown':
            continue
        evidence = check.get('evidence') or {}
        receipt = evidence.get('reread') or {}
        if (receipt.get('window') == int(now.timestamp()) // WINDOW_SECONDS
                and sum(bool(a.get('counted')) for a in receipt.get('attempts', [])) >= MAX_ATTEMPTS):
            continue
        failure = evidence.get('failure') or {}
        if failure.get('retryable') is False:
            continue
        retry_at = failure.get('retry_at')
        if retry_at and datetime.fromisoformat(retry_at) > now:
            continue
        if failure.get('retry_after_seconds') and now < datetime.fromisoformat(report['finished_at']) + timedelta(seconds=failure['retry_after_seconds']):
            continue
        dataset = check['dataset']
        if dataset in {'price:QQQM', *DATASETS}:
            if not check.get('comparison_basis') or check['comparison_basis'] != reread_basis(saved.get(dataset)):
                continue
            key = dataset
        elif dataset == 'model' or dataset.endswith(':model'):
            symbol = 'QQQM' if dataset == 'model' else dataset.split(':')[0]
            if symbol not in markets or timing(now, markets[symbol])['expected_session'] != check['target']:
                continue
            if dataset == 'model' and not check.get('comparison_basis'):
                continue
            key = 'model:' + symbol
        else:
            continue
        keys.add(key)
    return sorted(keys)


def _bound_result(conn, db, now, result, report, writer, decision, closure=None):
    from .weekly_review import _capture, _evidence_package, _writer_matches
    from .weekly_review_delivery import _failed_capture

    try:
        if (not weekly_due(now) <= datetime.fromisoformat(report['started_at'])
                <= datetime.fromisoformat(report['finished_at']) <= now
                or Path(report['snapshot_path']).name != report['run_id'] + '.json.gz'):
            raise ValueError('运行时间或快照身份不匹配')
        if decision == 'failed':
            _failed_capture(db, report, writer)
        elif not _writer_matches(writer, report):
            raise ValueError('运行回执与周检报告不匹配')
        elif decision == 'partial':
            _capture(db, report)
        else:
            _evidence_package(conn, db, report, now, closure)
    except (OSError, ValueError, KeyError, TypeError, IndexError, EOFError, zlib.error, sqlite3.Error):
        return {**result, 'decision': 'evidence_gap', 'reason': '原运行、快照、覆盖或补检绑定未通过'}
    return {**result, 'decision': decision}


def plan(db, now):
    due = weekly_due(now)
    week = due.date().isoformat()
    result = {'week': week}
    with connection(db, readonly=True) as conn:
        runs = _runs_since(conn, due)
        base = runs[0]['id'] if runs else None
        result.update(base_run_id=base, deep_attempts=len(runs))
        writer = conn.execute('SELECT * FROM runs WHERE id=?', (base,)).fetchone() if base else None
        if base and conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
            record = conn.execute("SELECT payload FROM quality_reports WHERE run_id=?", (base,)).fetchone()
            report = json.loads(record[0]) if record else {}
            state = report.get('execution_status')
            if report and (writer is None or report.get('run_id') != base or report.get('mode') != 'deep'
                           or report.get('started_at') != writer['started_at'] or report.get('finished_at') != writer['finished_at']):
                return {**result, 'decision': 'evidence_gap', 'reason': '报告与原运行不一致'}
            from . import factor_weekly_supplement as supplement
            if supplement.eligible(report):
                from .weekly_review import _writer_matches
                try:
                    if not _writer_matches(writer,report):
                        raise ValueError('深检运行与原快照不符')
                    linked = supplement.read(db, report, now)
                except (OSError, EOFError, KeyError, TypeError, ValueError, sqlite3.Error):
                    return {**result, 'decision':'evidence_gap','reason':'旧深检或补检回执不可验证'}
                if not linked or linked['factor_library']['execution_status'] != 'complete':
                    return {**result, 'decision':'inspect_factors','snapshot_sha256':report['snapshot_sha256']}
                report = {**report, **linked}
            if state == 'complete':
                return _bound_result(conn, db, now, result, report, writer, 'reuse_complete')
        else:
            report, state = {}, None
        active = conn.execute("SELECT id,mode,started_at FROM runs WHERE status='running' LIMIT 1").fetchone()
        if active and state == 'partial' and active['mode'] == 'quality_light':
            from .quality_permission_followup import recovery_request
            resumed = recovery_request(conn,report,report['checks'],now,week)
            if resumed and (resumed.get('resume_claim') or {}).get('id') == active['id']:
                active = None
        if active:
            progress = None
            if active['mode'] in {'quality_deep', 'quality_light'} and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='inspection_progress'"
            ).fetchone():
                progress = conn.execute("SELECT stage,changed_at FROM inspection_progress WHERE run_id=?", (active['id'],)).fetchone()
            return {**result, 'decision': 'writer_busy', 'active': dict(active),
                    'progress': dict(progress) if progress else None}
        mode, keys, recovered_request = 'deep', [], None
        if state == 'partial':
            progress = deep_followup(conn, report, include_pending=True) or {}
            if (progress.get('deep_run_id') == base and progress.get('resolved_checks')
                    and not progress.get('pending_checks') and not progress.get('unaccounted_external')):
                return _bound_result(conn, db, now, result, report, writer, 'reuse_followup', progress)
            bound = _bound_result(conn, db, now, result, report, writer, 'partial')
            if bound['decision'] == 'evidence_gap':
                return bound
            from .quality_permission_followup import recovery_request
            recovered_request = recovery_request(conn, report, progress.get('pending_checks', []), now, week)
            keys = (recovered_request['reread_keys'] if recovered_request else
                    _followup_keys(conn, report, progress.get('pending_checks', []), now))
            if not keys:
                return {**result, 'decision': 'partial_without_eligible_followup'}
            mode = 'light'
        if state == 'failed':
            bound = _bound_result(conn, db, now, result, report, writer, 'failed')
            if bound['decision'] == 'evidence_gap':
                return bound
        request = {**result, 'mode': mode, 'reread_keys': keys, 'attempt_id': _attempt_id(week, mode)}
        if recovered_request:
            request.update(recovered_request)
        elif mode == 'light':
            receipts = report.get('source_rereads', {})
            bases = {key: receipts[key]['basis'] for key in keys if (receipts.get(key) or {}).get('basis')}
            if not bases:
                return {**result, 'decision': 'partial_without_bound_source'}
            request.update(reread_keys=sorted(bases), comparison_bases=bases)
        blocked = check_claim(conn, request, now)
        if blocked:
            return {**result, 'decision': blocked}
    if mode == 'deep' and 'deep' not in quality_due(db, now):
        return {**result, 'decision': 'deep_not_due'}
    space = snapshot_space(db)
    if space['free_bytes'] < space['required_bytes']:
        return {**result, 'decision': 'insufficient_space', 'space': space}
    return {**request, 'decision': 'inspect'}


def drive(db, execute, *, followup_only=False, clock=lambda: datetime.now(UTC), pause=time.sleep):
    """At most one new deep and one targeted follow-up per week, including restarts."""
    actions: list[dict] = []
    waited = 0
    while len(actions) < 2:
        request = plan(db, clock())
        if followup_only and not (request['decision'] == 'inspect' and request.get('mode') == 'light'):
            return {'week': request['week'], 'actions': actions, 'result': request}
        if request['decision'] == 'inspect_factors':
            from .factor_weekly_supplement import run
            try:
                action = run(db,request['base_run_id'],request['snapshot_sha256'],clock=clock)
            except (OSError, EOFError, KeyError, TypeError, ValueError, sqlite3.Error) as exc:
                action = {'decision':'factor_supplement_unverified','reason':type(exc).__name__}
            actions.append(action)
            if action['decision'] not in {'factor_supplement_complete','reuse_factor_supplement'}:
                return {'week':request['week'],'actions':actions,'result':action}
            continue
        if request['decision'] == 'inspect':
            report = execute(request)
            if report.get('status') == 'writer_busy' and report.get('claim') == 'not_acquired':
                request = {**request, 'decision': 'writer_busy', 'claim': 'not_acquired',
                           'reason': '业务库写锁暂被占用，尚未创建本次运行'}
            else:
                action = {**request, **{k: report[k] for k in (
                    'run_id', 'status', 'execution_status', 'failure', 'snapshot_sha256') if k in report}}
                if not report.get('run_id'):
                    return {'week': request['week'], 'actions': actions,
                            'result': {**action, 'decision': report.get('status', 'not_started')}}
                actions.append(action)
                if report.get('execution_status') != 'partial' or request['mode'] != 'deep':
                    break
                continue
        if request['decision'] != 'writer_busy':
            return {'week': request['week'], 'actions': actions, 'result': request}
        changed = (request.get('progress') or {}).get('changed_at')
        advancing = changed and timedelta(0) <= clock() - datetime.fromisoformat(changed) < timedelta(minutes=10)
        if waited >= (1800 if advancing else 180):
            return {'week': request['week'], 'actions': actions, 'result': request}
        pause(15)
        waited += 15
    return {'week': request['week'], 'actions': actions, 'result': actions[-1]}
