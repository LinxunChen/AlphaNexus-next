"""Verified transparent compression. No pathname or content changes to archived evidence."""

import ctypes
import os
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from .artifact_maintenance import _attributes, _closed
from .artifact_store import sha


def private_bytes(path):
    if sys.platform != "darwin":
        raise OSError("APFS private size required")
    attrs = struct.pack("=HHIIIII", 5, 0, 0x80000000, 0, 0, 0, 8)
    buf = ctypes.create_string_buffer(64)
    if ctypes.CDLL(None).getattrlist(os.fsencode(path), attrs, buf, len(buf), 0x21):
        raise OSError("cannot determine private size")
    fields = struct.unpack_from("=6IQ", buf)
    if fields[0] != 32 or fields[5] != 8:
        raise OSError("missing private size")
    return fields[-1]


def _swap(a, b):
    if ctypes.CDLL(None).renamex_np(os.fsencode(a), os.fsencode(b), 2):
        raise OSError("atomic file exchange unavailable")


def _metadata(path):
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_uid != os.getuid():
        raise ValueError("independent user-owned file required")
    attrs = _attributes(path)
    if attrs is None:
        raise ValueError("unsupported extended attributes")
    return [s.st_mode, s.st_uid, s.st_gid, s.st_size, s.st_mtime_ns, repr(attrs)]


def _sides(path):
    result = {}
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(path) + suffix)
        if not os.path.lexists(side):
            continue
        meta = _metadata(side)
        if suffix == "-journal" or (suffix == "-wal" and meta[3]):
            raise ValueError("unmerged database group")
        result[suffix] = [side.stat().st_ino, meta, sha(side)]
    return result


def fingerprint(path):
    if sys.platform != "darwin":
        raise ValueError("transparent compression requires macOS")
    if path.resolve(strict=True) != path or path.stat().st_flags:
        raise ValueError("linked or flagged evidence")
    meta = _metadata(path)
    s = path.stat()
    if not s.st_blocks or private_bytes(path) != s.st_blocks * 512:
        raise ValueError("shared evidence must remain shared")
    return dict(path=str(path), inode=s.st_ino, meta=meta, sha256=sha(path),
                blocks=s.st_blocks * 512, sides=_sides(path))


def _check(path, item):
    if (_metadata(path) != item["meta"] or sha(path) != item["sha256"]
            or path.stat().st_flags != stat.UF_COMPRESSED):
        raise ValueError("content or attributes changed")
    if Path(item["path"]).suffix in {".sqlite", ".sqlite3"}:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("invalid SQLite archive")


def compress(item):
    """Use only after eligibility and open-file checks on the exact reviewed group."""
    path = Path(item["path"])
    if fingerprint(path) != item:
        raise ValueError("evidence changed after plan")
    folder = Path(tempfile.mkdtemp(prefix=".compact-", dir=path.parent))
    copy = folder / "candidate"
    swapped = False
    try:
        subprocess.run(["/usr/bin/ditto", "--hfsCompression", str(path), str(copy)], check=True)
        after = copy.stat().st_blocks * 512
        if after >= item["blocks"] or not copy.stat().st_flags & stat.UF_COMPRESSED:
            return dict(status="unchanged", saved=0)
        # ditto can attach provenance to a file which originally had no extended attributes.
        if item["meta"][-1] == repr(()) and _attributes(copy) != ():
            return dict(status="retained-original-attributes", saved=0)
        _check(copy, item)
        if item["sides"] or path.suffix in {".sqlite", ".sqlite3"}:
            _closed([path, *(Path(str(path) + s) for s in item["sides"])])
        if fingerprint(path) != item:
            raise ValueError("changed while compressing")
        _swap(copy, path)
        swapped = True
        try:
            if copy.stat().st_ino != item["inode"] or _sides(path) != item["sides"]:
                raise ValueError("unexpected file or SQLite sidecar")
            _check(path, item)
        except BaseException:
            _swap(copy, path)
            swapped = False
            raise
        copy.unlink()
        return dict(status="compressed", saved=item["blocks"] - after, inode=path.stat().st_ino)
    finally:
        if not swapped:
            copy.unlink(missing_ok=True)
        if not copy.exists():
            folder.rmdir()
