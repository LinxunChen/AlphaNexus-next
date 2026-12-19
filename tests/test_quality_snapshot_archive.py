import gzip
import hashlib
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from investment_assistant import quality_snapshot_archive as archive


def _capture(rows):
    return {'version': 'test', 'scores': {'records': [], 'snapshots': rows, 'attempts': []},
            'checks': [{'status': 'pass', 'key': '观察'}], 'protected': {'c': ['原始', None]}}


def _legacy(capture):
    destination = io.BytesIO()
    with gzip.GzipFile(filename='', mode='wb', fileobj=destination, compresslevel=1, mtime=0) as compressed:
        with io.TextIOWrapper(compressed, encoding='utf-8') as text:
            json.dump(capture, text, ensure_ascii=False, allow_nan=False)
    return destination.getvalue()


def _read_file(path):
    with gzip.open(path, 'rt', encoding='utf-8') as source:
        return json.load(source)


def _objects(folder):
    return set(folder.glob('objects/*/*.json.gz'))


def test_roundtrip_preserves_order_bytes_and_reuses_individual_rows(tmp_path):
    first = {'id': 'a', 'collected_at': '2026-11-07', 'payload': {'浮': 1.0, 'x': 'é\n"中'}}
    second = {'payload': {'n': -0.0}, 'id': 'b'}
    capture = _capture([first, second, first])
    path = tmp_path / 'a.json.gz'
    prepared = archive.prepare_snapshot(path, capture)
    assert not path.exists()
    capture['checks'][0]['lifecycle'] = 'persistent'
    digest = archive.write_snapshot(path, capture, prepared=prepared)
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    stored = _read_file(path)
    assert stored['checks'] == capture['checks']
    refs = stored['scores']['snapshots']['objects']
    assert len(refs) == 3
    assert refs[0] == refs[2]
    assert len(_objects(tmp_path)) == 2
    assert _legacy(archive.read_snapshot(path, digest)) == _legacy(capture)
    previous = {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.stat().st_size) for p in _objects(tmp_path)}

    newer = _capture([first, {'id': 'b', 'payload': {'n': 8}}, second])
    another = tmp_path / 'b.json.gz'
    sha = archive.write_snapshot(another, newer)
    assert _legacy(archive.read_snapshot(another, sha)) == _legacy(newer)
    assert len(_objects(tmp_path) - previous.keys()) == 1
    assert previous == {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.stat().st_size) for p in previous}
    assert _legacy(archive.read_snapshot(path, digest)) == _legacy(capture)
    with pytest.raises(FileExistsError):
        archive.write_snapshot(path, newer)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


def test_legacy_sha_and_small_failure_keep_original_encoding(tmp_path):
    capture = _capture([{'payload': '历史原件'}])
    old = tmp_path / 'old.json.gz'
    raw = _legacy(capture)
    old.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    assert archive.read_snapshot(old, digest) == capture
    assert archive.read_snapshot(old, digest, include_history=False)['scores']['snapshots'] == []
    with pytest.raises(ValueError):
        archive.read_snapshot(old, 'a' * 64)
    failure = {'run_id': 'new', 'failure': {'阶段': 'disk'}, 'checks': []}
    failed = tmp_path / 'failed.json.gz'
    sha = archive.write_snapshot(failed, failure)
    assert failed.read_bytes() == _legacy(failure)
    assert archive.read_snapshot(failed, sha, include_history=False) == failure
    assert not _objects(tmp_path)


