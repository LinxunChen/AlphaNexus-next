"""Read-only weekly audit eligibility; receipts live outside the business database."""

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .quality_snapshot_archive import read_snapshot
from .runtime import deep_baseline_status, weekly_due
from .storage import assert_symbol, connection
from .weekly_review_archive import (
    archive_marker,
    archive_old_reviews,
    read_body,
    receipt_path,
    review_folder,
    review_path,
    verify_retention,
)


def _writer_matches(writer, report):
    return bool(writer and writer['status'] == 'complete' and report['mode'] in {'light', 'deep'}
                and writer['mode'] == 'quality_' + report['mode'] and writer['revision'] == report['snapshot_sha256']
                and writer['finished_at'] == report['finished_at'] and writer['started_at'] == report['started_at']
                and writer['target'] == report['target'])


def _read_bound_snapshot(db, report):
    snapshot = Path(report['snapshot_path'])
    if snapshot.parent.resolve(strict=True) != (db.resolve().parent / 'quality-snapshots').resolve():
        raise ValueError('snapshot outside independent runtime')
    return read_snapshot(snapshot, expected_sha256=report['snapshot_sha256'], include_history=False)


def _capture_base(db, report):
    captured = _read_bound_snapshot(db, report)
    if captured['version'] != report['version'] or captured['as_of'] != report['target_at']:
        raise ValueError('snapshot version or target mismatch')
    # Preserve every row, even when two model inputs share a display key.
    # A selected follow-up key must still be unambiguous below.
    checks = report['checks']
    if not checks or checks != captured['checks']:
        raise ValueError('snapshot check coverage mismatch')
    coverage = report['coverage']
    if len(captured.get('external', {})) != coverage['external_checked'] or coverage['planned'] != len(checks) or coverage['evaluated'] <= 0 or coverage['evaluated'] != sum(c.get('evaluated_in_run', True) for c in captured['checks']):
        raise ValueError('deep coverage incomplete')
    if 'source_rereads' in report:
        from .quality_rereads import receipt_payloads, validate_receipts
        if (captured.get('source_rereads') != report['source_rereads']
                or captured.get('source_reread_context') != report['source_reread_context']
                or captured.get('source_round_id') != report['source_round_id']):
            raise ValueError('source receipts do not match snapshot')
        validate_receipts(receipt_payloads(captured), report['source_rereads'], report['source_reread_context'],
                          report['run_id'], report['started_at'], report['finished_at'])
    return captured


def _capture(db, report):
    captured = _capture_base(db, report)
    if proof := report.get('factor_supplement'):
        from .factor_weekly_supplement import read
        original = {k:v for k,v in report.items() if k not in ('factor_library','factor_supplement')}
        verified = read(db,original,datetime.fromisoformat(proof['finished_at']),expected=proof)
        if ('factor_library' in captured or 'factor_library_summary' in captured
                or verified['factor_library'] != report['factor_library']):
            raise ValueError('原深检与后续因子补检绑定不符')
    else:
        from .factor_weekly import verify_capture
        verify_capture(report, captured)
    return captured


def _read_report(conn, run_id):
    row = conn.execute('SELECT payload FROM quality_reports WHERE run_id=?', (run_id,)).fetchone()
    return json.loads(row[0]) if row else {}


