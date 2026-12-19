"""A release can use exactly the two original producer caches in its own database's shared store."""
import hashlib
import json

import pytest

from investment_assistant.dividend_index import DividendIndex, _release_receipt_caches
from investment_assistant.dividend_quality_model import VERSION
from investment_assistant.pipeline import digest


def layout(directory):
    live, shared = (directory/name for name in ('release','shared'))
    for folder in (live,shared):
        folder.mkdir()
    (shared/'runtime.sqlite').touch()
    (shared/'model-bundles').mkdir()
    caches = [shared/(VERSION+suffix) for suffix in ('-inputs','-quality-inputs')]
    for folder in caches:
        folder.mkdir()
    for item in [*caches, shared/'runtime.sqlite', shared/'model-bundles']:
        (live/item.name).symlink_to(item)
    return live,shared,caches


def test_registers_only_two_canonical_cache_paths(tmp_path):
    live,shared,caches = layout(tmp_path)
    assert _release_receipt_caches(live) == set(caches)
    assert _release_receipt_caches(shared) == set()
    other = tmp_path/'unrelated'
    other.mkdir()
    (live/'unrelated').symlink_to(other)
    assert _release_receipt_caches(live) == set(caches)
    alias = live/caches[0].name
    alias.unlink()
    alias.symlink_to(other)
    assert _release_receipt_caches(live) == {caches[1]}


@pytest.mark.parametrize('redirect', ['primary','bundles','both_wrong_names','shared_cache'])
def test_false_release_aliases_do_not_grant_access(tmp_path,redirect):
    live,shared,caches = layout(tmp_path)
    external = tmp_path/'external'
    external.mkdir()
    for key in ('runtime.sqlite','model-bundles'):
        obj = external/key
        (obj.touch if key.endswith('sqlite') else obj.mkdir)()
    if redirect=='shared_cache':
        for cache in caches:
            cache.rmdir()
            cache.symlink_to(external)
    else:
        for key in ({'primary':['runtime.sqlite'],'bundles':['model-bundles'],
                     'both_wrong_names':['runtime.sqlite','model-bundles']}[redirect]):
            alias=live/key
            alias.unlink()
            alias.symlink_to(external/key)
    assert _release_receipt_caches(live) == set()


def test_read_receipt_rejects_unregistered_folder_and_symlinked_file(tmp_path,monkeypatch):
    live,_,caches=layout(tmp_path)
    monkeypatch.setattr(DividendIndex,'data_root',live)
    monkeypatch.setattr(DividendIndex,'configured_caches',_release_receipt_caches(live))
    body={'target':'2026-12-10'}
    data=json.dumps(body).encode()
    name='macro-'+digest(body)+'.json'
    external=tmp_path/name
    external.write_bytes(data)
    ref={'kind':'dividend_macro_v1','path':str(external),'sha256':hashlib.sha256(data).hexdigest()}
    with pytest.raises(ValueError,match='原始回执丢失或变化'):
        DividendIndex.read_receipt(ref)
    candidate=caches[0]/name
    candidate.symlink_to(external)
    with pytest.raises(ValueError,match='原始回执丢失或变化'):
        DividendIndex.read_receipt(ref)
    candidate.unlink()
    candidate.write_bytes(data)
    assert DividendIndex.read_receipt({**ref,'path':str(candidate)}) == body
    candidate.write_bytes(b'{}')
    with pytest.raises(ValueError,match='原始回执丢失或变化'):
        DividendIndex.read_receipt({**ref,'path':str(candidate)})
