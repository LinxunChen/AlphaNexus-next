"""Validated automated command spool and source budgets shared with scheduling."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .notification_store import state, state_path
from .pipeline import digest
from .storage import connection


def _scheduled_count(primary, key, target):
    from .notification_store import model_routes
    path = primary
    if key.startswith('model:') and key != 'model:QQQM':
        path = model_routes(primary).get(key.split(':')[1])
    if path is None or not Path(path).exists():
        return 0
    with connection(path, readonly=True) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if key == 'price:QQQM':
            return conn.execute("SELECT count(*) FROM runs WHERE target=? AND mode='scheduled' AND NOT(status='deferred' AND attempts=0)", (target,)).fetchone()[0]
        if key == 'model:QQQM':
            from .refresh_policy import MISSING_PRICE_BATCH
            return conn.execute("SELECT count(*) FROM runs WHERE target=? AND mode='score-scheduled' AND reason IS NOT ?",
                                (target, MISSING_PRICE_BATCH)).fetchone()[0]
        if key.startswith('model:'):
            if key == 'model:BRK-B' and 'score_attempts' in tables:
                # Older workers charged local Yahoo cooldowns as failed runs.
                return conn.execute("""SELECT count(*) FROM runs r WHERE r.target=? AND r.mode LIKE '%-scheduled'
                    AND NOT(r.status='deferred' AND r.attempts=0) AND NOT EXISTS (
                      SELECT 1 FROM score_attempts a WHERE a.target=r.target AND a.attempted_at=r.finished_at
                      AND json_extract(a.payload,'$.source_failure.network_attempted')=0
                      AND json_extract(a.payload,'$.source_failure.classification')='source_cooldown'
                    )""", (target,)).fetchone()[0]
            count = conn.execute("SELECT count(*) FROM runs WHERE target=? AND (mode='score-scheduled' OR mode LIKE '%-scheduled') AND NOT(status='deferred' AND attempts=0)", (target,)).fetchone()[0]
            if 'dividend_brief_captures' in tables:
                rows = conn.execute('SELECT slot FROM dividend_brief_captures WHERE target=?', (target,))
                # Only the two explicitly reserved late 159209 slots use their
                # own allowance. Earlier claims still count towards the six.
                from .dividend_brief_schedule import late_index_slots
                dedicated = {s.isoformat() for s in late_index_slots(target)} if key == 'model:159209' else set()
                count += sum(row[0] not in dedicated for row in rows)
            return count
        if 'dashboard_runs' in tables:
            return conn.execute("SELECT count(*) FROM dashboard_runs d JOIN runs r ON r.id=d.run_id WHERE d.key=? AND d.target=? AND r.mode='dashboard_scheduled' AND NOT(r.status='deferred' AND r.attempts=0)", (key, target)).fetchone()[0]
    return 0


def shared_budget_available(primary, key, target, *, reserve=False, now=None):
    if not state_path(primary).exists():
        return True
    with state(primary) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if reserve and key == 'model:159209':
            from .dividend_brief_schedule import RESERVE_CLOSE_START, waiting_for_index
            if waiting_for_index(primary, target, now or datetime.now(UTC)):
                if target >= RESERVE_CLOSE_START or source_budget_remaining(conn, primary, key, target) <= 1:
                    return False
        return source_budget_in_transaction(conn, primary, key, target, reserve=reserve)


def source_budget_remaining(conn, primary, key, target):
    baseline = _scheduled_count(primary, key, target)
    identity = digest([key, target])
    row = conn.execute('SELECT used FROM source_budget WHERE id=?', (identity,)).fetchone() if conn is not None else None
    used = row[0] if row else 0
    maximum = 6 if key.startswith('model:') and key != 'model:QQQM' else 5
    return maximum - baseline - used


def source_budget_in_transaction(conn, primary, key, target, *, reserve):
    """The deadline scheduler claims its slot and source budget in one transaction."""
    if source_budget_remaining(conn, primary, key, target) <= 0:
        return False
    if reserve:
        identity = digest([key, target])
        conn.execute('INSERT INTO source_budget VALUES (?,1) ON CONFLICT(id) DO UPDATE SET used=used+1', (identity,))
    return True


def enqueue_repair(primary, batch, diagnosis, now):
    from .quality_commands import _directory, _lock, _read, _write

    evidence = batch['evidence']
    incident = next((i for i in evidence['incidents'] if i['id'] == diagnosis['incident_id']), None)
    keys = incident.get('repair_keys', []) if incident and diagnosis['action'] == 'repair' else []
    if diagnosis['action'] == 'repair' and not keys:
        raise ValueError('no allowed repair')
    identity = digest(['automatic-quality', batch['id'], batch['rounds']])
    path = _directory(primary) / ('auto-' + identity + '.json')
    key_targets = {key: next((c.get('target') for c in (incident or {}).get('checks', []) if c.get('dataset') == key), None) or batch['session']
                   for key in keys}
    command = {'id': identity, 'action': diagnosis['action'], 'keys': keys, 'state': 'queued', 'attempts': 0,
               'created_at': now.isoformat(), 'next_at': now.isoformat(), 'message': '等待受控自动复核',
               'incident_id': diagnosis['incident_id'], 'requested_report_id': evidence['report_id'],
               'automation': {'batch_id': batch['id'], 'round': batch['rounds'], 'session': batch['session'],
                              'market': batch['market'], 'deadline': min(datetime.fromisoformat(batch['deadline']),
                                  datetime.fromisoformat(batch['diagnosis_started_at']) + timedelta(minutes=30)).isoformat(),
                              'key_targets': key_targets}}
    with _lock(primary):
        old = _read(path)
        if not old:
            _write(path, command)
        else:
            command = old
    return command


def repair_receipt(primary, identity):
    from .quality_commands import _directory, _read
    return _read(_directory(primary) / ('auto-' + identity + '.json'))


def validate_command(primary, command, now):
    """Called at consumption, not merely when the LLM suggestion was enqueued."""
    from .market_clock import timing
    auto = command['automation']
    if now >= datetime.fromisoformat(auto['deadline']) or timing(now, auto['market'])['expected_session'] != auto['session']:
        raise ValueError('automated repair expired')
    if auto.get('agent_run_id'):
        with state(primary, readonly=True) as conn:
            run = conn.execute('SELECT status FROM quality_agent_runs WHERE id=?', (auto['agent_run_id'],)).fetchone()
            if not run or run['status'] not in {'running', 'waiting'}:
                raise ValueError('investigation no longer owns this repair')
        with connection(primary, readonly=True) as conn:
            row = conn.execute('SELECT run_id,payload FROM quality_reports ORDER BY rowid DESC LIMIT 1').fetchone()
            report = json.loads(row['payload']) if row else {}
            issue = next((i for i in report.get('daily_health', {}).get('incidents', []) if i['id'] == command['incident_id']), None)
            if (not row or row['run_id'] != command['requested_report_id'] or command['action'] not in {'repair', 'check'}
                    or command['action'] == 'repair' and (not issue or issue.get('scope') != 'today' or not set(command['keys']) <= set(issue.get('repair_keys', [])))):
                raise ValueError('current repair evidence changed')
        return True
    with state(primary, readonly=True) as conn:
        row = conn.execute('SELECT payload FROM batches WHERE id=?', (auto['batch_id'],)).fetchone()
        batch = json.loads(row[0]) if row else {}
    if batch.get('phase') not in {'diagnosing', 'repairing'} or batch.get('rounds') != auto['round']:
        raise ValueError('batch no longer owns this repair')
    with connection(primary, readonly=True) as conn:
        row = conn.execute('SELECT run_id,payload FROM quality_reports ORDER BY rowid DESC LIMIT 1').fetchone()
        if not row or row['run_id'] != command['requested_report_id']:
            raise ValueError('report changed before repair')
        if command['action'] == 'repair':
            report = json.loads(row['payload'])
            issue = next((i for i in report['daily_health']['incidents'] if i['id'] == command['incident_id']), None)
            if not issue or issue['scope'] != 'today' or not set(command['keys']) <= set(issue['repair_keys']):
                raise ValueError('repair outside current incident')
    return True


def enqueue_agent_repair(primary, evidence, args, now):
    """Agent ownership lasts beyond the brief deadline, never beyond its fault budget."""
    from .quality_commands import _directory, _lock, _read, _write
    incident = next((i for i in evidence['incidents'] if i['id'] == args['incident_id']), None)
    action = args.get('action', 'repair')
    if action not in {'repair', 'check'} or not incident:
        raise ValueError('unknown current recovery request')
    keys = incident.get('repair_keys', []) if action == 'repair' else []
    if action == 'repair' and not keys:
        raise ValueError('no safely repairable input')
    with state(primary, readonly=True) as conn:
        episodes = [json.loads(r[0]) for r in conn.execute("SELECT payload FROM quality_episodes WHERE market=? AND status='running'", (evidence['market'],))]
    owners = [e for e in episodes if e.get('incident_id') == incident['id'] and e.get('session') == evidence['session']]
    if not owners:
        raise ValueError('investigation no longer owns this issue')
    owner = owners[0]
    deadline = datetime.fromisoformat(owner['budget_started_at']) + timedelta(minutes=60)
    if now >= deadline:
        raise ValueError('investigation budget expired')
    identity = digest(['agent-repair', owner['run_id'], incident['id'], action, evidence['report_id']])
    command = {'id': identity, 'action': action, 'keys': keys, 'state': 'queued', 'attempts': 0,
        'created_at': now.isoformat(), 'next_at': now.isoformat(), 'incident_id': incident['id'],
        'requested_report_id': evidence['report_id'], 'message': '自主调查已请求受控恢复',
        'automation': {'agent_run_id': owner['run_id'], 'session': evidence['session'], 'market': evidence['market'],
            'deadline': deadline.isoformat(), 'key_targets': {k: next((c.get('target') for c in incident.get('checks', [])
                if c.get('dataset') == k), None) or evidence['session'] for k in keys}}}
    path = _directory(primary)/('auto-'+identity+'.json')
    with _lock(primary):
        old = _read(path)
        if not old:
            _write(path, command)
        command = old or command
    with state(primary) as conn:
        conn.execute('INSERT OR IGNORE INTO quality_agent_actions VALUES(?,?,?)',
            (identity, command['state'], json.dumps({'episode_id': owner['id'], 'run_id': owner['run_id'], 'command': command}, ensure_ascii=False)))
    return command
