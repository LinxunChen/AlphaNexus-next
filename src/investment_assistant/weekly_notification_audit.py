"""Independently compare source receipts and obligations with the final visible notification text."""

import hashlib
import json
import sqlite3
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .market_clock import sessions
from .market_notifications import session_brief_time
from .notification_presentation import contains_visible_text as _contains
from .notification_presentation import visible_text as _plain
from .notification_receipts import receipt_view
from .notification_store import state
from .storage import connection
from .weekly_briefs import archived_gap, obligations

BEIJING = ZoneInfo("Asia/Shanghai")
OCCUPIED = {"accepted", "ambiguous", "sending"}
URGENT = {"action", "persistent", "correction"}


def _declared(payload):
    yield from payload.get("notices", ())
    for batch in payload.get("batches", ()):
        for field in ("data_notices", "corrections"):
            yield from batch.get(field, ())


def _legacy_items(conn, message_id, payload):
    from .data_reminder_content import correction_text
    from .notification_corrections import _correction_id
    from .pipeline import digest

    # A partial or empty modern mark is evidence in its own right.
    if "rendered_notices" in payload or "rendered_notice_ids" in payload:
        return {}
    items = {}
    for n in _declared(payload):
        key, kind = n.get("id"), n.get("kind")
        if kind not in {"correction", "action"} or not key or key in items:
            continue
        linked = conn.execute("SELECT 1 FROM message_notices WHERE notice_id=? AND message_id=?",
                              (key, message_id)).fetchone()
        if not linked:
            continue
        if kind == "correction":
            original = conn.execute(
                """SELECT * FROM communicated_scores WHERE message_id=? AND symbol=? AND target=?
                   AND record_id=? AND score=?""",
                tuple(n.get(k) for k in ("original_message_id", "symbol", "target", "record_id", "score")),
            ).fetchone()
            if original is None or not original["record_id"] or _correction_id(original) != key:
                continue
            registered = conn.execute("SELECT payload FROM score_corrections WHERE id=?", (key,)).fetchone()
            if not registered:
                continue
            correction = json.loads(registered[0])
            if any(n.get(k) != correction.get(k) for k in ("id", "symbol", "target", "record_id",
                                                           "original_message_id", "score", "original_delivery")):
                continue
            items[key] = {**n, "body_excerpt": correction_text(n)}
        else:
            generation = n.get("action_generation") or n.get("first_seen")
            if not generation or not all(n.get(k) for k in ("action_id", "title", "summary", "action")):
                continue
            if key == digest(["user-action", n["action_id"], generation]):
                card = " ".join(n[k] for k in ("title", "summary", "action"))
                items[key] = {**n, "action_generation": generation, "body_excerpt": n["action"],
                              "body_fragments": [card]}
    return items


def _items(msg):
    return msg["payload"].get("rendered_notices", msg.get("legacy_items", {}).values())


def _body_verified(item, msg):
    fragments = [item.get("body_excerpt"), *item.get("body_fragments", [])]
    if item.get("kind") == "correction":
        from .data_reminder_content import correction_heading, correction_text
        try:
            fragments.append(f"{correction_heading(item)} {correction_text(item)}")
        except (KeyError, TypeError, ValueError):
            return False
    if item.get("kind") == "source" and item.get("title"):
        fragments.append(item["title"])
    if item.get("action"):
        fragments.append(item["action"])
    return (
        bool(item.get("id"))
        and (item["id"] in msg["payload"].get("rendered_notice_ids", ())
             or item == msg.get("legacy_items", {}).get(item["id"]))
        and all(_contains(msg["text"], part) for part in fragments)
    )


def _next_brief(at, market):
    local = at.astimezone(BEIJING)
    from .market_clock import calendar
    limit = min(local.date() + timedelta(days=30), calendar(market).last_session.date())
    if local.date() > limit:
        return None
    days = sessions((local.date() - timedelta(days=1)).isoformat(), limit.isoformat(), market)
    return next((due for day in days if (due := session_brief_time(market, day)) >= local), None)


