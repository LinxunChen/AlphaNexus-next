"""Finite display-only checks for data published after the initial daily run."""

from datetime import UTC, date, datetime, time, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

from .asset_catalog import DATASETS, LIXINGER_INDEX_FIELDS
from .dashboard_metrics import project_metric, series_freshness
from .refresh_policy import CHECK_HOURS, check_due, due_at
from .source_calendars import completed_dxy_capture

# Offsets from the original market/source due time, never from a retry's end.
LATE_CHECK_HOURS = CHECK_HOURS


def observation_date(saved: dict) -> str | None:
    rows = saved.get("rows" if saved.get("kind") == "price" else "observations", [])
    if saved.get('calendar') == 'ICE_DXY_WEEKDAYS' and rows:
        rows = completed_dxy_capture(saved, rows[-1]['date'])
    return next((row["date"] for row in reversed(rows)
                 if row.get("adj_close" if saved.get("kind") == "price" else "value") is not None), None)


def valid_statistic(item: dict | None, saved: dict, key: str, years: str) -> bool:
    if not isinstance(item, dict):
        return False
    value, raw = item.get("value"), item.get("raw_value")
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not isinstance(raw, (int, float)) or isinstance(raw, bool) or not isfinite(value) or not isfinite(raw)):
        return False
    futu = saved.get("source") == "futu"
    if futu and (years != "10" or item.get("raw_unit") != "percent"):
        return False
    metric = "PB.YEAR10.valuation_percentile" if futu else f"{LIXINGER_INDEX_FIELDS[key].rsplit('.', 1)[0]}.y{years}.mcw.cvpos"
    level = next((r["value"] for r in reversed(saved["observations"]) if r["value"] is not None), None)
    return (0 <= value <= 100 and 0 <= raw <= (100 if futu else 1)
            and abs(value - raw * (1 if futu else 100)) < 1e-10
            and item.get("source") == saved["source"] and item.get("subject") == saved["subject"]
            and item.get("date") == observation_date(saved) and item.get("current_value") == level
            and item.get("window") == "y" + years and item.get("metric") == metric)


def _fred_release_slot(key, target, now, runs, saved, latest):
    """Use an existing batch after a verified release, including after a weekend."""
    from .source_release import release_status

    receipt = saved.get('release_evidence') or {}
    day = receipt.get('last_observation_date')
    if not runs or not latest or not isinstance(day, str) or not latest <= day <= target or latest == target:
        return None
    publisher = {'release_evidence': receipt, 'observations': [{'date': day, 'value': receipt.get('last_value')}]}
    status = release_status(publisher if day > latest else saved, key, now, day)
    if not status or status['status'] != 'wait':
        return None
    if day == latest and receipt['next_release_date'] > now.astimezone(ZoneInfo('America/Chicago')).date().isoformat():
        return False
    if day > latest and len(runs) < 1 + len(CHECK_HOURS):
        try:
            released = datetime.fromisoformat(receipt['provider_updated_at'])
        except (KeyError, ValueError, TypeError):
            return None
        if released.tzinfo and released <= now:
            last_run = max(datetime.fromisoformat(run['started_at']) for run in runs)
            # A regular acquisition after the publisher timestamp can still have seen the old file.
            # Repeated metadata reads do not reset the cooldown or the target's batch count.
            return last_run < released or now >= last_run + timedelta(hours=CHECK_HOURS[0])
    return None