def test_lightweight_read_verifies_content_after_same_size_replacement(tmp_path, monkeypatch):
    capture = _capture([{'payload': 'aaaaaaaa'}])
    path = tmp_path / 'run.json.gz'
    sha = archive.write_snapshot(path, capture)
    shard, = _objects(tmp_path)
    # A verified inode should not need any gzip object decode on the checks path.
    read_gzip = gzip.GzipFile

    def no_history_decode(*args, **kwargs):
        fd = kwargs.get('fileobj')
        if fd is not None and os.fstat(fd.fileno()).st_ino == shard.stat().st_ino:
            raise AssertionError('warm checks path decompressed history')
        return read_gzip(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(archive.gzip, 'GzipFile', no_history_decode)
        checked = archive.read_snapshot(path, sha, include_history=False)
        assert checked['checks'] == capture['checks']
        assert checked['scores']['snapshots'] == []

    original = shard.stat()
    raw = bytearray(shard.read_bytes())
    raw[-5] ^= 1
    replacement = shard.with_name('substitute')
    replacement.write_bytes(raw)
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    replacement.replace(shard)
    with pytest.raises((OSError, ValueError)):
        archive.read_snapshot(path, sha, include_history=False)
    with pytest.raises((OSError, ValueError)):
        archive.write_snapshot(tmp_path / 'next.json.gz', capture)
    assert not (tmp_path / 'next.json.gz').exists()
    shard.unlink()
    with pytest.raises(FileNotFoundError):
        archive.read_snapshot(path, sha)


def test_shard_paths_are_confined_and_a_missing_prepared_object_blocks_publication(tmp_path):
    capture = _capture([{'id': 'x', 'payload': '中'}])
    path = tmp_path / 'first.json.gz'
    prepared = archive.prepare_snapshot(path, capture)
    shard, = _objects(tmp_path)
    external = tmp_path / 'external'
    shard.replace(external)
    shard.symlink_to(external)
    with pytest.raises(OSError):
        archive.write_snapshot(path, capture, prepared=prepared)
    assert not path.exists()
    shard.unlink()
    with pytest.raises(FileNotFoundError):
        archive.write_snapshot(path, capture, prepared=prepared)
    external.replace(shard)
    sha = archive.write_snapshot(path, capture, prepared=prepared)
    content = _read_file(path)
    content['scores']['snapshots']['objects'][0][0] = '../../../../outside'
    bad = tmp_path / 'bad.json.gz'
    bad.write_bytes(_legacy(content))
    with pytest.raises(ValueError, match='reference'):
        archive.read_snapshot(bad, hashlib.sha256(bad.read_bytes()).hexdigest())
    object_dir = shard.parent
    moved = tmp_path / 'outside-bucket'
    object_dir.rename(moved)
    object_dir.symlink_to(moved, target_is_directory=True)
    with pytest.raises(OSError):
        archive.read_snapshot(path, sha)


def test_interrupted_write_hides_partial_file_and_retry_reuses_complete_shards(tmp_path):
    path = tmp_path / 'retry.json.gz'
    capture = _capture([{'id': 25}])
    prepared = archive.prepare_snapshot(path, capture)
    capture['checks'] = [float('nan')]
    with pytest.raises(ValueError):
        archive.write_snapshot(path, capture, prepared=prepared)
    assert not path.exists()
    assert not list(tmp_path.rglob('.writing-*'))
    shards = _objects(tmp_path)
    capture['checks'] = []
    sha = archive.write_snapshot(path, capture, prepared=prepared)
    assert archive.read_snapshot(path, sha) == capture
    assert _objects(tmp_path) == shards


def test_concurrent_runs_share_one_complete_object_and_own_their_run(tmp_path):
    barrier = Barrier(4)

    def publish(i):
        capture = _capture([{'payload': 'same' * 1000}])
        target = tmp_path / f'{i}.json.gz'
        barrier.wait()
        sha = archive.write_snapshot(target, capture)
        return archive.read_snapshot(target, sha) == capture

    with ThreadPoolExecutor(max_workers=4) as threads:
        assert all(threads.map(publish, range(4)))
    assert len(_objects(tmp_path)) == 1
    assert not list(tmp_path.rglob('.writing-*'))


def test_preparation_is_bound_to_run_and_ordered_input(tmp_path):
    capture = _capture([{'id': 1}, {'id': 2}])
    path = tmp_path / 'run.json.gz'
    prepared = archive.prepare_snapshot(path, capture)
    with pytest.raises(ValueError, match='different capture'):
        archive.write_snapshot(tmp_path / 'other.json.gz', capture, prepared=prepared)
    capture['scores']['snapshots'].reverse()
    with pytest.raises(ValueError, match='different capture'):
        archive.write_snapshot(path, capture, prepared=prepared)
    assert not path.exists()


def test_symlink_run_cannot_read_or_replace_original(tmp_path):
    path = tmp_path / 'original.json.gz'
    sha = archive.write_snapshot(path, _capture([]))
    alias = tmp_path / 'alias.json.gz'
    alias.symlink_to(path)
    with pytest.raises(OSError):
        archive.read_snapshot(alias, sha)
    with pytest.raises(FileExistsError):
        archive.write_snapshot(alias, {'changed': True})
    assert hashlib.sha256(path.read_bytes()).hexdigest() == sha


def test_standalone_export_handles_both_formats_and_never_overwrites(tmp_path):
    capture = _capture([{'id': '从', 'payload': [1.1, None]}, {'payload': '中', 'id': '后'}])
    current = tmp_path / 'current.json.gz'
    sha = archive.write_snapshot(current, capture)
    standalone = tmp_path / 'full.json.gz'
    receipt = archive.export_snapshot(current, sha, standalone)
    assert receipt['source_sha256'] == sha
    assert receipt['bytes'] == standalone.stat().st_size
    assert standalone.read_bytes() == _legacy(capture)
    assert receipt['sha256'] == hashlib.sha256(standalone.read_bytes()).hexdigest()
    with pytest.raises(FileExistsError):
        archive.export_snapshot(current, sha, standalone)

    identical = tmp_path / 'copy.json.gz'
    archive.export_snapshot(standalone, receipt['sha256'], identical)
    assert identical.read_bytes() == standalone.read_bytes()
    next(iter(_objects(tmp_path))).unlink()
    missing = tmp_path / 'missing.json.gz'
    with pytest.raises(FileNotFoundError):
        archive.export_snapshot(current, sha, missing)
    assert not missing.exists()
    assert not list(tmp_path.rglob('.writing-*'))


def test_original_nonlist_and_missing_snapshot_sections_are_preserved(tmp_path):
    for i, capture in enumerate([{'scores': {'snapshots': None}}, {'checks': []}, {'scores': {'snapshots': {'legacy': 1}}}]):
        p = tmp_path / f'{i}.json.gz'
        digest = archive.write_snapshot(p, capture)
        assert archive.read_snapshot(p, digest) == capture
        assert p.read_bytes() == _legacy(capture)
