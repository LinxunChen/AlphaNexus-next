"""Evidence and append-only receipts for weekly partial reviews and failure diagnoses."""

import hashlib
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

from .runtime import weekly_due
from .storage import assert_symbol, connection
from .weekly_review import _capture, _read_bound_snapshot, _writer_matches, review_status
from .weekly_review_archive import review_folder

TRIGGERS = {'scheduled', 'manual', 'controlled'}
LABELS = {'partial': '部分审阅', 'diagnostic': '故障诊断'}


def _failed_capture(db, report, writer):
    # A failure snapshot contains an incident and carried checks, not source data.
    if (not writer or writer['status'] != 'failed' or writer['mode'] != 'quality_deep'
            or writer['revision'] != report['snapshot_sha256']
            or any(writer[k] != report[k] for k in ('target', 'started_at', 'finished_at'))):
        raise ValueError('失败运行与报告不匹配')
    capture = _read_bound_snapshot(db, report)
    from .factor_weekly import verify_capture
    verify_capture(report, capture)
    if not report.get('failure') or any(capture.get(k) != report[k] for k in ('run_id', 'version', 'failure', 'checks')):
        raise ValueError('失败快照与报告内容不一致')


def _evidence(db, root, at, *, project=None):
    due = weekly_due(at)
    week = due.date().isoformat()
    with connection(db, readonly=True) as conn:
        assert_symbol(conn, 'QQQM')
        row = None
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quality_reports'").fetchone():
            row = conn.execute("""SELECT run_id,payload FROM quality_reports WHERE mode='deep'
                AND julianday(json_extract(payload,'$.started_at')) >= julianday(?)
                AND julianday(json_extract(payload,'$.finished_at')) <= julianday(?)
                ORDER BY rowid DESC LIMIT 1""", (due.isoformat(), at.isoformat())).fetchone()
        report = json.loads(row['payload']) if row else None
        writer = conn.execute('SELECT * FROM runs WHERE id=?', (row['run_id'],)).fetchone() if row else None

    evidence = {'week': week, 'kind': 'diagnostic', 'execution_status': 'no_finished_report',
                'run_id': None, 'snapshot_sha256': None, 'coverage': {},
                'reason': '截至审阅时点，本周没有已结束的深检报告'}
    if report:
        if (row is None or row['run_id'] != report['run_id'] or report['mode'] != 'deep'
                or not due <= datetime.fromisoformat(report['started_at']) <= datetime.fromisoformat(report['finished_at']) <= at):
            raise ValueError('深检运行、目标周或时间不匹配')
        status = report['execution_status']
        from .factor_weekly_supplement import read as supplement
        linked = supplement(db,report,at)
        if linked and linked['factor_library']['execution_status'] == 'partial':
            if not _writer_matches(writer,report):
                raise ValueError('旧深检运行不符')
            _capture(db,{**report,**linked})
            evidence.update(kind='partial',execution_status='partial',reason='原深检另行补做的三层核验尚有缺口',
                            original_execution_status=status,
                            **{k:report[k] for k in ('run_id','target','snapshot_sha256','version','started_at','finished_at')},
                            coverage={k:report['coverage'][k] for k in ('evaluated','planned','external_checked','external_planned')},
                            **linked)
            return _package(root,evidence,report)
        if linked:
            report = {**report,**linked}
        if status == 'failed':
            _failed_capture(db, report, writer)
            # A failed inspection certifies no business-data coverage.
            evidence['reason'] = report['failure'].get('classification') or '深检执行失败'
        elif status == 'partial' or (status == 'complete' and project and not project['complete']):
            if not _writer_matches(writer, report):
                raise ValueError('部分运行与报告不匹配')
            _capture(db, report)
            evidence.update(kind='partial', reason='全项目核验尚有缺口' if status == 'complete' else '本周深检部分完成')
        else:
            raise ValueError('完整深检使用原有 record/verify 入口')
        evidence.update({k: report[k] for k in ('run_id', 'target', 'snapshot_sha256', 'version',
                                                'started_at', 'finished_at', 'execution_status')})
        if evidence['kind'] == 'partial':
            evidence['coverage'] = {k: report['coverage'][k] for k in
                                    ('evaluated', 'planned', 'external_checked', 'external_planned')}
        else:
            evidence['failure'] = report['failure']
        if report.get('factor_library'):
            evidence['factor_library'] = report['factor_library']
        if report.get('factor_supplement'):
            evidence['factor_supplement'] = report['factor_supplement']
    else:
        from .factor_weekly import missing_report_scope
        if scope := missing_report_scope(at):
            evidence['factor_library'] = scope
    return _package(root, evidence, report)


