"""One consistent baseline per session, independently writable derived databases."""

import errno
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from stat import S_ISREG

from .artifact_jobs import job
from .artifact_store import copy_file, sha, store_root


@contextmanager
def snapshot_session(primary, destination, *, copies=1, reserve_bytes=None):
    with _session(primary, destination, copies, reserve_bytes, handoff=False) as session:
        yield session


@contextmanager
def _session(primary, destination, copies, reserve_bytes, *, handoff, inspection=False):
    primary, destination = Path(primary).resolve(strict=True), Path(destination).resolve()
    if type(copies) is not int or copies < 1:
        raise ValueError("positive snapshot copy budget required")
    source = sqlite3.connect(primary.as_uri() + "?mode=ro", uri=True)
    try:
        # Pin the source version across backup chunks. Otherwise a heartbeat
        # written by another connection can restart a large live backup forever.
        # WAL writers can continue; the snapshot includes only committed rows
        # visible when this read transaction begins.
        source.execute("BEGIN")
        source.execute("SELECT rootpage FROM sqlite_schema LIMIT 1").fetchone()
        size = source.execute("PRAGMA page_count").fetchone()[0] * source.execute("PRAGMA page_size").fetchone()[0]
        # A published single image takes ownership of the verified staging
        # inode. Independent session forks can require full physical copies.
        extra = 0 if handoff else copies
        with job(store_root(destination), "quality-inspection" if inspection else "sqlite-snapshot", size * (extra + 1),
                 reserve_bytes=reserve_bytes, failure_policy="summary") as work:
            baseline = work.directory / "baseline.sqlite"
            target = sqlite3.connect(baseline)
            try:
                page_size = source.execute("PRAGMA page_size").fetchone()[0]

                def progress(status, remaining, total):
                    work.checkpoint((remaining + total * extra) * page_size)

                mode = source.execute("PRAGMA journal_mode").fetchone()[0]
                app_id = source.execute("PRAGMA application_id").fetchone()[0]
                source.backup(target, pages=1024, progress=progress)
                # Only the private image is needed for verification and forks.
                # Release the live WAL read mark before these long scans.
                source.rollback()
                if app_id == 1095653460 or mode == "wal":
                    target.execute("PRAGMA journal_mode=WAL")
                else:
                    target.execute("PRAGMA journal_mode=DELETE")
            finally:
                target.close()
            work.checkpoint(size * extra)
            fingerprint = _verify_image(baseline, parallel=inspection)
            yield SnapshotSession(baseline, copies, work, fingerprint)
    finally:
        source.close()


