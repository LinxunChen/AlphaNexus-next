"""Explicit historical cleanup plans; active routes and research roots are protected."""

import gzip
import stat
import tempfile
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from .artifact_store import ObjectStore, sha, store_root, write_json


def protected_paths(root):
    from .ai_observation_store import state_path as ai_state_path
    from .notification_store import model_routes
    from .score_promotion_report import ledger_path
    from .storage import connection

    root = Path(root).resolve()
    paths = {root / name for name in ["src", "scripts", "config", ".agents", ".venv", "data/model-bundles", "research/assets",
                                     "data/local-artifacts/independent-inputs-v1",
                                     "data/local-artifacts/static-allocation",
                                     "data/local-artifacts/static-allocation-full"]}
    primary = root / "data/runtime.sqlite"
    pending = []
    promotions = ledger_path(primary)
    if promotions.is_file():
        import sqlite3
        from contextlib import closing

        paths.update(Path(str(promotions) + suffix) for suffix in ('', '-wal', '-shm', '-journal'))
        with closing(sqlite3.connect(promotions.as_uri() + '?mode=ro', uri=True)) as ledger:
            for (payload,) in ledger.execute('SELECT payload FROM score_promotion_reports'):
                pending.append(json.loads(payload))
    if primary.exists():
        routes = set(model_routes(primary).values())
        routes.add(primary)
        routes.add(Path(str(primary) + ".notifications.sqlite"))
        # The AI archive has its own application ID and no model activation tables.
        ai_archive = ai_state_path(primary).resolve()
        paths.update(Path(str(ai_archive) + suffix) for suffix in ('', '-wal', '-shm', '-journal'))
        paths.update(p.resolve() for p in routes)
        for path in routes:
            if not path.exists() or path.name.endswith("notifications.sqlite"):
                continue
            with connection(path, readonly=True) as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for table in ("model_activation", "model_implementation_reviews", "qqqm_model_activation"):
                    if table in tables:
                        for row in conn.execute(f"SELECT payload FROM {table}"):
                            pending.append(json.loads(row[0]))
    for folder in (root / "research/assets").glob("*"):
        for name in ["profile.json", "deployment.json", "current.json"]:
            path = folder / name
            if not path.exists():
                continue
            value = json.loads(path.read_text())
            if name == "current.json":
                value = {k: value[k] for k in ("active_profile", "active_assets_root", "deployment") if k in value}
            pending.append(value)
    seen = set()
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            # A UI file manifest names the checkout as its resolution base.
            # Protect each listed dependency, not the whole checkout.
            if (value.get("root") == str(root) and value.get("candidate")
                    and isinstance(value.get("files"), list) and value["files"]
                    and all(isinstance(f, dict) and f.get("path") and "install" in f for f in value["files"])):
                pending.extend((str(root / f["path"]) for f in value["files"]))
                pending.extend(v for k, v in value.items() if k != "root")
            else:
                pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and (value.startswith(str(root)) or value.startswith(("data/", "research/", ".scratch/"))):
            candidate = Path(value)
            candidate = (root / candidate).resolve()
            if not candidate.is_relative_to(root) or not candidate.exists() or candidate in seen:
                continue
            seen.add(candidate)
            paths.add(candidate)
            if candidate.is_file() and candidate.suffix == ".json" and candidate.stat().st_size < 8 * 1024**2:
                try:
                    pending.append(json.loads(candidate.read_text()))
                except (ValueError, UnicodeError):
                    pass
    return sorted(paths)


def _sqlite_members(path, protected):
    """Only offline SQLite groups with a closed, empty WAL. Preserve every sidecar."""
    if path.suffix != ".sqlite" or path.stat().st_nlink != 1:
        raise ValueError("requires independent sqlite file")
    with path.open("rb") as src:
        if src.read(16) != b"SQLite format 3\x00":
            raise ValueError("invalid sqlite file")
    members = {}
    for suffix in ("-journal", "-wal", "-shm"):
        side = Path(str(path) + suffix)
        if side.is_symlink() or side in protected:
            raise ValueError("protected sidecar")
        if side.exists():
            info = side.stat()
            if (not side.is_file() or info.st_nlink != 1 or suffix == "-journal"
                    or (suffix == "-wal" and info.st_size)):
                raise ValueError("active or uncheckpointed sqlite database")
            members[suffix] = dict(sha256=sha(side), inode=info.st_ino, bytes=info.st_size, mtime_ns=info.st_mtime_ns)
    return members