def _package(root, evidence, report=None):
    week = evidence['week']
    key = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    folder = review_folder(root.resolve(), 'deliveries')
    stem = f'{week}-{key}'
    return {'evidence': evidence, 'report': report, 'review_path': str(folder / (stem + '.md')),
            'receipt_path': str(folder / (stem + '.json'))}


def _observation(db, root, at, reason):
    """Retain what the reader observed without adopting an unverified snapshot."""
    due = weekly_due(at)
    with connection(db, readonly=True) as conn:
        assert_symbol(conn, 'QQQM')
        rows = conn.execute("""SELECT id,mode,status,started_at,finished_at,revision,target FROM runs
            WHERE mode='quality_deep' AND julianday(started_at) BETWEEN julianday(?) AND julianday(?)
            ORDER BY started_at,id""", (due.isoformat(), at.isoformat())).fetchall()
        observed = []
        has_reports = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quality_reports'").fetchone()
        for row in rows:
            item = dict(row)
            if item['finished_at'] and datetime.fromisoformat(item['finished_at']) > at:
                item.update(status='unfinished_at_cutoff', finished_at=None, revision=None)
            elif has_reports and item['finished_at']:
                payload = conn.execute('SELECT CAST(payload AS BLOB) FROM quality_reports WHERE run_id=?',
                                       (row['id'],)).fetchone()
                if payload:
                    item['stored_report_sha256'] = hashlib.sha256(payload[0]).hexdigest()
            observed.append(item)
    evidence = {'week': due.date().isoformat(), 'kind': 'diagnostic', 'execution_status': 'evidence_unavailable',
                'reason': reason, 'run_id': None, 'snapshot_sha256': None, 'coverage': {},
                'observed_runs': observed, 'verification_scope': 'observation_only'}
    from .factor_weekly import missing_report_scope
    if scope := missing_report_scope(at):
        evidence['factor_library'] = scope
    return _package(root, evidence)


def delivery_evidence(db, root, now, *, project=None):
    status = review_status(db, root, now)
    if status['state'] == 'reviewed' or status['state'] == 'ready' and (not project or project['complete']):
        raise ValueError(f"完整审阅使用现有入口：{status['state']}")
    if status['state'] == 'evidence_gap' or status.get('reason') == '本周程序深检仍在运行':
        package = _observation(db, root, now, status['reason'])
    else:
        try:
            package = _evidence(db, root, now, project=project)
        except (ValueError, OSError, KeyError, TypeError, EOFError) as exc:
            package = _observation(db, root, now, f'原始证据核验失败：{exc}')
    if project:
        from .weekly_project import verify
        verify(root, project, package['evidence'], now)
        package = _package(root, {**package['evidence'], 'project': project}, package.get('report'))
    result = {**package.pop('evidence'), **package}
    receipt = Path(result['receipt_path'])
    result['delivery'] = verify_delivery(db, root, now, receipt) if receipt.exists() else None
    return result


def _check_body(package, raw):
    body = raw.decode('utf-8')
    required = [package['week'], LABELS[package['kind']]]
    if package.get('project'):
        required.append(package['project']['sha256'])
    if package['run_id']:
        required.extend((package['run_id'], package['snapshot_sha256']))
    if len(body.strip()) < 40 or any(token not in body for token in required):
        raise ValueError('正文须标明周次、审阅类型和本次运行及快照')
    if package.get('factor_library'):
        from .factor_weekly import validate_body
        validate_body(body, package['factor_library'])
    if proof := package.get('factor_supplement'):
        if proof['run_id'] not in body or proof['sha256'] not in body:
            raise ValueError('部分报告须标明独立因子补检运行 ID 和回执指纹')
    return hashlib.sha256(raw).hexdigest()


