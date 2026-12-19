"""Durable fault episodes independent of market days and presentation wording."""
import json
import re
import sqlite3
from datetime import datetime, timedelta

from .notification_store import state
from .pipeline import digest
from .storage import connection

SCHEMA = '''
CREATE TABLE IF NOT EXISTS quality_episodes(id TEXT PRIMARY KEY,market TEXT,status TEXT,payload TEXT);
CREATE TABLE IF NOT EXISTS quality_agent_runs(id TEXT PRIMARY KEY,status TEXT,payload TEXT);
CREATE TABLE IF NOT EXISTS quality_agent_actions(id TEXT PRIMARY KEY,status TEXT,payload TEXT);
CREATE TABLE IF NOT EXISTS quality_agent_events(run_id TEXT,seq INTEGER,payload TEXT,PRIMARY KEY(run_id,seq));
'''
TERMINAL = {'recovered', 'needs_user', 'exhausted'}


def ensure(primary):
    with state(primary) as conn:
        conn.executescript(SCHEMA)


def _neutral(value):
    if isinstance(value, dict):
        return {k: _neutral(v) for k, v in value.items() if k not in {
            'id', 'key', 'record_id', 'report_id', 'target', 'expected', 'observed_at',
            'finished_at', 'checked_at', 'attempts', 'raw_sha256', 'raw_bytes', 'evidence_id'}}
    if isinstance(value, list):
        return sorted((_neutral(v) for v in value), key=digest)
    if isinstance(value, str):
        return re.sub(r'\d{4}-\d{2}-\d{2}(?:T[^ ;]+)?', '<日期>', value)
    return value