def _evidence_package(conn, db, report, now, closure):
    from .pipeline import digest

    original = _capture(db, report)
    if (report.get('factor_library') or {}).get('execution_status', 'complete') != 'complete':
        raise ValueError('因子库未检项不能用普通来源补检结清')
    coverage = report['coverage']
    planned = coverage['external_planned']
    if planned <= 0:
        raise ValueError('深度巡检缺少外部覆盖计划')
    if not closure:
        if report['execution_status'] != 'complete' or coverage['external_checked'] != planned:
            raise ValueError('深度巡检覆盖不足')
        return {}
    if closure['deep_run_id'] != report['run_id'] or report['execution_status'] != 'partial':
        raise ValueError('补检未绑定原深度巡检')
    pending = [c for c in original['checks'] if c.get('evaluated_in_run', True)
               and c['status'] == 'unknown' and c['rule'] in {'evaluation', 'snapshot_recompute', 'source_reread'}]
    pending_by_key = {c['key']: c for c in pending}
    refs = closure['resolved_checks']
    if not pending or len(refs) != len(pending) or len(pending_by_key) != len(pending) or set(pending_by_key) != {r['check_key'] for r in refs}:
        raise ValueError('原缺项未逐一绑定补检')
    evidence, reports, sources = [], [], set(original['external'])
    for run_id in dict.fromkeys(r['run_id'] for r in refs):
        later = _read_report(conn, run_id)
        writer = conn.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        if (not later or later['run_id'] != run_id or not _writer_matches(writer, later)
                or later['execution_status'] not in {'complete', 'partial'}
                or later['model_definition_id'] != report['model_definition_id']
                or not datetime.fromisoformat(report['finished_at']) <= datetime.fromisoformat(later['started_at'])
                <= datetime.fromisoformat(later['finished_at']) <= now):
            raise ValueError('补检运行时间、模型或运行记录不匹配')
        captured = _capture(db, later)
        keys = sorted(r['check_key'] for r in refs if r['run_id'] == run_id)
        for key in keys:
            matches = [c for c in captured['checks'] if c['key'] == key]
            if len(matches) != 1:
                raise ValueError('补检项缺失或标识重复')
            old, check = pending_by_key[key], matches[0]
            if (old['rule'] != 'source_reread' or check['status'] not in {'pass', 'limit', 'action'}
                    or not check.get('evaluated_in_run')
                    or any(old.get(k) != check.get(k) for k in ('dataset', 'field', 'rule', 'target', 'source'))):
                raise ValueError('补检不是同一来源、字段和目标的实际复查')
            dataset = old['dataset']
            historical = dataset in (later.get('historical_source_followups') or {})
            if historical:
                from .quality_permission_followup import verify_bound_comparison
                verify_bound_comparison(conn, report, original, later, captured, old, check)
            elif later['version'] != report['version']:
                raise ValueError('补检程序版本变化且没有同口径历史复核回执')
            if dataset.endswith(':model'):
                symbol = dataset.split(':')[0]
                def observation(capture, *, symbol=symbol):
                    return capture['x0599'] if symbol == '563020' else capture['cn_observations'][symbol]
                before, after = observation(original), observation(captured)
                if not before.get('snapshot') or digest(before['snapshot']) != digest(after['snapshot']) or not after.get('fresh_snapshot'):
                    raise ValueError('观察模型补检缺少同一基准或回源快照')
                def identity(capture, *, dataset=dataset):
                    return next((c['actual'] for c in capture['checks'] if c.get('dataset') == dataset
                                 and c.get('rule') == 'identity' and c['status'] == 'pass' and c.get('evaluated_in_run')), None)
                if not identity(original) or identity(original) != identity(captured):
                    raise ValueError('观察模型定义不匹配')
                for obs in (before, after):
                    score = obs['observation']['score']
                    revision = score.get('latest_revision')
                    if revision and (score.get('admission') or {}).get('record_id') == revision['record_id']:
                        raise ValueError('补检未绑定实际采用的修订基准')
            else:
                if not old.get('comparison_basis') or check.get('comparison_basis') != old['comparison_basis']:
                    raise ValueError('补检比较基准已变化')
                fresh = captured['external'][dataset]
                if dataset == 'model':
                    fresh = fresh['series'][check['field']]
                if not fresh or digest(fresh) != check['actual']['fresh_sha256']:
                    raise ValueError('补检缺少实际回源响应')
                sources.add(dataset)
        evidence.append({k: later[k] for k in ('run_id', 'mode', 'snapshot_sha256', 'finished_at')}
                        | {'check_keys': keys})
        reports.append(later)
    if len(sources) != planned:
        raise ValueError('组合证据未覆盖全部原计划来源')
    return {'evidence_chain': evidence, 'followup_reports': reports,
            'combined_coverage': {'external_checked': len(sources), 'external_planned': planned,
                                  'followup_checks': len(pending)}}


