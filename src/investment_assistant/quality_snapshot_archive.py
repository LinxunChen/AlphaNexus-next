"""Immutable per-inspection gzip envelopes with shared, content-addressed score inputs."""

import gzip
import hashlib
import io
import json
import os
import re
import shutil
import stat
import uuid
import zlib
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

_FORMAT_KEY = '_quality_snapshot_archive'
_FORMAT = 'score-snapshot-rows-v1'
_SECTIONS = 'inspection-sections-v2'
_SECTION_MIN = 64 * 1024
# Existing v1 files remain immutable. Rollback readers must support section references.
WRITE_SECTIONS = True
_SHA = re.compile(r'[0-9a-f]{64}')
_BLOCK = 256 * 1024
_VERIFIED_LIMIT = 1024
_verified: OrderedDict[tuple, None] = OrderedDict()
_cache_lock = Lock()


@dataclass(frozen=True)
class PreparedSnapshot:
    path: Path
    # Preparation freezes these rows. Lifecycle enrichment subsequently changes checks only.
    rows: list
    records: tuple
    references: tuple
    sections: tuple = ()


def _run_path(path):
    path = Path(path).absolute()
    if not path.name.endswith('.json.gz') or path.name == '.json.gz':
        raise ValueError('invalid inspection snapshot filename')
    return path