def observe(primary, evidence, now):
    """A new report/date is an observation, not another fault or another budget."""
    ensure(primary)
    found = []
    attempts = evidence.get('attempts', [])
    report_times = {}
    def fault_time(item):
        if item.get('last_fault_checked_at'):
            return item['last_fault_checked_at']
        report_id = item.get('report_id')
        if report_id not in report_times:
            try:
                with connection(primary, readonly=True) as business:
                    row = business.execute('SELECT finished_at FROM quality_reports WHERE run_id=?', (report_id,)).fetchone()
                report_times[report_id] = row[0] if row else None
            except (OSError, sqlite3.Error):
                report_times[report_id] = None
        return report_times[report_id] or item.get('last_seen')
    checked = evidence.get('checked_at') if evidence.get('report_id') else None
    try:
        if not checked or datetime.fromisoformat(checked).tzinfo is None or datetime.fromisoformat(checked) > now:
            checked = None
    except (ValueError, TypeError):
        checked = None
    with state(primary) as conn:
        from .alert_policy import policy_for, root_for
        projection = {c.get('key'): g for g in evidence.get('issue_groups') or [] for c in g.get('checks', [])}
        for issue in evidence.get('incidents', []):
            checks = issue.get('checks') or [{'dataset': d, 'rule': issue.get('category'), 'field': 'collection'}
                for d in issue.get('datasets') or [issue.get('source', 'inspection')]]
            for check in checks:
                semantic = [issue.get('source'), check.get('dataset'), check.get('rule'), check.get('field')]
                identity = digest(['quality-episode-v1', semantic])
                owner = conn.execute('SELECT market,payload FROM quality_episodes WHERE id=?', (identity,)).fetchone()
                if owner and (owner['market'] != evidence['market'] or json.loads(owner['payload']).get('market') != evidence['market']):
                    identity = digest(['quality-episode-v2', evidence['market'], semantic])
                row = conn.execute('SELECT payload FROM quality_episodes WHERE id=?', (identity,)).fetchone()
                previous = json.loads(row[0]) if row else {}
                if (previous.get('status') == 'recovered' and checked and previous.get('recovery_checked_at')
                        and datetime.fromisoformat(checked) <= datetime.fromisoformat(previous['recovery_checked_at'])):
                    continue  # A late old packet cannot create another fault generation.
                while previous.get('status') == 'recovered':
                    identity = digest([identity, previous['generation'] + 1])
                    row = conn.execute('SELECT payload FROM quality_episodes WHERE id=?', (identity,)).fetchone()
                    previous = json.loads(row[0]) if row else {'generation': previous['generation'] + 1}
                prior_checked = fault_time(previous) if previous.get('last_seen') else None
                if checked and prior_checked and datetime.fromisoformat(checked) < datetime.fromisoformat(prior_checked):
                    found.append(previous)
                    continue
                relevant = [a for a in attempts if a['dataset'] == check.get('dataset')
                            and (not a.get('target') or a['target'] == check.get('target'))]
                token = digest(_neutral({'check': check, 'source': issue.get('source'),
                    'assets': issue.get('assets'), 'attempts': relevant, 'category': issue.get('category')}))
                item = {**previous, 'id': identity, 'semantic': semantic, 'generation': previous.get('generation', 0),
                    'market': evidence['market'], 'status': previous.get('status', 'new'),
                    'first_seen': previous.get('first_seen', now.isoformat()), 'last_seen': now.isoformat(),
                    'last_fault_checked_at': checked or now.isoformat(),
                    'session': evidence['session'], 'target': check.get('target'), 'incident_id': issue['id'], 'check_key': check.get('key'),
                    'dataset': check.get('dataset'), 'report_id': evidence.get('report_id'), 'token': token,
                    'assets': issue.get('assets', []), 'material_change': token != previous.get('diagnosed_token'),
                    'previous_sessions': sorted(set(previous.get('previous_sessions', [])) | {evidence['session']})}
                group = projection.get(check.get('key'))
                if group:
                    item.update(alert=policy_for(group), root_cause=root_for(group))
                if item['status'] not in TERMINAL and item.get('budget_started_at') and now >= datetime.fromisoformat(item['budget_started_at']) + timedelta(minutes=60):
                    item['status'] = 'exhausted'
                save_episode(conn, item)
                found.append(item)
        if evidence.get('ready'):
            for row in conn.execute("SELECT payload FROM quality_episodes WHERE market=? AND (status!='recovered' OR json_extract(payload,'$.recovery_checked_at') IS NULL)", (evidence['market'],)).fetchall():
                item = json.loads(row[0])
                # A cached earlier report or another session cannot resolve a newer fault.
                checked = evidence.get('checked_at')
                if (not evidence.get('report_id') or not checked
                        or evidence['session'] < item['session']
                        or datetime.fromisoformat(checked) < datetime.fromisoformat(fault_time(item))):
                    continue
                if item['status'] == 'recovered':
                    # Correct legacy cancellation summaries only after a fresh check,
                    # retaining the original recovery observation for audit.
                    item['initial_recovery'] = {k: item.get(k) for k in ('recovered_at', 'recovery_report_id')}
                item.update(status='recovered', recovered_at=item.get('recovered_at') or now.isoformat(),
                    recovery_report_id=evidence['report_id'], recovery_checked_at=checked,
                    recovery_session=evidence['session'])
                save_episode(conn, item)
            for row in conn.execute('SELECT id FROM quality_agent_runs').fetchall():
                close_recovered_run(conn, row['id'], now)
    return found


