"""Durable delivery of verified user actions and corrections to previously sent scores."""

import json
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .notification_store import state
from .pipeline import digest

SCHEMA = """CREATE TABLE IF NOT EXISTS exception_policy(
    id INTEGER PRIMARY KEY CHECK(id=1),activated_at TEXT NOT NULL,baseline_rowid INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS fault_notification_coverage(episode_id TEXT PRIMARY KEY,message_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS baseline_user_actions(id TEXT PRIMARY KEY);"""
OCCUPIED = {"accepted", "ambiguous", "sending"}


def current_window(now, market):
    from .market_clock import CALENDARS, session_close_at, timing

    target = timing(now, market)["expected_session"]
    closed = session_close_at(target, market)
    if closed is None:
        raise ValueError("expected market session has no close")
    return target, closed + timedelta(seconds=CALENDARS[market][1])


def activate(primary, now):
    with state(primary) as conn:
        conn.executescript(SCHEMA)
        if conn.execute("SELECT 1 FROM exception_policy WHERE id=1").fetchone():
            return
    # Include faults not previously observed by an off-cycle coordinator.
    # This is a local read/observation only, with no diagnosis, fetch or send.
    from .notification_evidence import EvidenceReader
    from .quality_episodes import observe

    reader = EvidenceReader(primary)
    packets = []
    for market in ("US", "CN"):
        target, due = current_window(now, market)
        evidence = reader(market, target, now, due)
        packets.append(evidence)
        if evidence.get("report_id"):
            observe(primary, evidence, now)
    with state(primary) as conn:
        initialized = conn.execute(
            "INSERT OR IGNORE INTO exception_policy VALUES (1,?,?)",
            (
                now.isoformat(),
                conn.execute("SELECT coalesce(max(rowid),0) FROM quality_episodes").fetchone()[0],
            ),
        )
        if initialized.rowcount:
            from .data_reminder_content import packet_notices

            conn.executemany(
                "INSERT OR IGNORE INTO baseline_user_actions VALUES (?)",
                [(n["id"],) for n in packet_notices(packets)],
            )


def episode_ids(conn, evidence):
    """Bind a daily snapshot to existing fault generations before sending it."""
    from .alert_policy import visible_groups
    from .market_notification_presentation import _groups

    live = {m["incident_id"] for g in visible_groups(_groups(evidence)) for m in g.get("members", [])}
    return [
        item["id"]
        for row in conn.execute(
            "SELECT payload FROM quality_episodes WHERE market=? AND status!='recovered'",
            (evidence["market"],),
        )
        if (item := json.loads(row[0])).get("incident_id") in live
    ]


def recoveries(conn, evidence):
    """Only program-verified, previously alerted recoveries enter a later brief."""
    alerted, reported = set(), set()
    for row in conn.execute(
        "SELECT payload FROM messages WHERE status IN ('accepted','ambiguous','sending')"
    ):
        payload = json.loads(row[0])
        if payload.get("kind") == "exception":
            alerted.update(payload.get("episode_ids", []))
        else:
            for batch in payload.get("batches", []):
                reported.update(batch.get("recovered_episode_ids", []))
    live = {i["id"] for i in evidence.get("incidents", [])}
    return [
        item
        for row in conn.execute(
            "SELECT payload FROM quality_episodes WHERE market=? AND status='recovered'",
            (evidence["market"],),
        )
        if (item := json.loads(row[0]))["id"] in alerted - reported and item.get("incident_id") not in live
    ]