def refresh_due(key: str, target: str, now: datetime, runs: list[dict], saved: dict | None) -> bool:
    """At most five batches/target, coalescing missed slots and stopping on fresh data."""
    if key == 'CFETS_USDCNY_1630':
        from .cfets_usdcny import refresh_ready
        return refresh_ready(target, now, runs, saved)
    if key == 'TIINGO_USDCNY_DAILY':
        from .tiingo_fx import first_check
        opening = first_check(target)
        midnight = datetime.combine(date.fromisoformat(target), time.min, UTC)
        # Use actual run starts to consume missed slots once, including after a restart.
        # Two pre-freeze reads at 16:55 and 17:45 Beijing retain revisions to today's bar.
        slots = sorted({opening, *(midnight + timedelta(minutes=m) for m in (535, 585, 720, 1455))})
        elapsed = [slot for slot in slots if opening <= slot <= now]
        if not elapsed or len(runs) >= len(slots):
            return False
        return not runs or max(datetime.fromisoformat(r["started_at"]) for r in runs) < elapsed[-1]
    contract = DATASETS[key]
    current = False
    if saved:
        if saved.get('source') == 'fred' and key != 'DFII10':
            release_slot = _fred_release_slot(key, target, now, runs, saved, observation_date(saved))
            if release_slot is not None:
                return release_slot
        if contract["kind"] == "price":
            current = (observation_date(saved) == target and saved.get("coverage", {}).get("complete", True)
                       and not saved.get("revision_assessment", {}).get("blocked"))
        else:
            rows = [row for row in saved["observations"] if row["date"] <= target]
            if key == 'DX-Y.NYB':
                rows = completed_dxy_capture(saved, target)
            # Display tolerance does not certify that the upstream is caught up.
            strict = {**contract, "publication_lag_sessions": 0}
            current = series_freshness(key, strict, saved, rows, target, now=now)["raw_market_current"]
            if saved.get("source") in {"lixinger", "futu"} and contract.get("group") == "valuation":
                years = ("10",) if saved["source"] == "futu" else ("5", "10")
                statistics = saved.get("provider_percentiles", {})
                current = current and all(valid_statistic(statistics.get(y), saved, key, y) for y in years)
                if current:
                    # Reuse the page's same-history numeric verification. Short
                    # history alone is structural, not a recoverable source error.
                    metric = project_metric(key, contract, saved, None,
                                            {"expected_session": target, "closed_session": target})
                    current = all(
                        metric["provider_percentiles"][y]["status"] != "unverified"
                        and (metric["provider_percentiles"][y]["status"] != "unknown_window"
                             or metric["percentiles"][y]["status"] == "unknown_window")
                        for y in years)
            if current and contract.get('group') == 'macro':
                metric = project_metric(key, contract, saved, None,
                                        {'expected_session': target, 'closed_session': target, 'read_at': now.isoformat()})
                current = not any(change.get('status') == 'incomplete_history'
                                  or (change.get('method') == 'calendar_endpoints' and change.get('missing_dates'))
                                  for change in metric.get('changes', {}).values())
    due = due_at(target, contract["market"], native_source=contract.get("calendar") in {"US_FED", "ICE_DXY_WEEKDAYS"}, source_calendar=contract.get("calendar"))
    if key == 'DFII10':
        from .treasury_real_yield import real_yield_due
        due = real_yield_due(target)
        current = current and (saved or {}).get('source') == 'us-treasury'
    if key == 'DX-Y.NYB' and not current and due and runs:
        # The US brief is earlier than the last DXY close check. Keep the fifth slot for it.
        end = datetime.combine(date.fromisoformat(target) + timedelta(days=1), time(0, 15),
                               ZoneInfo("America/New_York"))
        if len(runs) >= len(CHECK_HOURS) and now < end:
            return False
        if max(datetime.fromisoformat(r['started_at']) for r in runs) < end <= now:
            return len(runs) < 1 + len(CHECK_HOURS)
    if contract["market"] == "US" and not current and due and runs:
        from .market_notifications import US_READINESS_START, score_deadline, session_brief_time
        if target >= US_READINESS_START and due <= now < score_deadline("US", target):
            # Reserve the last two retry slots for the period around the morning brief.
            start = session_brief_time("US", target)
            slots = (due + timedelta(hours=1), due + timedelta(hours=2), start, start + timedelta(minutes=20))
            latest = max(datetime.fromisoformat(r["started_at"]) for r in runs)
            return len(runs) < 1 + len(CHECK_HOURS) and any(latest < t <= now for t in slots)
    if key in {"h30269_pb", "h30269_dy"} and not current and due and runs:
        from .market_notifications import session_brief_time
        # Bring the six-hour retry forward for the standby receipt cutoff.
        # Keep the remaining slots, total request limit and final revision check.
        cutoff = session_brief_time("CN", target)
        first = cutoff - timedelta(minutes=10)
        starts = [datetime.fromisoformat(r["started_at"]) for r in runs]
        missing = (observation_date(saved or {}) or "") < target
        # If the worker missed this window, the regular six-hour retry remains.
        if due < first < due + timedelta(hours=CHECK_HOURS[0]) and (
                (missing and now < cutoff) or any(first <= start < cutoff for start in starts)):
            slots = [first, *(due + timedelta(hours=h) for h in (CHECK_HOURS[0], *CHECK_HOURS[2:]))]
            latest = max(starts)
            return len(runs) < 1 + len(CHECK_HOURS) and any(latest < slot <= now for slot in slots)
    if contract["market"] == "CN" and contract["kind"] == "price" and not current and due and runs:
        from .market_notifications import CN_READINESS_START, score_deadline
        if target >= CN_READINESS_START and due <= now < score_deadline('CN', target):
            # Reuse the five scheduled batches, coalescing missed slots after a restart.
            slots = [due + timedelta(minutes=m) for m in (30, 60, 90, 130)]
            latest = max(datetime.fromisoformat(run["started_at"]) for run in runs)
            return len(runs) < 1 + len(CHECK_HOURS) and any(latest < slot <= now for slot in slots)
    return check_due(due, now, runs, pending=not current or bool((saved or {}).get("pending_recovery_dates")))
