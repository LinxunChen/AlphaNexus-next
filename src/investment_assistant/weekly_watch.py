"""The existing worker checks weekly coverage and delivery without joining the business writer."""
import fcntl
import json
import logging
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import weekly_cases, weekly_project, weekly_runtime
from .artifact_store import sha, write_json
from .notification_receipts import receipt_view
from .notification_store import state
from .pipeline import digest
from .runtime import weekly_due
from .storage import connection
from .weekly_review_archive import receipt_path, review_folder

ERRORS = (OSError, EOFError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError)


def begin(db, root, now):
    week = weekly_due(now).date().isoformat()
    active = weekly_runtime.binding(db)
    path = weekly_project.directory(root) / week / 'started.json'
    if not path.exists():
        write_json(path, dict(week=week, started_at=now.isoformat(), runtime=active))
    launch(db, now)
    return json.loads(path.read_bytes())


def _summary(conn, saved, receipt, now):
    limited = 'evidence' in saved
    source = saved.get('evidence', saved)
    key = receipt.stem if limited else saved['snapshot_sha256']
    kind = source['kind'] if limited else 'complete'
    message = 'weekly-review:' + digest([source['week'], kind, key, saved['review_sha256']])
    row = conn.execute('SELECT * FROM messages WHERE id=?', (message,)).fetchone()
    registered = datetime.fromisoformat(saved['delivered_at' if limited else 'reviewed_at'])
    status = 'not_queued'
    if row:
        payload = json.loads(row['payload'])
        if (payload['render_sha256'] != digest([payload['title'], payload['content']])
                or payload['review_sha256'] != saved['review_sha256'] or payload['receipt_id'] != key
                or payload['week'] != source['week'] or payload['primary'] != saved['summary_push_requested']):
            raise ValueError('摘要与周报不匹配')
        view = receipt_view(row['status'], json.loads(row['receipt'] or '{}'), row['attempts'], as_of=now)
        if view['acceptance'] == 'accepted' and view['channel_status'] != 'failed':
            return dict(state='accepted', message_id=message, **view)
        status = 'failed' if view['channel_status'] == 'failed' else row['status']
        if status in ('invalid', 'expired') or status == 'failed' and row['attempts'] >= 3:
            return dict(state='failed', message_id=message, status=status)
    return dict(state='overdue' if now-registered >= timedelta(minutes=15) else 'processing',
                message_id=message, status=status)