def review_status(db: Path, receipts: Path, now: datetime) -> dict:
    due = weekly_due(now)
    week = due.date().isoformat()
    result = {'week': week, 'due_at': due.isoformat(), 'checked_at': now.isoformat()}
    root = receipts.resolve()
    try:
        receipt = receipt_path(root, week)
    except ValueError as exc:
        return {**result, 'state': 'evidence_gap', 'reason': str(exc)}
    if receipt.exists():
        try:
            saved = json.loads(receipt.read_text())
            review = review_path(root, saved['review_path'])
            body = read_body(root, review)
            location = {'report_path': str(review)} if review.is_file() else {'archive_marker': str(archive_marker(root, review))}
            if saved['week'] != week or saved['mode'] != 'report-review-only' or hashlib.sha256(body).hexdigest() != saved['review_sha256']:
                raise ValueError('receipt or review binding changed')
            text = body.decode('utf-8')
            if saved['run_id'] not in text or saved['snapshot_sha256'] not in text:
                raise ValueError('review does not bind receipt run and snapshot')
            with connection(db, readonly=True) as conn:
                assert_symbol(conn, 'QQQM')
                row = conn.execute('SELECT payload FROM quality_reports WHERE run_id=?', (saved['run_id'],)).fetchone()
                bound = json.loads(row[0]) if row else {}
                writer = conn.execute('SELECT * FROM runs WHERE id=?', (saved['run_id'],)).fetchone()
                if not bound or bound['mode'] != 'deep' or not _writer_matches(writer, bound) or not (
                    due <= datetime.fromisoformat(bound['started_at']) <= datetime.fromisoformat(bound['finished_at'])
                    <= datetime.fromisoformat(saved['reviewed_at']) <= now
                ) or any(saved[k] != bound[k] for k in ('run_id', 'target', 'snapshot_sha256', 'finished_at')):
                    raise ValueError('receipt does not match completed weekly run')
                if project := saved.get('project'):
                    from .weekly_project import verify
                    verify(root, project, bound, datetime.fromisoformat(saved['reviewed_at']))
                    if not project['complete'] or project['sha256'] not in text:
                        raise ValueError('缺少项目核对依据')
                if proof := saved.get('factor_supplement'):
                    from .factor_weekly_supplement import read
                    linked = read(db, bound, datetime.fromisoformat(saved['reviewed_at']), expected=proof)
                    if (not linked or linked['factor_library']['execution_status'] != 'complete'
                            or proof['run_id'] not in text or proof['sha256'] not in text):
                        raise ValueError('补检归档与周报正文不一致')
                    bound = {**bound, **linked}
                if saved.get('evidence_chain'):
                    refs = [{'check_key': key, 'run_id': r['run_id']} for r in saved['evidence_chain'] for key in r['check_keys']]
                    package = _evidence_package(conn, db, bound, datetime.fromisoformat(saved['reviewed_at']),
                                                {'deep_run_id': bound['run_id'], 'resolved_checks': refs})
                    if package['evidence_chain'] != saved['evidence_chain'] or not _review_mentions_chain(text, saved['evidence_chain']):
                        raise ValueError('补检证据或审阅绑定已变化')
                elif bound['execution_status'] != 'complete':
                    raise ValueError('部分完成的原报告没有绑定补检回执')
            if bound.get('factor_library'):
                from .factor_weekly import validate_body
                validate_body(text, bound['factor_library'])
            if not saved.get('evidence_chain'):
                _capture(db, bound)
        except (OSError, EOFError, ValueError, KeyError, TypeError):
            return {**result, 'state': 'evidence_gap', 'reason': '既有审阅回执或正文损坏/缺失/已变化，不能重复宣称已完成'}
        return {**result, 'state': 'reviewed', 'receipt': saved, **location}
    with connection(db, readonly=True) as conn:
        assert_symbol(conn, 'QQQM')
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
            return {**result, 'state': 'incomplete' if now-due >= timedelta(hours=3) else 'waiting', 'reason': '尚无本周程序深检报告'}
        reports = [json.loads(r[0]) for r in conn.execute("""SELECT payload FROM quality_reports WHERE mode='deep'
            AND julianday(json_extract(payload,'$.started_at')) BETWEEN julianday(?) AND julianday(?) ORDER BY rowid DESC""",
            (due.isoformat(), now.isoformat()))]
        running = conn.execute("SELECT id,started_at FROM runs WHERE mode='quality_deep' AND status='running'").fetchall()
        if any(due <= datetime.fromisoformat(r['started_at']) <= now for r in running):
            return {**result, 'state': 'waiting', 'reason': '本周程序深检仍在运行', 'attempts': len(reports)}
        if not reports:
            baseline = deep_baseline_status(db, now)
            return {**result, 'state': 'incomplete' if now-due >= timedelta(hours=3) else 'waiting',
                    'reason': '尚无本周程序深检报告' if baseline['ready'] else '部分评分比较基准缺失；首小时等待，之后其余消费者仍须深检',
                    'baseline': baseline}
        report = reports[0]
        writer = conn.execute('SELECT * FROM runs WHERE id=?', (report['run_id'],)).fetchone()
        from .factor_weekly_supplement import read as supplement
        try:
            linked = supplement(db,report,now)
        except (OSError, EOFError, KeyError, TypeError, ValueError) as exc:
            return {**result, 'state':'evidence_gap','reason':'因子补检归档无法验证：'+str(exc)}
        if linked:
            report = {**report,**linked}
        result.update({'run_id': report['run_id'], 'execution_status': report['execution_status'],
                       'target': report['target'], 'snapshot_sha256': report['snapshot_sha256'],
                       'attempts': len(reports), 'finished_at': report['finished_at']})
        if datetime.fromisoformat(report['finished_at']) > now:
            return {**result, 'state': 'evidence_gap', 'reason': '完成时间在未来，不能确认为已执行'}
        if linked and linked['factor_library']['execution_status'] != 'complete':
            return {**result,'state':'incomplete','reason':'独立因子补检尚有未检项'}
        from .quality_store import deep_followup
        closure = deep_followup(conn, report, as_of=now) if report['execution_status'] == 'partial' else None
        if report['execution_status'] != 'complete' and not closure:
            state = 'incomplete' if len(reports) >= 3 or now - datetime.fromisoformat(report['finished_at']) >= timedelta(hours=3) else 'waiting'
            return {**result, 'state': state, 'reason': '本周深检尚未完成；不能沿用旧报告或把部分覆盖称正常'}
        if report['mode'] != 'deep' or not _writer_matches(writer, report):
            return {**result, 'state': 'evidence_gap', 'reason': '深检报告与实际运行记录不匹配'}
        try:
            package = _evidence_package(conn, db, report, now, closure)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return {**result, 'state': 'evidence_gap', 'reason': '报告绑定证据未通过：' + str(exc)}
    return {**result, 'state': 'ready', 'report': report, **package,
            'snapshot_path': str(Path(report['snapshot_path']).resolve()),
            'note': '程序执行完成仅授予独立审阅资格，不代表数据无异常或全部限制已验证'}