@contextmanager
def _directory(path, parent=None, *, create=False):
    if create:
        try:
            os.mkdir(path, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield directory
    finally:
        os.close(directory)


@contextmanager
def _bucket(root, digest, *, create=False):
    with _directory('objects', root, create=create) as objects, _directory(digest[:2], objects, create=create) as bucket:
        yield bucket


@contextmanager
def _regular(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('regular inspection evidence file required')
        yield source


def _publish(directory, name, produce):
    """A collision never replaces a published inode. Unfinished data stays private."""
    temporary = '.writing-' + uuid.uuid4().hex
    fd = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, 'w+b') as output:
            result = produce(output)
            output.flush()
            os.fsync(output.fileno())
        os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
        return result
    finally:
        os.unlink(temporary, dir_fd=directory)


@contextmanager
def _read_gzip(source):
    try:
        with gzip.GzipFile(fileobj=source, mode='rb') as zipped:
            yield zipped
    except (EOFError, gzip.BadGzipFile, zlib.error) as error:
        raise ValueError('damaged inspection gzip evidence') from error


def _identity(source, ref):
    s = os.fstat(source.fileno())
    return (ref, s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _remember(key):
    with _cache_lock:
        _verified[key] = None
        _verified.move_to_end(key)
        if len(_verified) > _VERIFIED_LIMIT:
            _verified.popitem(last=False)


def _object(bucket, reference, *, decode=False):
    digest, size = reference
    with _regular(bucket, digest + '.json.gz') as source:
        key = _identity(source, reference)
        with _cache_lock:
            if not decode and key in _verified:
                _verified.move_to_end(key)
                return None
        actual = hashlib.sha256()
        buffer = io.BytesIO() if decode else None
        count = 0
        with _read_gzip(source) as raw:
            while piece := raw.read(min(_BLOCK, size - count + 1)):
                count += len(piece)
                if count > size:
                    raise ValueError('score snapshot object exceeds bound length')
                actual.update(piece)
                if buffer is not None:
                    buffer.write(piece)
        if count != size or actual.hexdigest() != digest or key != _identity(source, reference):
            raise ValueError('score snapshot object integrity mismatch')
        _remember(key)
        return json.loads(buffer.getvalue()) if buffer is not None else None


def _put_row(root, row):
    data = json.dumps(row, ensure_ascii=False, allow_nan=False).encode('utf-8')
    return _put_bytes(root, data)


def _put_bytes(root, data):
    digest = hashlib.sha256(data).hexdigest()
    reference = (digest, len(data))
    with _bucket(root, digest, create=True) as bucket:
        try:
            _object(bucket, reference)
            return reference
        except FileNotFoundError:
            pass

        def write(output):
            with gzip.GzipFile(filename='', mode='wb', fileobj=output, compresslevel=1, mtime=0) as zipped:
                zipped.write(data)

        try:
            _publish(bucket, digest + '.json.gz', write)
        except FileExistsError:
            # A concurrent inspection won. Verify the winner under its own identity.
            pass
        _object(bucket, reference)
    return reference


def _rows(capture):
    scores = capture.get('scores')
    return scores.get('snapshots') if isinstance(scores, dict) else None


def _section_paths(capture):
    for key in ('datasets', 'protected', 'scores', 'x0599', 'cn_observations'):
        entries = capture.get(key)
        if not isinstance(entries, dict):
            continue
        for name, value in entries.items():
            if not isinstance(name, str) or (key == 'scores' and name == 'snapshots'):
                continue
            if key == 'cn_observations':
                if isinstance(value, dict) and 'snapshot' in value:
                    yield (key, name, 'snapshot'), value['snapshot']
            elif key != 'x0599' or name == 'snapshot':
                yield (key, name), value


def _section_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')


def _set_section(capture, path, value):
    # Copy only container dictionaries so a published reference never alters the live capture.
    parent = capture
    for key in path[:-1]:
        parent[key] = dict(parent[key])
        parent = parent[key]
    parent[path[-1]] = value


def prepare_snapshot(path, capture, *, share_sections=WRITE_SECTIONS):
    """Freeze content-addressed rows before acquiring the SQLite writer transaction."""
    path = _run_path(path)
    rows = _rows(capture)
    if not isinstance(rows, list) or not rows:
        return None
    records = tuple(rows)
    with _directory(path.parent) as root:
        refs = tuple(_put_row(root, row) for row in records)
        sections = []
        if share_sections:
            for keys, value in _section_paths(capture):
                data = _section_bytes(value)
                if len(data) >= _SECTION_MIN:
                    sections.append((keys, _put_bytes(root, data)))
    return PreparedSnapshot(path, rows, records, refs, tuple(sections))


def write_snapshot(path, capture, *, prepared=None):
    """Publish the run file exclusively and return the SHA-256 of its actual gzip bytes."""
    path = _run_path(path)
    if _FORMAT_KEY in capture:
        raise ValueError('reserved inspection snapshot key')
    if prepared is None:
        prepared = prepare_snapshot(path, capture)
    body = capture
    with _directory(path.parent) as root:
        if prepared is not None:
            rows = _rows(capture)
            if (path != prepared.path or rows is not prepared.rows or len(rows) != len(prepared.records)
                    or any(a is not b for a, b in zip(rows, prepared.records, strict=True))):
                raise ValueError('prepared score snapshots belong to a different capture')
            # Catch disappearance/replacement between preparation and publication without
            # decoding unchanged objects again while SQLite owns the writer transaction.
            for ref in set(prepared.references):
                with _bucket(root, ref[0]) as bucket:
                    _object(bucket, ref)
            body = {_FORMAT_KEY: _FORMAT, **capture,
                    'scores': {**capture['scores'], 'snapshots': {'objects': prepared.references}}}
            if prepared.sections:
                current = dict(_section_paths(capture))
                for keys, ref in prepared.sections:
                    if keys not in current or hashlib.sha256(_section_bytes(current[keys])).hexdigest() != ref[0]:
                        raise ValueError('inspection section changed during preparation')
                    with _bucket(root, ref[0]) as bucket:
                        _object(bucket, ref)
                    _set_section(body, keys, None)
                body[_FORMAT_KEY] = {'version': _SECTIONS, 'references': prepared.sections}
            # Persist new bucket names before publishing a manifest that depends on them.
            with _directory('objects', root) as objects:
                os.fsync(objects)

        def write(output):
            with gzip.GzipFile(filename='', fileobj=output, mode='wb', compresslevel=1, mtime=0) as compressed:
                with io.TextIOWrapper(compressed, encoding='utf-8') as text:
                    # Same JSON separators, key ordering, Unicode, gzip level and trailer
                    # as the historical writer. Small failure captures remain directly readable.
                    json.dump(body, text, ensure_ascii=False, allow_nan=False)

            return _output_digest(output)[0]

        return _publish(root, path.name, write)


def _output_digest(output):
    size = output.tell()
    output.seek(0)
    return hashlib.file_digest(output, 'sha256').hexdigest(), size


@contextmanager
def _bound_source(root, name, expected_sha256):
    if not isinstance(expected_sha256, str) or not _SHA.fullmatch(expected_sha256):
        raise ValueError('invalid inspection snapshot digest')
    with _regular(root, name) as source:
        if hashlib.file_digest(source, 'sha256').hexdigest() != expected_sha256:
            raise ValueError('snapshot hash mismatch')
        source.seek(0)
        yield source


def _reference(item):
    if (not isinstance(item, list) or len(item) != 2 or not isinstance(item[0], str)
            or not _SHA.fullmatch(item[0]) or type(item[1]) is not int or item[1] < 1):
        raise ValueError('invalid score snapshot object reference')
    return tuple(item)


def _manifest(root, run):
    if not isinstance(run, dict):
        raise ValueError('invalid inspection snapshot')
    if _FORMAT_KEY not in run:
        return None
    version = run.pop(_FORMAT_KEY)
    if isinstance(version, dict) and version.get('version') == _SECTIONS:
        sections = version.get('references')
        if not isinstance(sections, list) or not sections or set(version) != {'version', 'references'}:
            raise ValueError('invalid inspection section manifest')
        allowed = {path for path, value in _section_paths(run) if value is None}
        for section in sections:
            if (not isinstance(section, list) or len(section) != 2 or not isinstance(section[0], list)
                    or not all(isinstance(s, str) for s in section[0]) or tuple(section[0]) not in allowed):
                raise ValueError('invalid inspection section path')
            keys = tuple(section[0])
            allowed.remove(keys)
            ref = _reference(section[1])
            with _bucket(root, ref[0]) as bucket:
                _set_section(run, keys, _object(bucket, ref, decode=True))
    elif version != _FORMAT:
        raise ValueError('unknown inspection snapshot format')
    descriptor = _rows(run)
    if not isinstance(descriptor, dict) or set(descriptor) != {'objects'} or not isinstance(descriptor['objects'], list):
        raise ValueError('invalid inspection snapshot manifest')
    return [_reference(item) for item in descriptor['objects']]


def read_snapshot(path, expected_sha256, *, include_history=True):
    """Verify a bound run, reconstructing its original capture in insertion order.

    When only checks or metadata are needed, keep scores.snapshots empty. Shared
    object integrity is still checked; a changed inode/size/mtime/ctime requires
    verification again. Historical full-file gzip digests retain their original meaning.
    """
    path = _run_path(path)
    with _directory(path.parent) as root, _bound_source(root, path.name, expected_sha256) as source:
        with _read_gzip(source) as zipped:
            run = json.load(zipped)
        refs = _manifest(root, run)
        if refs is None:
            if not include_history and isinstance(_rows(run), list):
                run['scores']['snapshots'] = []
            return run
        run['scores']['snapshots'] = []
        for reference in refs:
            with _bucket(root, reference[0]) as bucket:
                row = _object(bucket, reference, decode=include_history)
            if include_history:
                run['scores']['snapshots'].append(row)
        return run


def _write_expanded(root, output, run, refs):
    """Stream the canonical historical JSON, holding at most one decoded score row."""
    def dump(value):
        json.dump(value, text, ensure_ascii=False, allow_nan=False)

    with gzip.GzipFile(filename='', fileobj=output, mode='wb', compresslevel=1, mtime=0) as zipped:
        with io.TextIOWrapper(zipped, encoding='utf-8') as text:
            text.write('{')
            for i, (key, value) in enumerate(run.items()):
                if i:
                    text.write(', ')
                dump(key)
                text.write(': ')
                if key != 'scores':
                    dump(value)
                    continue
                text.write('{')
                for j, (section, original) in enumerate(value.items()):
                    if j:
                        text.write(', ')
                    dump(section)
                    text.write(': ')
                    if section != 'snapshots':
                        dump(original)
                        continue
                    text.write('[')
                    for k, ref in enumerate(refs):
                        if k:
                            text.write(', ')
                        with _bucket(root, ref[0]) as bucket:
                            dump(_object(bucket, ref, decode=True))
                    text.write(']')
                text.write('}')
            text.write('}')


def export_snapshot(path, expected_sha256, destination):
    """Export a standalone, verified legacy gzip, exclusively creating destination."""
    path, destination = _run_path(path), _run_path(destination)
    with _directory(path.parent) as root, _directory(destination.parent) as target:
        # The final link remains exclusive even if another exporter starts after this check.
        try:
            os.stat(destination.name, dir_fd=target, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError(str(destination))
        with _bound_source(root, path.name, expected_sha256) as source:
            def produce(output):
                with _read_gzip(source) as zipped:
                    # The format tag is always the first key in newly published files.
                    # Native historical gzip has no tag. Validate its CRC and trailer
                    # without decoding hundreds of MiB into Python before copying it.
                    prefix = zipped.peek(96)
                    if prefix.startswith(('{"' + _FORMAT_KEY + '":').encode()):
                        run = json.load(zipped)
                        refs = _manifest(root, run)
                        if refs is None:
                            raise ValueError('missing inspection archive version')
                        _write_expanded(root, output, run, refs)
                    else:
                        while zipped.read(_BLOCK):
                            pass
                        source.seek(0)
                        shutil.copyfileobj(source, output, _BLOCK)
                return _output_digest(output)

            digest, size = _publish(target, destination.name, produce)
    return {'path': str(destination), 'sha256': digest, 'bytes': size, 'source_sha256': expected_sha256}