def _brief_cut(msg):
    frozen = msg["payload"].get("score_brief_as_of")
    return datetime.fromisoformat(frozen) if frozen else msg["at"]


def _market_brief(msg, market):
    payload = msg["payload"]
    return (payload.get("kind", "daily") == "daily"
            and any(b.get("market") == market for b in payload.get("batches", ())))


def _due(stage, at, market, messages, waits=()):
    if stage not in URGENT:
        scheduled = _next_brief(at, market)
        if scheduled is None:
            return None
        for held_market, regular, until in waits:
            if held_market == market and (regular == scheduled or regular <= at <= until):
                scheduled = until
                break
        # On late wake or a bounded score wait, an actual same-market brief can
        # include a fact that first arose after its nominal 09:00/18:00 slot.
        issued = [m["at"] for m in messages if m["status"] in OCCUPIED
                  and _market_brief(m, market) and _brief_cut(m) >= at]
        return min([scheduled, *issued])
    local = at.astimezone(BEIJING)
    day = local.date() + timedelta(days=local.hour >= 22)
    window = max(local, datetime.combine(day, time(8), BEIJING))
    occupied = any(
        m["at"] <= window
        and m["at"].astimezone(BEIJING).date() == day
        and m["payload"].get("kind") == "exception"
        and m["status"] in OCCUPIED
        for m in messages
    )
    if not occupied:
        return window
    next_morning = datetime.combine(day + timedelta(days=1), time(8), BEIJING)
    briefs = [m["at"] for m in messages if m["at"] >= window and m["payload"].get("batches")]
    return min([next_morning, *briefs])


def _read_messages(conn, start, cutoff, facts, corrections, *, prior_notice_ids=()):
    # Only load earlier messages that are linked to an episode still under review.
    from .pipeline import digest

    prev: set = set()
    ids = [c["id"] for c in corrections] + list(prior_notice_ids)
    for f in facts:
        stem = digest(["source-event-v1", f["source"], f["scope"], f["generation"]])
        prev.update(
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT message_id FROM message_notices WHERE notice_id GLOB ?",
                (f"source-notice-v1:{stem}:*",),
            )
        )
    for notice_id in ids:
        prev.update(
            r[0] for r in conn.execute("SELECT message_id FROM message_notices WHERE notice_id=?", (notice_id,))
        )
    sql = "SELECT id,status,attempts,next_at,payload,receipt FROM messages WHERE "
    first_day = start.astimezone(BEIJING).date().isoformat()
    if prior_notice_ids:
        if not prev:
            return []
        sql += "day <= ? AND id IN (" + ",".join("?" for _ in prev) + ")"
        params = [first_day, *sorted(prev)]
    else:
        sql += "day BETWEEN ? AND ?"
        params = [first_day, cutoff.astimezone(BEIJING).date().isoformat()]
    if prev and not prior_notice_ids:
        sql += " OR id IN (" + ",".join("?" for _ in prev) + ")"
        params.extend(sorted(prev))
    messages = []
    for row in conn.execute(sql + " ORDER BY day,rowid", params):
        p = json.loads(row["payload"])
        receipt = json.loads(row["receipt"] or "{}") or {}
        stamp = (
            receipt.get("send_started_at")
            or receipt.get("checked_at")
            or p.get("score_brief_as_of")
            or p.get("created_at")
            or row["next_at"]
        )
        at = datetime.fromisoformat(stamp)
        if at <= cutoff and (not prior_notice_ids or at < start):
            messages.append(
                {
                    "id": row["id"],
                    "at": at,
                    "status": row["status"],
                    "receipt": receipt,
                    "delivery": receipt_view(row["status"], receipt, row["attempts"], as_of=cutoff),
                    "payload": p,
                    "legacy_items": _legacy_items(conn, row["id"], p),
                    "text": _plain(p.get("content", "")),
                }
            )
    return messages