def _review_mentions_chain(text, chain):
    return all(r['run_id'] in text and r['snapshot_sha256'] in text for r in chain)


def record_review(db: Path, receipts: Path, now: datetime, run_id: str, review_file: Path, *, trigger=None,
                  request_summary=False) -> dict:
    status = review_status(db, receipts, now)
    if status['state'] == 'reviewed':
        return status
    if status['state'] != 'ready' or status['run_id'] != run_id:
        raise ValueError('only the current completed bound deep report can be recorded')
    root = receipts.resolve()
    if review_file.is_symlink():
        raise ValueError('review body cannot be a symbolic link')
    review_file = review_path(root, review_file.resolve(strict=True))
    raw = review_file.read_bytes()
    text = raw.decode('utf-8')
    if len(text.strip()) < 40 or run_id not in text or status['snapshot_sha256'] not in text:
        raise ValueError('review must identify exact run and snapshot with a substantive conclusion')
    chain = status.get('evidence_chain', [])
    if not _review_mentions_chain(text, chain):
        raise ValueError('review must identify each follow-up run and snapshot')
    if status.get('report', {}).get('factor_library'):
        from .factor_weekly import validate_body
        validate_body(text, status['report']['factor_library'])
    supplement = status['report'].get('factor_supplement')
    if supplement and (supplement['run_id'] not in text or supplement['sha256'] not in text):
        raise ValueError('周报必须列出独立因子补检运行 ID 和回执指纹')
    receipt = {k: status[k] for k in ('week', 'due_at', 'run_id', 'target', 'snapshot_sha256', 'finished_at')}
    receipt.update({'reviewed_at': now.isoformat(), 'review_path': str(review_file),
                    'review_sha256': hashlib.sha256(raw).hexdigest(), 'mode': 'report-review-only'})
    from .weekly_project import prepared, required
    if required(db, status['week']):
        project = prepared(db, root, status['report'], now)
        if not project or not project['complete'] or project['sha256'] not in text:
            raise ValueError('完整交付必须绑定本次全项目核验清单')
        receipt['project'] = project
    if trigger is not None:
        receipt['trigger'] = trigger
    if request_summary and trigger in ('scheduled', 'manual'):
        receipt['summary_push_requested'] = str(db.resolve())
    if chain:
        receipt['evidence_chain'] = chain
    if supplement:
        receipt['factor_supplement'] = supplement
    # Publish only a complete, flushed receipt; link refuses to replace a prior one.
    receipt_dir = review_folder(root, 'receipts')
    receipt_dir.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=receipt_dir, prefix='.receipt-', delete=False) as output:
            temp_path = Path(output.name)
            json.dump(receipt, output, ensure_ascii=False, indent=2)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(temp_path, receipt_dir / (status['week'] + '.json'))
        except FileExistsError:
            return review_status(db, receipts, now)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return {'state': 'recorded', **receipt}


