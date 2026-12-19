"""Persistent, finite rechecks shared by prices, scores and display sources."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .market_clock import CALENDARS, session_close_at
from .source_calendars import dxy_probe_at

CHECK_HOURS = (1, 6, 12, 23)
MISSING_CLOSE_DELAY = timedelta(minutes=30)
MISSING_PRICE_BATCH = "当期暂停出分：current price batch unavailable; score not attempted"


def due_at(target: str, market: str = "US", *, native_source: bool = False, source_calendar: str | None = None) -> datetime | None:
    if source_calendar == 'ICE_DXY_WEEKDAYS':
        return dxy_probe_at(datetime.fromisoformat(target).date())
    if native_source:
        return datetime.combine(datetime.fromisoformat(target).date(), time(19, 15), ZoneInfo("America/New_York"))
    close = session_close_at(target, market)
    return close + timedelta(seconds=CALENDARS[market][1]) if close else None


def check_due(due: datetime | None, now: datetime, runs: list[dict], *, pending: bool) -> bool:
    """Coalesce missed slots; current data still gets one final revision check."""
    if not runs:
        return True
    if due is None or len(runs) >= 1 + len(CHECK_HOURS):
        return False
    offsets = CHECK_HOURS if pending else CHECK_HOURS[-1:]
    slots = [due + timedelta(hours=h) for h in offsets if now >= due + timedelta(hours=h)]
    return bool(slots) and max(datetime.fromisoformat(r["started_at"]) for r in runs) < max(slots).astimezone(UTC)


def us_price_slot(target, now, runs, *, pending, legacy_retry_at=None):
    """Borrow an existing slot once for each recoverable failure before NY midnight.

    A recorded slot is consumed across restarts, including when its worker dies.
    For earlier databases infer consumed regular slots from actual start times.
    """
    due = due_at(target)
    if due is None:
        return None
    slots = [due] + [due + timedelta(hours=h) for h in CHECK_HOURS]
    if not runs:
        return max((i for i, when in enumerate(slots) if when <= now), default=0), None
    if len(runs) >= len(slots):
        return None
    last = runs[-1]
    started = datetime.fromisoformat(last['started_at'])
    used = max([r['slot'] for r in runs if r['slot'] is not None]
               + [i for i, when in enumerate(slots) if when <= started] + [0])
    eligible = [i for i, when in enumerate(slots) if i > used and when <= now]
    if not pending:
        return (len(CHECK_HOURS), None) if len(CHECK_HOURS) in eligible else None
    if eligible:
        return max(eligible), None

    ny = ZoneInfo('America/New_York')
    if now.astimezone(ny).date().isoformat() != target or used >= len(CHECK_HOURS):
        return None
    kind = last['failure']
    early = {r['borrowed_for'] for r in runs}
    # An earlier regular check after a limit doesn't spend the single early rate-limit retry.
    # Keep the final scheduled independent reconciliation at its original time.
    if kind == 'rate_limit' and used + 1 < len(CHECK_HOURS) and 'rate_limit' not in early:
        retry_at = last['retry_at'] or legacy_retry_at
        if retry_at and now >= datetime.fromisoformat(retry_at):
            return used + 1, kind
    if kind == 'missing_daily_close' and used <= 1 and kind not in early:
        if now >= started + MISSING_CLOSE_DELAY:
            return used + 1, kind
    return None


def core_retry_ready_during_tick(target, checked_at, now, cooldown):
    if (cooldown.get('status') != 'ready_to_retry' or not cooldown.get('retry_at')
            or cooldown.get('limited_scope') not in {'history:QQQM', 'history:BRK-B'}):
        return False
    return (now.astimezone(ZoneInfo('America/New_York')).date().isoformat() == target
            and checked_at < datetime.fromisoformat(cooldown['retry_at']) <= now)