def _matches(messages, at, accepts):
    matches, errors = [], []
    for msg in messages:
        if msg["at"] < at:
            continue
        for item in _items(msg):
            if not accepts(item):
                continue
            if _body_verified(item, msg):
                matches.append(
                    {
                        "message_id": msg["id"],
                        "channel": msg["payload"].get("kind", "daily"),
                        "binding": "legacy_ledger_and_body" if item["id"] in msg.get("legacy_items", {})
                        else "rendered_notice_and_body",
                        "text": item["body_excerpt"],
                        "status": msg["status"],
                        "acceptance": msg.get("delivery", msg["receipt"]).get("acceptance"),
                        "human_receipt": msg["receipt"].get("human_receipt", "unverified"),
                        "at": msg["at"].isoformat(),
                    }
                )
            else:
                errors.append(msg["id"])
    return matches, errors


def _channel_occupied(match):
    if match.get("acceptance") == "rejected":
        return False
    if match["status"] == "accepted" and match.get("binding") == "legacy_ledger_and_body":
        return match.get("acceptance") == "accepted"
    return match["status"] in OCCUPIED


def _rendered_state(matches):
    return "rendered" if any(_channel_occupied(m) for m in matches) else "rendered_without_channel_acceptance"


def _missed_messages(messages, stage, market, at, due, end, matches):
    matched = {m["message_id"] for m in matches if _channel_occupied(m)}
    first = min((m["at"] for m in messages if m["id"] in matched), default=None)
    regular_slots = [m["at"] for m in messages if m["status"] in OCCUPIED
                     and m["payload"].get("kind") == "exception" and m["payload"].get("slot", "regular") == "regular"]
    missed = []
    for msg in messages:
        if msg["status"] not in OCCUPIED or msg["id"] in matched or (first and msg["at"] >= first):
            continue
        frozen = _brief_cut(msg)
        if frozen < at or (end and frozen >= end):
            continue
        payload = msg["payload"]
        urgent_slot = (stage in URGENT and msg["at"] >= due and payload.get("kind") == "exception"
                       and payload.get("slot", "regular") == "regular")
        other_brief = (stage in URGENT and payload.get("kind", "daily") == "daily" and payload.get("batches")
                       and any(t <= frozen and t.astimezone(BEIJING).date() == frozen.astimezone(BEIJING).date()
                               for t in regular_slots))
        if _market_brief(msg, market) or urgent_slot or other_brief:
            missed.append(msg["id"])
    return missed