def verify_publication(db: Path, receipts: Path, now: datetime) -> dict:
    result = review_status(db, receipts, now)
    if result['state'] != 'reviewed':
        return {k: result[k] for k in ('state', 'week', 'reason') if k in result}
    try:
        retained = verify_retention(receipts)
    except (OSError, EOFError, ValueError, KeyError, TypeError) as exc:
        return {'state': 'retention_gap', 'week': result['week'], 'reason': str(exc)}
    return {'state': 'verified', 'week': result['week'], 'receipt': result['receipt'], **retained}


def main():
    import argparse
    import sqlite3
    import subprocess

    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['begin', 'prepare', 'workspace', 'findings', 'watch', 'packet', 'deliver', 'status', 'record', 'schedule', 'archive', 'verify'])
    parser.add_argument('--db', type=Path, default=root / 'data/runtime.sqlite')
    parser.add_argument('--receipts', type=Path, default=(root / 'data/runtime.sqlite').resolve().parent / 'codex-quality-reviews')
    parser.add_argument('--report', action='store_true', help='include full bound report only when ready')
    parser.add_argument('--run-id')
    parser.add_argument('--findings-file', type=Path)
    parser.add_argument('--review-file', type=Path)
    parser.add_argument('--trigger', choices=['scheduled', 'manual', 'controlled'])
    args = parser.parse_args()
    production_delivery = (args.command == 'deliver'
                           and args.db.resolve() == (root / 'data/runtime.sqlite').resolve()
                           and args.receipts.resolve() == ((root / 'data/runtime.sqlite').resolve().parent / 'codex-quality-reviews'))
    from . import weekly_project, weekly_watch
    now = datetime.now(UTC)
    if args.command in ('begin', 'prepare', 'workspace', 'findings') and (
            not weekly_project.required(args.db, weekly_due(now).date().isoformat())
            or args.receipts.resolve() != args.db.resolve().parent / 'codex-quality-reviews'):
        parser.error('请从已核对的正式版本在启用周执行')
    if args.command == 'begin':
        result = weekly_watch.begin(args.db, args.receipts, now)
    elif args.command == 'watch':
        result = weekly_watch.inspect(args.db, args.receipts, now)
    elif args.command == 'schedule':
        from .weekly_review_schedule import WEEKLY, schedule_review
        try:
            result = schedule_review(args.db, args.receipts, datetime.now(UTC))
        except Exception as exc:
            # Never leave an hourly plan on disk/eligibility errors. Caller must apply and read back.
            result = {'action': 'stop', 'reason': 'schedule_error', 'detail': str(exc), 'rrule': WEEKLY}
    elif args.command in ('packet', 'prepare', 'workspace', 'findings', 'deliver'):
        from .weekly_review_delivery import delivery_evidence, record_delivery

        now = datetime.now(UTC)
        result = review_status(args.db, args.receipts, now)
        full = result['state'] in ('ready', 'reviewed')
        if not full:
            result = delivery_evidence(args.db, args.receipts, now)
        report = result.get('report') or {}
        project = (result['receipt'].get('project') if result.get('state') == 'reviewed'
                   else weekly_project.prepared(args.db, args.receipts, report, now))
        if args.command == 'workspace':
            from .weekly_cases import workspace
            if not project or args.run_id != report.get('run_id') or not args.run_id:
                parser.error('须绑定本次项目清单和运行 ID')
            result = workspace(args.db, project)
        elif args.command == 'findings':
            from .weekly_cases import submit
            if not project or not args.findings_file or args.run_id != report.get('run_id'):
                parser.error('须绑定本次项目清单、运行 ID 和发现文件')
            result = {'registered': submit(args.db, now, args.run_id, project, json.loads(args.findings_file.read_bytes()))}
        elif args.command in ('packet', 'prepare'):
            from .weekly_notification_audit import audit_week
            audit = audit_week(args.db, now)
            if args.command == 'prepare' and result.get('state') != 'reviewed' and not project:
                project = weekly_project.prepare(args.db, args.receipts, now, report, audit)
            if project:
                from .weekly_cases import overview
                if result.get('state') != 'reviewed' and (not full or not project['complete']):
                    result = delivery_evidence(args.db, args.receipts, now, project=project)
                result['project'] = project
                result['project_path'] = str(weekly_project.directory(args.receipts) / 'evidence' / (project['sha256'] + '.json'))
                result['cases'] = overview(args.db, now)
            elif weekly_project.required(args.db, result['week']):
                result['project'] = {'complete': False, 'reason': '尚未执行 prepare，不能登记完整周报'}
            result['notification_body_audit'] = audit
            factor = (result.get('report') or {}).get('factor_library')
            if not factor and result.get('state') == 'reviewed' and result.get('receipt'):
                from .factor_weekly import read_latest_factor_review
                factor = read_latest_factor_review(args.db, run_id=result['receipt']['run_id'])
            if factor:
                result['factor_library'] = factor
                if args.report and result.get('report') and factor.get('details_sha256'):
                    result['factor_snapshot_path'] = result['report'].get('snapshot_path')
                    if ref := result['report'].get('factor_supplement'):
                        from .factor_weekly_supplement import archive_path
                        result['factor_snapshot_path'] = str(archive_path(args.db,result['report'],ref))
                        result['factor_supplement'] = ref
        else:
            if not args.review_file or not args.trigger:
                parser.error('deliver requires --review-file and --trigger')
            if result.get('state') == 'ready' and (not project or project['complete']):
                if args.run_id != result['run_id']:
                    parser.error('deliver requires the current bound --run-id')
                result = record_review(args.db, args.receipts, now, args.run_id, args.review_file,
                                       trigger=args.trigger, request_summary=production_delivery)
            elif result.get('state') != 'reviewed':
                result = record_delivery(args.db, args.receipts, now, args.review_file, args.trigger,
                                         expected_run_id=args.run_id, request_summary=production_delivery, project=project)
    elif args.command == 'record':
        if not args.run_id or not args.review_file:
            parser.error('record requires --run-id and --review-file')
        result = record_review(args.db, args.receipts, datetime.now(UTC), args.run_id, args.review_file)
    elif args.command == 'status':
        result = review_status(args.db, args.receipts, datetime.now(UTC))
    elif args.command == 'verify':
        result = verify_publication(args.db, args.receipts, datetime.now(UTC))
    else:
        result = {}
    if args.command == 'archive' or (args.command in ('record', 'deliver') and result['state'] in {'recorded', 'reviewed'}):
        try:
            result['retention'] = {'state': 'checked', **archive_old_reviews(args.receipts)}
        except (OSError, EOFError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            result['retention'] = {'state': 'blocked', 'reason': str(exc)}
        if args.command == 'deliver':
            result = {**verify_publication(args.db, args.receipts, datetime.now(UTC)), 'retention': result['retention']}
    if (production_delivery and result['state'] in {'verified', 'delivery_verified'}
            and result.get('retention', {}).get('state') != 'blocked'):
        from .weekly_review_push import enqueue_verified
        try:
            result['summary_push'] = enqueue_verified(args.db, args.receipts, result, args.review_file,
                                                     args.trigger, args.run_id, datetime.now(UTC))
        except (OSError, sqlite3.Error) as exc:
            result['summary_push'] = {'status': 'queue_unavailable', 'reason': type(exc).__name__}
    if 'report' in result and not args.report:
        result.pop('followup_reports', None)
        report = result.get('report') or {}
        result['report'] = {k: report[k] for k in ('version', 'code_sha256', 'model_definition_id', 'coverage', 'counts', 'conclusion', 'targets', 'scheduled', 'factor_library', 'factor_supplement') if k in report}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == 'deliver' and (result['state'] not in {'verified', 'delivery_verified'}
                                      or result.get('retention', {}).get('state') == 'blocked'
                                      or result.get('summary_push', {}).get('status') == 'queue_unavailable'):
        raise SystemExit(1)