def close_recovered_run(conn, run_id, now):
    """Verified episode evidence outranks cancellation; never infer LLM causality."""
    row = conn.execute('SELECT payload FROM quality_agent_runs WHERE id=?', (run_id,)).fetchone()
    if not row:
        return None
    run = json.loads(row[0])
    ids = run.get('episode_ids', [])
    if not ids:
        return None
    episodes = []
    for identity in ids:
        row = conn.execute('SELECT payload FROM quality_episodes WHERE id=?', (identity,)).fetchone()
        item = json.loads(row[0]) if row else {}
        if (item.get('status') != 'recovered' or not item.get('recovery_report_id')
                or item.get('market') != run.get('market')
                or item.get('recovery_session', '') < run.get('session', '')
                or not item.get('recovery_checked_at') or not run.get('started_at')
                or datetime.fromisoformat(item['recovery_checked_at']) < datetime.fromisoformat(run['started_at'])):
            return None
        episodes.append(item)
    reports = sorted({e['recovery_report_id'] for e in episodes})
    actions = []
    for row in conn.execute("SELECT id,payload FROM quality_agent_actions WHERE status='finished'"):
        action = json.loads(row['payload'])
        receipt = action.get('receipt', {})
        if (action.get('run_id') == run_id and action.get('episode_id') in ids
                and action.get('command', {}).get('action') == 'repair'
                and receipt.get('state') == 'finished' and receipt.get('outcome') == 'verified'
                and receipt.get('report_id') in reports):
            actions.append(row['id'])
    method = 'llm_requested_repair' if actions else 'routine_verification'
    summary = ('LLM 发起的受控补取已通过程序复核，本轮问题均已恢复。' if actions else
               '本轮问题已由常规采集或检查确认恢复；未将其记为 LLM 修复成功。')
    recovery = {'method': method, 'action_ids': sorted(actions), 'report_ids': reports,
                'checked_at': max(e['recovery_checked_at'] for e in episodes)}
    if run.get('recovery') != recovery or run.get('status') != 'recovered':
        if run.get('status') and run['status'] != 'recovered':
            run['prior_outcome'] = {k: run[k] for k in ('status', 'summary', 'finished_at') if k in run}
        run.update(status='recovered', summary=summary, recovery=recovery, recovered_at=now.isoformat())
        conn.execute('UPDATE quality_agent_runs SET status=?,payload=? WHERE id=?',
                     ('recovered', json.dumps(run, ensure_ascii=False), run_id))
    return run


def save_episode(conn, item):
    conn.execute('INSERT INTO quality_episodes VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status,payload=excluded.payload',
        (item['id'], item['market'], item['status'], json.dumps(item, ensure_ascii=False)))


def read_episodes(primary):
    try:
        with state(primary, readonly=True) as conn:
            return [json.loads(r[0]) for r in conn.execute('SELECT payload FROM quality_episodes ORDER BY rowid DESC LIMIT 200')]
    except Exception:
        return []  # Projection only; mutation paths never suppress storage failures.


def annotate(groups, episodes):
    """Add persisted identity/status without replacing the factual group projection."""
    from copy import deepcopy

    from .quality_group_projection import merge_suggestions
    groups = deepcopy(groups)
    # Annotations are a replaceable projection, never an append-only event log.
    # The factual base is retained so recovery also removes obsolete warnings.
    for group in groups:
        base = group.pop('_agent_base', None)
        if base is not None:
            for key in ('handling', 'processing_details', 'handling_gap'):
                group.pop(key, None)
            group.update(base)
        for key in ('episode_ids', 'agent_states', 'first_seen', 'unchanged', 'agent_summary', 'agent_notes'):
            group.pop(key, None)
    proposals = [p for item in episodes for p in item.get('merges', [])]
    groups = merge_suggestions(groups, proposals)
    for group in groups:
        group['_agent_base'] = deepcopy({k: group[k] for k in
            ('handling', 'processing_details', 'handling_gap') if k in group})
        keys = {c.get('key') for c in group.get('checks', [])}
        members = [e for e in episodes if e.get('check_key') in keys and (e.get('target') or e.get('session')) in
                   {c.get('target') for c in group.get('checks', [])} and e['status'] != 'recovered']
        group['episode_ids'] = sorted(e['id'] for e in members)
        group['stable_id'] = digest(['stable-display', group['source'], group['kind'], sorted(group['datasets'])])
        if members:
            group['first_seen'] = min(e['first_seen'] for e in members)
            group['agent_states'] = sorted({e['status'] for e in members})
            group['unchanged'] = all(not e.get('material_change') and len(e.get('previous_sessions', [])) > 1 for e in members)
            if any(e['status'] == 'running' for e in members):
                group['handling_gap'] = '正在自主排查和修复，结果更新到本页。'
            elif any(e['status'] in {'exhausted', 'needs_user'} for e in members):
                reasons = list(dict.fromkeys(e.get('investigation_summary') or '停止原因未留存' for e in members
                    if e['status'] in {'exhausted', 'needs_user'}))
                summary = '自动排查未完成：' + '；'.join(reasons)
                group['agent_notes'] = [{'id': digest(['agent-stop', summary]), 'summary': summary, 'details': []}]
                group['handling_gap'] = '自动排查未完成。'
                if not any(e.get('last_action') for e in members):
                    group['handling_gap'] += ' 本项未执行自动修复。'
            for item in members:
                group.setdefault('processing_details', []).extend(item.get('investigation_details', []))
                if item.get('finding', {}).get('uncertainty'):
                    group.setdefault('handling', []).append('尚未确认：' + item['finding']['uncertainty'])
                if item.get('finding', {}).get('human_action'):
                    group.setdefault('handling', []).append('后续建议：' + item['finding']['human_action'])
                if item.get('last_action'):
                    group.setdefault('handling', []).append('修复结果：' + item['last_action'].get('message', '结果待核验'))
                if item.get('finding'):
                    group.setdefault('handling', []).append('LLM诊断：' + item['finding']['summary'])
        for field in ('handling', 'processing_details'):
            if field in group:
                group[field] = list(dict.fromkeys(group[field]))
    from .alert_policy import decorate
    return decorate(groups)