def _candidate(root, name, protected, *, sqlite_group=False):
    original = root / name
    path = original.resolve(strict=True)
    if original.is_symlink() or not path.is_file() or not path.is_relative_to(root / "data/local-artifacts"):
        raise ValueError("cleanup requires regular historical artifact files")
    if path.name == ".restore.json" or (path.parent / ".restore.json").exists():
        raise ValueError("recovery group requires whole-tree preservation")
    if path in protected or any(parent in protected for parent in path.parents):
        raise ValueError("active runtime/research/recovery dependency: " + name)
    if sqlite_group:
        _sqlite_members(path, protected)
        return path
    if path.name.endswith(("-wal", "-shm", "-journal")) or any(
        Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
    ):
        raise ValueError("SQLite WAL, SHM and journals require whole-tree preservation")
    return path


def _validate_items(root, items, protected, *, reviewed=False, outputs=()):
    if not items:
        raise ValueError("empty cleanup plan")
    protected = set(protected)
    targets = []
    sidecars = []
    retained = set()
    for item in items:
        evidence = item.get("retained")
        if (item.get("action") not in {"discard", "archive", "archive-sqlite", "share", "compress"} or not str(item.get("reason") or "").strip()
                or not isinstance(evidence, list) or not evidence):
            raise ValueError("explicit action, reason and retained evidence required")
        if reviewed and set(item.get("retained_sha256", {})) != set(evidence):
            raise ValueError("retained evidence identity mismatch")
        for name in evidence:
            path = (root / name).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise ValueError("retained summary/evidence missing: " + name)
            retained.add(path)
        if item["action"] == "share":
            if len(evidence) != 1 or not item["path"].endswith(Path(evidence[0]).name):
                raise ValueError("shared storage requires a matching retained file")
            _candidate(root, evidence[0], protected)
        group = item["action"] == "archive-sqlite"
        path = _candidate(root, item["path"], protected, sqlite_group=group)
        if item["action"] == "compress":
            if path.suffix not in {".json", ".html", ".xml", ".csv", ".jsonl"}:
                raise ValueError("transparent compression is limited to inactive report files")
            if reviewed and item["original"]["path"] != str(path):
                raise ValueError("compression target changed")
        if group:
            members = _sqlite_members(path, protected)
            if reviewed and item.get("sidecars") != members:
                raise ValueError("sqlite sidecars changed since review")
            sidecars.extend(Path(str(path) + s) for s in members)
        targets.append(path)
    outputs = [Path(p).resolve() for p in outputs]
    outputs.extend(p.with_name(p.name + ".archived.json") for p, item in zip(targets, items, strict=True)
                   if item["action"] == "archive")
    outputs.extend(p.with_name(p.name + ".archived-tree.json") for p, item in zip(targets, items, strict=True)
                   if item["action"] == "archive-sqlite")
    paths = targets + outputs + sidecars
    if len(set(paths)) != len(paths) or retained.intersection(paths):
        raise ValueError("cleanup targets, outputs and retained evidence overlap")
    if any(p.exists() for p in outputs):
        raise ValueError("cleanup output already exists")
    return targets


def plan(root, specification, destination):
    root = Path(root).resolve()
    rows, protected = [], protected_paths(root)
    spec = json.loads(Path(specification).read_text())
    targets = _validate_items(root, spec["items"], protected, outputs=[destination])
    for item, path in zip(spec["items"], targets, strict=True):
        info = path.stat()
        if item["action"] == "archive-sqlite":
            item["sidecars"] = _sqlite_members(path, protected)
        if item["action"] == "compress":
            from .artifact_compression import fingerprint
            item["original"] = fingerprint(path)
        rows.append({**item, "sha256": sha(path), "inode": info.st_ino, "mtime_ns": info.st_mtime_ns,
                     "bytes": info.st_size, "blocks": info.st_blocks * 512,
                     "retained_sha256": {p: sha(root / p) for p in item["retained"]}})
    result = dict(schema="artifact-cleanup-plan-v1", created_at=datetime.now(UTC).isoformat(),
                  root=str(root), items=rows, protected=[str(p) for p in protected])
    write_json(destination, result)
    return dict(status="planned", files=len(rows), logical_bytes=sum(r["bytes"] for r in rows), plan=str(destination))


