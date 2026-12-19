"""Evidenced release deadlines for FRED and completed ICE dollar-index bars."""

import json
import math
from datetime import datetime
from zoneinfo import ZoneInfo

from .asset_catalog import DATASETS
from .dashboard_metrics import expected_dates
from .source_calendars import FRED_SERIES, completed_rows, dxy_bar_complete, fred_row_dates, source_target
from .source_release import release_status
from .web_read_cache import snapshot_projection

NATIVE_SOURCES = {**dict.fromkeys(FRED_SERIES, "fred"), "DX-Y.NYB": "yahoo-chart"}


def release_receipts(conn, start, stop, keys):
    if (
        not set(keys) & FRED_SERIES
        or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone()
    ):
        return []
    records, seen = [], set()
    for run, finished, raw in conn.execute(
        """SELECT run_id,finished_at,json_extract(payload,'$.release_checks') FROM quality_reports
           WHERE finished_at>=? AND finished_at<=? ORDER BY finished_at""",
        (start, stop),
    ):
        for key, receipt in (json.loads(raw) if raw else {}).items():
            evidence = receipt.get("evidence") or {}
            stamp = receipt.get("checked_at")
            identity = (key, evidence.get("evidence_id"))
            if (
                key not in keys
                or receipt.get("status") != "verified"
                or not stamp
                or not start <= stamp <= finished
                or identity in seen
                or not start <= (evidence.get("checked_at") or "") <= stamp
            ):
                continue
            seen.add(identity)
            records.append((run, finished, key, None, "release", None, evidence, None, None))
    return records


def _dollar_values(item, cutoff, read_at):
    """An incomplete holiday grid cannot establish that a price existed."""
    try:
        chart = item["raw_response"]["chart"]
        (result,) = chart["result"]
        meta = result["meta"]
        if (
            chart.get("error")
            or meta["symbol"] != "DX-Y.NYB"
            or meta["currency"] != "USD"
            or meta["exchangeTimezoneName"] != "America/New_York"
            or item.get("source") != "yahoo-chart"
        ):
            return {}
        pairs = zip(result["timestamp"], result["indicators"]["quote"][0]["close"], strict=True)
        rows = [
            {"date": datetime.fromtimestamp(t, ZoneInfo(meta["exchangeTimezoneName"])).date().isoformat(), "value": v}
            for t, v in pairs
            if type(v) in (int, float) and math.isfinite(v) and v > 0 and dxy_bar_complete(t, meta, read_at)
        ]
        valid = completed_rows(rows, "ICE_DXY_WEEKDAYS", cutoff)
        if len(valid) != len({r["date"] for r in valid}):
            return {}
        values = {r["date"]: r["value"] for r in valid}
        probe = item.get("dxy_close_probe") or {}
        if probe.get("target") and probe["target"] <= cutoff:
            from .source_calendars import dxy_verified_close
            verified = dxy_verified_close(probe.get("raw_response") or {}, probe["target"], read_at)
            if verified is not None:
                values[probe["target"]] = verified
        return values
    except (TypeError, KeyError, IndexError, ValueError, OSError, OverflowError):
        return {}


def _fred_fact(key, evidence, now, last):
    if not isinstance(evidence, dict) or not last:
        return None
    day, value = evidence.get("last_observation_date"), evidence.get("last_value")
    item = {"release_evidence": evidence, "observations": [{"date": day, "value": value}]}
    state = release_status(item, key, now, day)
    if not state or evidence.get("url") != "https://fred.stlouisfed.org/series/" + key:
        return None
    cutoff = source_target(now, DATASETS[key]["calendar"])
    if day is None or day > cutoff:
        return None
    if day > last:
        due = day
        points = {day: value}
    elif day == last and state["status"] == "late":
        # This is a promised release date, not an invented observation date.
        due = evidence["next_release_date"]
        points = {}
    else:
        return None
    if len(fred_row_dates(key, last, cutoff)) - 1 <= DATASETS[key].get("publication_lag_sessions", 0):
        return None
    return {
        "due": due,
        "points": points,
        "identity": evidence["evidence_id"],
        "next_release": evidence["next_release_date"],
    }


@snapshot_projection
def _published_dollar_values(conn, get_payload, publication, cutoff, at, *, include_inputs=False):
    # A publication and its original receipt time are fixed. Table updates invalidate the projection.
    return _dollar_values(get_payload(conn, publication), cutoff, at)


