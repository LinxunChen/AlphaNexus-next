"""One durable observation clock per source identity, independent of capture caches."""
import fcntl
import json
from datetime import date
from pathlib import Path


def observe_periods(path, periods, day):
    path = Path(path)
    date.fromisoformat(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        seen = json.loads(path.read_text()) if path.exists() else {}
        for period, first in seen.items():
            date.fromisoformat(period + '-01')
            date.fromisoformat(first)
        updated = dict(seen)
        for period in periods:
            date.fromisoformat(period + '-01')
            updated.setdefault(period, day)
        if updated != seen:
            temporary = path.with_suffix('.pending')
            temporary.write_text(json.dumps(updated, sort_keys=True) + '\n')
            temporary.replace(path)
        return updated
