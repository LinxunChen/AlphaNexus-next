"""Read-only delivery statistics from immutable admission records. No supplier calls."""

import json
from datetime import timedelta
from pathlib import Path

from . import ai_observation_store
from .factor_catalog import _part, _release, active_qualification, qualification_evidence_issue
from .factor_production import AI, QUANT, READ_ERRORS, _has, registered_paths
from .feature_timing import instant
from .market_clock import sessions
from .market_notifications import score_deadline
from .pipeline import digest
from .storage import connection


def _receipts(primary, symbol, use, start, end):
    if not primary.is_file():
        return
    if use == AI:
        with ai_observation_store._db(primary) as conn:
            if not conn:
                return
            for row in conn.execute(
                """SELECT session,snapshot,metadata FROM judgments
                    WHERE symbol=? AND session>=? AND julianday(enqueued_at)<=julianday(?)""",
                (symbol, start.date().isoformat(), end.isoformat()),
            ):
                proof = json.loads(row["metadata"]).get("input_qualification") or {}
                snapshot = json.loads(row["snapshot"])
                if proof.get("snapshot_sha256") == digest(snapshot):
                    if "feature_timing" not in proof and proof.get("status") == "passed":
                        from .factor_production_inputs import ai_fields

                        proof = dict(
                            proof,
                            fields=[
                                dict(f, qualified=True)
                                for f in ai_fields(snapshot)
                                if f["field"] in proof.get("used", ()) and f["field"] in proof.get("evidence", {})
                            ],
                        )
                    yield row["session"], proof
    elif use == QUANT:
        for path in registered_paths(primary, start, end).get(symbol, ()):
            with connection(Path(path), readonly=True) as conn:
                if not _has(conn, "score_admissions"):
                    continue
                for row in conn.execute(
                    """SELECT r.date,a.payload,a.id,r.snapshot_id FROM score_records r
                        JOIN score_admissions a ON a.record_id=r.id AND a.snapshot_id=r.snapshot_id
                        WHERE r.record_kind='original' AND r.date>=? AND julianday(a.checked_at)<=julianday(?)""",
                    (start.date().isoformat(), end.isoformat()),
                ):
                    admission = json.loads(row["payload"])
                    proof = admission.get("input_qualification") or {}
                    if (
                        admission.get("status") == "passed"
                        and proof.get("snapshot_sha256") == row["snapshot_id"]
                        and digest({k: v for k, v in admission.items() if k != "id"}) == row["id"]
                    ):
                        if symbol == "518850":
                            # Earlier admissions recorded only the end date of the change.
                            raw = conn.execute(
                                "SELECT payload FROM score_snapshots WHERE id=?", (row["snapshot_id"],)
                            ).fetchone()
                            if raw:
                                snapshot = json.loads(raw[0])
                                if digest(snapshot) == row["snapshot_id"]:
                                    proof = dict(
                                        proof,
                                        decision_at=snapshot.get("collected_at"),
                                        origins={
                                            k: (v.get("evidence", {}).get("lookback") or {}).get("date")
                                            for k, v in snapshot.get("series", {}).items()
                                            if k in ("DFII10_chg60", "ECB_FIXED6_CHANGE")
                                        },
                                    )
                        yield row["date"], proof


def summary(days, readings):
    out = []
    for n in (20, 60, 250):
        window = days[-n:]
        known = [readings[d] for d in window if d in readings]
        out.append(
            dict(
                window=n,
                due=len(window),
                on_time=known.count("on_time"),
                late=known.count("late"),
                omitted=known.count("omitted"),
                unknown=len(window) - len(known),
            )
        )
    return out