def inspect(db, root, now, *, due=None):
    """Read only. Never infer a start from schedule settings or delivery from a cron exit."""
    due = due or weekly_due(now)
    week = due.date().isoformat()
    result = dict(week=week, review='not_due', delivery='not_due', summaries=[], supplements=[], errors=[])
    home = weekly_project.directory(root) / week
    try:
        started = json.loads((home / 'started.json').read_bytes())
        if (started['week'] != week or not due <= datetime.fromisoformat(started['started_at']) <= now
                or started['runtime']['database'] != str(db.resolve())):
            raise ValueError('启动记录不符')
        result['review'] = 'started'
    except FileNotFoundError:
        if now >= due + timedelta(hours=3, minutes=30):
            result['review'] = 'missing'
    except ERRORS:
        result['review'] = 'evidence_gap'
    receipts = [receipt_path(root.resolve(), week), *review_folder(root.resolve(), 'deliveries').glob(week + '-*.json')]
    for path in receipts:
        if not path.exists():
            continue
        try:
            saved = json.loads(path.read_bytes())
            if saved.get('trigger') != 'scheduled' or saved.get('summary_push_requested') != str(db.resolve()):
                continue
            if path.is_symlink() or saved.get('evidence', saved)['week'] != week:
                raise ValueError('交付回执不符')
            import hashlib

            from .weekly_review_archive import read_body, review_path
            body = path.with_suffix('.md') if 'evidence' in saved else review_path(root.resolve(), saved['review_path'])
            if body.is_symlink() or hashlib.sha256(read_body(root, body)).hexdigest() != saved['review_sha256']:
                raise ValueError('交付正文不符')
            source = saved.get('evidence', saved)
            score_issues = {}
            if ref := source.get('project'):
                at = datetime.fromisoformat(saved.get('delivered_at') or saved['reviewed_at'])
                project = weekly_project.verify(root, ref, source, at)
                score_issues = {r['id'][5:]: r['status'] for r in project['rows']
                                if r['id'].startswith('page/') and r['status'] != 'passed'}
            original = sha(path)
            for extra in (home / 'supplements').glob(original + '*.json'):
                entry = json.loads(extra.read_bytes())
                if (extra.is_symlink() or entry.pop('sha256') != digest(entry) or entry['receipt_sha256'] != original
                        or entry['original_run'] != source['run_id'] or entry['snapshot'] != source['snapshot_sha256']):
                    raise ValueError('补检回执不符')
                result['supplements'].append(str(extra))
            # Recheck the cryptographic evidence once per receipt, then monitor the actual message.
            verification = home / ('verified-' + original + '.json')
            if not verification.exists():
                if 'evidence' in saved:
                    from .weekly_review_delivery import verify_delivery
                    verify_delivery(db, root, now, path)
                else:
                    from .weekly_review import verify_publication
                    if verify_publication(db, root, datetime.fromisoformat(saved['reviewed_at']))['state'] != 'verified':
                        raise ValueError('完整交付回读失败')
            with state(db, readonly=True) as conn:
                summary = _summary(conn, saved, path, now)
            result['summaries'].append({**summary, 'receipt': str(path), 'receipt_sha256': original,
                                        'score_issues': score_issues,
                                        'verified_complete': ('evidence' not in saved
                                            and saved.get('mode') == 'report-review-only'
                                            and (week < weekly_project.FIRST_WEEK or bool(ref and ref['complete']))),
                                        'execution_status': source.get('execution_status'), 'run_id': source['run_id']})
            if result['delivery'] != 'complete':
                result['delivery'] = source.get('kind', 'complete')
        except ERRORS as exc:
            result['errors'].append(dict(receipt=path.name, reason=type(exc).__name__))
    if not result['summaries'] and now >= due + timedelta(hours=4, minutes=30):
        result['delivery'] = 'evidence_gap' if result['errors'] else 'missing'
    elif result['review'] == 'started' and not result['summaries']:
        result['delivery'] = 'processing'
    return result


def problems(result):
    messages = []
    if result['review'] in ('missing', 'evidence_gap'):
        messages.append('未核实周审启动')
    if result['delivery'] == 'missing':
        messages.append('周报超时未登记')
    if result['errors'] or result['delivery'] == 'evidence_gap':
        messages.append('周报正文或回执无法核验')
    if result['delivery'] == 'diagnostic':
        messages.append('深检故障，已交付诊断')
    for item in result['summaries']:
        if item['state'] in ('failed', 'overdue'):
            messages.append('摘要发送失败' if item['state'] == 'failed' else '摘要登记满 15 分钟仍未确认受理')
    return sorted(set(messages))


def record(db, result, now):
    issues = problems(result)
    week = result['week']
    with state(db) as conn:
        conn.execute('BEGIN IMMEDIATE')
        old = next((c for c in weekly_cases.current(conn) if c['origin'] == 'watch' and c['target'] == week), None)
        if not issues and (not old or result['delivery'] not in ('complete', 'partial')
                           or any(s['state'] != 'accepted' for s in result['summaries'])):
            return
        weekly_cases.update(conn, dict(origin='watch', key='weekly', asset='周报交付', target=week, version='1',
            stage='investigating' if issues else 'recovered', severity='P1' if issues else 'P2',
            summary=week + ' ' + ('，'.join(issues) or '周报和摘要已核实'),
            owner='后台或周审任务，待按回执定位', evidence=issues or [s['message_id'] for s in result['summaries']],
            action='请在 Codex 查看本周巡检记录。受理不明时不会重复推送。', recheck='原周次的启动、交付与服务回执'), now)


