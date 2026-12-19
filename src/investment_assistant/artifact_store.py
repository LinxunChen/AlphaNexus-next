"""Immutable compressed evidence, exact restoration and independent writable copies."""

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

CHUNK = 1024 * 1024
TREE_SCHEMA = "artifact-tree-v1"


def sha(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def store_root(path):
    """Frozen runtimes keep finding the containing project, including Git worktrees."""
    path = Path(path).resolve()
    for parent in (path, *path.parents):
        if (parent / ".git").exists() or (parent / "pyproject.toml").is_file():
            return parent / "data/artifact-store"
    return path.parent / ".artifact-store"


def _identity(path):
    value = path.stat()
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns


def copy_file(source, destination):
    """APFS clone when available; never hard-link writable evidence or databases."""
    source, destination = Path(source), Path(destination)
    if source.is_symlink() or not source.is_file() or destination.exists() or destination.is_symlink():
        raise ValueError("regular source and new independent destination required")
    before = _identity(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    method = "copy"
    try:
        if sys.platform == "darwin":
            result = subprocess.run(["/bin/cp", "-c", str(source), str(destination)], capture_output=True, check=False)
            if result.returncode == 0:
                method = "cow_clone"
            else:
                destination.unlink(missing_ok=True)
        if not destination.exists():
            with source.open("rb") as reader, destination.open("xb") as writer:
                shutil.copyfileobj(reader, writer, CHUNK)
        if before != _identity(source) or sha(source) != sha(destination):
            raise ValueError("source changed during evidence copy")
        return method
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def copy_tree(source, destination):
    source, destination = Path(source), Path(destination)
    if destination.exists() or source.is_symlink():
        raise ValueError("new frozen directory required")
    destination.mkdir(parents=True)
    for path in sorted(source.rglob("*")):
        if any(p in {"__pycache__", ".pytest_cache"} for p in path.relative_to(source).parts) or path.suffix == ".pyc":
            continue
        if path.is_symlink():
            raise ValueError("symbolic evidence is not portable")
        if path.is_file():
            copy_file(path, destination / path.relative_to(source))


class ObjectStore:
    def __init__(self, root):
        self.root = Path(root).resolve()

    def _path(self, item):
        key = item["sha256"]
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ValueError("invalid evidence object identity")
        path = self.root / "objects" / key[:2] / (key + ".gz")
        if path.is_symlink() or not path.resolve().is_relative_to(self.root):
            raise ValueError("evidence object escapes store")
        return path

    def put(self, source):
        source = Path(source)
        if source.is_symlink() or not source.is_file():
            raise ValueError("regular evidence file required")
        before = _identity(source)
        raw_sha = sha(source)
        item = dict(sha256=raw_sha, bytes=before[2], encoding="gzip")
        path = self._path(item)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                try:
                    with source.open("rb") as stream, gzip.GzipFile(
                        filename="", mode="wb", fileobj=output, compresslevel=1, mtime=0
                    ) as encoded:
                        shutil.copyfileobj(stream, encoded, CHUNK)
                    output.flush()
                    os.fsync(output.fileno())
                    output.close()
                    if before != _identity(source):
                        raise ValueError("source changed while freezing evidence")
                    try:
                        os.link(temporary, path)  # Atomic publish, never overwrite another writer.
                    except FileExistsError:
                        pass
                finally:
                    temporary.unlink(missing_ok=True)
        item.update(stored_sha256=sha(path), stored_bytes=path.stat().st_size)
        self.verify(item)
        if before != _identity(source):
            raise ValueError("source changed while freezing evidence")
        return item

    def put_delta(self, source, baseline, base):
        """One full object plus independently reversible changed blocks. No delta chains."""
        source = Path(source)
        baseline = Path(baseline)
        before = _identity(source)
        if source.is_symlink() or base["encoding"] != "gzip" or not source.is_file():
            raise ValueError("invalid differential evidence")
        digest = hashlib.sha256()
        blocks = []
        with tempfile.TemporaryDirectory(dir=self.root) as area:
            changes = Path(area) / "changed"
            with source.open("rb") as new, baseline.open("rb") as old, changes.open("xb") as out:
                index = 0
                while data := new.read(CHUNK):
                    digest.update(data)
                    if old.read(len(data)) != data:
                        blocks.append(index)
                        out.write(data)
                    index += 1
            if changes.stat().st_size > before[2] // 2:
                return self.put(source)
            item = dict(encoding="gzip-blocks-v1", base=base, changes=self.put(changes),
                        bytes=before[2], sha256=digest.hexdigest(), blocks=blocks, block_size=CHUNK)
        self.verify(item)
        if _identity(source) != before:
            raise ValueError("source changed during differential archive")
        return item

    def _gzip_path(self, item):
        path = self._path(item)
        if item.get("encoding") != "gzip" or sha(path) != item["stored_sha256"]:
            raise ValueError("compressed evidence fingerprint changed")
        return path

    def _blocks(self, item):
        if item.get("encoding") == "gzip-blocks-v1":
            indexes = item["blocks"]
            size = item["block_size"]
            if size != 1024 * 1024 or indexes != sorted(set(indexes)) or any(
                    type(i) is not int or i < 0 or i * size >= item["bytes"] for i in indexes):
                raise ValueError("invalid block index")
            changed = set(indexes)
            with gzip.open(self._gzip_path(item["base"]), "rb") as base, gzip.open(
                    self._gzip_path(item["changes"]), "rb") as diff:
                for offset in range(0, item["bytes"], size):
                    length = min(size, item["bytes"] - offset)
                    original = base.read(length)
                    data = diff.read(length) if offset // size in changed else original
                    if len(data) != length:
                        raise ValueError("incomplete differential object")
                    yield data
                if diff.read(1):
                    raise ValueError("excess differential bytes")
            return
        with gzip.open(self._gzip_path(item), "rb") as source:
            while chunk := source.read(CHUNK):
                yield chunk

    def _stream(self, item, output=None):
        checksum, length = hashlib.sha256(), 0
        for chunk in self._blocks(item):
            length += len(chunk)
            if length > item["bytes"]:
                raise ValueError("evidence exceeds declared size")
            checksum.update(chunk)
            if output is not None:
                output.write(chunk)
        if length != item["bytes"] or checksum.hexdigest() != item["sha256"]:
            raise ValueError("restored evidence fingerprint changed")

    def verify(self, item):
        self._stream(item)

    def read(self, item):
        with BytesIO() as output:
            self._stream(item, output)
            return output.getvalue()

    def restore(self, item, destination):
        destination = Path(destination)
        if destination.exists() or destination.is_symlink():
            raise ValueError("restoration cannot overwrite an existing path")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
            temporary = Path(output.name)
            try:
                self._stream(item, output)
                output.flush()
                os.fsync(output.fileno())
                output.close()
                os.link(temporary, destination)  # Exclusive publication, independent restored bytes.
            finally:
                temporary.unlink(missing_ok=True)

    def capture_tree(self, source, manifest):
        source, manifest = Path(source).resolve(), Path(manifest).resolve()
        if manifest.is_relative_to(source):
            raise ValueError("tree manifest must be outside its input tree")
        files = {}
        for path in sorted(source.rglob("*")):
            relative = path.relative_to(source)
            if "__pycache__" in relative.parts or path.suffix == ".pyc":
                continue
            if path.is_symlink():
                raise ValueError("tree contains symbolic evidence")
            if path.is_file():
                files[str(relative)] = self.put(path)
        value = dict(schema=TREE_SCHEMA, store=os.path.relpath(self.root, manifest.parent), files=files)
        write_json(manifest, value)
        from .artifact_jobs import pin

        pin(self.root, str(manifest), manifest)
        return value


def read_tree(manifest):
    manifest = Path(manifest).resolve(strict=True)
    value = json.loads(manifest.read_text())
    if value.get("schema") != TREE_SCHEMA or not value.get("files"):
        raise ValueError("complete evidence tree manifest required")
    for name in value["files"]:
        path = Path(name)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError("unsafe evidence tree path")
    return ObjectStore(manifest.parent / value["store"]), value


def verify_tree(manifest):
    store, value = read_tree(manifest)
    for item in value["files"].values():
        store.verify(item)


@contextmanager
def tree_view(manifest):
    """Materialize while used; success releases work, failed work remains for diagnosis."""
    store, value = read_tree(manifest)
    from .artifact_jobs import job

    size = sum(item["bytes"] for item in value["files"].values())
    with job(store.root, "evidence-view", size, failure_policy="summary") as work:
        destination = work.directory / "view"
        for name, item in value["files"].items():
            store.restore(item, destination / name)
        yield destination


@contextmanager
def evidence_path(parent, item):
    """Read legacy path references and new content-addressed tree references alike."""
    path = (Path(parent) / item["path"]).resolve(strict=True)
    if sha(path) != item["sha256"]:
        raise ValueError("evidence reference fingerprint changed")
    if "tree_member" not in item:
        yield path
        return
    member = Path(item["tree_member"])
    if member.is_absolute() or ".." in member.parts:
        raise ValueError("unsafe evidence member")
    with tree_view(path) as directory:
        target = directory / member
        if sha(target) != item["member_sha256"]:
            raise ValueError("algorithm admission member changed")
        yield target
