"""Durable notification metadata; never adopt or write a business database."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .storage import connection, isolated_route, restore_scope

APP_ID = 1095653454
VERSION = 'market-digest-v1'
SCHEMA = '''
CREATE TABLE IF NOT EXISTS policy(id INTEGER PRIMARY KEY CHECK(id=1),activated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY,market TEXT,session TEXT,day TEXT,phase TEXT,payload TEXT);
CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY,day TEXT,status TEXT,attempts INTEGER,next_at TEXT,payload TEXT,receipt TEXT);
CREATE TABLE IF NOT EXISTS source_budget(id TEXT PRIMARY KEY,used INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS service_state(id INTEGER PRIMARY KEY CHECK(id=1),checked_at TEXT,error TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
'''


def state_path(primary):
    return Path(str(Path(primary).resolve()) + '.notifications.sqlite')


@contextmanager
def state(primary, *, readonly=False):
    restore_scope(primary, writing=not readonly)
    path = state_path(primary)
    restore_scope(path, writing=not readonly)
    if not path.exists():
        raise FileNotFoundError(path)
    conn = sqlite3.connect(path.as_uri() + ('?mode=ro' if readonly else '?mode=rw'), uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        if conn.execute('PRAGMA application_id').fetchone()[0] != APP_ID:
            raise ValueError('notification database identity mismatch')
        if readonly:
            conn.execute('PRAGMA query_only=ON')
        yield conn
        if not readonly:
            conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def legacy_disabled(conn):
    if (conn.execute("SELECT 1 FROM sqlite_master WHERE name='market_notification_policy'").fetchone()
            and conn.execute('SELECT 1 FROM market_notification_policy WHERE id=1').fetchone()):
        return True
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_origin'").fetchone():
        origin = conn.execute('SELECT path FROM quality_origin LIMIT 1').fetchone()
        if origin:
            try:
                with connection(Path(origin[0]), readonly=True) as primary:
                    return bool(primary.execute("SELECT 1 FROM sqlite_master WHERE name='market_notification_policy'").fetchone())
            except (OSError, ValueError, sqlite3.Error):
                return True  # An unreadable origin must not reopen a legacy sender.
    return False


def install_guards(primary):
    for db in dict.fromkeys(model_routes(primary).values()):
        if db.exists():
            with connection(db) as conn:
                conn.execute('CREATE TABLE IF NOT EXISTS market_notification_policy(id INTEGER PRIMARY KEY CHECK(id=1),primary_path TEXT NOT NULL)')
                conn.execute('INSERT OR IGNORE INTO market_notification_policy VALUES (1,?)', (str(Path(primary).resolve()),))


def model_routes(primary):
    """Registration is authoritative; default companion paths are not activation."""
    scope = restore_scope(primary)
    if scope and scope.get('primary') != str(Path(primary).resolve()):
        raise ValueError('unbound recovery routes; restore with --runnable')
    routes = {'QQQM': Path(primary)}
    with connection(primary, readonly=True) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='observation_models'").fetchone():
            routes.update({r['symbol']: Path(r['path']) for r in conn.execute('SELECT symbol,path FROM observation_models')})
    if scope:
        for path in routes.values():
            if isolated_route(scope, str(path)) != str(path):
                raise ValueError('registered path outside isolated recovery scope')
    return routes


def activate(primary, now):
    """Opt-in once; preserve all accepted receipts and import their daily quota."""
    install_guards(primary)
    path = state_path(primary)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open('xb'):
                pass
        except FileExistsError:
            pass
        else:
            with sqlite3.connect(path) as conn:
                conn.execute(f'PRAGMA application_id={APP_ID}')
                conn.executescript(SCHEMA)
                conn.execute('PRAGMA journal_mode=WAL')
    with state(primary) as conn:
        conn.execute('INSERT OR IGNORE INTO policy VALUES (1,?)', (now.isoformat(),))
        conn.execute("INSERT OR IGNORE INTO settings VALUES ('diagnosis_enabled','true')")
    from .quality_episodes import ensure
    ensure(primary)
    from .exception_notifications import activate as activate_exceptions
    activate_exceptions(primary, now)
    synchronize_legacy(primary)


def synchronize_legacy(primary):
    """Only the business worker calls this, including after new model activation."""
    from zoneinfo import ZoneInfo

    for db in dict.fromkeys(model_routes(primary).values()):
        if not db.exists():
            continue
        # Install the guard before importing. A failed import prevents coordinator
        # startup rather than reopening the old transport paths.
        with connection(db) as business:
            business.execute('CREATE TABLE IF NOT EXISTS market_notification_policy(id INTEGER PRIMARY KEY CHECK(id=1),primary_path TEXT NOT NULL)')
            business.execute('INSERT OR IGNORE INTO market_notification_policy VALUES (1,?)', (str(Path(primary).resolve()),))
            tables = {r[0] for r in business.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ('quality_outbox', 'score_notification_outbox'):
                if table not in tables:
                    continue
                for row in business.execute(f"SELECT * FROM {table} WHERE status IN ('accepted','ambiguous','sending')").fetchall():
                    receipt = json.loads(row['receipt'] or '{}')
                    at = receipt.get('checked_at', row['next_at'])
                    day = datetime.fromisoformat(at).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
                    identity = f'legacy:{db.resolve()}:{table}:{row["id"]}'
                    with state(primary) as metadata:
                        metadata.execute('INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?,?,?)',
                                         (identity, day, 'ambiguous' if row['status'] == 'sending' else row['status'],
                                          row['attempts'], at, '{}', json.dumps(receipt)))
                business.execute(f"UPDATE {table} SET status='suppressed',receipt=json_object('acceptance','not_sent','reason','replaced_by_market_digest','previous_receipt',json(receipt)) WHERE status IN ('pending','failed')")


def read_status(primary):
    """Strictly read-only, including before initialization or if metadata breaks."""
    try:
        with state(primary, readonly=True) as conn:
            policy = conn.execute('SELECT activated_at FROM policy WHERE id=1').fetchone()
            batches = [json.loads(r[0]) for r in conn.execute('SELECT payload FROM batches ORDER BY rowid DESC LIMIT 20')]
            messages = []
            from .notification_receipts import receipt_view
            for row in conn.execute("SELECT * FROM messages WHERE id NOT LIKE 'legacy:%' ORDER BY rowid DESC LIMIT 20"):
                item = dict(row)
                item['payload'] = json.loads(item['payload'])
                item['receipt'] = json.loads(item['receipt']) if item['receipt'] else None
                item['delivery'] = receipt_view(item['status'], item['receipt'], item['attempts'])
                messages.append(item)
            episodes = [json.loads(r[0]) for r in conn.execute('SELECT payload FROM quality_episodes ORDER BY rowid DESC LIMIT 100')] if conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_episodes'").fetchone() else []
            investigations = [{**json.loads(r['payload']), 'status': r['status']} for r in conn.execute('SELECT status,payload FROM quality_agent_runs ORDER BY rowid DESC LIMIT 20')] if episodes else []
            exception_policy = dict(conn.execute('SELECT * FROM exception_policy WHERE id=1').fetchone() or {}) if conn.execute("SELECT 1 FROM sqlite_master WHERE name='exception_policy'").fetchone() else None
            return {'episodes': episodes, 'investigations': investigations, 'version': VERSION, 'status': 'enabled', 'activated_at': policy[0] if policy else None,
                    'exception_policy': exception_policy,
                    'batches': batches, 'messages': messages,
                    'diagnosis_enabled': conn.execute("SELECT value FROM settings WHERE key='diagnosis_enabled'").fetchone()[0] == 'true',
                    'runtime': dict(conn.execute('SELECT * FROM service_state WHERE id=1').fetchone() or {})}
    except FileNotFoundError:
        return {'status': 'not_enabled', 'batches': [], 'messages': []}
    except (OSError, ValueError, sqlite3.Error):
        return {'status': 'unavailable', 'batches': [], 'messages': []}