def research_supplement(root, saved, receipt, folder, now):
    source = saved['evidence']
    ref = source.get('project')
    path = folder / (sha(receipt) + '-research.json')
    if not ref or ref['complete'] or path.exists():
        return
    value = weekly_project.verify(root, ref, source, datetime.fromisoformat(saved['delivered_at']))
    if not any(row['id'] == 'research' and row['status'] == 'unchecked' for row in value['rows']):
        return
    release = value['frozen']['scope']['runtime']['release']
    work = weekly_project.work(root, source['week'], release)
    research = weekly_project.research_evidence(work, release)
    if (not research.get('complete') or not value.get('research_manifest')
            or value['research_manifest'] != research['manifest']):
        return
    extra = dict(receipt=str(receipt), receipt_sha256=sha(receipt), original_run=source['run_id'],
                 snapshot=source['snapshot_sha256'], target=source['target'], at=now.isoformat(),
                 project_sha256=ref['sha256'], research=research,
                 conclusion='原冻结研究清单已补查，逐项异常和缺证保留。原周报及业务结论不变。')
    write_json(path, {**extra, 'sha256': digest(extra)})


def followup(db, root, receipt, now):
    """Append a separately verifiable result. Never promote the original limited review."""
    from .quality_store import deep_followup
    from .weekly_review import _evidence_package, _read_report
    from .weekly_review_delivery import verify_delivery

    saved = json.loads(receipt.read_bytes())
    evidence = saved['evidence']
    if evidence['kind'] != 'partial' or not evidence.get('run_id'):
        return
    folder = weekly_project.directory(root) / evidence['week'] / 'supplements'
    research_supplement(root, saved, receipt, folder, now)
    path = folder / (sha(receipt) + '.json')
    if path.exists() or evidence['execution_status'] != 'partial':
        return
    with connection(db, readonly=True) as conn:
        original = _read_report(conn, evidence['run_id'])
        if any(original.get(k) != evidence[k] for k in ('run_id', 'target', 'snapshot_sha256', 'version')):
            raise ValueError('补检与原始目标不符')
        closure = deep_followup(conn, original, as_of=now)
        if not closure:
            return
        package = _evidence_package(conn, db, original, now, closure)
    verify_delivery(db, root, now, receipt)
    resolved = {c['check_key'] for c in closure['resolved_checks']}
    findings = [dict(key=c['key'], target=c['target'], status=c['status'], dataset=c['dataset'])
                for r in package['followup_reports'] for c in r['checks'] if c['key'] in resolved]
    value = dict(receipt=str(receipt), receipt_sha256=sha(receipt), original_run=evidence['run_id'],
                 snapshot=evidence['snapshot_sha256'], target=evidence['target'], at=now.isoformat(),
                 coverage=package['combined_coverage'], chain=package['evidence_chain'], findings=findings,
                 conclusion='原目标缺少的检查已有补检证据，原周报保留。业务恢复另按评分和账户核验。')
    write_json(path, {**value, 'sha256': digest(value)})
    if any(c['status'] == 'action' for c in findings):
        with state(db) as conn:
            weekly_cases.update(conn, dict(origin='supplement', key=receipt.stem, asset='深检补查',
                target=evidence['target'], version=evidence['version'], severity='P1', stage='investigating',
                owner='待定位', summary='同目标补检发现需处理异常。', evidence=str(path),
                action='请查看周报补检结论和影响范围。', recheck='核实同一目标的评分和账户'), now)


def observe_deep(db, folder, due, now):
    from .weekly_review import _capture, _writer_matches
    with connection(db, readonly=True) as conn:
        row = conn.execute('''SELECT run_id FROM quality_reports WHERE mode='deep'
                              AND julianday(finished_at) BETWEEN julianday(?) AND julianday(?)
                              ORDER BY rowid DESC LIMIT 1''', (due.isoformat(), now.isoformat())).fetchone()
        if not row:
            return
        path = folder / ('observed-' + digest(row[0]) + '.json')
        if path.is_file():
            return
        from .weekly_review import _read_report
        report = _read_report(conn, row[0])
        writer = conn.execute('SELECT * FROM runs WHERE id=?', (row[0],)).fetchone()
        if not _writer_matches(writer, report):
            return
    _capture(db, report)
    audit = {}
    if any(c['rule'] == 'current_score' and c['status'] == 'action' for c in report['checks']):
        from .weekly_notification_audit import _score_alerts
        audit['current_web_scores'] = _score_alerts(db, now)
    with state(db) as conn:
        conn.execute('BEGIN IMMEDIATE')
        models = json.loads((folder / 'scope.json').read_bytes())['scope']['models']
        weekly_cases.observe_report(conn, dict(report, weekly_models={k:v['version'] for k,v in models.items()}), now, audit)
    write_json(path, dict(run_id=report['run_id'], snapshot_sha256=report['snapshot_sha256']))


