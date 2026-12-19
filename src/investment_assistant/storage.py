"""Independent SQLite; append-only observations and atomic publication."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

APPLICATION_ID = 1095653460
SCHEMA = """
CREATE TABLE dataset_identity (symbol TEXT PRIMARY KEY);
CREATE TABLE runs (
 id TEXT PRIMARY KEY, target TEXT NOT NULL, started_at TEXT NOT NULL,
 finished_at TEXT, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 reason TEXT, revision TEXT, mode TEXT NOT NULL
);
CREATE UNIQUE INDEX one_writer ON runs(status) WHERE status='running';
CREATE TABLE raw_batches (
 id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, collected_at TEXT NOT NULL,
 source TEXT NOT NULL, source_version TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
 payload TEXT NOT NULL, digest TEXT NOT NULL
);
CREATE TABLE observations (
 id TEXT PRIMARY KEY, date TEXT NOT NULL, close REAL NOT NULL, adj_close REAL NOT NULL,
 source TEXT NOT NULL, source_version TEXT NOT NULL, source_available_at TEXT,
 collected_at TEXT NOT NULL, quality TEXT NOT NULL, raw_batch_id INTEGER NOT NULL
);
CREATE TABLE publications (
 id INTEGER PRIMARY KEY, run_id TEXT NOT NULL UNIQUE, revision TEXT NOT NULL,
 published_at TEXT NOT NULL, payload TEXT NOT NULL
);
"""


def assert_symbol(conn, symbol: str) -> None:
    if symbol not in {"QQQ", "QQQM", "563020", "518850", "BRK-B", "159361", "159209"}:
        raise ValueError("unsupported price dataset")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='dataset_identity'").fetchone():
        bound = conn.execute("SELECT symbol FROM dataset_identity").fetchall()
        if len(bound) != 1 or bound[0][0] != symbol:
            raise ValueError("price dataset symbol mismatch")
    else:
        # Existing task01/02 databases are QQQM; never adopt an unbound one
        # for a new QQQ archive, including empty or failed-first-run databases.
        if symbol != "QQQM":
            raise ValueError("unbound legacy price dataset is reserved for QQQM")
    publication = latest(conn)
    if publication and publication["symbol"] != symbol:
        raise ValueError("price publication symbol mismatch")


def initialize(path: Path, *, symbol: str = "QQQM") -> None:
    path = Path(path).resolve()
    if symbol not in {"QQQ", "QQQM", "563020", "518850", "BRK-B", "159361", "159209"}:
        raise ValueError("unsupported price dataset")
    if path.exists():
        with connection(path, readonly=True) as conn:
            assert_symbol(conn, symbol)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation prevents adopting any existing legacy database.
    with path.open("xb"):
        pass
    with sqlite3.connect(path) as conn:
        conn.execute(f"PRAGMA application_id={APPLICATION_ID}")
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO dataset_identity VALUES (?)", (symbol,))
        conn.execute("PRAGMA journal_mode=WAL")


def restore_scope(path, *, writing=False):
    """Raw recovery images are evidence only. An isolated ledger may not escape its directory."""
    path = Path(path).absolute()
    marker = path.parent / '.restore.json'
    if not marker.exists():
        if not path.is_symlink() or not (path.resolve().parent / '.restore.json').exists():
            return None
        raise ValueError("recovery ledger alias is not a safe route")
    scope = json.loads(marker.read_bytes())
    if scope.get('mode') == 'archive':
        if writing:
            raise ValueError("raw recovery image is read-only; restore with --runnable")
        return scope
    if (scope.get('mode') != 'isolated' or path.name not in scope['ledgers']
            or path.is_symlink() or path.parent.resolve() != Path(scope['primary']).parent):
        raise ValueError("ledger outside isolated recovery scope")
    return scope


def isolated_route(scope, original):
    if not scope:
        return original
    mapped = scope.get('routes', {}).get(original, original)
    path = Path(mapped)
    if (path.parent != Path(scope['primary']).parent or path.name not in scope['ledgers']
            or path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("route outside isolated recovery scope")
    return str(path)


@contextmanager
def connection(path: Path, *, readonly: bool = False):
    restore_scope(path, writing=not readonly)
    path = Path(path).resolve(strict=True)
    conn = sqlite3.connect(path.as_uri() + ("?mode=ro" if readonly else "?mode=rw"), uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    diagnostic_native = None
    try:
        if conn.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
            raise ValueError("refusing database without AlphaNexus-next identity")
        from .diagnostic_store import install

        diagnostic_native = install(conn)
        if readonly:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
        yield conn
        if not readonly:
            from .read_index import maintain
            maintain(conn)
            conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
        if diagnostic_native is not None:
            diagnostic_native.close()


def latest(conn):
    row = conn.execute("SELECT * FROM publications ORDER BY id DESC LIMIT 1").fetchone()
    return json.loads(row["payload"]) if row else None
