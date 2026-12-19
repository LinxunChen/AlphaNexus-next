"""SQLite snapshot projections; never cache time-dependent decisions.

Each persistent read connection pins its own data_version inside a transaction.
Transactional table generations invalidate only dependent results, including
UPDATE/DELETE of old rows. Legacy databases retain whole-database invalidation.
No TTL, max(rowid), or file-mtime approximation is used. Unscoped callers
retain normal connections.
"""
import pickle
import re
import sqlite3
import sys
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import datetime
from functools import wraps
from hashlib import sha256
from itertools import chain
from pathlib import Path
from sys import getsizeof
from threading import RLock

from .diagnostic_store import QUALITY_FROM as _QUALITY_FROM

_ACTIVE: "ContextVar[WebReadCache | None]" = ContextVar('web_read_cache', default=None)
_INSTALL_LOCK = RLock()
_VOLATILE = re.compile(r"\b(random|randomblob|current_timestamp|current_date|current_time)\b|['\"]now['\"]", re.I)
_QUALITY_RULES = "IN ('source_reread','source_revision','snapshot_recompute','append_only')"


class _QualityChecks:
    """An exact, bounded SQL projection of one pinned diagnostic snapshot.

    The existing admission SQL still runs with all its predicates and ordering.
    Only the repeated JSON expansion is materialized, never its decision/result.
    """

    def __init__(self, source, limit):
        self.db = sqlite3.connect(':memory:', check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        from .diagnostic_store import admission_candidate
        self.db.create_function('audit_candidate', 2, admission_candidate, deterministic=True)
        self.db.create_function('audit_visible', 2, lambda stamp, cutoff:
                                cutoff is None or datetime.fromisoformat(stamp) <= datetime.fromisoformat(cutoff), deterministic=True)
        try:
            self.db.executescript('''
                CREATE TABLE quality_reports(run_id,finished_at);
                CREATE TABLE quality_checks(report_rowid INTEGER,key,value TEXT);
            ''')
            self.db.executemany('INSERT INTO quality_reports(rowid,run_id,finished_at) VALUES (?,?,?)',
                                source.execute('SELECT rowid,run_id,finished_at FROM quality_reports'))
            scan = """SELECT r.rowid,j.key,j.value FROM quality_reports r,
                json_each(diagnostic_checks(r.payload)) j
                WHERE substr(json_extract(j.value,'$.rule'),1,instr(json_extract(j.value,'$.rule')||':',':')-1)
                IN ('source_reread','source_revision','snapshot_recompute','append_only')"""
            size = 0
            for row in source.execute(scan):
                size += 160 + len(row[2].encode('utf-8'))
                if size > limit:
                    raise OverflowError('diagnostic projection exceeds bounded Web memory')
                self.db.execute('INSERT INTO quality_checks VALUES (?,?,?)', tuple(row))
            self.db.execute('CREATE INDEX quality_report_checks ON quality_checks(report_rowid,key)')
            self.db.commit()
        except BaseException:
            self.close()
            raise

    def execute(self, sql, parameters):
        rewritten = _QUALITY_FROM.sub(
            'FROM quality_reports r JOIN quality_checks j ON r.rowid=j.report_rowid', sql, count=1)
        return self.db.execute(rewritten, parameters)

    def close(self):
        self.db.close()


class _Rows:
    def __init__(self, rows, description):
        self.rows = iter(rows)
        self.description = description
        self.rowcount = -1
        self.lastrowid = None

    def __iter__(self):
        return self

    def __next__(self):
        return next(self.rows)

    def fetchone(self):
        return next(self.rows, None)

    def fetchall(self):
        return list(self.rows)

    def fetchmany(self, size=1):
        result = []
        for _ in range(size):
            row = self.fetchone()
            if row is None:
                break
            result.append(row)
        return result


class _Reader:
    def __init__(self, path, cache):
        self.path = path
        stat = path.stat()
        self.identity = (stat.st_dev, stat.st_ino)
        self.cache = cache
        self.source = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=5, check_same_thread=False)
        self.source.row_factory = sqlite3.Row
        from .diagnostic_store import install
        self.diagnostics = install(self.source)
        self.source.execute('PRAGMA query_only=ON')
        self.version = None
        self.wal = self.source.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        self.verified = {}
        self.schema = None
        self.index_valid = False
        self.generations = {}
        self.query_deps: OrderedDict = OrderedDict()
        self.projection_deps: OrderedDict = OrderedDict()
        self.captures = []
        self.references = 0
        self.quality = None

    def begin(self):
        self.source.execute('BEGIN')
        # This PRAGMA pins the read snapshot; later commits are seen next request.
        version = self.source.execute('PRAGMA data_version').fetchone()[0]
        if self.source.execute('PRAGMA application_id').fetchone()[0] != 1095653460:
            raise ValueError('refusing database without AlphaNexus-next identity')
        schema = self.source.execute('PRAGMA schema_version').fetchone()[0]
        if schema != self.schema:
            from .read_index import valid
            self.index_valid = valid(self.source)
            self.schema = schema
            self.query_deps.clear()
            self.projection_deps.clear()
            self.cache.discard(self.path)
            self.verified.clear()
        generations = (dict(self.source.execute('SELECT name,generation FROM read_cache_versions'))
                       if self.index_valid else {})
        if self.generations and version != self.version and (
                generations == self.generations or any(generations.get(k, -1) < v for k, v in self.generations.items())):
            # Counter resets or untracked metadata writes are not a reuse proof.
            self.diagnostics.clear()
            self.cache.discard(self.path)
            self.verified.clear()
        diagnostic_changed = self.generations.get('diagnostic_objects') != generations.get('diagnostic_objects')
        self.generations = generations
        for key in list(self.cache.rows):
            if key[0] != self.path:
                continue
            dependencies = {name for name, value in key[1][1]} if isinstance(key[1][1], tuple) else {'*'}
            if key[1] != self.token(dependencies):
                self.cache.size -= self.cache.rows.pop(key)[2]
        if version != self.version:
            if not self.index_valid:
                self.cache.discard(self.path)
                self.verified.clear()
            if not self.index_valid or diagnostic_changed:
                self.diagnostics.clear()
            self.version = version

    def token(self, dependencies):
        if not self.index_valid or any(d not in self.generations and d != '__schema__' for d in dependencies):
            return (self.schema, self.version)
        return (self.schema, tuple(sorted((d, self.generations.get(d, self.schema)) for d in dependencies)))

    def observe(self, dependencies):
        for capture in self.captures:
            capture.update(dependencies)

    @contextmanager
    def capture(self):
        dependencies: set[str] = set()
        self.captures.append(dependencies)
        try:
            yield dependencies
        finally:
            self.captures.pop()

    def dependencies(self, sql, parameters):
        if sql in self.query_deps:
            self.query_deps.move_to_end(sql)
            return self.query_deps[sql]
        result = set()
        def authorize(action, first, second, database, trigger):
            if action == sqlite3.SQLITE_READ and first not in {'json_each', 'json_tree'}:
                result.add('__schema__' if first in {'sqlite_master','sqlite_schema'} else first)
                if database not in {'main', None}:
                    result.add('*')
            if action == sqlite3.SQLITE_FUNCTION and (second or '').startswith('diagnostic_'):
                result.update({'diagnostic_objects'} if 'diagnostic_objects' in self.generations else set())
            return sqlite3.SQLITE_OK
        self.source.set_authorizer(authorize)
        try:
            # The authorizer runs during preparation. Plan literals are not
            # stored diagnostics and must never pass through the row factory.
            self.source.execute('EXPLAIN ' + sql, parameters).close()
        finally:
            self.source.set_authorizer(None)
        # Row-factory expansion has an implicit diagnostic object dependency.
        if result & {'quality_reports','runtime_ticks'}:
            result.update({'diagnostic_objects'} if 'diagnostic_objects' in self.generations else set())
        if _QUALITY_FROM.search(sql):
            result.add('read_cache_quality')
        self.query_deps[sql] = result
        if len(self.query_deps) > 512:
            self.query_deps.popitem(last=False)
        return result

    def execute(self, sql, parameters=()):
        # Only deterministic SELECT rows are reusable. Clock-dependent decisions
        # remain ordinary Python on each request, or parameterized SQL.
        if not sql.lstrip().upper().startswith('SELECT ') or _VOLATILE.search(sql):
            return self.source.execute(sql, parameters)
        try:
            bindings = tuple(sorted(parameters.items())) if isinstance(parameters, dict) else tuple(parameters)
            dependencies = self.dependencies(sql, parameters)
            self.observe(dependencies)
            key = (self.path, self.token(dependencies), sql, bindings)
            hash(key)
        except TypeError:
            return self.source.execute(sql, parameters)
        found = self.cache.rows.get(key)
        if found is not None:
            self.cache.hits += 1
            self.cache.rows.move_to_end(key)
            return _Rows(found[0], found[1])
        self.cache.misses += 1
        if self.index_valid and _QUALITY_FROM.search(sql):
            from .read_index import rewrite
            cursor = self.source.execute(rewrite(self.source, sql), parameters)
        elif _QUALITY_RULES in sql and _QUALITY_FROM.search(sql):
            if self.quality is None:
                try:
                    self.quality = _QualityChecks(self.source, self.cache.limit // 2)
                except OverflowError:
                    self.quality = False
            cursor = (self.quality.execute(sql, parameters) if isinstance(self.quality, _QualityChecks) else self.source.execute(sql, parameters))
        else:
            cursor = self.source.execute(sql, parameters)
        rows, size = [], 0
        for row in cursor:
            rows.append(row)
            size += 96+len(row)*8+sum(getsizeof(v) for v in row)
            if size > self.cache.limit // 64 or self.captures:
                # Preserve streaming/early-break behavior for large evidence.
                return _Rows(chain(rows, cursor), cursor.description)
        frozen_rows = tuple(rows)
        self.cache.rows[key] = (frozen_rows, cursor.description, size)
        self.cache.size += size
        self.cache.trim()
        return _Rows(frozen_rows, cursor.description)

    def __getattr__(self, name):
        return getattr(self.source, name)

    def close(self):
        self.clear_projection()
        self.source.close()
        self.diagnostics.close()

    def clear_projection(self):
        if self.quality:
            self.quality.close()
        self.quality = None


class WebReadCache:
    def __init__(self, *, max_bytes=48*1024*1024):
        with _INSTALL_LOCK:
            install_read_adapters()
        self.limit = max_bytes
        self.rows = OrderedDict()
        self.readers = {}
        self.borrowed = set()
        self.request_proofs: dict = {}
        self.price_proofs: OrderedDict = OrderedDict()
        self.size = 0
        self.hits = self.misses = 0
        # Coalesce concurrent cold reads; query-only transactions never block WAL
        # writers. Static resources and POST queues do not acquire this lock.
        self.lock = RLock()

    @contextmanager
    def scope(self):
        with self.lock:
            if _ACTIVE.get() is self:
                yield self
                return
            token = _ACTIVE.set(self)
            try:
                yield self
            finally:
                try:
                    for path in self.borrowed:
                        self.readers[path].source.rollback()
                        self.readers[path].references = 0
                finally:
                    self.request_proofs.clear()
                    self.borrowed.clear()
                    _ACTIVE.reset(token)

    def reader(self, path):
        path = Path(path).resolve(strict=True)
        stat = path.stat()
        reader = self.readers.get(path)
        if reader and reader.identity != (stat.st_dev, stat.st_ino):
            if path in self.borrowed:
                raise sqlite3.OperationalError('database replaced during read')
            reader.close()
            self.discard(path)
            del self.readers[path]
            reader = None
        if reader is None:
            reader = self.readers[path] = _Reader(path, self)
        if path not in self.borrowed:
            self.borrowed.add(path)
            reader.begin()
        reader.references += 1
        return reader

    def release(self, reader):
        reader.references -= 1
        # Keep each database pinned for the entire request, even between
        # sequential component borrows. Writers continue normally in WAL mode.
        if reader.references < 0:
            raise RuntimeError('unbalanced read connection')
        if reader.references == 0 and not reader.wal:
            reader.source.rollback()
            self.borrowed.remove(reader.path)

    def discard(self, path):
        if path in self.readers:
            self.readers[path].clear_projection()
        for key in [key for key in self.rows if key[0] == path]:
            self.size -= self.rows.pop(key)[2]

    def trim(self):
        # Decoded charts replace their raw rows. Prefer discarding cheap SQL
        # rows over making another asset's one-use query evict that full decode.
        # Allow a full multi-asset page of small queries to survive a second
        # request. The byte budget still applies even below this row limit.
        while self.size > self.limit or len(self.rows) > 2048:
            victim = next((key for key in self.rows if isinstance(key[2], str)), next(iter(self.rows)))
            self.size -= self.rows.pop(victim)[2]

    def close(self):
        with self.lock:
            for reader in self.readers.values():
                reader.close()
            self.readers.clear()
            self.rows.clear()
            self.price_proofs.clear()
            self.borrowed.clear()
            self.size = 0


def current_reader(path):
    cache = _ACTIVE.get()
    return cache.reader(path) if cache is not None else None


@contextmanager
def projected_reads(*paths):
    """Share one ledger projection across a read-only calculation phase.

    Pin only the explicitly shared ledgers; companion connections retain
    their ordinary lifetime. Do not keep this scope across provider requests.
    """
    cache = WebReadCache(max_bytes=96 * 1024 * 1024)
    try:
        with cache.scope(), ExitStack() as pins:
            for path in dict.fromkeys(Path(p).resolve() for p in paths):
                pins.enter_context(connection(path, readonly=True))
            yield
    finally:
        cache.close()


def pinned_reader(conn):
    return isinstance(conn, _Reader) and _ACTIVE.get() is conn.cache and conn.path in conn.cache.borrowed


def frozen_projection(function):
    """Memoize pure transforms of complete, ordered in-memory inputs only.

    No files, queries, admission decisions or wall clock reads belong inside
    this adapter. The key includes types and order, not a supplier's claimed
    digest. The cache shares the existing byte budget and stores owned copies.
    """
    @wraps(function)
    def read(*args, **kwargs):
        cache = _ACTIVE.get()
        if cache is None:
            return function(*args, **kwargs)
        key = (None, sha256(pickle.dumps((args, kwargs), protocol=5)).digest(), function)
        found = cache.rows.get(key)
        if found is not None:
            cache.hits += 1
            cache.rows.move_to_end(key)
            return pickle.loads(found[0])
        cache.misses += 1
        result = function(*args, **kwargs)
        encoded = pickle.dumps(result, protocol=5)
        size = len(encoded) + 160
        if size <= cache.limit // 8:
            cache.rows[key] = (encoded, None, size)
            cache.size += size
            cache.trim()
        return result
    return read


def request_proof(key, check):
    """Share identical evidence only inside the current read, never between requests."""
    cache = _ACTIVE.get()
    if cache is None:
        return check()
    if key not in cache.request_proofs:
        cache.request_proofs[key] = pickle.dumps(check(), protocol=5)
    return pickle.loads(cache.request_proofs[key])


def verified_daily_prices(payload, identity, verify):
    """Reuse only the exact daily payload with both provider objects still byte-identical."""
    from .tiingo_prices import CACHE

    cache = _ACTIVE.get()
    receipt = payload.get("source_receipt") or {}
    if cache is None or "opening_price_receipt" in payload or not receipt:
        return verify(payload)

    def objects():
        hashes = [receipt[part]["raw_sha256"] for part in ("identity", "prices")]
        if any(not re.fullmatch("[a-f0-9]{64}", h) for h in hashes):
            raise ValueError("invalid Tiingo evidence hash")
        return tuple(sha256((CACHE / "objects" / (h + ".gz")).read_bytes()).digest() for h in hashes)

    key = (identity, verify, objects())
    if key not in cache.price_proofs:
        result = verify(payload)
        if objects() != key[2]:
            raise ValueError("Tiingo evidence changed during verification")
        cache.price_proofs[key] = result
        if len(cache.price_proofs) > 32:
            cache.price_proofs.popitem(last=False)
    cache.price_proofs.move_to_end(key)
    return cache.price_proofs[key]


def verified_read(conn, verification):
    """Reuse a successful guard only while all tables it actually read match."""
    if isinstance(conn, _Reader) and _ACTIVE.get() is conn.cache:
        previous = conn.verified.get(verification)
        if previous and previous[0] == conn.token(previous[1]):
            conn.observe(previous[1])
            return
        with conn.capture() as dependencies:
            verification(conn)
        conn.verified[verification] = (conn.token(dependencies), dependencies)
    else:
        verification(conn)


def snapshot_projection(function):
    """Reuse decoded, time-independent tracking data; return owned copies."""
    @wraps(function)
    def read(conn, *args, **kwargs):
        if not isinstance(conn, _Reader) or _ACTIVE.get() is not conn.cache or kwargs.get('include_inputs', True):
            return function(conn, *args, **kwargs)
        cache = conn.cache
        identity = (function, args, tuple(sorted(kwargs.items())))
        dependencies = conn.projection_deps.get(identity, {'*'})
        key = (conn.path, conn.token(dependencies), function, args, tuple(sorted(kwargs.items())))
        found = cache.rows.get(key)
        if found is not None:
            cache.hits += 1
            cache.rows.move_to_end(key)
            conn.observe(dependencies)
            return pickle.loads(found[0])
        with conn.capture() as dependencies:
            result = function(conn, *args, **kwargs)
        conn.projection_deps[identity] = dependencies
        conn.projection_deps.move_to_end(identity)
        if len(conn.projection_deps) > 512:
            conn.projection_deps.popitem(last=False)
        key = (conn.path, conn.token(dependencies), function, args, tuple(sorted(kwargs.items())))
        # Bytes are produced and consumed only in this process, never loaded
        # from disk or user input. A compact value copy avoids re-decoding huge
        # historical seed metadata and keeps each caller's objects independent.
        encoded = pickle.dumps(result, protocol=5)
        size = len(encoded)+64
        if size <= cache.limit // 2:
            cache.rows[key] = (encoded, None, size)
            cache.size += size
            cache.trim()
        return result
    return read


# These adapters are installed by a read cache. Unscoped calls use the originals.
# Protected model/source files remain byte-identical; no attestation is changed.
_ORIGINAL_CONNECTION = None
_INSTALLED = False


@contextmanager
def connection(path, *, readonly=False):
    if readonly:
        reader = current_reader(path)
        if reader is not None:
            try:
                yield reader
            finally:
                reader.cache.release(reader)
            return
    if _ORIGINAL_CONNECTION is None:
        from .storage import connection as original
    else:
        original = _ORIGINAL_CONNECTION
    with original(path, readonly=readonly) as conn:
        yield conn


def install_read_adapters():
    global _INSTALLED, _ORIGINAL_CONNECTION
    if _INSTALLED:
        return
    from . import a500_pb_cycle_model, futu_pb, source_admission, storage, tracking, x0599_runtime
    _ORIGINAL_CONNECTION = storage.connection
    original_tracking = tracking.read_tracking
    original_verify = x0599_runtime.verify_retained
    cached_tracking = snapshot_projection(original_tracking)

    @wraps(original_verify)
    def verify(conn):
        return verified_read(conn, original_verify)

    replacements = {_ORIGINAL_CONNECTION: connection, original_tracking: cached_tracking, original_verify: verify}
    # Only data transformations. Re-read the actual inputs and compare the
    # canonical digest to the supplied proof on every admission. No model
    # identity, source selection, eligibility or cutoff result is retained.
    for transform in (futu_pb.parse_pb, a500_pb_cycle_model.components, source_admission._hash):
        replacements[transform] = frozen_projection(transform)
    # Existing from-imports and subsequent lazy imports must use the same adapter.
    # Identity matching changes only these read helpers, never writers.
    for name, module in tuple(sys.modules.items()):
        if not name.startswith('investment_assistant.') or module is None or name == __name__:
            continue
        for key, value in tuple(vars(module).items()):
            if callable(value):
                try:
                    replacement = replacements.get(value)
                except TypeError:
                    continue
                if replacement is not None:
                    setattr(module, key, replacement)
    _INSTALLED = True