def _closed_image(path):
    # Neither scan may depend on a sidecar that will not be handed off.
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(path) + suffix)
        try:
            info = sidecar.lstat()
        except FileNotFoundError:
            continue
        if not S_ISREG(info.st_mode) or info.st_size:
            raise ValueError("baseline still has an unmerged WAL or journal")
    info = path.lstat()
    if not S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("baseline must be a private file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verify_image(path, *, parallel):
    """Both readers must finish on the same closed, independently owned image."""
    identity = _closed_image(path)

    def integrity():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("consistent baseline integrity failed")

    if parallel:
        # The worker owns only the file reader. Never share SQLite connections
        # across threads or release the private directory before both finish.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="snapshot-sha") as pool:
            pending = pool.submit(sha, path)
            integrity()
            fingerprint = pending.result()
    else:
        integrity()
        fingerprint = sha(path)
    if _closed_image(path) != identity:
        raise ValueError("baseline changed during verification")
    return fingerprint


class SnapshotSession:
    def __init__(self, baseline, copies, work, fingerprint):
        self.baseline, self.copies, self.work = baseline, copies, work
        self.baseline_sha256 = fingerprint

    def fork(self, destination):
        if not self.copies:
            raise ValueError("snapshot copy budget exhausted")
        destination = Path(destination)
        if destination.is_relative_to(self.work.directory):
            raise ValueError("published snapshot must be outside temporary baseline")
        method = copy_file(self.baseline, destination)
        self.copies -= 1
        self.work.checkpoint(self.baseline.stat().st_size * self.copies)
        return dict(status="passed", snapshot=dict(path=str(destination.resolve()), sha256=self.baseline_sha256),
                    method="sqlite_backup_full", derivation=method, baseline_sha256=self.baseline_sha256)


def _device(path):
    # Both target and staging directories can be new.
    for entry in (path, *path.parents):
        if entry.exists():
            return entry.stat().st_dev
    raise FileNotFoundError(path)


def snapshot_image_count(destination):
    destination = Path(destination).resolve()
    return 1 if _device(destination.parent) == _device(store_root(destination)) else 2


_SHARE_MIN = 64 * 1024**2


def _clone_image(source, destination):
    # Unlike cp -c, never fall back to a second full copy.
    if sys.platform != "darwin":
        raise OSError(errno.ENOTSUP, "clonefile unavailable")
    import ctypes
    if ctypes.CDLL(None, use_errno=True).clonefile(os.fsencode(source), os.fsencode(destination), 0):
        raise OSError(ctypes.get_errno(), "clonefile failed")


def _share_unchanged(primary, session):
    """Use a private clone only as storage. The verified backup defines every byte."""
    baseline = session.baseline
    size = baseline.stat().st_size
    if size < _SHARE_MIN:
        return False
    working = session.work.directory / "shared.sqlite"
    budget = min(size // 4, 256 * 1024**2)
    try:
        session.work.checkpoint(budget)
        _clone_image(Path(primary).resolve(strict=True), working)
        if _closed_image(working)[2] > size + budget:
            return False
        working.chmod(0o600)
        with baseline.open("rb") as reference, working.open("r+b", buffering=0) as clone:
            clone.truncate(size)
            offset = 0
            while chunk := reference.read(1024**2):
                current = clone.read(len(chunk))
                if current != chunk:
                    for i in range(0, len(chunk), 16384):
                        block = chunk[i:i+16384]
                        if current[i:i+16384] != block:
                            budget -= len(block)
                            if budget < 0 or os.pwrite(clone.fileno(), block, offset + i) != len(block):
                                return False
                offset += len(chunk)
                if offset % (128 * 1024**2) == 0:
                    session.work.checkpoint(budget)
            os.fsync(clone.fileno())
        identity = _closed_image(working)
        if sha(working) != session.baseline_sha256 or identity != _closed_image(working):
            return False
        working.replace(baseline)
        return True
    except OSError:
        # Unsupported volume, space pressure or I/O error: retain the original backup.
        return False
    finally:
        working.unlink(missing_ok=True)
        session.work.checkpoint(0)


def snapshot(primary, destination, *, reserve_bytes=None, inspection=False, share_unchanged=False):
    target = Path(destination)
    if target.exists() or target.is_symlink():
        raise ValueError("snapshot destination already exists")
    destination = target.resolve()
    handoff = snapshot_image_count(destination) == 1
    published_inode = None
    try:
        with _session(primary, destination, 1, reserve_bytes, handoff=handoff, inspection=inspection) as session:
            if handoff:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shared = share_unchanged and not inspection and _share_unchanged(primary, session)
                # Exclusive publication of an independently created, closed,
                # integrity-checked database. Remove the private staging name
                # immediately. Neither the input nor another fork shares it.
                identity = session.baseline.stat()
                try:
                    os.link(session.baseline, destination)
                except OSError as exc:
                    if exc.errno not in {errno.EPERM, errno.ENOTSUP, errno.EXDEV, errno.EMLINK}:
                        raise
                    # Some file systems disallow hard links. Budget a second
                    # full image on top of the already materialized baseline.
                    session.work.checkpoint(identity.st_size)
                    result = session.fork(destination)
                else:
                    published_inode = (identity.st_dev, identity.st_ino)
                    session.baseline.unlink()
                    result = dict(status="passed", snapshot=dict(path=str(destination), sha256=session.baseline_sha256),
                                  method="sqlite_backup_full",
                                  derivation="verified_cow_image" if shared else "single_image_handoff",
                                  baseline_sha256=session.baseline_sha256)
            else:
                result = session.fork(destination)
        return {**result, "source": str(Path(primary).resolve())}
    except BaseException:
        if published_inode is not None and not destination.is_symlink():
            try:
                current = destination.stat()
            except FileNotFoundError:
                pass
            else:
                if (current.st_dev, current.st_ino) == published_inode:
                    destination.unlink()
        raise