def _source_outcomes(facts, messages, start, cutoff, waits=()):
    results = []
    for fact in facts:
        stages = [
            (t, datetime.fromisoformat(t["at"]))
            for t in fact["transitions"]
            if t["stage"] in {"brief", "persistent", "action", "partial", "recovered"}
        ]
        scope = {k: fact[k] for k in ("source", "scope", "generation")}
        mentioned = False
        initial_notice_was_due = False
        for i, (transition, at) in enumerate(stages):
            stage = transition["stage"]
            end = stages[i + 1][1] if i + 1 < len(stages) else None
            due = _due(stage, at, fact["market"], messages, waits)
            if due is None:
                results.append(dict(**scope, stage=stage, at=at.isoformat(), due_at=None, state="calendar_pending",
                                    market=fact["market"], datasets=fact["datasets"], matches=[],
                                    run_id=transition.get("run_id"), target=transition.get("target"),
                                    first_rendered_at=None, body_mismatch_ids=[], missed_message_ids=[],
                                    original_failure=fact.get("failure_evidence", {}), candidate_messages=[]))
                continue

            def same(item, *, scope=scope, stage=stage, transition=transition):
                if item.get("kind") != "source" or item.get("stage") != stage:
                    return False
                if stage == "partial" and set(item.get("open_fields", [])) != set(transition["open_fields"]):
                    return False
                return all(item.get(k) == v for k, v in scope.items())

            matches, errors = _matches(messages, at, same)
            missed = _missed_messages(messages, stage, fact["market"], at, due, end, matches)
            if errors:
                verdict = "body_missing"
            elif any(end is not None and datetime.fromisoformat(m["at"]) >= end for m in matches):
                verdict = "sent_after_stage_changed"
            elif matches:
                verdict = _rendered_state(matches)
                if verdict == "rendered" and missed:
                    verdict = "disclosed_after_missed_window"
            elif end is not None and end <= due:
                verdict = "changed_before_window"
            elif stage in {"recovered", "partial"} and not (
                mentioned or (stage == "recovered" and initial_notice_was_due)
            ):
                verdict = "no_verified_prior_notice"
            elif cutoff < due:
                verdict = "not_due"
            else:
                verdict = "no_bound_body"
            if stage in {"brief", "action", "persistent"} and due <= min(end or cutoff, cutoff):
                initial_notice_was_due = True
            mentioned |= any(_channel_occupied(m) for m in matches)
            if (end is None or end >= start) and (
                verdict != "rendered"
                or end is not None
                or any(datetime.fromisoformat(m["at"]) >= start for m in matches)
            ):
                results.append(
                    dict(
                        **scope,
                        datasets=fact["datasets"],
                        market=fact["market"],
                        stage=stage,
                        at=at.isoformat(),
                        run_id=transition.get("run_id"),
                        target=transition.get("target"),
                        due_at=due.isoformat(),
                        first_rendered_at=min((m["at"] for m in matches), default=None),
                        state=verdict,
                        matches=matches,
                        body_mismatch_ids=errors,
                        missed_message_ids=missed,
                        original_failure=fact.get("failure_evidence", {}),
                        candidate_messages=[
                            {
                                "id": m["id"],
                                "kind": m["payload"].get("kind", "daily"),
                                "status": m["status"],
                                "title": m["payload"].get("title"),
                                "content_sha256": hashlib.sha256(m["payload"].get("content", "").encode()).hexdigest(),
                                "excerpt": m["text"][:350],
                            }
                            for m in messages
                            if verdict in {"no_bound_body", "body_missing"}
                            and max(at, start) <= m["at"] < (end or cutoff)
                            and (
                                m["payload"].get("kind") == "exception"
                                or any(b.get("market") == fact["market"] for b in m["payload"].get("batches", []))
                            )
                        ],
                    )
                )
    return results


def _frozen_obligations(messages, window_rows=()):
    from .quality_dimensions import window_gap_dates

    checked = {(r["message_id"], r["market"], r["dataset"]) for r in window_rows if r.get("notice_id")}
    results = []
    for msg in messages:
        p = msg["payload"]
        audited_actions = set()
        for batch in p.get("batches", []):
            packet = batch.get("evidence") or {}
            for group in packet.get("issue_groups", []):
                cells = group.get("checks") or ()
                if cells and all(window_gap_dates(c) and (msg["id"], batch.get("market"), c["dataset"]) in checked
                                 for c in cells):
                    continue
                item = group.get("incident") or {}
                if (
                    not item.get("visible")
                    or group.get("status") == "recovered"
                    or (group.get("alert") or {}).get("delivery") not in {"digest", "push"}
                ):
                    continue
                wording = item.get("action") or item.get("summary")
                if not wording:
                    continue
                datasets = set(group.get("datasets", []))
                if any(datasets & set(n.get("datasets", [])) for n in packet.get("source_notices", [])):
                    continue  # The dated source obligation is checked against all scheduled and standalone messages.
                if item.get("action_id") and "rendered_notices" not in p and "rendered_notice_ids" not in p:
                    generation = item.get("action_generation") or item.get("first_seen")
                    audited_actions.add((item["action_id"], generation))
                    matches, _ = _matches([msg], msg["at"], lambda n, generation=generation, item=item: n.get("kind") == "action"
                                          and n.get("action_id") == item["action_id"]
                                          and n.get("action_generation") == generation)
                    verdict = _rendered_state(matches) if matches else "verify_wording"
                else:
                    shown = _contains(msg["text"], wording) or any(
                        item.get("action_id") and n.get("action_id") == item["action_id"] and _body_verified(n, msg)
                        for n in _items(msg)
                    )
                    verdict = "rendered" if shown else "verify_wording"
                results.append(
                    {
                        "message_id": msg["id"],
                        "incident_id": group.get("id"),
                        "datasets": sorted(datasets),
                        "title": item.get("title"),
                        "expected_text": wording,
                        "state": verdict,
                        "channel": msg["status"],
                    }
                )
        for item in msg.get("legacy_items", {}).values():
            if item["kind"] != "action" or (item["action_id"], item["action_generation"]) in audited_actions:
                continue
            matches, _ = _matches([msg], msg["at"], lambda n, item=item: n["id"] == item["id"])
            results.append({
                "message_id": msg["id"], "incident_id": item["action_id"],
                "datasets": item.get("datasets", []), "title": item["title"], "expected_text": item["action"],
                "channel": msg["status"], "state": _rendered_state(matches) if matches else "verify_wording",
            })
    return results