def _attributes(f):
    import ctypes
    libc=ctypes.CDLL(None,use_errno=True);path=os.fsencode(f)
    buf=ctypes.create_string_buffer(1024)
    n=libc.listxattr(path,buf,1024,0)
    if n<0:return None
    names=buf.raw[:n].rstrip(b'\0').split(b'\0') if n else []
    if not names:return ()
    if names!=[b'com.apple.provenance']:return None
    n=libc.getxattr(path,names[0],buf,1024,0,0)
    if n<=0:return None
    return buf.raw[:n]

def _coalesce(source, destination, item):
    """Copy-on-write only. Retain independently writable, byte-identical, offline evidence paths."""
    import ctypes
    import sys

    if sys.platform != "darwin":
        raise ValueError("clonefile required for sharing")
    old = destination.stat()
    def info(f):
        t = f.lstat()
        if (not stat.S_ISREG(t.st_mode) or t.st_nlink != 1 or f.suffix in {".sqlite", ".db"}
                or t.st_flags or _attributes(f) is None):
            raise ValueError("sharing requires ordinary independent files")
        return t.st_mode, t.st_uid, t.st_gid, t.st_size, _attributes(f)
    if info(source) != info(destination) or sha(source) != item["sha256"] or sha(destination) != item["sha256"]:
        raise ValueError("shared evidence mismatch")
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        clone = Path(temp) / "clone"
        if ctypes.CDLL(None, use_errno=True).clonefile(os.fsencode(source), os.fsencode(clone), 0):
            raise OSError(ctypes.get_errno(), "cannot create independent clone")
        os.utime(clone, ns=(old.st_atime_ns, old.st_mtime_ns))
        if info(clone) != info(destination) or sha(clone) != item["sha256"]:
            raise ValueError("clone mismatch")
        t = destination.lstat()
        if (t.st_ino, t.st_size, t.st_mtime_ns) != (item["inode"], item["bytes"], item["mtime_ns"]):
            raise ValueError("shared evidence changed")
        os.replace(clone, destination)


def _closed(paths):
    for pos in range(0, len(paths), 320):
        opened = subprocess.run(["lsof", "-nP", "-F", "pn", "--", *map(str, paths[pos:pos + 320])],
                                capture_output=True, text=True, timeout=120)
        if opened.returncode != 1 or opened.stdout:
            raise ValueError("open file or uncertain process inspection")


