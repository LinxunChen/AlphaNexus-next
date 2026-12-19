"""Self-contained compressed diagnostic objects with legacy SQL/JSON projections.

Business records stay unchanged. Objects live inside their owning SQLite DB, so
SQLite backup/rollback always includes the complete diagnostic dependency graph.
"""

import gzip
import hashlib
import json
import re
import sqlite3
from datetime import datetime
from functools import lru_cache

MARKER = '{"_diagnostic_object":'
# Inline history stays in SQLite. Compact references still require the verified projection.
CHECKS_EXPR = (f"CASE WHEN substr(r.payload,1,{len(MARKER)})='{MARKER}' THEN diagnostic_checks(r.payload) "
               "ELSE json_extract(r.payload,'$.checks') END")
QUALITY_FROM = re.compile(r"FROM\s+quality_reports\s+r,\s*json_each\((?:diagnostic_checks\(r\.payload\)|"
                          + re.escape(CHECKS_EXPR) + r")\)\s+j\b")
SCHEMA = """CREATE TABLE IF NOT EXISTS diagnostic_objects(
 sha256 TEXT PRIMARY KEY, raw_bytes INTEGER NOT NULL, encoded_sha256 TEXT NOT NULL, data BLOB NOT NULL,
 checks_json TEXT, checks_sha256 TEXT)"""


def ensure_schema(conn):
    conn.execute(SCHEMA)
    names = {r[1] for r in conn.execute("PRAGMA table_info(diagnostic_objects)")}
    for name in ("checks_json", "checks_sha256"):
        if name not in names:
            conn.execute("ALTER TABLE diagnostic_objects ADD COLUMN " + name + " TEXT")



def is_reference(raw):
    return isinstance(raw, str) and raw.startswith(MARKER)


def load_text(conn, raw):
    if not is_reference(raw):
        return raw
    item = json.loads(raw)
    row = conn.execute("SELECT raw_bytes,encoded_sha256,data FROM diagnostic_objects WHERE sha256=?",
                       (item["_diagnostic_object"],)).fetchone()
    if row is None or hashlib.sha256(row[2]).hexdigest() != row[1]:
        raise ValueError("diagnostic object missing or corrupt")
    content = gzip.decompress(row[2])
    if len(content) != row[0] or hashlib.sha256(content).hexdigest() != item["_diagnostic_object"]:
        raise ValueError("diagnostic raw fingerprint changed")
    return content.decode("utf-8")


def encode(conn, raw):
    if is_reference(raw):
        raw = load_text(conn, raw)
    if not isinstance(raw, str) or len(raw.encode()) < 16384:
        return raw
    content = raw.encode("utf-8")
    compressed = gzip.compress(content, compresslevel=1, mtime=0)
    if len(compressed) + 1024 >= len(content):
        return raw
    value = json.loads(raw)
    if not isinstance(value, dict) or "_diagnostic_object" in value:
        raise ValueError("diagnostic payload must be a plain JSON object")
    key = hashlib.sha256(content).hexdigest()
    ensure_schema(conn)
    checks_json = json.dumps(value['checks'], ensure_ascii=False, allow_nan=False) if 'checks' in value else None
    checks_sha = hashlib.sha256((checks_json or '').encode()).hexdigest()
    conn.execute("INSERT OR IGNORE INTO diagnostic_objects(sha256,raw_bytes,encoded_sha256,data,checks_json,checks_sha256) VALUES (?,?,?,?,?,?)",
                 (key, len(content), hashlib.sha256(compressed).hexdigest(), compressed, checks_json, checks_sha))
    conn.execute("UPDATE diagnostic_objects SET checks_json=?,checks_sha256=? WHERE sha256=? AND checks_sha256 IS NULL",
                 (checks_json, checks_sha, key))
    # Indexed fields remain visible even to basic SQL tools. Large arrays and
    # ledgers are expanded by the application connection/diagnostic_json UDF.
    summary = {k: v for k, v in value.items() if k not in {"checks", "protected", "events", "unrechecked"}}
    if "runtime_status" in value:
        summary = {k: value[k] for k in ("runtime_status", "daily_status") if k in value}
    envelope = json.dumps({"_diagnostic_object": key, "_diagnostic_checks_sha256": checks_sha, **summary},
                          ensure_ascii=False, allow_nan=False)
    return envelope