def _later_brief(conn, local, markets):
    """Count real exchange sessions, including a CN close still in the future."""
    from .market_clock import session_close_at

    day = local.date().isoformat()
    claimed = conn.execute(
        """SELECT count(*) FROM messages WHERE day=?
        AND coalesce(json_extract(payload,'$.kind'),'daily')='daily'
        AND (status IN ('accepted','ambiguous','sending') OR (status='failed' AND attempts>0))""",
        (day,),
    ).fetchone()[0]
    if claimed >= 2:
        return False
    frozen = {
        b.get("id")
        for r in conn.execute(
            """SELECT payload FROM messages WHERE day=?
        AND coalesce(json_extract(payload,'$.kind'),'daily')='daily' AND attempts>0
        AND status IN ('failed','sending')""",
            (day,),
        )
        for b in json.loads(r[0]).get("batches", [])
    }
    for market in markets:
        target = local.date() - timedelta(days=1 if market == "US" else 0)
        if not session_close_at(target.isoformat(), market):
            continue
        row = conn.execute(
            "SELECT id,phase FROM batches WHERE market=? AND session=?", (market, target.isoformat())
        ).fetchone()
        if row:
            if row["phase"] not in {"sent", "expired", "baseline"} and row["id"] not in frozen:
                return True
        elif local.hour < (9 if market == "US" else 18):
            return True
    return False


