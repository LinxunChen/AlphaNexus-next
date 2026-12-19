"""Capture a late dividend-quality close during the CN brief's waiting window."""

import json
import logging
import sqlite3
from contextlib import nullcontext
from datetime import UTC, date, datetime, time, timedelta
from threading import Event, Thread
from zoneinfo import ZoneInfo

from .input_failure import missing_failure
from .market_clock import calendar
from .notification_evidence import historical_index_conflict, only_index_close_unpublished
from .notification_repair import source_budget_in_transaction, source_budget_remaining
from .notification_store import model_routes, state, state_path
from .score_admission import score_eligible
from .storage import connection
from .web_read_cache import projected_reads

SYMBOL = '159209'
KEY = 'model:' + SYMBOL
BEIJING = ZoneInfo('Asia/Shanghai')
EXTENDED_BRIEF_START = '2026-12-01'
RESERVE_CLOSE_START = '2026-12-18'
SLOTS = ((17, 55), (18, 10), (18, 25))


def index_close_brief_cutoff(session: str) -> datetime:
    day = date.fromisoformat(session)
    return datetime.combine(day, time(19, 30) if session >= EXTENDED_BRIEF_START else time(18, 30), BEIJING)


def late_index_slots(session):
    if session < EXTENDED_BRIEF_START:
        return ()
    cutoff = index_close_brief_cutoff(session)
    return cutoff - timedelta(minutes=30), cutoff - timedelta(minutes=5)


def closing_slots(session):
    """Two dedicated slots plus up to two *shared* claims saved from early retries."""
    dedicated = late_index_slots(session)
    if session < RESERVE_CLOSE_START:
        return dedicated
    cutoff = index_close_brief_cutoff(session)
    return dedicated[0], cutoff - timedelta(minutes=15), dedicated[1], cutoff - timedelta(minutes=1)


def slot_at(now):
    local = now.astimezone(BEIJING)
    for hour, minute in SLOTS:
        start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if start <= local < start + timedelta(minutes=4):
            if calendar('CN').is_session(local.date().isoformat()):
                return start
    session = local.date().isoformat()
    late = closing_slots(session)
    if late and late[0] <= local < index_close_brief_cutoff(session) and calendar('CN').is_session(session):
        # An occupied writer can finish after the slot starts. Keep trying that
        # slot until the next one starts, and never catch up an expired slot.
        return max(slot for slot in late if slot <= local)
    return None


def waiting_for_index(primary, target, now, *, require_settled_account=False):
    wall = now.astimezone(BEIJING)
    window = (time(17) <= wall.time() < time(19, 30) if target >= RESERVE_CLOSE_START
              else time(18, 10) <= wall.time() < time(18, 25))
    if target != wall.date().isoformat() or not window:
        return False
    path = model_routes(primary).get(SYMBOL)
    if not path or not path.is_file():
        return False
    with connection(path, readonly=True) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('score_attempts','model_activation','tracking_versions','tracking_accounts')"
        )}
        if not {'score_attempts', 'model_activation'} <= tables:
            return False
        last = conn.execute(
            """SELECT payload FROM score_attempts WHERE target=? AND json_extract(payload,'$.model_version')=(
               SELECT json_extract(payload,'$.model_version') FROM model_activation ORDER BY rowid DESC LIMIT 1)
               ORDER BY id DESC LIMIT 1""", (target,)
        ).fetchone()
        if not last:
            return False
        attempt = json.loads(last[0])
        failure = attempt.get('source_failure') or {}
        if attempt.get('status') != 'missing' or not (
            only_index_close_unpublished(failure, target)
            or (target >= RESERVE_CLOSE_START and historical_index_conflict(failure, target))
        ):
            return False
        if require_settled_account:
            # The worker's ordinary call also settles accounts. Let it run if that work is still due.
            if not {'tracking_accounts', 'tracking_versions'} <= tables:
                return False
            return bool(conn.execute(
                """SELECT 1 FROM tracking_accounts WHERE version=(SELECT id FROM tracking_versions
                   ORDER BY rowid DESC LIMIT 1) AND date=? AND strategy='model' AND friction=0""", (target,)
            ).fetchone())
    return True