def _corrections(conn, start, cutoff):
    rows = conn.execute(
        """SELECT payload FROM score_corrections
        WHERE julianday(json_extract(payload,'$.first_seen'))<=julianday(?)
        AND julianday(coalesce(json_extract(payload,'$.last_confirmed_at'),json_extract(payload,'$.first_seen')))>=julianday(?)""",
        (cutoff.isoformat(), start.isoformat()),
    )
    return [json.loads(r[0]) for r in rows]


def _score_alerts(primary, cutoff):
    from .alert_policy import visible_groups
    from .market_clock import timing
    from .notification_evidence import MARKETS, _score_at
    from .notification_store import model_routes
    from .overview import read_overview

    overview = read_overview(primary, cutoff, include_timeline=False)["data_overview"]
    groups = visible_groups(overview["issue_groups"])
    results = []
    for symbol, db_path in model_routes(primary).items():
        market = MARKETS.get(symbol)
        if not market:
            continue
        target = timing(cutoff, market)["expected_session"]
        score = _score_at(db_path, symbol, market, target, cutoff, include_change=False)
        visible = [
            g
            for g in groups
            if g.get("status") != "recovered"
            and symbol in g.get("assets", [])
            and "score" in (g.get("incident") or {}).get("scopes", [])
        ]
        archive = None
        verdict = "consistent"
        if visible and score["status"] == "current":
            verdict = "verify_current_impact"
        elif not visible and score["status"] != "current" and cutoff >= session_brief_time(market, target):
            archive = archived_gap(primary, db_path, symbol, target, score, cutoff)
            if not archive:
                verdict = "verify_missing_alert"
        results.append(
            {
                "symbol": symbol,
                "target": target,
                "record_id": score.get("record_id"),
                "record_date": score.get("date"),
                "score": score.get("score"),
                "record_status": score["status"],
                "historical_disposition": archive,
                "alerts": [{"id": g["id"], "title": g["incident"]["title"]} for g in visible],
                "state": verdict,
            }
        )
    return results