def record_result(primary, episodes, result, now):
    covered = set(result.get('evidence_ids', [])) | {f.get('incident_id') for f in result.get('findings', [])}
    with state(primary) as conn:
        for old in episodes:
            if old['incident_id'] not in covered:
                continue
            row = conn.execute('SELECT payload FROM quality_episodes WHERE id=?', (old['id'],)).fetchone()
            item = json.loads(row[0])
            item.update(diagnosed_token=old['token'], material_change=False, finding={'summary': result['summary']},
                        last_result=result, diagnosed_at=now.isoformat(), status='waiting')
            save_episode(conn, item)


def reconcile_actions(primary, now):
    """Collect durable worker receipts even after a market brief has been sent."""
    from .notification_repair import repair_receipt
    with state(primary) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_agent_actions'").fetchone():
            return
        for row in conn.execute("SELECT id,payload FROM quality_agent_actions WHERE status IN ('queued','running')").fetchall():
            receipt = repair_receipt(primary, row['id'])
            if not receipt:
                continue
            payload = json.loads(row['payload'])
            payload.update(receipt=receipt, checked_at=now.isoformat())
            conn.execute('UPDATE quality_agent_actions SET status=?,payload=? WHERE id=?',
                (receipt['state'], json.dumps(payload, ensure_ascii=False), row['id']))
            if receipt['state'] not in {'queued', 'running'}:
                for episode in conn.execute('SELECT payload FROM quality_episodes WHERE id=?', (payload['episode_id'],)).fetchall():
                    item = json.loads(episode[0])
                    item['last_action'] = receipt
                    save_episode(conn, item)


def reconcile_publications(primary, now):
    from pathlib import Path
    with state(primary) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_agent_runs'").fetchone():
            return
        for row in conn.execute('SELECT id,payload FROM quality_agent_runs').fetchall():
            item = json.loads(row['payload'])
            if (item.get('publication') or {}).get('status') != 'queued':
                continue
            receipt = Path(primary).parent/'local-artifacts/quality-agent'/row['id']/'release-receipt.json'
            if not receipt.exists():
                continue
            outcome = json.loads(receipt.read_text())
            item['publication'] = outcome
            conn.execute('UPDATE quality_agent_runs SET payload=? WHERE id=?', (json.dumps(item, ensure_ascii=False), row['id']))
            for episode in conn.execute('SELECT payload FROM quality_episodes').fetchall():
                value = json.loads(episode[0])
                if value.get('run_id') != row['id']:
                    continue
                value['publication'] = outcome
                if value['status'] != 'recovered' and outcome['status'] != 'verified':
                    value['status'] = 'needs_user'
                save_episode(conn, value)