class DiagnosticReader:
    def __init__(self, native, clear):
        self.native, self.clear = native, clear

    def close(self):
        self.clear()
        self.native.close()


def admission_candidate(raw, symbol):
    from .score_admission import admission_candidate as eligible
    return eligible(json.loads(raw), symbol)


@lru_cache(maxsize=512)
def _small_candidate(raw, symbol):
    return admission_candidate(raw, symbol)


def install(conn):
    """Preserve sqlite3.Row and existing consumers; resolve only our explicit marker."""
    # A Web reader can be borrowed by different request threads under its
    # existing lock. Its JSON evaluator must follow the same lifetime/thread rule.
    native = sqlite3.connect(":memory:", check_same_thread=False)

    @lru_cache(maxsize=2)
    def expand(raw):
        return load_text(conn, raw)

    def factory(cursor, row):
        return sqlite3.Row(cursor, tuple(expand(value) if is_reference(value) else value for value in row))

    @lru_cache(maxsize=16)
    def checks(raw):
        if is_reference(raw):
            item = json.loads(raw)
            expected = item.get('_diagnostic_checks_sha256')
            if expected:
                row = conn.execute("SELECT checks_json,checks_sha256 FROM diagnostic_objects WHERE sha256=?",
                                   (item['_diagnostic_object'],)).fetchone()
                if (row is None or row[1] != expected
                        or hashlib.sha256((row[0] or '').encode()).hexdigest() != expected):
                    raise ValueError('diagnostic check projection changed')
                return row[0]
            raw = expand(raw)  # Legacy compact envelopes remain readable.
        return native.execute("SELECT json_extract(?,'$.checks')", (raw,)).fetchone()[0]

    def clear():
        expand.cache_clear()
        checks.cache_clear()

    conn.create_function('audit_candidate', 2,
                         lambda raw, symbol: _small_candidate(raw, symbol) if len(raw) <= 4096 else admission_candidate(raw, symbol),
                         deterministic=True)
    from .source_issues import lifecycle_state
    conn.create_function('source_lifecycle_state', 3, lifecycle_state, deterministic=True)
    conn.create_function('audit_visible', 2, lambda stamp, cutoff:
                         cutoff is None or datetime.fromisoformat(stamp) <= datetime.fromisoformat(cutoff), deterministic=True)
    conn.row_factory = factory
    conn.create_function("diagnostic_json", 1, lambda raw: expand(raw) if is_reference(raw) else raw, deterministic=True)
    conn.create_function("diagnostic_checks", 1, checks, deterministic=True)
    conn.create_function("diagnostic_summary", 1, lambda raw: native.execute(
        "SELECT json_remove(?,'$.checks','$.protected','$.events','$.unrechecked')",
        (expand(raw) if is_reference(raw) else raw,)).fetchone()[0], deterministic=True)
    # Preserve SQLite's native JSON functions/optimizer for per-check predicates.
    return DiagnosticReader(native, clear)



def migrate(conn):
    """Caller owns transaction and service maintenance; preserve every rowid/raw byte."""
    results = []
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("runtime_ticks", "quality_reports"):
        if table not in tables:
            continue
        # Disable the row projection only for this migration cursor, so old
        # references can be distinguished from original inline JSON.
        cursor = conn.cursor()
        cursor.row_factory = None
        rows = cursor.execute(f"SELECT rowid FROM {table} WHERE payload IS NOT NULL").fetchall()
        raw_bytes, inline_bytes, changed = 0, 0, 0
        for (rowid,) in rows:
            raw = cursor.execute(f"SELECT payload FROM {table} WHERE rowid=?", (rowid,)).fetchone()[0]
            old = load_text(conn, raw)
            packed = encode(conn, raw)
            raw_bytes += len(old.encode())
            inline_bytes += len(packed.encode())
            if packed != raw:
                conn.execute(f"UPDATE {table} SET payload=? WHERE rowid=?", (packed, rowid))
                if load_text(conn, packed) != old:
                    raise ValueError("diagnostic migration changed original bytes")
                changed += 1
        results.append(dict(table=table, rows=len(rows), compressed_rows=changed,
                            raw_bytes=raw_bytes, inline_bytes=inline_bytes))
    return results
