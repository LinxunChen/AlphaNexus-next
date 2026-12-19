"""Immutable audit reports, persistent transitions and notification outbox."""

import json
import sqlite3
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from .diagnostic_store import encode
from .pipeline import digest
from .quality_dimensions import accepted_check, inactive_check
from .quality_snapshot_archive import prepare_snapshot, read_snapshot, write_snapshot
from .storage import assert_symbol, connection

HISTORICAL_SAVE_WAIT_MS = 30_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS quality_reports(
 run_id TEXT PRIMARY KEY, mode TEXT NOT NULL, target TEXT NOT NULL, finished_at TEXT NOT NULL,
 snapshot_sha256 TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quality_events(
 id TEXT PRIMARY KEY, run_id TEXT NOT NULL, issue_key TEXT NOT NULL, transition TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quality_brk_ai_input_verdicts(
 run_id TEXT NOT NULL, session TEXT NOT NULL, record_id TEXT NOT NULL, checked_at TEXT NOT NULL,
 status TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(run_id,session));
CREATE INDEX IF NOT EXISTS quality_brk_ai_verdict_by_score ON quality_brk_ai_input_verdicts(record_id,session);
CREATE TABLE IF NOT EXISTS quality_outbox(
 id TEXT PRIMARY KEY, run_id TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 next_at TEXT NOT NULL, receipt TEXT);
"""


def input_fingerprint(conn, *, failure_basis=False):
    tables: tuple[str, ...] = ('score_history_reconstructions', 'publications', 'dashboard_publications', 'score_records', 'score_attempts', 'tracking_accounts', 'tracking_inputs', 'score_effect_archives')
    state = {}
    if failure_basis:
        # Attempt rows and worker heartbeats do not establish changed audit inputs.
        tables = tuple(t for t in tables if t != 'score_attempts')
        state['schema'] = _failure_schema(conn)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='qqqm_model_activation'").fetchone():
        active = conn.execute('SELECT id FROM qqqm_model_activation ORDER BY rowid DESC LIMIT 1').fetchone()
        state['qqqm_model_activation'] = active[0] if active else None
    for table in tables:
        if conn.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone():
            state[table] = conn.execute(f'SELECT max(rowid) FROM {table}').fetchone()[0]
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='observation_models'").fetchone():
        from pathlib import Path
        from typing import Any
        companions: dict[str, Any]={}
        for item in conn.execute('SELECT symbol,path FROM observation_models'):
            path=Path(item['path'])
            if not path.exists():
                companions[item['symbol']]='missing'
                continue
            with connection(path,readonly=True) as asset:
                companions[item['symbol']]={table:asset.execute(f'SELECT max(rowid) FROM {table}').fetchone()[0]
                    for table in ('model_input_checks','model_implementation_reviews','score_history_reconstructions','score_records','tracking_accounts','tracking_executions','tracking_events','tracking_inputs','score_effect_archives')
                    if (not failure_basis or table != 'model_input_checks')
                    and asset.execute("SELECT 1 FROM sqlite_master WHERE name=?",(table,)).fetchone()}
                if failure_basis:
                    companions[item['symbol']]['schema'] = _failure_schema(asset)
            # Identical row counts in two model DBs are not the same input state.
            companions[item['symbol']]['database_path'] = str(path.resolve())
            with connection(path, readonly=True) as asset:
                if asset.execute("SELECT 1 FROM sqlite_master WHERE name='model_activation'").fetchone():
                    activation = asset.execute("SELECT id FROM model_activation ORDER BY rowid DESC LIMIT 1").fetchone()
                    companions[item['symbol']]['activation_id'] = activation[0] if activation else None
        state['observation_models']=companions
    if not failure_basis:
        state['runs'] = tuple(conn.execute("SELECT rowid,status FROM runs WHERE mode NOT LIKE 'quality_%' ORDER BY rowid DESC LIMIT 1").fetchone() or ())
    return digest(state)


def _failure_schema(conn):
    # Diagnostic/progress tables are created by the failing inspection itself.
    # Business schema repairs, unlike these journals, must release the wait.
    return digest([tuple(row) for row in conn.execute(
        "SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name")
        if not row[0].startswith(('diagnostic_', 'inspection_', 'quality_', 'sqlite_'))])


def _problem_extent(value):
    """Count explicitly identified failed dates/rows; numeric drift stays evidence."""
    if isinstance(value, dict):
        return sum(len(item) if isinstance(item, list) and key in {'missing_dates', 'missing_rows', 'changed_dates', 'changed_sessions'}
                   else _problem_extent(item) for key, item in value.items())
    if isinstance(value, list):
        return len(value) + sum(_problem_extent(item) for item in value)
    return 0


def deep_followup(conn, deep, *, include_pending=False, as_of=None):
    """Close execution gaps only with same-model/target evaluated follow-up evidence.

    The original deep report stays partial. Data faults may remain actionable
    even when all of its planned comparisons have finally executed.
    """
    if not deep or deep['execution_status'] != 'partial':
        return None
    # Summary projections and older reports can omit run_id. The stored end
    # time must still identify exactly one original deep inspection.
    original_sql = """SELECT run_id,json_extract(payload,'$.model_definition_id'),
        json_extract(payload,'$.coverage'),diagnostic_checks(payload),json_extract(payload,'$.version'),snapshot_sha256,
        json_extract(payload,'$.factor_library.execution_status')
        FROM quality_reports WHERE mode='deep' AND finished_at=?"""
    args = [deep['finished_at']]
    if deep.get('run_id'):
        original_sql += ' AND run_id=?'
        args.append(deep['run_id'])
    original = conn.execute(original_sql + ' LIMIT 2', args).fetchall()
    if len(original) != 1 or as_of and datetime.fromisoformat(deep['finished_at']) > as_of:
        return None
    run_id, definition, coverage_json, checks_json, original_version, snapshot_hash, factor_execution = original[0]
    coverage = json.loads(coverage_json) if coverage_json else {}
    if not definition:
        return None
    cutoff = (as_of.isoformat(),) if as_of is not None else ()
    cutoff_filter = ' AND julianday(finished_at)<=julianday(?)' if cutoff else ''
    current = conn.execute("SELECT json_extract(payload,'$.model_definition_id') FROM quality_reports WHERE 1=1"
                           + cutoff_filter + ' ORDER BY rowid DESC LIMIT 1', cutoff).fetchone()
    if not current or current[0] != definition:
        return None
    pending = [c for c in json.loads(checks_json) if c.get('evaluated_in_run', True)
               and c['status'] == 'unknown' and c['rule'] in {'evaluation', 'snapshot_recompute', 'source_reread'}]
    if not pending or factor_execution == 'partial':
        if include_pending and factor_execution == 'partial':
            return {'pending_checks': pending, 'unaccounted_factor_scope': True}
        return None
    from .asset_catalog import DATASETS
    gap = coverage.get('external_planned', 0) - coverage.get('external_checked', 0)
    external_pending = {c['dataset'] for c in pending if c['rule'] == 'source_reread'
                        and c.get('dataset') in {'price:QQQM', 'model', *DATASETS}}
    accounted = 0 <= gap <= len(external_pending)
    receipts, unresolved = [], []
    for check in pending:
        match = conn.execute("""SELECT r.run_id,r.finished_at,json_extract(j.value,'$.status') status,
            json_extract(j.value,'$.comparison_basis') comparison_basis,
            json_extract(j.value,'$.source') source,json_extract(r.payload,'$.version') version,
            json_extract(r.payload,'$.historical_source_followups') historical,
            json_array_length(j.value,'$.actual.changed_dates') changed,
            json_array_length(j.value,'$.actual.missing_dates') missing
            FROM quality_reports r,json_each(diagnostic_checks(r.payload)) j
            WHERE r.finished_at>? AND json_extract(r.payload,'$.model_definition_id')=?
              AND json_extract(j.value,'$.key')=? AND json_extract(j.value,'$.target')=?
              AND json_extract(j.value,'$.evaluated_in_run')=1
              AND coalesce(json_extract(r.payload,'$.execution_status'),'complete')!='failed'
            """ + cutoff_filter + ' ORDER BY r.rowid DESC LIMIT 1',
            (deep['finished_at'], definition, check['key'], check['target'], *cutoff)).fetchone()
        link = (json.loads(match['historical'] or '{}').get(check.get('dataset')) or {}) if match else {}
        historical_bound = (link.get('deep_run_id') == run_id and link.get('deep_snapshot_sha256') == snapshot_hash
                            and link.get('check_key') == check['key'] and link.get('target') == check['target']
                            and link.get('comparison_basis') == check.get('comparison_basis'))
        if (not match or ((link or match['version'] != original_version) and not historical_bound)
                or match['status'] not in {'pass', 'limit', 'action'}
                or check.get('comparison_basis') and match['comparison_basis'] != check['comparison_basis']
                or check.get('source') and match['source'] != check['source']):
            unresolved.append({k: check.get(k) for k in ('key', 'dataset', 'field', 'rule', 'target')})
        else:
            receipt = {'check_key': check['key'], 'run_id': match['run_id'], 'finished_at': match['finished_at']}
            if historical_bound:
                receipt.update(dataset=check['dataset'], target=check['target'], status=match['status'],
                               changed_dates_count=match['changed'], missing_dates_count=match['missing'])
            receipts.append(receipt)
    if not accounted or unresolved:
        return {'pending_checks': unresolved, 'unaccounted_external': max(0, gap-len(external_pending))} if include_pending else None
    return {'deep_run_id': run_id, 'original_execution_status': 'partial', 'resolved_checks': receipts}


def read_quality(conn, now: datetime, *, run_id: str | None = None, summary: bool = False,
                 at_report_time: bool = False) -> dict:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
        return {'status': 'not_run', 'latest': None, 'history': [], 'notifications': []}
    projection = "diagnostic_summary(payload)" if summary else 'payload'
    row = conn.execute(f'SELECT {projection} FROM quality_reports WHERE run_id=?', (run_id,)).fetchone() if run_id else conn.execute(f'SELECT {projection} FROM quality_reports ORDER BY rowid DESC LIMIT 1').fetchone()
    latest = json.loads(row[0]) if row else None
    params: tuple
    cutoff, params = '', ()
    if at_report_time:
        if not latest or datetime.fromisoformat(latest['finished_at']) > now:
            return {'status': 'not_run', 'latest': None, 'history': [], 'notifications': []}
        now = datetime.fromisoformat(latest['finished_at'])
        cutoff, params = ' AND audit_visible(finished_at,?)', (latest['finished_at'],)
    # History only needs metadata. Never decode thirty immutable field reports
    # merely to build links to them, including on the legacy complete API.
    history = [dict(r) for r in conn.execute(f'''SELECT run_id,mode,target,finished_at,
        json_extract(payload,'$.conclusion') conclusion,json_extract(payload,'$.coverage') coverage
        FROM quality_reports WHERE 1=1{cutoff} ORDER BY rowid DESC LIMIT 30''', params)]
    for item in history:
        item['coverage'] = json.loads(item['coverage'])
    # Delivery receipts can arrive after completion. In an archive, include only
    # deliveries belonging to that report, keeping the delivery record distinct.
    outbox_filter = ' WHERE run_id=?' if at_report_time else ''
    notifications = [dict(row) for row in conn.execute(
        f'SELECT * FROM quality_outbox{outbox_filter} ORDER BY rowid DESC LIMIT 30',
        (run_id,) if at_report_time else ())]
    for row in notifications:
        row['receipt'] = json.loads(row['receipt']) if row['receipt'] else None
    stale = latest is None or now - datetime.fromisoformat(latest['finished_at']) > timedelta(hours=26)
    last_by_mode = {}
    for mode in ('light', 'deep'):
        row = conn.execute(f"SELECT finished_at,json_extract(payload,'$.execution_status') execution_status FROM quality_reports WHERE mode=?{cutoff} ORDER BY rowid DESC LIMIT 1", (mode, *params)).fetchone()
        last_by_mode[mode] = dict(row) if row else None
    deep, light = last_by_mode['deep'], last_by_mode['light']
    progress = deep_followup(conn, deep, include_pending=True, as_of=now if at_report_time else None) or {}
    followup = progress if progress.get('resolved_checks') else None
    return {'status': 'overdue' if stale else 'current', 'latest': latest,
            'last_light_at': light['finished_at'] if light else None,
            'last_deep_at': deep['finished_at'] if deep else None,
            'deep_status': 'overdue' if deep is None or now - datetime.fromisoformat(deep['finished_at']) > timedelta(days=8) else 'complete' if followup else deep['execution_status'],
            'deep_followup': followup,
            'deep_pending_checks': progress.get('pending_checks', []),
            'deep_unaccounted_external': progress.get('unaccounted_external', 0),
            'history': history,
            'notifications': notifications}


def prior_verifications(conn, previous, report):
    """Reuse bound positive history for recovery, never label it a new reread."""
    from .daily_health import _dxy_window
    current = {c['key']: c for c in report['checks']}
    receipts = []
    snapshots = {}
    for issue in previous.get('incidents', []):
        for member in issue['checks']:
            if 'verified_endpoint_windows' in (report.get('daily_health') or {}) and _dxy_window(member):
                continue  # Only currently verified endpoint values can resolve an active display window.
            candidate = current.get(member['key'])
            if candidate and (candidate.get('evaluated_in_run', True) or inactive_check(candidate)):
                continue
            row = conn.execute('''SELECT r.run_id,r.finished_at,r.snapshot_sha256,
                json_extract(r.payload,'$.snapshot_path') snapshot_path,j.value check_json
                FROM quality_reports r,json_each(diagnostic_checks(r.payload)) j
                WHERE json_extract(j.value,'$.key')=? AND json_extract(j.value,'$.target')=?
                  AND json_extract(j.value,'$.source')=?
                  AND coalesce(json_extract(j.value,'$.evaluated_in_run'),1)=1
                  AND json_extract(r.payload,'$.execution_status')!='failed'
                ORDER BY r.rowid DESC LIMIT 1''',
                (member['key'], member.get('target'), issue['source'])).fetchone()
            if row and accepted_check(json.loads(row['check_json'])):
                if row['run_id'] not in snapshots:
                    try:
                        path = Path(row['snapshot_path'])
                        if path.is_symlink() or path.name != row['run_id'] + '.json.gz':
                            raise ValueError('invalid snapshot identity')
                        saved = read_snapshot(path, expected_sha256=row['snapshot_sha256'], include_history=False)
                        snapshots[row['run_id']] = saved['checks']
                    except (OSError, EOFError, ValueError, TypeError, KeyError):
                        snapshots[row['run_id']] = []
                if json.loads(row['check_json']) not in snapshots[row['run_id']]:
                    continue
                receipts.append({'check_key': member['key'], 'target': member.get('target'), 'source': issue['source'],
                    'run_id': row['run_id'], 'checked_at': row['finished_at'], 'snapshot_sha256': row['snapshot_sha256']})
    return receipts


@contextmanager
def _published_snapshot(db, snapshot, run_id):
    # A failed SQL transaction must allow the same run to save its failure evidence.
    try:
        yield
    except BaseException:
        with connection(db, readonly=True) as check:
            committed = check.execute('SELECT 1 FROM quality_reports WHERE run_id=?', (run_id,)).fetchone()
        if not committed:
            snapshot.unlink(missing_ok=True)
        raise


def save_report(path, report: dict, writer_id: str, *, capture=None) -> dict:
    keys = [check['key'] for check in report['checks']]
    if len(keys) != len(set(keys)):
        raise ValueError('duplicate inspection check identities')
    rank = {'pass': 0, 'limit': 0, 'wait': 1, 'unknown': 2, 'action': 3}
    prepared = None
    if capture is not None:
        snapshot = Path(report['snapshot_path'])
        if snapshot.resolve().parent != (Path(path).resolve().parent / 'quality-snapshots').resolve() or snapshot.name != writer_id + '.json.gz':
            raise ValueError('snapshot does not match this new audit run')
        # Score inputs are immutable. Publish their content outside the writer lock.
        prepared = prepare_snapshot(snapshot, capture)
    with ExitStack() as published, connection(path) as conn:
        assert_symbol(conn, 'QQQM')
        # SQLite waits only before the transaction. Once begun, do not replay its writes.
        if report.get('historical_source_followups'):
            conn.execute(f'PRAGMA busy_timeout={HISTORICAL_SAVE_WAIT_MS}')
        for attempt in range(4 if report.get('historical_source_followups') else 1):
            try:
                conn.execute('BEGIN IMMEDIATE')
                break
            except sqlite3.OperationalError as exc:
                if (attempt == 3 or not report.get('historical_source_followups')
                        or (getattr(exc, 'sqlite_errorcode', 0) & 255) not in {sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED}):
                    raise
        active = conn.execute('SELECT status FROM runs WHERE id=?', (writer_id,)).fetchone()
        if not active or active[0] != 'running':
            raise ValueError('quality writer lease no longer active')
        # Scope-specific keys distinguish recent windows from full-history checks.
        row = conn.execute('SELECT payload FROM quality_reports ORDER BY rowid DESC LIMIT 1').fetchone()
        previous = json.loads(row[0]) if row else {}
        old = {c['key']: c for c in previous.get('checks', [])}
        events = []
        for check in report['checks']:
            before = old.get(check['key'])
            state = check['status']
            transition = 'new' if not before else 'worsened' if rank[state] > rank[before['status']] else 'persistent'
            if before and state in {'action', 'unknown', 'wait'}:
                if check['issue_id'] != before['issue_id']:
                    transition = 'new'
                elif _problem_extent(check.get('actual')) > _problem_extent(before.get('actual')):
                    transition = 'worsened'
            if not check.get('evaluated_in_run', True):
                transition = 'persistent'
            if before and before['status'] in {'action', 'unknown', 'wait'} and state == 'pass' and check.get('evaluated_in_run', True):
                transition = 'recovered'
            check['lifecycle'] = transition
            check['previous_run_id'] = previous.get('run_id') if before else None
            if (state in {'action', 'unknown'} and transition in {'new', 'worsened'}) or transition == 'recovered':
                event = {'check': check, 'transition': transition, 'previous_run_id': check['previous_run_id']}
                event_id = digest([report['run_id'], check['key'], transition])
                events.append(event)
                conn.execute('INSERT INTO quality_events VALUES (?,?,?,?,?)',
                             (event_id, report['run_id'], check['key'], transition, json.dumps(event, ensure_ascii=False)))
        if capture is not None:
            # Freeze after lifecycle enrichment under the same writer transaction.
            # Carried checks keep their original last-evaluated evidence as well.
            capture = {**capture, 'checks': report['checks']}
            report['snapshot_sha256'] = write_snapshot(snapshot, capture, prepared=prepared)
            published.enter_context(_published_snapshot(path, snapshot, writer_id))
            if report.get('daily_health') is not None:
                report['daily_health']['snapshot_sha256'] = report['snapshot_sha256']
        # Missing checks are explicitly carried as unverified rather than silently recovered.
        present = {c['key'] for c in report['checks']}
        report['unrechecked'] = [c for key, c in old.items() if key not in present and c['status'] != 'pass']
        report['events'] = events
        from .daily_health import daily_events
        summary = report.get('daily_health')
        if summary is not None:
            # Older reports remain immutable. Only their actionable incidents form
            # the migration baseline; historical unknowns never become a backlog.
            previous_daily = previous.get('daily_health')
            if previous_daily is None:
                accepted = conn.execute("SELECT r.payload FROM quality_reports r JOIN quality_outbox o ON o.run_id=r.run_id WHERE o.status='accepted' ORDER BY r.rowid DESC LIMIT 1").fetchone()
                if accepted:
                    from .daily_health import build_daily_health
                    accepted_report = json.loads(accepted[0])
                    previous_daily = accepted_report.get('daily_health') or build_daily_health(True, accepted_report)
            receipts = prior_verifications(conn, previous_daily or {}, report)
            if receipts:
                summary['verification_receipts'] = receipts
                summary['verified_keys'] = sorted(set(summary['verified_keys']) | {r['check_key'] for r in receipts})
            summary['events'] = daily_events(previous_daily or {}, summary)
            for event in summary['events']:
                key = event['incident']['id']
                conn.execute('INSERT INTO quality_events VALUES (?,?,?,?,?)',
                             (digest(['daily', report['run_id'], key, event['transition']]), report['run_id'],
                              'daily:' + key, event['transition'], json.dumps(event, ensure_ascii=False)))
        conn.execute('INSERT INTO quality_reports VALUES (?,?,?,?,?,?)',
                     (report['run_id'], report['mode'], report['target'], report['finished_at'], report['snapshot_sha256'],
                      encode(conn, json.dumps(report, ensure_ascii=False, allow_nan=False))))
        if report.get('brk_ai_receipts'):
            conn.executemany('INSERT INTO quality_brk_ai_input_verdicts VALUES (?,?,?,?,?,?)', (
                (report['run_id'], item['session'], item['record_id'], report['finished_at'], item['status'], item['reason'])
                for item in report['brk_ai_receipts'] if item.get('record_id')))
        notify_events = summary.get('events', []) if summary is not None else events
        if notify_events:
            conn.execute("INSERT INTO quality_outbox(id,run_id,status,next_at) VALUES (?,?,'pending',?)",
                         (digest(['quality', report['run_id']]), report['run_id'], report['finished_at']))
        conn.execute("UPDATE runs SET status=?,finished_at=?,revision=?,attempts=1 WHERE id=?",
                     ('failed' if report['execution_status'] == 'failed' else 'complete', report['finished_at'], report['snapshot_sha256'], writer_id))
        if report.get('source_checkpoint_recovery'):
            conn.execute('UPDATE runs SET started_at=? WHERE id=?',(report['started_at'],writer_id))
    return report
