import json
import sqlite3

import pytest

from investment_assistant import read_index
from investment_assistant import x0599_runtime as runtime
from investment_assistant.pipeline import digest


def database(tmp_path):
    path=tmp_path/'ledger.sqlite'
    c=sqlite3.connect(path)
    c.row_factory=sqlite3.Row
    c.executescript('CREATE TABLE tracking_accounts(payload TEXT); CREATE TABLE model_activation(payload TEXT);')
    c.execute('INSERT INTO tracking_accounts VALUES (?)',('frozen',))
    c.execute('INSERT INTO model_activation VALUES (?)',(json.dumps({'protected':{'tracking_accounts':{'1':digest(('frozen',))}}}),))
    read_index.install(c)
    c.commit()
    c.execute('BEGIN IMMEDIATE')
    runtime.verify_retained(c)
    read_index.maintain(c)
    c.commit()
    c.close()
    return path


def test_verified_guard_survives_connection_restart(tmp_path,monkeypatch):
    path=database(tmp_path)
    calls=[]
    original=runtime.digest
    monkeypatch.setattr(runtime,'digest',lambda x:(calls.append(x),original(x))[1])
    with sqlite3.connect(path) as c:
        c.row_factory=sqlite3.Row
        c.execute('PRAGMA query_only=ON')
        c.execute('BEGIN')
        runtime.verify_retained(c)
    assert calls==[], 'cold reads must reuse the transaction-bound verified result'


@pytest.mark.parametrize('sql',[
    "UPDATE tracking_accounts SET payload='changed'",
    'DELETE FROM tracking_accounts',
])
def test_native_historical_changes_invalidate_guard(tmp_path,sql):
    path=database(tmp_path)
    with sqlite3.connect(path) as c:
        c.execute(sql)
    with sqlite3.connect(path) as c:
        c.row_factory=sqlite3.Row
        c.execute('BEGIN')
        with pytest.raises(ValueError,match='保护失败'):
            runtime.verify_retained(c)


def test_proof_tampering_forces_full_reverification(tmp_path,monkeypatch):
    path=database(tmp_path)
    calls=[]
    original=runtime.digest
    with sqlite3.connect(path) as c:
        c.execute('UPDATE read_cache_retained SET token=token')
    monkeypatch.setattr(runtime,'digest',lambda x:(calls.append(x),original(x))[1])
    with sqlite3.connect(path) as c:
        c.row_factory=sqlite3.Row
        c.execute('PRAGMA query_only=ON')
        c.execute('BEGIN')
        runtime.verify_retained(c)
    assert len(calls)==1


def test_missing_trigger_never_reuses_old_guard(tmp_path):
    path=database(tmp_path)
    with sqlite3.connect(path) as c:
        c.execute('DROP TRIGGER read_cache_tracking_accounts_update')
        c.execute("UPDATE tracking_accounts SET payload='changed'")
    with sqlite3.connect(path) as c:
        c.row_factory=sqlite3.Row
        c.execute('BEGIN')
        with pytest.raises(ValueError,match='保护失败'):
            runtime.verify_retained(c)


def test_generation_reset_cannot_hide_changed_original(tmp_path):
    path=database(tmp_path)
    with sqlite3.connect(path) as c:
        old=c.execute("SELECT generation FROM read_cache_versions WHERE name='tracking_accounts'").fetchone()[0]
        c.execute("UPDATE tracking_accounts SET payload='changed'")
        c.execute("UPDATE read_cache_versions SET generation=? WHERE name='tracking_accounts'",(old,))
    with sqlite3.connect(path) as c:
        c.row_factory=sqlite3.Row
        c.execute('BEGIN')
        with pytest.raises(ValueError,match='保护失败'):
            runtime.verify_retained(c)


def test_baseline_change_requires_a_new_full_verification(tmp_path,monkeypatch):
    path=database(tmp_path)
    calls=[]
    original=runtime.digest
    with sqlite3.connect(path) as c:
        c.execute('UPDATE model_activation SET payload=payload')
    monkeypatch.setattr(runtime,'digest',lambda x:(calls.append(x),original(x))[1])
    with sqlite3.connect(path) as c:
        c.row_factory=sqlite3.Row
        c.execute('PRAGMA query_only=ON')
        c.execute('BEGIN')
        runtime.verify_retained(c)
    assert len(calls)==1


def test_verifier_never_writes_even_without_query_only_pragma(tmp_path):
    path=database(tmp_path)
    with sqlite3.connect(path) as c:
        c.execute('DELETE FROM read_cache_retained')
    with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as c:
        c.row_factory=sqlite3.Row
        c.execute('BEGIN')
        runtime.verify_retained(c)


def test_unpinned_reads_do_not_accept_a_receipt(tmp_path,monkeypatch):
    path=database(tmp_path)
    calls=[]
    original=runtime.digest
    monkeypatch.setattr(runtime,'digest',lambda x:(calls.append(x),original(x))[1])
    with sqlite3.connect(path) as c:
        c.row_factory=sqlite3.Row
        runtime.verify_retained(c)
    assert len(calls)==1


def test_pinned_receipt_does_not_hide_a_later_concurrent_change(tmp_path):
    path=database(tmp_path)
    with sqlite3.connect(path) as c:
        c.execute('PRAGMA journal_mode=WAL')
    c=sqlite3.connect(path)
    c.row_factory=sqlite3.Row
    c.execute('BEGIN')
    runtime.verify_retained(c)
    with sqlite3.connect(path) as writer:
        writer.execute("UPDATE tracking_accounts SET payload='changed'")
    runtime.verify_retained(c)  # the pinned reader still sees the verified original
    c.rollback()
    c.execute('BEGIN')
    with pytest.raises(ValueError,match='保护失败'):
        runtime.verify_retained(c)
    c.close()


def test_appended_history_is_verified_before_publishing_reusable_guard(tmp_path,monkeypatch):
    path=database(tmp_path)
    calls=[]
    original=runtime.digest
    monkeypatch.setattr(runtime,'digest',lambda x:(calls.append(x),original(x))[1])
    with sqlite3.connect(path) as c:
        c.row_factory=sqlite3.Row
        c.execute("INSERT INTO tracking_accounts VALUES ('new independent observation')")
        read_index.maintain(c)
    assert len(calls)==2
    calls.clear()
    with sqlite3.connect(path) as c:
        c.row_factory=sqlite3.Row
        c.execute('BEGIN')
        runtime.verify_retained(c)
    assert not calls


def test_deleted_generation_cannot_be_reissued_as_an_incomplete_receipt(tmp_path):
    path=database(tmp_path)
    with sqlite3.connect(path) as c:
        c.row_factory=sqlite3.Row
        c.execute("DELETE FROM read_cache_versions WHERE name='tracking_accounts'")
        read_index.maintain(c)
    with sqlite3.connect(path) as c:
        c.execute("UPDATE tracking_accounts SET payload='changed'")
    with sqlite3.connect(path) as c:
        c.row_factory=sqlite3.Row
        c.execute('BEGIN')
        with pytest.raises(ValueError,match='保护失败'):
            runtime.verify_retained(c)
