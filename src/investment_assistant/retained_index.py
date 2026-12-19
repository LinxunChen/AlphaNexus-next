"""Derived successful integrity guards, bound to the same SQLite transaction.

Only a complete verification in a writer transaction can publish a receipt.
GETs reuse it while source generations, schema, and implementation match.
Ordinary SQLite edits to either source rows or receipts invalidate reuse.
"""
import hashlib
import json
from pathlib import Path

TABLES = frozenset({
    'observations', 'publications', 'raw_batches', 'score_records', 'score_snapshots',
    'score_history_archives', 'tracking_versions', 'tracking_inputs', 'tracking_accounts',
    'tracking_decisions', 'tracking_executions', 'tracking_events',
    'model_input_checks', 'model_integrity', 'model_activation', 'diagnostic_objects',
})
KEY = 'original-observation-account-guard-v1'


def schema(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS read_cache_retained(key TEXT PRIMARY KEY,token TEXT NOT NULL,implementation TEXT NOT NULL)')
    conn.execute('CREATE TABLE IF NOT EXISTS read_cache_retained_dirty(key TEXT PRIMARY KEY)')


def triggers():
    result = {}
    for op in ('INSERT', 'UPDATE', 'DELETE'):
        name = 'read_cache_retained_' + op.lower()
        refs = ['NEW.key'] if op == 'INSERT' else ['OLD.key'] if op == 'DELETE' else ['OLD.key', 'NEW.key']
        body = "UPDATE read_cache_versions SET generation=generation+1 WHERE name='read_cache_retained';"
        body += ''.join(' INSERT OR IGNORE INTO read_cache_retained_dirty VALUES ('+ref+');' for ref in refs)
        result[name] = f'CREATE TRIGGER "{name}" AFTER {op} ON read_cache_retained BEGIN {body} END'
        name = 'read_cache_retained_dirty_' + op.lower()
        result[name] = (f'CREATE TRIGGER "{name}" AFTER {op} ON read_cache_retained_dirty BEGIN '
                        "UPDATE read_cache_versions SET generation=generation+1 WHERE name='read_cache_retained_dirty'; END")
    result['read_cache_retained_counter_reset'] = (
        'CREATE TRIGGER "read_cache_retained_counter_reset" AFTER UPDATE ON read_cache_versions '
        'WHEN NEW.generation != OLD.generation+1 BEGIN '
        'INSERT OR IGNORE INTO read_cache_retained_dirty SELECT key FROM read_cache_retained; END')
    result['read_cache_retained_counter_delete'] = (
        'CREATE TRIGGER "read_cache_retained_counter_delete" AFTER DELETE ON read_cache_versions BEGIN '
        'INSERT OR IGNORE INTO read_cache_retained_dirty SELECT key FROM read_cache_retained; END')
    return result


def _identity(conn):
    # A token read without a pinned transaction cannot prove what subsequent
    # reads see. Legacy/unmigrated databases always take the original full path.
    if not conn.in_transaction:
        return None
    from .read_index import valid
    native = getattr(conn, 'source', conn)
    if not valid(native):
        return None
    generations = dict(native.execute('SELECT name,generation FROM read_cache_versions'))
    existing = {row[0] for row in native.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    dependencies = TABLES & existing
    # Never reissue a receipt that silently omits a deleted generation row.
    # Missing counters force the original full verification until repaired.
    if any(name not in generations or type(generations[name]) is not int or generations[name] < 0
           for name in dependencies):
        return None
    if hasattr(conn, 'observe'):
        conn.observe(dependencies | {'__schema__', 'read_cache_retained', 'read_cache_retained_dirty'})
    schema_version = native.execute('PRAGMA schema_version').fetchone()[0]
    token = json.dumps([schema_version, sorted((name,generations[name]) for name in dependencies)])
    folder = Path(__file__).resolve().parent
    implementation = hashlib.sha256(b''.join((folder/name).read_bytes() for name in
        ('retained_index.py', 'x0599_runtime.py', 'pipeline.py', 'diagnostic_store.py'))).hexdigest()
    return native, token, implementation


def accepted(conn):
    identity = _identity(conn)
    if identity is None:
        return False
    native, token, implementation = identity
    row = native.execute('SELECT token,implementation FROM read_cache_retained WHERE key=?', (KEY,)).fetchone()
    return bool(row and tuple(row) == (token, implementation)
                and not native.execute('SELECT 1 FROM read_cache_retained_dirty WHERE key=?',(KEY,)).fetchone())


def record(conn):
    if conn.execute('PRAGMA query_only').fetchone()[0]:
        return
    identity = _identity(conn)
    if identity is None:
        return
    native, token, implementation = identity
    native.execute('INSERT OR REPLACE INTO read_cache_retained VALUES (?,?,?)', (KEY,token,implementation))
    native.execute('DELETE FROM read_cache_retained_dirty WHERE key=?',(KEY,))


def refresh(conn):
    if not conn.in_transaction or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='model_activation'").fetchone():
        return
    if accepted(conn):
        return
    from .x0599_runtime import verify_retained
    try:
        verify_retained(conn)
        record(conn)
    except (ValueError, KeyError, TypeError):
        # Cache maintenance must not suppress diagnostic writes about corrupt
        # originals. No successful receipt is issued; consumers still fail.
        pass