def audit_week(primary, cutoff):
    """Review the last seven days without changing the source, notification or review stores."""
    from .source_notices import read_source_notices

    start = cutoff - timedelta(days=7)
    result = {"from": start.isoformat(), "through": cutoff.isoformat(), "mode": "read_only"}
    try:
        with connection(primary, readonly=True) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"dashboard_runs", "dashboard_publications", "runs"} <= tables:
                raise ValueError("missing source receipt tables")
        from . import weekly_window_audit

        facts = read_source_notices(primary, cutoff, since=start)
        with state(primary, readonly=True) as conn:
            conn.execute("BEGIN")
            corrections = _corrections(conn, start, cutoff)
            messages = _read_messages(conn, start, cutoff, facts, corrections)
            policy = conn.execute('SELECT activated_at FROM policy WHERE id=1').fetchone()
            week = [m for m in messages if m["at"] >= start]
            with connection(primary, readonly=True) as db:
                window_rows = weekly_window_audit.obligations(db, week)
            ids = {r["notice_id"] for r in window_rows if "notice_id" in r}
            if ids:
                # Indexed links can point to a disclosure before the seven-day interval.
                before = _read_messages(conn, start, cutoff, [], [], prior_notice_ids=ids)
                messages = list({m["id"]: m for m in [*before, *messages]}.values())
            waits = []
            for market, session, held in conn.execute(
                """SELECT market,session,coalesce(json_extract(payload,'$.us_catchup_wait_until'),
                       json_extract(payload,'$.cn_catchup_wait_until'),json_extract(payload,'$.index_close_wait_until')) AS held FROM batches
                   WHERE day BETWEEN ? AND ? AND held IS NOT NULL""",
                (start.astimezone(BEIJING).date().isoformat(), cutoff.astimezone(BEIJING).date().isoformat()),
            ):
                waits.append((market, session_brief_time(market, session), datetime.fromisoformat(held)))
            briefs = obligations(conn, start, cutoff, messages, waits)
        sources = _source_outcomes(facts, messages, start, cutoff, waits)
        windows = weekly_window_audit.compare(window_rows, messages, _body_verified,
            lambda m: m["status"] in OCCUPIED and m["delivery"]["acceptance"] != "rejected")
        frozen = _frozen_obligations(week, windows)
        mismatches = []
        planned = []
        for m in week:
            p = m["payload"]
            items = _items(m)
            bound = {n["id"] for n in items if _body_verified(n, m)}
            marks = set(p.get("rendered_notice_ids", [])) | {n.get("id") for n in items}
            for identity in marks - bound:
                mismatches.append({"message_id": m["id"], "notice_id": identity})
            for n in _declared(p):
                if n.get("id") not in bound:
                    planned.append({"message_id": m["id"], "notice_id": n.get("id"), "stage": n.get("stage")})
        corrected = []
        for c in corrections:
            at = datetime.fromisoformat(c["first_seen"])
            matches, errors = _matches(messages, at, lambda n, c=c: n.get("kind") == "correction" and all(
                n.get(k) == c[k] for k in ("id", "symbol", "target", "score")))
            due = _due("correction", at, "US", messages)
            corrected.append(
                {
                    "id": c["id"],
                    "symbol": c["symbol"],
                    "target": c["target"],
                    "score": c["score"],
                    "original_message_id": c.get("original_message_id"),
                    "matches": matches,
                    "state": "body_missing"
                    if errors
                    else _rendered_state(matches)
                    if matches
                    else "not_due"
                    if cutoff < due
                    else "no_bound_body",
                }
            )
        score_alerts = _score_alerts(primary, cutoff)
        uncertain = [m["id"] for m in week if m["status"] == "ambiguous"
                     and m["delivery"]["acceptance"] != "accepted"]
        channel_failures = [m["id"] for m in week if m["delivery"]["channel_status"] == "failed"]
        needs_review = {
            "calendar_pending",
            "rendered_without_channel_acceptance",
            "body_missing",
            "sent_after_stage_changed",
            "disclosed_after_missed_window",
            "no_bound_body",
            "verify_wording",
            "evidence_gap",
        }
        return dict(
            result,
            state="review_required"
            if mismatches
            or any(b["state"] not in {"checked", "waiting"} for b in briefs)
            or planned
            or uncertain
            or channel_failures
            or any(r["state"] != "consistent" for r in score_alerts)
            or any(r["state"] in needs_review for r in [*sources, *frozen, *corrected, *windows])
            else "checked",
            messages=len(week),
            market_policy_since=policy[0] if policy else None,
            market_briefs=briefs,
            source_transitions=sources,
            frozen_issues=frozen,
            inspection_window_notices=windows,
            current_web_scores=score_alerts,
            corrections=corrected,
            body_mismatches=mismatches,
            planned_without_text=planned,
            delivery_review={
                "state": "follow_up" if uncertain or channel_failures else "checked",
                "acceptance_unknown": uncertain,
                "channel_failed": channel_failures,
            },
            delivery=[
                {
                    "message_id": m["id"],
                    "status": m["status"],
                    "acceptance": m["delivery"]["acceptance"],
                    "original_acceptance": m["receipt"].get("acceptance"),
                    "channel_status": m["delivery"]["channel_status"],
                    "human_receipt": m["delivery"]["human_receipt"],
                    "summary": m["delivery"]["summary"],
                }
                for m in week
            ],
        )
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, StopIteration) as exc:
        return dict(result, state="evidence_gap", reason=f"来源或通知正文不可核验（{type(exc).__name__}）")
