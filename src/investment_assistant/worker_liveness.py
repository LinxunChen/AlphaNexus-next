"""Queue availability follows the independent heartbeat, not completed work."""
import json
import math
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path


def fresh(value, now):
    try:
        checked = datetime.fromisoformat(value)
        # The heartbeat may commit after the HTTP request captured `now`.
        # Allow only the bounded subsecond read race, not a future clock.
        return (-timedelta(seconds=1) < now - checked < timedelta(seconds=90))
    except (TypeError, ValueError):
        return False


def worker_online(db, now, *, legacy_checked_at=None):
    path = Path(db).resolve()
    if not path.exists():
        return fresh(legacy_checked_at, now)
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('runtime_ticks','runtime_liveness')")}
            if 'runtime_ticks' not in tables:
                return fresh(legacy_checked_at, now)
            tick = conn.execute("SELECT pid,started_at FROM runtime_ticks WHERE mode='scheduled' ORDER BY rowid DESC LIMIT 1").fetchone()
            if not tick:
                return fresh(legacy_checked_at, now)
            if independent_heartbeat(path, tick[0], now):
                return True
            if 'runtime_liveness' not in tables:
                return False
            heartbeat = conn.execute('SELECT checked_at FROM runtime_liveness WHERE pid=?', (tick[0],)).fetchone()
            return bool(heartbeat and fresh(heartbeat[0], now))
    except (OSError, sqlite3.Error):
        return False


def heartbeat_path(db):
    return Path(str(Path(db).resolve()) + '.worker-heartbeat.json')


def publish_heartbeat(db, pid, now):
    """Atomic process evidence stays available while the main database is busy."""
    path = heartbeat_path(db)
    evidence = {'schema': 1, 'pid': pid, 'checked_at': now.isoformat(),
                'continuous_since': now.isoformat(), 'max_gap_seconds': 0}
    try:
        previous = json.loads(path.read_text())
        checked, since, maximum = _continuity_fields(previous, pid)
        elapsed = (now - checked).total_seconds()
        if 0 <= elapsed <= 300:
            evidence.update(continuous_since=since.isoformat(), max_gap_seconds=max(maximum, elapsed))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass  # Legacy or invalid evidence cannot prove earlier continuity.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix=path.name+'.', delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(evidence, stream)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def independent_heartbeat(db, pid, now):
    try:
        value = json.loads(heartbeat_path(db).read_text())
        if isinstance(value, dict) and value.get('pid') == pid and fresh(value.get('checked_at'), now):
            return value['checked_at']
    except (OSError, ValueError):
        pass
    return None


def _continuity_fields(value, pid):
    if value['schema'] != 1 or value['pid'] != pid:
        raise ValueError('unrecognized heartbeat continuity')
    checked = datetime.fromisoformat(value['checked_at'])
    since = datetime.fromisoformat(value['continuous_since'])
    maximum = float(value['max_gap_seconds'])
    if since > checked or not math.isfinite(maximum) or not 0 <= maximum <= 300:
        raise ValueError('invalid continuity interval')
    return checked, since, maximum


def continuous_activity(db, pid, since, until):
    """Bounded process evidence; never claims financial recovery or data coverage."""
    try:
        value = json.loads(heartbeat_path(db).read_text())
        checked, started, maximum = _continuity_fields(value, pid)
        if started <= since <= checked and fresh(value['checked_at'], until):
            return {'basis': 'continuous_worker_heartbeat', 'pid': pid,
                    'continuous_since': started.isoformat(), 'checked_at': checked.isoformat(),
                    'max_gap_seconds': maximum, 'financial_recovery_verified': False}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None