def native_notices(conn, events, baseline, since, get_payload):
    active: dict
    attempts: dict
    active, completed, attempts, current, identities = {}, [], {}, dict(baseline), set()
    latest_rows = dict(baseline)
    for run, stamp, key, target, status, pub, raw, _, _ in events:
        if key not in NATIVE_SOURCES:
            continue
        at = datetime.fromisoformat(stamp)
        calendar = DATASETS[key]["calendar"]
        cutoff = source_target(at, calendar)
        source = NATIVE_SOURCES[key]
        evidence, item = {}, None
        if status == "release":
            evidence = raw
        elif status == "complete" and pub:
            tail = json.loads(raw) if raw else []
            if len(tail) != 6 or tail[4] != source:
                continue
            if isinstance(tail[2], str) and tail[3] is not None:
                latest_rows[key] = tail[2]
            if tail[3] is None or tail[2] > cutoff:
                item = get_payload(conn, pub)
                values = [r["date"] for r in item.get("observations", []) if r.get("value") is not None]
                if values:
                    latest_rows[key] = max(values)
                if closed := [d for d in values if d <= cutoff]:
                    current[key] = max(closed)
            evidence = tail[5]
        else:
            continue
        if latest_rows.get(key) and latest_rows[key] <= cutoff:
            current[key] = latest_rows[key]
        last = current.get(key)
        if not last or last > cutoff:
            continue
        issue = active.get(key)
        if issue and pub:
            item = get_payload(conn, pub)
            rows = {
                r["date"]: r["value"]
                for r in item.get("observations", [])
                if r.get("value") is not None and r["date"] <= cutoff
            }
            points = issue["observed_values"]
            if key in FRED_SERIES:
                receipt = item.get("source_receipt") or {}
                meta = item.get("release_evidence") or {}
                day = meta.get("last_observation_date")
                intact = (
                    receipt.get("series_id") == key
                    and bool(item.get("raw_sha256"))
                    and receipt.get("raw_sha256") == item.get("raw_sha256")
                    and day == last
                    and release_status(item, key, at, day) is not None
                    and rows.get(last) == meta.get("last_value")
                )
            else:
                raw_values = _dollar_values(item, cutoff, at)
                intact = last in raw_values and rows.get(last) == raw_values[last]
            if intact and last > issue["last_good"][key] and all(rows.get(d) == v for d, v in points.items()):
                issue.update(stage="recovered", open_fields=[], recovered_fields=[key], last_seen=stamp)
                issue["missing_dates"][key] = []
                issue["transitions"].append(
                    dict(stage="recovered", at=stamp, run_id=run, dataset=key, target=last, open_fields=[])
                )
                issue["recovery_evidence"][key] = dict(
                    complete=True,
                    publication_id=pub,
                    run_id=run,
                    at=stamp,
                    date=last,
                    value=rows[last],
                    required_dates=sorted(points),
                    missing_dates=[],
                )
                active.pop(key)
                attempts.pop(key, None)
                completed.append(issue)
                issue = None
        fact = None
        if key in FRED_SERIES:
            fact = _fred_fact(key, evidence, at, last)
        elif pub and last < cutoff:
            # Examine raw bars only when there is an apparent lag. Restrict to
            # the request's own closed horizon, including retrospective replays.
            published = _published_dollar_values(conn, get_payload, pub, min(target, cutoff), at, include_inputs=False)
            if days := sorted(d for d in published if d > last):
                fact = dict(due=days[-1], points={d: published[d] for d in days}, identity=run, next_release=None)
        if not fact:
            if not issue and pub and key in attempts:
                previous_dates = {d for records in attempts[key].values() for f in records for d in f["points"]}
                if previous_dates and last >= max(previous_dates):
                    attempts.pop(key)
            continue
        identity = (key, fact["identity"])
        if identity in identities:
            continue
        identities.add(identity)
        due = fact["due"]
        checks = attempts.setdefault(key, {})
        checks.setdefault(due, []).append(fact)
        if issue:
            issue["observed_values"].update(fact["points"])
            issue["missing_dates"][key] = sorted(issue["observed_values"])
        verified = [d for d, records in sorted(checks.items()) if len(records) >= 2]
        if due not in verified:
            continue
        level = "brief"
        if len(verified) > 1 and due == verified[-1]:
            previous = verified[-2]
            grid = fred_row_dates(key, previous, due) if key in FRED_SERIES else expected_dates(previous, due, calendar)
            if grid == [previous, due] or any(f["next_release"] == due for f in checks[previous]):
                level = "persistent"
        if not issue:
            issue = dict(
                source=source,
                scope="series/" + key,
                market=DATASETS[key]["market"],
                generation=run,
                first_seen=stamp,
                last_seen=stamp,
                last_good={key: last},
                datasets=[key],
                open_fields=[key],
                missing_dates={key: []},
                recovered_fields=[],
                recovery_evidence={},
                required_targets={},
                failure_evidence={},
                transitions=[],
                observed_values={},
            )
            active[key] = issue
        issue["observed_values"].update(
            {d: v for records in checks.values() for f in records for d, v in f["points"].items()}
        )
        issue["missing_dates"][key] = sorted(issue["observed_values"])
        issue["last_seen"] = stamp
        issue["required_targets"][key] = due
        if level not in [e["stage"] for e in issue["transitions"]]:
            issue["stage"] = level
            issue["transitions"].append(
                dict(
                    stage=level,
                    at=stamp,
                    run_id=run,
                    dataset=key,
                    target=due,
                    open_fields=[key],
                    evidence_id=fact["identity"],
                    checked_due=due,
                )
            )
    return [i for i in completed if i["last_seen"] >= since] + list(active.values())
