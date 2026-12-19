"""Bounded inspection storage and safe, operation-bound failure evidence."""

import errno
import hashlib
import re
import shutil
import sqlite3
import traceback
from datetime import datetime, timedelta
from pathlib import Path

from .source_errors import failure_detail
from .storage import connection

RESERVE_BYTES = 5 * 1024**3


def implementation_fingerprint():
    from .pipeline import digest
    return digest({p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                   for p in sorted(Path(__file__).parent.glob('*.py'))})


def retry_basis(conn):
    from .quality_store import input_fingerprint
    return {'inputs': input_fingerprint(conn, failure_basis=True), 'implementation': implementation_fingerprint()}


def retry_wait(report, basis, now):
    """Persisted failed work is not a successful check and not an every-tick job."""
    retry = report.get('failure_retry') or {}
    if report.get('execution_status') != 'failed' or not retry or retry.get('basis') != basis:
        return None
    if (report.get('failure') or {}).get('classification') == 'disk_space':
        return None  # Existing cheap disk-space probe handles recovery without a copy.
    until = datetime.fromisoformat(retry['next_at'])
    return retry if now < until else None


def retry_receipt(basis, failure, stamp):
    # Transient operations get a bounded probe; deterministic failures await a
    # real input/code change or the normal six-hour inspection ceiling.
    delay = timedelta(minutes=15) if failure.get('retryable') else timedelta(hours=6)
    return {'basis': basis, 'next_at': (stamp + delay).isoformat()}


class SnapshotSpaceError(OSError):
    def __init__(self, evidence):
        self.evidence = evidence
        super().__init__(errno.ENOSPC, 'insufficient free space for inspection snapshot')


def snapshot_space(path):
    """Disk estimates are evidence, not a reservation against other processes."""
    with connection(path, readonly=True) as conn:
        size = conn.execute('PRAGMA page_count').fetchone()[0] * conn.execute('PRAGMA page_size').fetchone()[0]
    free = shutil.disk_usage(Path(path).parent).free
    from .artifact_snapshots import snapshot_image_count
    images = snapshot_image_count(Path(path).parent / 'quality-snapshots' / 'snapshot.sqlite')
    return {'database_bytes': size, 'free_bytes': free, 'reserve_bytes': RESERVE_BYTES,
            'snapshot_images': images, 'required_bytes': images * size + RESERVE_BYTES}


def copy_snapshot(path, destination):
    evidence = snapshot_space(path)
    if evidence['free_bytes'] < evidence['required_bytes']:
        raise SnapshotSpaceError(evidence)
    from .artifact_snapshots import snapshot

    try:
        snapshot(path, destination, reserve_bytes=RESERVE_BYTES, inspection=True)
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            from .artifact_jobs import CapacityError
            if isinstance(exc, CapacityError):
                evidence.update(required_bytes=exc.required_bytes, free_bytes=exc.free_bytes)
            else:
                evidence['free_bytes'] = shutil.disk_usage(Path(destination).parent).free
            raise SnapshotSpaceError(evidence) from exc
        raise


