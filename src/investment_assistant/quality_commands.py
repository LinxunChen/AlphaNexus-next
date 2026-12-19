"""Durable explicit inspection/repair commands. HTTP queues; the existing worker writes SQLite."""

import fcntl
import json
import os
import sqlite3
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from .pipeline import digest
from .storage import connection

LIFETIME = timedelta(minutes=30)
COOLDOWN = timedelta(seconds=60)


def check_feedback(daily, report_id):
    if report_id and daily.get('run_id') == report_id:
        if daily.get('data_status') == 'issues' or daily.get('status') == 'issues':
            return 'issues_remain', '检查完成，仍有数据问题需要关注'
        inspection = daily.get('inspection', {})
        if inspection.get('daily') == 'complete':
            if items := inspection.get('open_items'):
                return 'not_verified', f'检查已完成，仍有 {len(items)} 项待核验，详见最近核验。'
            if daily.get('status') == 'normal':
                return 'verified', '检查完成，已核验范围正常'
    return 'not_verified', '检查已结束，暂时无法确认本次数据状态'


def _directory(db):
    return Path(str(db) + '.quality-commands')


def _read(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _write(path, value):
    temporary = path.with_suffix('.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _lock(db):
    directory = _directory(db)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _attempt_path(path, command):
    # Each claim gets its own inode. A later worker owning a different command
    # (or retrying this one) cannot provide liveness for the former claim.
    identity = digest([command['id'], command['attempts']])
    return path.parent / ('.attempt-' + identity + '.lock')


def _owned(path, command):
    if command.get('state') != 'running' or not command.get('started_at') or not command.get('attempts'):
        return False
    try:
        with _attempt_path(path, command).open('rb') as attempt:
            try:
                fcntl.flock(attempt, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    return False


def _expired(path, command, now):
    return (command.get('state') in {'queued', 'running'}
            and now - datetime.fromisoformat(command['created_at']) >= LIFETIME
            and not _owned(path, command))


def command_status(db, now):
    values = []
    for file in _directory(db).glob('*.json'):
        value = _read(file)
        if not value.get('id'):
            continue
        if _expired(file, value, now):
            # The worker publishes the terminal record before releasing the lease.
            # If the read raced completion, return that published result immediately.
            value = _read(file)
            if not value.get('id'):
                continue
            if _expired(file, value, now):
                value = {**value, 'state': 'interrupted', 'message': '请求已超时，结果未确认；可重新检查'}
        if (value.get('state') == 'finished' and value.get('action') == 'check' and not value.get('automation')
                and value.get('report_id') and value.get('outcome') in {'issues_remain','verified'}):
            # Older workers inferred a current problem from any stored incident.
            # Already-open clients may still use their original JS and message.
            value = {**value,'outcome':'report_ready','message':'本次检查报告已生成'}
        values.append(value)
    heartbeat = _read(Path(str(db) + '.display-refresh') / 'worker.json')
    from .worker_liveness import worker_online
    online = worker_online(db, now, legacy_checked_at=heartbeat.get('checked_at'))
    return {'requests': sorted(values, key=lambda v: v['created_at'], reverse=True)[:30], 'worker_online': online}


def enqueue_command(db, payload, now):
    action = payload.get('action')
    keys = []
    if action in {'check', 'deep'} and set(payload) == {'action'}:
        pass
    elif action == 'repair' and set(payload) == {'action', 'incident_id', 'run_id'}:
        with connection(db, readonly=True) as conn:
            row = conn.execute('SELECT run_id,payload FROM quality_reports ORDER BY rowid DESC LIMIT 1').fetchone() if conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone() else None
            report = json.loads(row['payload']) if row else {}
        if report.get('run_id') != payload['run_id']:
            raise ValueError('report changed; inspect again')
        incident = next((i for i in report.get('daily_health', {}).get('incidents', []) if i['id'] == payload['incident_id']), None)
        if not incident or not incident['repair_keys'] or incident['scope'] != 'today':
            raise ValueError('no safely repairable current incident')
        keys = incident['repair_keys']
    else:
        raise ValueError('invalid inspection command')
    key = digest([action, payload.get('incident_id'), keys])
    path = _directory(db) / (key + '.json')
    with _lock(db):
        previous = _read(path)
        active = previous.get('state') in {'queued', 'running'} and not _expired(path, previous, now)
        recent = previous.get('finished_at') and now-datetime.fromisoformat(previous['finished_at']) < COOLDOWN
        if not (active or recent):
            if previous.get('state') == 'running' and previous.get('started_at') and previous.get('attempts'):
                _attempt_path(path, previous).unlink(missing_ok=True)
            value = {'id': uuid.uuid4().hex, 'action': action, 'keys': keys, 'state': 'queued', 'attempts': 0,
                     'created_at': now.isoformat(), 'next_at': now.isoformat(), 'message': '等待后台处理',
                     'incident_id': payload.get('incident_id'), 'requested_report_id': payload.get('run_id')}
            _write(path, value)
    return command_status(db, now)


def process_commands(db, source_factory, price_source, model_source, admission, now, *, pause=None):
    """One bounded command per wake. No tracking advance or historical rebuild is reachable."""
    import time

    from .daily_scoring import update_score
    from .dashboard_store import update_dashboard
    from .pipeline import collect
    from .quality import run_quality

    directory = _directory(db)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.worker.lock').open('a') as worker, ExitStack() as claim:
        try:
            fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'busy'}
        with _lock(db):
            selected = None
            for path in sorted(directory.glob('*.json')):
                value = _read(path)
                if value.get('state') not in {'queued', 'running'}:
                    continue
                if value.get('state') == 'running' and value.get('started_at') and value.get('attempts'):
                    # Holding the command worker lock proves an earlier claim is over.
                    _attempt_path(path, value).unlink(missing_ok=True)
                if now-datetime.fromisoformat(value['created_at']) >= LIFETIME or value.get('attempts', 0) >= 3:
                    _write(path, {**value, 'state': 'interrupted', 'finished_at': now.isoformat(), 'message': '有限重试已结束，请查看检查报告'})
                    continue
                if now < datetime.fromisoformat(value['next_at']):
                    continue
                command = {**value, 'state': 'running', 'attempts': value['attempts']+1,
                           'started_at': now.isoformat(), 'message': '正在检查' if value['action'] != 'repair' else '正在定向补取并复核'}
                marker = _attempt_path(path, command)
                attempt = claim.enter_context(marker.open('ab'))
                try:
                    fcntl.flock(attempt, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return {'status': 'busy'}
                claim.callback(marker.unlink, missing_ok=True)
                _write(path, command)
                selected = path
                break
        if selected is None:
            return {'status': 'idle'}
        started = time.monotonic()
        def clock():
            return now + timedelta(seconds=time.monotonic()-started)
        sources = []
        reread_keys = []
        try:
            if command.get('automation'):
                from .notification_repair import validate_command
                validate_command(db, command, clock())
            if command['action'] == 'repair':
                for key in command['keys']:
                    if key.startswith('model:'):
                        from .observation_schedule import closed_session
                        closed = closed_session(db, key.split(':', 1)[1], clock())
                        if closed:
                            sources.append(dict(key=key, target=closed, status='window_closed', run_id=None))
                            continue
                    if command.get('automation'):
                        from .notification_repair import shared_budget_available, validate_command
                        validate_command(db, command, clock())
                        if not shared_budget_available(db, key, command['automation']['key_targets'][key], reserve=True):
                            raise ValueError('shared source budget exhausted')
                    if key == 'price:QQQM':
                        result = collect(db, price_source, clock(), scheduled=False, pause=pause or time.sleep)
                    elif key.startswith('model:') and key != 'model:QQQM':
                        from .observation_models import inputs_for_active_model as inputs_for
                        from .observation_models import registered_symbols
                        from .x0599_runtime import update_observation
                        symbol = key.split(':', 1)[1]
                        if symbol not in registered_symbols(Path(db)):
                            raise ValueError('repair model is not registered')
                        source=source_factory()
                        result=update_observation(db, inputs_for(Path(db), secrets_file=getattr(source,'secrets_file',None), symbol=symbol, fresh=True),
                                                  clock(), scheduled=False, clock=clock, advance=False,symbol=symbol)
                    elif key == 'model:QQQM':
                        result = update_score(db, model_source, clock(), admission, scheduled=False, clock=clock)
                    else:
                        result = update_dashboard(db, source_factory(), clock(), keys=[key], scheduled=False,
                                                  pause=pause or time.sleep)['results'][key]
                    reread_keys.append(key)
                    sources.append({'key': key, 'status': result['status'], 'run_id': result.get('run_id')})
                # Price changes can affect the current score. Append a current
                # recomputation only; update_score never advances accounts.
                if 'price:QQQM' in command['keys'] and 'model:QQQM' not in command['keys'] and model_source is not None and not command.get('automation'):
                    update_score(db, model_source, clock(), admission, scheduled=False, clock=clock)
            report = run_quality(db, clock(), mode='deep' if command['action'] == 'deep' or (not command.get('automation') and any(k in {'model:563020','model:518850','model:BRK-B'} for k in reread_keys)) else 'light',
                                 source=source_factory(), price_source=price_source, model_source=model_source, clock=clock,
                                 reread_keys=reread_keys if command['action'] == 'repair' else None,
                                 resume_rereads=command['action'] == 'deep')
            if report.get('status') == 'busy':
                raise RuntimeError('writer busy')
            if report.get('execution_status') == 'failed':
                raise RuntimeError('inspection incomplete')
            summary = report['daily_health']
            if command['action'] == 'check' and not command.get('automation'):
                # The report records raw findings. The current overview already
                # verifies their dispositions when the browser reloads this ID.
                outcome, message = 'report_ready', '本次检查报告已生成'
            else:
                unresolved = summary['status'] != 'normal' or bool(summary['incidents'])
                waiting_source = False
                if command['action'] == 'repair':
                    unresolved = (summary['status'] == 'unchecked' or any(
                        i['id'] == command['incident_id'] or set(i.get('datasets', [])) & set(command['keys'])
                        or set(i.get('repair_keys', [])) & set(command['keys']) for i in summary['incidents']))
                    waiting_source = any(w['dataset'] in command['keys'] or (w['dataset'] == 'model' and 'model:QQQM' in command['keys']) for w in summary['waiting'])
                outcome = 'issues_remain' if unresolved else 'waiting_source' if waiting_source else 'verified'
                message = {'issues_remain': '检查完成，问题仍未恢复',
                           'waiting_source': '检查完成，来源按发布节奏等待；原始日期尚未追上',
                           'verified': '检查完成，已核验范围正常'}[outcome]
                if outcome == 'verified' and any(s['status'] == 'window_closed' for s in sources):
                    outcome, message = 'not_verified', '本期评分已截止，未重新采集，保留原核验结果'
            final = {**command, 'state': 'finished', 'finished_at': clock().isoformat(), 'sources': sources,
                     'report_id': report['run_id'], 'outcome': outcome,'message':message}
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, sqlite3.Error):
            retry = not command.get('automation') and command['attempts'] < 3 and clock()-datetime.fromisoformat(command['created_at']) < LIFETIME
            final = {**command, 'state': 'queued' if retry else 'interrupted', 'sources': sources,
                     'next_at': (clock()+timedelta(seconds=60*command['attempts'])).isoformat(),
                     'message': '检查未完成，等待有限重试' if retry else '检查未完成，有限重试已结束'}
            if not retry:
                final['finished_at'] = clock().isoformat()
                if command.get('automation'):
                    final.update(outcome='not_verified', message='自动动作未完成或证据/预算已失效，未确认恢复')
        with _lock(db):
            if _read(selected).get('id') == command['id']:
                _write(selected, final)
        return {'status': final['state'], 'request': final}