def run(db, root, now):
    due = weekly_due(now)
    base = weekly_project.directory(root)
    cursor = base / 'worker.json'
    prior = json.loads(cursor.read_bytes()) if cursor.exists() else {}
    first = datetime.fromisoformat(weekly_project.first_week(db) + 'T10:30:00+08:00')
    start = max(first, datetime.fromisoformat(prior['due']) if prior else first)
    if start > due:
        raise ValueError('监督游标超过本周')
    while start <= due:
        result = inspect(db, root, now, due=start)
        record(db, result, now)
        for item in result['summaries']:
            write_json(base / result['week'] / ('verified-' + item['receipt_sha256'] + '.json'),
                       dict(checked_at=now.isoformat(), receipt=item['receipt']))
            path = Path(item['receipt'])
            if path.parent.name == 'deliveries':
                followup(db, root, path, now)
        start += timedelta(weeks=1)
    write_json(cursor, dict(due=due.isoformat(), checked_at=now.isoformat(), last=result))
    weekly_cases.refresh(db, now)
    if result['delivery'] == 'complete' and not problems(result):
        return
    active = weekly_runtime.binding(db)
    if active['root'] != str(weekly_runtime.ROOT):
        raise ValueError('后台版本已变更')
    folder = weekly_project.work(root, result['week'], active['release'])
    weekly_project.freeze(db, folder, active, now)
    observe_deep(db, folder, due, now)
    path = folder / 'research.json'
    if not path.is_file() or not json.loads(path.read_bytes()).get('complete'):
        from .weekly_research import run as research
        research(db.resolve().parents[1], folder, active['release'], now)
    pending = {item['run_id'] for item in result['summaries'] if item['execution_status'] == 'partial'
               and not (folder.parent / 'supplements' / (item['receipt_sha256'] + '.json')).exists()}
    if result['delivery'] == 'partial' and pending:
        from .weekly_inspection import plan
        request = plan(db, now)
        if (request.get('mode') == 'light' and request['decision'] == 'inspect'
                and request['base_run_id'] in pending):
            # Keep supervision responsive. The CLI repeats target, writer and budget checks at claim.
            with (folder / 'followup.lock').open('a') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                subprocess.Popen([sys.executable, '-B', 'scripts/run_qqqm.py', 'weekly-inspect', '--db', str(db),
                                  '--followup-only'], pass_fds=(lock.fileno(),), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL)


def launch(db, now):
    if not weekly_project.required(db, weekly_due(now).date().isoformat()):
        return
    folder = weekly_project.directory(Path(db).resolve().parent / 'codex-quality-reviews')
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / 'monitor.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        subprocess.Popen([sys.executable, '-B', '-m', __name__, str(Path(db).resolve()), str(lock.fileno())],
                         cwd=weekly_runtime.ROOT, pass_fds=(lock.fileno(),), stdin=subprocess.DEVNULL,
                         env=dict(os.environ, PYTHONPATH=str(weekly_runtime.ROOT / 'src')))


if __name__ == '__main__':
    primary = Path(sys.argv[1])
    os.nice(15)
    with os.fdopen(int(sys.argv[2]), 'a'):
        try:
            run(primary, primary.parent / 'codex-quality-reviews', datetime.now(UTC))
        except ERRORS as exc:
            logging.getLogger(__name__).warning('项目周检监督异常 (%s)', type(exc).__name__)
            record(primary, dict(week=weekly_due(datetime.now(UTC)).date().isoformat(), review='unknown',
                   delivery='evidence_gap', errors=[type(exc).__name__], summaries=[]), datetime.now(UTC))