def inspection_failure(exc, stage, *, path=None):
    """Preserve SQLite/OS codes and code locations, never arbitrary error text."""
    result = {**failure_detail(exc), 'stage': stage, 'operation': stage}
    chain, seen = [], set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    for error in chain:
        if isinstance(error, SnapshotSpaceError):
            result.update(classification='disk_space', errno=errno.ENOSPC, **error.evidence)
            break
        code = getattr(error, 'sqlite_errorcode', None)
        name = getattr(error, 'sqlite_errorname', None)
        if isinstance(error, sqlite3.Error):
            if type(code) is int:
                result['sqlite_errorcode'] = code
            if isinstance(name, str) and re.fullmatch(r'SQLITE_[A-Z0-9_]+', name):
                result['sqlite_errorname'] = name
            base = code & 255 if type(code) is int else None
            category = {sqlite3.SQLITE_FULL: 'disk_space', sqlite3.SQLITE_IOERR: 'storage_io',
                        sqlite3.SQLITE_BUSY: 'database_locked', sqlite3.SQLITE_LOCKED: 'database_locked',
                        sqlite3.SQLITE_CORRUPT: 'database_corrupt', sqlite3.SQLITE_NOTADB: 'database_corrupt',
                        sqlite3.SQLITE_READONLY: 'storage_readonly', sqlite3.SQLITE_CANTOPEN: 'storage_unavailable'}.get(base) if base is not None else None
            missing = re.fullmatch(r'no such (table|column): ([a-zA-Z_][a-zA-Z0-9_.]*)', str(error))
            if missing:
                category = 'database_schema'
                result.update(object_type=missing[1], object_name=missing[2])
            if category:
                result['classification'] = category
            break
        if isinstance(error, OSError) and error.errno in {errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS}:
            result.update(errno=error.errno, classification='disk_space' if error.errno in {errno.ENOSPC, errno.EDQUOT} else 'storage_io')
            break
    if path is not None and 'free_bytes' not in result:
        try:
            result['free_bytes'] = shutil.disk_usage(Path(path).parent).free
        except OSError:
            pass
    code_root = Path(__file__).parent
    result['frames'] = [{'file': Path(frame.filename).name, 'function': frame.name, 'line': frame.lineno}
                        for frame in traceback.extract_tb(exc.__traceback__)
                        if Path(frame.filename).parent == code_root][-8:]
    return result


def failure_from_checks(checks):
    for check in checks:
        if check.get('field') != 'inspection' or not isinstance(check.get('actual'), dict):
            continue
        actual = check['actual']
        failure = actual.get('failure', actual)
        if isinstance(failure, dict) and failure.get('classification'):
            return failure
    return None


def failure_title(failure):
    return {'disk_space': '磁盘空间不足，数据检查中断', 'storage_io': '数据库读写失败，数据检查中断',
            'database_locked': '数据库被占用，数据检查未完成', 'database_schema': '数据库结构缺失，数据检查中断',
            'database_corrupt': '数据库完整性异常，数据检查中断',
            'storage_readonly': '数据库不可写，数据检查中断',
            'storage_unavailable': '数据库无法打开，数据检查中断'}.get(failure.get('classification'), '数据检查执行失败')


def failure_cause(failure):
    stage = {'snapshot_copy': '建立检查快照', 'snapshot_read': '读取检查快照',
             'source_release': '核对来源发布', 'product_projection': '生成产品视图',
             'dataset_checks': '核对数据集', 'model_checks': '复核评分',
             'observation_checks': '复核已启用模型', 'report_save': '保存检查报告'}.get(failure.get('stage'), '执行数据检查')
    cause = {'disk_space': '可用磁盘空间不足', 'storage_io': 'SQLite 底层读写失败',
             'database_locked': '数据库写入锁未释放', 'database_schema': '缺少所需数据库表或字段',
             'database_corrupt': '数据库完整性校验报错', 'storage_readonly': '存储处于只读状态',
             'storage_unavailable': '数据库文件无法打开'}.get(failure.get('classification'), '发生未分类异常')
    detail = ''
    if failure.get('classification') == 'disk_space' and all(type(failure.get(k)) is int for k in ('free_bytes', 'required_bytes')):
        detail = f"；可用 {failure['free_bytes']/1024**3:.2f} GiB，本步需要 {failure['required_bytes']/1024**3:.2f} GiB（含保留空间）"
        deficit = max(0, failure['required_bytes'] - failure['free_bytes'])
        detail += f'，尚缺 {deficit/1024**3:.2f} GiB'
    code = failure.get('sqlite_errorname')
    if code and re.fullmatch(r'SQLITE_[A-Z0-9_]+', str(code)):
        detail += '；错误码 ' + code
    return stage + '时，' + cause + detail + '。'