def hold_regular_capture(primary, now):
    target = now.astimezone(BEIJING).date().isoformat()
    if not waiting_for_index(primary, target, now, require_settled_account=True):
        return False
    if target >= RESERVE_CLOSE_START:
        return True
    with state(primary, readonly=True) if state_path(primary).exists() else nullcontext(None) as budget:
        return source_budget_remaining(budget, primary, KEY, target) == 1


def _eligibility(primary, conn, slot, now):
    target = slot.date().isoformat()
    active = conn.execute('SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1').fetchone()
    if not active:
        return 'not_needed'
    row = conn.execute(
        'SELECT payload,attempted_at FROM score_attempts WHERE target=? ORDER BY id DESC LIMIT 1', (target,)
    ).fetchone()
    if not row:
        return 'not_needed'
    last = json.loads(row['payload'])
    failure = last.get('source_failure')
    version = json.loads(active['payload'])['model_version']
    if last.get('status') != 'missing' or last.get('model_version') != version:
        return 'not_needed'
    if slot in closing_slots(target):
        if not (only_index_close_unpublished(failure or {}, target)
                or historical_index_conflict(failure, target)):
            return 'not_needed'
    else:
        if not missing_failure(failure, SYMBOL, target):
            return 'not_needed'
        missing = failure['missing']
        if (len(missing) != 1 or missing[0].get('series') != 'index_total'
                or missing[0].get('field') != 'r_cp' or target not in (missing[0].get('dates') or [])):
            return 'not_needed'
    saved = conn.execute(
        """SELECT payload FROM score_records WHERE date=? AND symbol=?
        AND model_version=? AND record_kind='original' ORDER BY rowid DESC LIMIT 1""",
        (target, SYMBOL, version),
    ).fetchone()
    if saved:
        with projected_reads(primary):
            if score_eligible(conn, json.loads(saved[0]), now=now):
                return 'not_needed'
    if datetime.fromisoformat(row['attempted_at']) >= slot - timedelta(minutes=1):
        return 'recent_attempt'
    if conn.execute(
        "SELECT 1 FROM runs WHERE status='running' AND started_at>=?",
        ((now - timedelta(minutes=10)).astimezone(UTC).isoformat(),),
    ).fetchone():
        return 'busy'
    return 'needed'