def _report(primary, rule, now):
    market = rule["availability_policy"]["market"]
    start = now - timedelta(days=550)
    dates = sessions(start.date().isoformat(), now.date().isoformat(), market)
    days = []
    versions = {}
    for day in reversed(dates):
        due = score_deadline(market, day)
        if due > now:
            continue
        release = _release(due)
        if not release:
            break
        if release["id"] not in versions:
            versions[release["id"]] = next(
                (
                    r
                    for r in _part(release, "qualifications")
                    if r["key"] == rule["key"] and not qualification_evidence_issue(release, r)
                ),
                None,
            )
        q = versions[release["id"]]
        if q and active_qualification(q, due):
            days.append(day)
            if len(days) == 250:
                break
    days.reverse()
    readings, events = {}, []
    for day, proof in _receipts(primary, rule["asset"], rule["use"], start, now):
        if day not in days or proof.get("consumer") != rule["use"]:
            continue
        checks = proof.get("feature_timing", ())
        if isinstance(checks, dict):
            checks = checks.values()
        bound = [c for c in checks if c["qualification_id"] == rule["key"]]
        if bound:
            check = max(bound, key=lambda c: c["observation_date"])
            readings[day] = (
                "on_time" if all(instant(c["visible_at"]) <= instant(c["cutoff"]) for c in bound) else "late"
            )
            events.append(
                dict(
                    day=day,
                    observed=check["observation_date"],
                    decision=proof.get("decision_at"),
                    received=check["received_at"],
                    revision=check.get("revision") or proof["snapshot_sha256"],
                    age=check["age"],
                    previous=check.get("previous_date") or proof.get("origins", {}).get(rule["field"]),
                )
            )
        elif rule["field"] in proof.get("omitted", {}) or rule["field"] in proof.get("missing_required", []):
            readings.setdefault(day, "omitted")
        elif rule["use"] in {QUANT, AI}:
            # Older admissions did not retain the publication clock for every field.
            legacy = [
                f
                for f in proof.get("fields", [])
                if (rule["use"] == AI or f.get("record_id") == rule["record_id"])
                and f.get("qualified")
                and f.get("source") == rule["source"]
                and f.get("source_version") == rule["source_version"]
                and f.get("field") == rule["field"]
                and f.get("collected_at")
            ]
            if legacy:
                readings[day] = (
                    "on_time"
                    if all(instant(c["collected_at"]) <= score_deadline(market, day) for c in legacy)
                    else "late"
                )
                c = max(legacy, key=lambda f: f["observation_date"])
                events.append(
                    dict(
                        day=day,
                        observed=c["observation_date"],
                        decision=proof.get("decision_at"),
                        received=c["collected_at"],
                        revision=c.get("revision") or proof["snapshot_sha256"],
                        previous=proof.get("origins", {}).get(rule["field"]),
                    )
                )
    result = _delivery(rule, days, readings, events)
    if rule["asset"] == "518850" and rule["use"] == QUANT and result["period_checked"]:
        from .gold_treasury import FIELDS

        if rule["field"] in FIELDS:
            _gold_supply(primary, rule["field"], days, result)
    return result


def _gold_supply(primary, field, days, report):
    """The last five applicable sessions include absences, even if no original was produced."""
    from .gold_treasury import FIELDS, MissingPeriod, fx, period_status, read_rates

    recent = report["recent"]
    for day in days[-5:]:
        if not any(r["day"] == day for r in recent):
            recent.append(dict(day=day, observed=None, freshness="unknown"))
    for row in recent:
        day = row["day"]
        try:
            row.update(period_status(field, day, row["observed"], row.get("previous")))
            stamp = row.get("decision") or score_deadline("CN", day)
            row["supply_basis"] = "freeze" if row.get("decision") else "deadline"
            at = instant(stamp)
            receipt = (
                fx.read_feature(fx.default_store(primary), day, at)
                if field == FIELDS[2]
                else read_rates(primary, day, at)
            )
            if receipt["status"] != "available":
                raise MissingPeriod("缺少截止前原件")
            row.update(supply="received", supplied=receipt["latest"]["date"], supplied_at=receipt["received_at"])
            if row["freshness"] == "stale":
                row["supply"] = "not_adopted"
        except MissingPeriod:
            row["supply"] = "missing"
        except READ_ERRORS:
            row["supply"] = "unverified"
    report["recent"] = sorted(recent, key=lambda r: r["day"], reverse=True)[:5]