def record_delivery(db, root, now, review_file, trigger, *, expected_run_id=None, request_summary=False, project=None):
    """Publish an independent delivery. An existing valid delivery wins on retry."""
    if trigger not in TRIGGERS:
        raise ValueError('缺少有效触发方式')
    package = delivery_evidence(db, root, now, project=project)
    if expected_run_id is not None and expected_run_id != package['run_id']:
        raise ValueError('指定运行与本周待交付证据不匹配')
    review_file = Path(review_file).absolute()
    if str(review_file) != package['review_path'] or review_file.is_symlink():
        raise ValueError('正文必须位于本周证据指定的 deliveries 路径')
    receipt = Path(package['receipt_path'])
    if package['delivery']:
        return package['delivery']
    evidence = {k: v for k, v in package.items() if k not in ('review_path', 'receipt_path', 'report', 'delivery')}
    saved = {'schema': 'weekly-limited-delivery-v1', 'trigger': trigger, 'delivered_at': now.isoformat(),
             'evidence': evidence, 'review_sha256': _check_body(evidence, review_file.read_bytes())}
    if request_summary and trigger in ('scheduled', 'manual'):
        saved['summary_push_requested'] = str(db.resolve())
    with tempfile.NamedTemporaryFile('w', dir=receipt.parent, prefix='.delivery-', delete=False) as temp:
        name = Path(temp.name)
        try:
            json.dump(saved, temp, ensure_ascii=False, indent=2)
            temp.flush()
            os.fsync(temp.fileno())
            try:
                os.link(name, receipt)
            except FileExistsError:
                pass
        finally:
            name.unlink(missing_ok=True)
    return verify_delivery(db, root, now, receipt)


def verify_delivery(db, root, now, receipt_file):
    """Verify the original evidence at delivery time even after a later complete review."""
    receipt = Path(receipt_file).absolute()
    folder = review_folder(root.resolve(), 'deliveries')
    if receipt.parent != folder or receipt.suffix != '.json' or receipt.is_symlink():
        raise ValueError('无效的独立周报交付回执路径')
    saved = json.loads(receipt.read_text())
    at = datetime.fromisoformat(saved['delivered_at'])
    if at > now or saved['schema'] != 'weekly-limited-delivery-v1' or saved['trigger'] not in TRIGGERS:
        raise ValueError('交付时间、回执或触发方式无效')
    evidence = saved['evidence']
    project = evidence.get('project')
    if project:
        from .weekly_project import verify
        verify(root, project, evidence, at)
    if evidence.get('verification_scope') == 'observation_only':
        # A later repair, receipt or completed writer may change what is on disk.
        # Verify the persisted observation fingerprint, not an enduring source claim.
        if (evidence['week'] != weekly_due(at).date().isoformat() or evidence['kind'] != 'diagnostic'
                or evidence['run_id'] is not None or evidence['snapshot_sha256'] is not None or evidence['coverage']
                or evidence['execution_status'] != 'evidence_unavailable'):
            raise ValueError('不可用证据的交付只能记录运行诊断')
        package = _package(root, evidence)
    else:
        package = _evidence(db, root, at, project=project)
        if project:
            package = _package(root, {**package['evidence'], 'project': project})
    if str(receipt) != package['receipt_path'] or package['evidence'] != evidence:
        raise ValueError('交付回执与实际运行证据不匹配')
    body = Path(package['review_path'])
    if body.is_symlink() or _check_body(evidence, body.read_bytes()) != saved['review_sha256']:
        raise ValueError('独立周报正文哈希不匹配')
    return {'state': 'delivery_verified', 'kind': evidence['kind'], 'week': evidence['week'],
            'verification_scope': evidence.get('verification_scope', 'original_evidence'),
            'run_id': evidence['run_id'], 'trigger': saved['trigger'], 'delivered_at': saved['delivered_at'],
            'review_path': str(body), 'receipt_path': str(receipt)}
