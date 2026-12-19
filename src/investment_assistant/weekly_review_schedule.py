"""Durable bounded decisions for the existing project cron, never a business writer.

The caller applies rrule with automation_update and verifies the app readback.
This helper deliberately cannot claim that an external schedule was applied.
"""
import fcntl
import json
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from .weekly_review import review_status
from .weekly_review_archive import review_folder

WEEKLY = 'FREQ=WEEKLY;BYDAY=TU;BYHOUR=13;BYMINUTE=30'


def _save(path: Path, state: dict) -> None:
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as out:
            temp = Path(out.name)
            json.dump(state, out, ensure_ascii=False, indent=2)
            out.write('\n')
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def schedule_review(db: Path, receipts: Path, now: datetime) -> dict:
    """Consume at most one due attempt under a lock; duplicate early calls are idempotent."""
    operations = review_folder(receipts, 'operations')
    operations.mkdir(parents=True, exist_ok=True)
    with (operations / '.retry.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        status = review_status(db, receipts, now)
        path = operations / 'retry-state.json'
        previous_path = path if path.exists() else receipts / path.name
        previous = None
        invalid = False
        if previous_path.exists():
            try:
                previous = json.loads(previous_path.read_text())
                valid = (previous['version'] == 1 and type(previous['attempt']) is int
                         and 0 <= previous['attempt'] <= 3 and previous['week'] and previous['reason']
                         and previous['action'] in ('retry', 'stop', 'review', 'quiet'))
                decided = datetime.fromisoformat(previous['decided_at'])
                if not valid or decided.tzinfo is None or decided > now:
                    raise ValueError('invalid persisted retry decision')
                if previous['action'] == 'retry':
                    valid = (previous['attempt'] in (1, 2) and previous['remaining'] == 3 - previous['attempt']
                             and previous['rrule'] == f'FREQ=HOURLY;INTERVAL=1;BYMINUTE={datetime.fromisoformat(previous["next_at"]).minute};COUNT={previous["remaining"]}'
                             and datetime.fromisoformat(previous['next_at']).tzinfo is not None
                             and datetime.fromisoformat(previous['expires_at']).tzinfo is not None)
                    if not valid:
                        raise ValueError('invalid persisted retry limits')
                    next_at = datetime.fromisoformat(previous['next_at'])
                    expires = datetime.fromisoformat(previous['expires_at'])
                    aligned = decided.replace(second=0, microsecond=0)
                    if (next_at != aligned + timedelta(hours=1)
                            or not next_at <= expires <= aligned + timedelta(hours=previous['remaining'], minutes=6)):
                        raise ValueError('inconsistent persisted retry times')
                elif previous['rrule'] != WEEKLY:
                    raise ValueError('invalid persisted weekly plan')
            except (ValueError, KeyError, TypeError):
                invalid = True
        plan = {'version': 1, 'week': status['week'], 'state': status['state'],
                'attempt': previous['attempt'] if previous and not invalid and previous['week'] == status['week'] else 0,
                'remaining': 0, 'action': 'stop', 'reason': status['state'], 'rrule': WEEKLY,
                'decided_at': now.isoformat()}
        first_due = datetime.fromisoformat(status['due_at']) + timedelta(hours=3)
        if invalid:
            # Preserve corrupt evidence. The returned weekly recovery is safe even if disk writes fail.
            plan['reason'] = 'corrupt'
            return plan
        if previous and previous['week'] != status['week'] and previous['action'] == 'retry':
            plan['reason'] = 'cross_week'
        elif not first_due <= now < first_due + timedelta(hours=10):
            plan['reason'] = 'outside_window'
        elif status['state'] in ('ready', 'reviewed'):
            plan['action'] = 'review' if status['state'] == 'ready' else 'quiet'
        elif status['state'] not in ('waiting', 'incomplete'):
            pass
        elif previous and previous['week'] == status['week'] and previous['reason'] in ('exhausted', 'expired', 'cross_week'):
            return previous
        elif previous and previous['week'] == status['week'] and previous['action'] == 'retry' and now > datetime.fromisoformat(previous['expires_at']):
            plan['reason'] = 'expired'
        elif previous and previous['week'] == status['week'] and previous['action'] == 'retry' and now < datetime.fromisoformat(previous['next_at']):
            return previous
        else:
            plan['attempt'] += 1
            plan['remaining'] = max(0, 3 - plan['attempt'])
            if plan['remaining']:
                plan.update(action='retry', reason='unfinished',
                            next_at=(now.replace(second=0, microsecond=0) + timedelta(hours=1)).isoformat(),
                            expires_at=previous['expires_at'] if previous and previous['week'] == status['week'] and previous['action'] == 'retry'
                            else (now + timedelta(hours=2, minutes=5)).isoformat(),
                            rrule=f'FREQ=HOURLY;INTERVAL=1;BYMINUTE={now.minute};COUNT={plan["remaining"]}')
                if datetime.fromisoformat(plan['next_at']) > datetime.fromisoformat(plan['expires_at']):
                    plan.update(action='stop', reason='expired', remaining=0, rrule=WEEKLY)
                    del plan['next_at'], plan['expires_at']
            else:
                plan['reason'] = 'exhausted'
        _save(path, plan)
        return plan