def _delivery(rule, days, readings, events):
    """Punctuality and observation currency are independent. Never count absence as a holiday."""
    from .gold_treasury import FIELDS, period_status

    policy = rule["availability_policy"]
    name = rule["field"]
    currency = rule["asset"] == "518850" and name in (*FIELDS, "DFII10.value")
    daily = {}
    for row in events:
        day = row["day"]
        if currency:
            try:
                field = "DFII10" if name == "DFII10.value" else name
                row.update(period_status(field, day, row["observed"], row.get("previous")))
            except (ValueError, IndexError, OSError):
                row["freshness"] = "unknown"
        elif policy["join_method"] == "same_session":
            row.update(expected=day, freshness="fresh" if day == row["observed"] else "stale")
        else:
            row["freshness"] = "unknown"
        # Multiple versions used on the same day must not mask a stale use.
        rank = {"fresh": 0, "unchanged": 1, "unknown": 2, "stale": 3}
        if day not in daily or rank[row["freshness"]] > rank[daily[day]]:
            daily[day] = row["freshness"]
    windows = summary(days, readings)
    for window in windows:
        states = [daily.get(d, "unknown") for d in days[-window["window"] :]]
        window["periods"] = {k: states.count(k) for k in ("fresh", "unchanged", "stale", "unknown")}
    return dict(
        windows=windows,
        recent=sorted(events, key=lambda x: x["day"], reverse=True)[:5],
        period_checked=currency or policy["join_method"] == "same_session",
    )


def field_detail(db, item, now):
    release = _release(now)
    if not release or "feature_timing" not in release["files"]:
        return item
    rules = {r["key"]: r for r in _part(release, "qualifications")}
    policies = _part(release, "feature_timing")
    variants = []
    for v in item["variants"]:
        key = v.get("qualification_id")
        if key not in policies:
            variants.append(v)
            continue
        policy = policies[key]
        try:
            delivery = _report(Path(db), dict(rules[key], availability_policy=policy), now)
        except READ_ERRORS:
            delivery = {"error": "历史收件凭证无法核验"}
        variants.append(dict(v, current_policy=policy, delivery=delivery))
    return dict(item, variants=variants)


def weekly_delivery(rule, policy, row):
    sessions = row.get("evidence", {}).get("sessions", [])
    checked = [s for s in sessions if s.get("status") == "passed"]
    extra = {}
    if rule.get("asset") == "518850" and rule.get("use") == QUANT:
        from .gold_treasury import FIELDS, period_status

        if rule["field"] in FIELDS:
            periods = []
            for s in sessions:
                receipt = s.get("evidence") or {}
                day = s["session"]
                actual = (receipt.get("latest") or {}).get("date") if s["status"] == "passed" else None
                previous = (receipt.get("lookback") or {}).get("date")
                try:
                    info = period_status(rule["field"], day, actual, previous)
                except READ_ERRORS:
                    info = {"freshness": "unknown"}
                periods.append(dict(session=day, observed=actual, **info))
            extra = dict(
                periods=periods,
                latest_verified=sum(p["freshness"] in {"fresh", "unchanged"} for p in periods),
                exceptions=[p for p in periods if p["freshness"] != "fresh"],
            )
    return dict(
        **extra,
        qualification_id=rule["key"],
        version=policy["version"],
        join_method=policy["join_method"],
        available_by=policy["available_by"],
        checked=len(sessions),
        passed=len(checked),
        failed=sum(s.get("status") == "failed" for s in sessions),
        unknown=sum(s.get("status") not in ("passed", "failed") for s in sessions),
    )