def dispatch(primary, sender, now, evidences, reader):
    """Claim one regular slot, or the final correction slot, under the outbox lock."""
    from .data_reminder_content import content, packet_notices, rendered_notices
    from .notification_corrections import (
        correction_verdict_key,
        eligible_notices,
        ensure,
        observe_corrections,
        pending,
        reserve,
    )
    from .notification_evidence import MARKETS
    from .notification_store import model_routes

    local = now.astimezone(ZoneInfo("Asia/Shanghai"))
    day = local.date().isoformat()
    if not 8 <= local.hour < 22:
        return []
    try:
        markets = {MARKETS[s] for s in model_routes(primary) if s in MARKETS}
    except (OSError, sqlite3.Error):
        # Scheduled briefs still go out. An unknown market list cannot prove
        # today's remaining briefs are exhausted or waive the regular quota.
        return []
    unreadable = set()

    from .weekly_cases import notices as weekly_notices

    def select(conn):
        occupied = conn.execute(
            """SELECT count(*) FROM messages WHERE day=? AND json_extract(payload,'$.kind')='exception'
            AND status IN ('accepted','ambiguous','sending')""",
            (day,),
        ).fetchone()[0]
        if occupied >= 2:
            return None, [], []
        correction_only = bool(occupied)
        if correction_only and _later_brief(conn, local, markets):
            return None, [], []
        slot = "correction" if correction_only else "regular"
        prior = conn.execute(
            """SELECT * FROM messages WHERE day=? AND json_extract(payload,'$.kind')='exception'
            AND coalesce(json_extract(payload,'$.slot'),'regular')=? AND status IN ('pending','failed')
            AND attempts<3 ORDER BY rowid LIMIT 1""",
            (day, slot),
        ).fetchone()
        if prior and datetime.fromisoformat(prior["next_at"]) > now:
            return None, [], []
        previous_id = prior["id"] if prior else None
        outstanding = pending(conn, day, retry_message=previous_id)
        corrections = [n for n in outstanding if correction_verdict_key(n) not in unreadable]
        packets = evidences if initial is None else fresh
        urgent = [n for n in weekly_notices(conn, packets) if initial is None or n['id'] in initial]
        actions = [] if correction_only else eligible_notices(conn, current_actions + urgent, day, retry_message=previous_id)
        if not conn.execute("SELECT 1 FROM exception_policy WHERE id=1").fetchone():
            return None, [], []
        exhausted = {
            n["id"]
            for n in corrections
            if conn.execute(
                """SELECT 1 FROM message_notices n JOIN messages m ON m.id=n.message_id
               WHERE n.notice_id=? AND json_extract(m.payload,'$.kind')='exception'
               AND m.attempts>=3 AND m.status IN ('failed','expired')""",
                (n["id"],),
            ).fetchone()
        }
        corrections = [n for n in corrections if n["id"] not in exhausted]
        if prior and prior["attempts"]:
            allowed = {n["id"] for n in json.loads(prior["payload"]).get("notices", [])}
            actions = [n for n in actions if n["id"] in allowed]
            corrections = [n for n in corrections if n["id"] in allowed]
        identity = previous_id or digest(
            ["exception-v2", day, slot, sorted(n["id"] for n in [*corrections, *actions])]
        )
        deferred = any(correction_verdict_key(n) in unreadable for n in outstanding)
        if prior and not (corrections or actions or deferred):
            conn.execute(
                "UPDATE messages SET status='suppressed' WHERE id=? AND status IN ('pending','failed')",
                (identity,),
            )
        return (identity, slot), corrections, actions

    initial = None
    current_actions = packet_notices(evidences, urgent_only=True)
    with state(primary) as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure(conn)
        # A caller can reach the exception sender without a current market batch.
        for row in conn.execute(
            """SELECT id,receipt FROM messages WHERE json_extract(payload,'$.kind')='exception'
                AND status='sending' AND next_at<=?""",
            ((now - timedelta(minutes=5)).isoformat(),),
        ).fetchall():
            receipt = json.loads(row["receipt"] or "{}")
            receipt.update(acceptance="unknown", reason="send_interrupted")
            conn.execute(
                "UPDATE messages SET status='ambiguous',receipt=? WHERE id=?",
                (json.dumps(receipt), row["id"]),
            )
        conn.execute(
            """UPDATE messages SET status='expired' WHERE day<? AND json_extract(payload,'$.kind')='exception'
                     AND status IN ('pending','failed')""",
            (day,),
        )
        _, corrections, actions = select(conn)
    if not (actions or corrections):
        return []
    fresh = []
    if actions:
        initial = {n["id"] for n in actions}
        for market in {e["market"] for e in evidences}:
            target, due = current_window(now, market)
            try:
                fresh.append(reader(market, target, now, due))
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                continue
        current_actions = [n for n in packet_notices(fresh, urgent_only=True) if n["id"] in initial]
    else:
        current_actions = []
    if corrections:
        # An exact positive recheck may have landed after initial selection.
        unreadable = observe_corrections(primary, fresh, now)
    with state(primary) as conn:
        conn.execute("BEGIN IMMEDIATE")
        key, corrections, actions = select(conn)
        notices = corrections + actions
        if not notices:
            return []
        identity, slot = key
        title, body = content(notices, now)
        rendered = rendered_notices(notices, body)
        if len(rendered) != len(notices):
            return []
        payload = {"kind": "exception", "slot": slot, "notices": notices, "title": title, "content": body,
                   "rendered_notices": rendered, "rendered_notice_ids": [n["id"] for n in rendered]}
        encoded = json.dumps(payload, ensure_ascii=False)
        conn.execute(
            "INSERT OR IGNORE INTO messages VALUES (?,?,'pending',0,?,?,NULL)",
            (identity, day, now.isoformat(), encoded),
        )
        claimed = conn.execute(
            """UPDATE messages SET status='sending',attempts=attempts+1,next_at=?,payload=?
            WHERE id=? AND status IN ('pending','failed') AND attempts<3 AND next_at<=? RETURNING attempts""",
            (now.isoformat(), encoded, identity, now.isoformat()),
        ).fetchone()
        if not claimed:
            return []
        reserve(conn, identity, rendered)
        attempt = claimed["attempts"]
    try:
        receipt = sender.send(title, body)
    except Exception:
        receipt = {"acceptance": "unknown", "reason": "sender_failed_after_claim"}
    status = {"accepted": "accepted", "rejected": "failed"}.get(receipt.get("acceptance"), "ambiguous")
    receipt.update(checked_at=now.isoformat(), attempt=attempt, human_receipt="unverified")
    with state(primary) as conn:
        conn.execute(
            """UPDATE messages SET status=?,receipt=?,next_at=? WHERE id=? AND status='sending'""",
            (
                status,
                json.dumps(receipt, ensure_ascii=False),
                (now + timedelta(seconds=(60, 300, 1800)[attempt - 1])).isoformat(),
                identity,
            ),
        )
    return [{"id": identity, "status": status, "receipt": receipt}]
