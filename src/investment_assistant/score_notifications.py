"""One durable alert per new original daily score; transport shared with quality."""
import json
from datetime import datetime, timedelta
from typing import Any

from .market_clock import sessions, timing
from .notification_presentation import score_notification_content
from .pipeline import digest
from .score_admission import score_eligible
from .storage import assert_symbol, connection

SCHEMA = '''
CREATE TABLE IF NOT EXISTS score_notification_policy(id INTEGER PRIMARY KEY CHECK(id=1), activated_at TEXT NOT NULL, baseline_rowid INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS score_notification_events(id TEXT PRIMARY KEY, record_id TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS score_notification_outbox(id TEXT PRIMARY KEY, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_at TEXT NOT NULL, receipt TEXT);
'''


def activate(path, now, *, symbol="QQQM"):
    """Idempotent startup baseline: never enqueue old scores during deployment."""
    with connection(path, readonly=True) as conn:
        assert_symbol(conn, symbol)
    with connection(path) as conn:
        conn.executescript(SCHEMA)
        conn.execute('BEGIN IMMEDIATE')
        baseline = (conn.execute('SELECT max(rowid) FROM score_records').fetchone()[0] or 0
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_records'").fetchone() else 0)
        conn.execute('INSERT OR IGNORE INTO score_notification_policy VALUES (1,?,?)', (now.isoformat(), baseline))


def enqueue_score(conn, record, now):
    if record.get('notification_baseline'):
        return
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_notification_policy'").fetchone():
        return
    policy = conn.execute('SELECT * FROM score_notification_policy WHERE id=1').fetchone()
    rowid = conn.execute('SELECT rowid FROM score_records WHERE id=?', (record['record_id'],)).fetchone()[0]
    if (record['record_kind'] != 'original' or rowid <= policy['baseline_rowid']
            or now < datetime.fromisoformat(policy['activated_at'])
            or record['date'] != timing(now, 'CN' if record['symbol'] in {'563020','518850','159361','159209'} else 'US')['expected_session'] or not score_eligible(conn, record, now=now)):
        return
    previous = None
    for row in conn.execute("SELECT payload FROM score_records WHERE symbol=? AND model_version=? AND date<? AND record_kind='original' ORDER BY date DESC,rowid DESC",
                            (record['symbol'], record['model_version'], record['date'])):
        value = json.loads(row[0])
        if value.get('model_definition_id') == record.get('model_definition_id') and score_eligible(conn, value, now=now):
            previous = value
            break
    delta = record['score'] - previous['score'] if previous else None
    reasons = (['score_change'] if delta is not None and abs(delta) > 1 else []) + (['high_score'] if record['score'] >= 6 else [])
    if not reasons:
        return
    event = {'record_id': record['record_id'], 'snapshot_id': record['input_snapshot_id'],
             'symbol': record['symbol'], 'model_version': record['model_version'], 'date': record['date'],
             'score': record['score'], 'previous_date': previous['date'] if previous else None,
             'previous_score': previous['score'] if previous else None, 'change': delta, 'reasons': reasons,
             'sessions': len(sessions(previous['date'], record['date'], 'CN' if record['symbol'] in {'563020','518850','159361','159209'} else 'US'))-1 if previous else None}
    event_id = digest(['score-alert-v1', record['symbol'], record['model_version'], record['date']])
    conn.execute('INSERT OR IGNORE INTO score_notification_events VALUES (?,?,?,?)',
                 (event_id, record['record_id'], now.isoformat(), json.dumps(event, ensure_ascii=False)))
    conn.execute("INSERT OR IGNORE INTO score_notification_outbox(id,status,next_at) VALUES (?,'pending',?)", (event_id, now.isoformat()))


def read_notifications(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_notification_outbox'").fetchone():
        return []
    result = []
    for row in conn.execute('SELECT o.*,e.payload FROM score_notification_outbox o JOIN score_notification_events e ON e.id=o.id ORDER BY o.rowid DESC LIMIT 30'):
        item = dict(row)
        item['event'] = json.loads(item.pop('payload'))
        item['receipt'] = json.loads(item['receipt']) if item['receipt'] else None
        result.append(item)
    return result


def dispatch_score_notifications(path, now, sender, *, limit=1):
    results: list[dict[str, Any]] = []
    with connection(path) as conn:
        from .notification_store import legacy_disabled
        if legacy_disabled(conn):
            return results
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_notification_outbox'").fetchone():
            return results
        # A model writer may persist admission after saving its score. Recover
        # that current original here; the activation baseline and event id keep
        # startup/history silent and retries idempotent for every model writer.
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {"score_records", "score_notification_policy"} <= tables and conn.execute(
            "SELECT 1 FROM score_notification_policy WHERE id=1"
        ).fetchone():
            current = conn.execute(
                "SELECT payload FROM score_records WHERE record_kind='original' ORDER BY date DESC,rowid DESC LIMIT 1"
            ).fetchone()
            if current:
                enqueue_score(conn, json.loads(current[0]), now)
        conn.execute("UPDATE score_notification_outbox SET status='ambiguous',receipt=? WHERE status='sending' AND next_at<?",
                     (json.dumps({'acceptance': 'unknown', 'reason': 'process_exited_during_send'}), (now-timedelta(minutes=5)).isoformat()))
    for _ in range(limit):
        with connection(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute("SELECT o.*,e.payload,e.record_id FROM score_notification_outbox o JOIN score_notification_events e ON e.id=o.id WHERE o.status IN ('pending','failed') AND o.attempts<3 AND o.next_at<=? ORDER BY o.rowid LIMIT 1", (now.isoformat(),)).fetchone()
            if row is None:
                break
            event = json.loads(row['payload'])
            score = conn.execute('SELECT payload FROM score_records WHERE id=?', (row['record_id'],)).fetchone()
            stale = event['date'] != timing(now, 'CN' if event['symbol'] in {'563020','518850','159361','159209'} else 'US')['expected_session']
            active = conn.execute("SELECT id FROM score_records WHERE symbol=? AND date<=? AND record_kind='original' ORDER BY date DESC,rowid DESC LIMIT 1",
                                  (event['symbol'], timing(now, 'CN' if event['symbol'] in {'563020','518850','159361','159209'} else 'US')['expected_session'])).fetchone()
            if not score or stale or not active or active[0] != event['record_id'] or not score_eligible(conn, json.loads(score[0]), now=now):
                conn.execute("UPDATE score_notification_outbox SET status='suppressed',receipt=? WHERE id=?",
                             (json.dumps({'acceptance': 'not_sent', 'reason': 'superseded_or_ineligible'}), row['id']))
                continue
            attempt = row['attempts'] + 1
            conn.execute("UPDATE score_notification_outbox SET status='sending',attempts=?,next_at=? WHERE id=?", (attempt, now.isoformat(), row['id']))
        title, content = score_notification_content(event, now)
        try:
            receipt = sender.send(title, content)
        except (OSError, ValueError, RuntimeError):
            receipt = {'acceptance': 'unknown', 'reason': 'sender_failed_after_claim'}
        state = {'accepted': 'accepted', 'rejected': 'failed'}.get(receipt.get('acceptance'), 'ambiguous')
        receipt.update(attempt=attempt, checked_at=now.isoformat(), event_id=row['id'], record_id=event['record_id'])
        with connection(path) as conn:
            conn.execute("UPDATE score_notification_outbox SET status=?,receipt=?,next_at=? WHERE id=? AND status='sending'",
                         (state, json.dumps(receipt, ensure_ascii=False), (now+timedelta(seconds=(60, 300, 1800)[attempt-1])).isoformat(), row['id']))
        results.append({'id': row['id'], 'status': state, 'receipt': receipt})
    return results