def apply(plan_path, receipt_path):
    value = json.loads(Path(plan_path).read_text())
    if value.get("schema") != "artifact-cleanup-plan-v1":
        raise ValueError("reviewed cleanup plan required")
    root = Path(value["root"]).resolve()
    protected = protected_paths(root)
    targets = _validate_items(root, value["items"], protected, reviewed=True, outputs=[receipt_path])
    if Path(plan_path).resolve() in targets:
        raise ValueError("cannot delete the cleanup plan")
    for item, path in zip(value["items"], targets, strict=True):
        info = path.stat()
        if (info.st_ino, info.st_size, info.st_mtime_ns) != (item["inode"], item["bytes"], item["mtime_ns"]):
            raise ValueError("artifact fingerprint changed since review")
        if sha(path) != item["sha256"] or any(sha(root / p) != h for p, h in item["retained_sha256"].items()):
            raise ValueError("artifact or retained evidence changed since review")
    _closed(targets)
    receipt = dict(started_at=datetime.now(UTC).isoformat(), plan_sha256=sha(plan_path),
                   free_before=shutil.disk_usage(root).free, items=[])
    store = ObjectStore(store_root(root))
    pairs = list(zip(value["items"], targets, strict=True))
    large = [(i, p) for i, p in pairs if i["action"] == "archive-sqlite" and i["bytes"] >= 128 * 1024**2]
    base = None
    if len(large) > 1:
        anchor, baseline = large[0]
        base = store.put(baseline)
        if base["sha256"] != anchor["sha256"]:
            raise ValueError("baseline changed")
        pairs.sort(key=lambda pair: pair[1] == baseline)
    for item, path in pairs:
        expected = item["inode"], item["bytes"], item["mtime_ns"]
        info = path.stat()
        if (info.st_ino, info.st_size, info.st_mtime_ns) != expected or sha(path) != item["sha256"]:
            raise ValueError("artifact changed since cleanup review")
        if any(sha(root / p) != h for p, h in item["retained_sha256"].items()):
            raise ValueError("retained evidence changed since review")
        row = dict(item)
        group = item["action"] == "archive-sqlite"
        sides = []
        if item["action"] == "compress":
            from .artifact_compression import compress
            from .artifact_jobs import job
            with job(store.root, "offline-compression", info.st_size + 16 * 1024**2):
                _closed([path])
                row["compression"] = compress(item["original"])
            receipt["items"].append(row)
            write_json(receipt_path, receipt)
            continue
        if item["action"] == "share":
            _coalesce(root / item["retained"][0], path, item)
            row["shared_inode"] = path.stat().st_ino
            receipt["items"].append(row)
            if len(receipt["items"]) % 200 == 0:
                write_json(receipt_path, receipt)
            continue
        if group:
            from .artifact_store import TREE_SCHEMA
            from .artifact_jobs import pin

            sides = [Path(str(path) + suffix) for suffix in item["sidecars"]]
            marker = path.with_name(path.name + ".archived-tree.json")
            refs = {f.name: store.put(f) for f in sides}
            if base and path == baseline:
                refs[path.name] = base
            elif base and (item, path) in large:
                refs[path.name] = store.put_delta(path, baseline, base)
            else:
                refs[path.name] = store.put(path)
            expected_files = {path.name: item["sha256"], **{path.name+k:v["sha256"] for k,v in item["sidecars"].items()}}
            if {k:v["sha256"] for k,v in refs.items()} != expected_files:
                raise ValueError("sqlite group hash changed")
            write_json(marker, dict(schema=TREE_SCHEMA, store=os.path.relpath(store.root, marker.parent), files=refs))
            pin(store.root, str(marker), marker)
            row.update(marker=str(marker.relative_to(root)), files=refs)
        if item["action"] == "archive":
            reference = store.put(path)
            marker = path.with_name(path.name + ".archived.json")
            write_json(marker, dict(schema="artifact-file-archive-v1", path=item["path"],
                                   store=os.path.relpath(store.root, marker.parent), object=reference))
            from .artifact_jobs import pin

            pin(store.root, str(marker), marker)
            row.update(marker=str(marker.relative_to(root)), object=reference)
        info = path.stat()
        if (info.st_ino, info.st_size, info.st_mtime_ns) != expected:
            raise ValueError("artifact changed while archiving")
        opened = subprocess.run(["lsof", "-nP", "-F", "pn", "--", str(path), *map(str, sides)],
                                capture_output=True, text=True, timeout=120)
        if opened.returncode != 1 or opened.stdout:
            raise ValueError("artifact became active before deletion")
        if group and item["sidecars"] != _sqlite_members(path, protected):
            raise ValueError("sqlite sidecar changed during archive")
        if _candidate(root, item["path"], protected, sqlite_group=group) != path:
            raise ValueError("cleanup target changed")
        path.unlink()
        for side in sides:
            side.unlink()
        receipt["items"].append(row)
        write_json(receipt_path, receipt)
    receipt.update(completed_at=datetime.now(UTC).isoformat(), free_after=shutil.disk_usage(root).free)
    write_json(receipt_path, receipt)
    return receipt


def restore(marker, destination=None):
    marker = Path(marker).resolve(strict=True)
    value = json.loads(marker.read_text())
    destination = Path(destination) if destination else marker.with_name(marker.name.removesuffix(".archived.json"))
    if destination.exists():
        raise ValueError("restore destination already exists")
    if value.get("schema") == "artifact-file-archive-v1":
        ObjectStore(marker.parent / value["store"]).restore(value["object"], destination)
    else:
        # The first reviewed cleanup batch used sibling .gz files; its markers
        # remain supported by the shared recovery command.
        archive = marker.with_name(marker.name.removesuffix(".archived.json") + ".gz")
        if sha(archive) != value["compressed_sha256"]:
            raise ValueError("archive fingerprint changed")
        temporary = destination.with_name(destination.name + ".restore-partial")
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with gzip.open(archive, "rb") as source, temporary.open("xb") as output:
                shutil.copyfileobj(source, output, 1024**2)
            if sha(temporary) != value["sha256"]:
                raise ValueError("restored original fingerprint changed")
            os.link(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    return dict(status="restored", path=str(destination), sha256=sha(destination))