def poll(primary, now, *, run):
    slot = slot_at(now)
    if slot is None:
        return 'outside_window'
    target = slot.date().isoformat()
    path = model_routes(primary).get(SYMBOL)
    if path is None or not path.is_file():
        return 'not_configured'
    with connection(path, readonly=True) as conn:
        status = _eligibility(primary, conn, slot, now)
    if status != 'needed':
        return status
    identity = slot.isoformat()
    late = slot in closing_slots(target)
    dedicated = slot in late_index_slots(target)
    # Automatic repairs and deadline claims share the same accounting. The model
    # owns the claim even when no delivery channel has ever been configured.
    with state(primary) if state_path(primary).exists() else nullcontext(None) as budget:
        if budget is not None:
            budget.execute('BEGIN IMMEDIATE')
            if late and budget.execute(
                '''SELECT 1 FROM messages m, json_each(m.payload,'$.batches') b
                   WHERE m.day=? AND coalesce(json_extract(m.payload,'$.kind'),'daily')='daily'
                   AND (m.status IN ('sending','accepted','ambiguous') OR
                        (m.status='failed' AND m.attempts>0 AND json_extract(m.payload,'$.score_brief_as_of')<>''))
                   AND json_extract(b.value,'$.market')='CN' AND json_extract(b.value,'$.session')=?
                   UNION ALL SELECT 1 FROM batches WHERE market='CN' AND session=? AND phase='sent' LIMIT 1''',
                (target, target, target),
            ).fetchone():
                return 'brief_closed'
        with connection(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute("""CREATE TABLE IF NOT EXISTS dividend_brief_captures(
                slot TEXT PRIMARY KEY, target TEXT NOT NULL, started_at TEXT NOT NULL,
                finished_at TEXT, status TEXT NOT NULL)""")
            if conn.execute('SELECT 1 FROM dividend_brief_captures WHERE slot=?', (identity,)).fetchone():
                return 'already_checked'
            if late:
                # A regular run may have committed while we waited for the
                # lock. Read the model again inside the slot claim transaction.
                status = _eligibility(primary, conn, slot, now)
                if status != 'needed':
                    return status
            # The two late slots have one dedicated claim each. The earlier
            # captures and ordinary notification repairs retain their shared cap.
            if not dedicated and target >= RESERVE_CLOSE_START:
                # Preserve the last remaining shared claim for the final minute,
                # even after an unrelated source outage earlier in the session.
                remaining = source_budget_remaining(budget, primary, KEY, target)
                if remaining == 1 and slot < closing_slots(target)[-1]:
                    return 'budget_reserved'
            if not dedicated and not source_budget_in_transaction(budget, primary, KEY, target, reserve=False):
                return 'budget_exhausted'
            conn.execute(
                "INSERT INTO dividend_brief_captures VALUES (?,?,?,NULL,'claimed')", (identity, target, now.isoformat())
            )
    # No notification or model transaction remains open during provider I/O.
    # If interrupted here the durable claim prevents a duplicate remote request.
    try:
        status = run(path, now)['status']
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
        status = 'failed'
        logging.getLogger(__name__).error('Dividend deadline capture failed on %s', target)
    with connection(path) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if status == 'busy':
            # The model's writer gate rejected this attempt before fetching.
            conn.execute('DELETE FROM dividend_brief_captures WHERE slot=?', (identity,))
        else:
            conn.execute(
                'UPDATE dividend_brief_captures SET status=?,finished_at=? WHERE slot=?',
                (status, datetime.now(UTC).isoformat(), identity),
            )
    return status


class DividendBriefService:
    """Owned by the long-lived worker. Serial market collection cannot delay this clock."""

    def __init__(self, primary, secrets_file):
        self.primary = primary
        self.secrets_file = secrets_file
        self.stop = Event()
        self.thread = Thread(target=self._run, name='dividend-brief-capture', daemon=True)
        self.thread.start()

    def _capture(self, path, now):
        from .observation_models import inputs_for
        from .x0599_runtime import update_observation

        # If a writer was busy, the clock sampled before acquiring the slot is stale.
        fresh = datetime.now(UTC)
        if slot_at(fresh) != slot_at(now):
            return {'status': 'expired'}
        source = inputs_for(self.primary, secrets_file=self.secrets_file, symbol=SYMBOL, scheduled_macro=True)
        return update_observation(
            self.primary,
            source,
            fresh,
            scheduled=False,
            advance=False,
            observation_path=path,
            symbol=SYMBOL,
            brief_slot=slot_at(now).isoformat(),
        )

    def _run(self):
        finished = None
        while not self.stop.is_set():
            now = datetime.now(UTC)
            try:
                from .cn_index_shadow import sample_due
                sample_due(self.primary, self.secrets_file, now)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                logging.getLogger(__name__).warning('Index shadow clock could not start sample')
            try:
                slot = slot_at(now)
                if slot and slot != finished:
                    status = poll(self.primary, now, run=self._capture)
                    if status not in {'busy', 'not_needed', 'not_configured'}:
                        finished = slot
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                logging.getLogger(__name__).error('Dividend deadline scheduler could not read its state')
            self.stop.wait(10)

    def close(self):
        self.stop.set()
        self.thread.join(timeout=2)
