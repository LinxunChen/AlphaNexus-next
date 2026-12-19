"""Link a confirmed score withdrawal to the exact score previously sent."""

import json
import sqlite3
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .notification_store import model_routes, state
from .pipeline import digest
from .score_admission import _decisions, record_admission, refresh_transport
from .storage import connection


def ensure(conn):
    # Separate statements preserve the caller's write transaction.
    for sql in (
        "CREATE TABLE IF NOT EXISTS notice_indexed_messages(id TEXT PRIMARY KEY)",
        """CREATE TABLE IF NOT EXISTS communicated_scores(
            message_id TEXT, symbol TEXT, target TEXT, version TEXT, record_id TEXT,
            snapshot_id TEXT, score REAL, PRIMARY KEY(message_id,symbol,target,record_id))""",
        "CREATE INDEX IF NOT EXISTS communicated_score_period ON communicated_scores(symbol,target)",
        "CREATE TABLE IF NOT EXISTS unchecked_score_targets(symbol TEXT,target TEXT,PRIMARY KEY(symbol,target))",
        """CREATE TABLE IF NOT EXISTS unchecked_ai_brief_inputs(
            message_id TEXT,target TEXT,record_id TEXT,score REAL,PRIMARY KEY(message_id,record_id))""",
        "CREATE TABLE IF NOT EXISTS score_verdict_cursor(symbol TEXT PRIMARY KEY, through_row INTEGER)",
        "CREATE TABLE IF NOT EXISTS score_corrections(id TEXT PRIMARY KEY,payload TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS message_notices(notice_id TEXT,message_id TEXT,PRIMARY KEY(notice_id,message_id))",
    ):
        conn.execute(sql)


def index_messages(conn):
    """Index original and late scores once, including messages from earlier versions."""
    rows = conn.execute("""SELECT m.id,m.payload FROM messages m
        WHERE m.status IN ('accepted','ambiguous') AND NOT EXISTS
        (SELECT 1 FROM notice_indexed_messages k WHERE k.id=m.id)""")
    for row in rows:
        for batch in json.loads(row["payload"]).get("batches", []):
            current = batch.get("evidence", {}).get("scores", [])
            for score in [*batch.get('evidence', {}).get('ai_scores', []), *batch.get('late_scores', [])]:
                if (score.get('symbol') == 'BRK-B' and score.get('score_kind') == 'ai'
                        and score.get('record_id') and score.get('status') == 'current' and score.get('score') in (3, 5, 7)):
                    conn.execute('INSERT OR IGNORE INTO unchecked_ai_brief_inputs VALUES (?,?,?,?)',
                                 (row['id'], score.get('date') or score.get('target') or batch['session'],
                                  score['record_id'], score['score']))
            for score in [*current, *batch.get("late_scores", [])]:
                if (
                    score.get("score_kind", "research") != "research"
                    or score.get("status") != "current"
                    or score.get("score") is None
                    or not score.get("symbol")
                    or not score.get("record_id")
                ):
                    continue
                target = score.get("date") or score.get("target") or batch["session"]
                conn.execute(
                    "INSERT OR IGNORE INTO communicated_scores VALUES (?,?,?,?,?,?,?)",
                    (
                        row["id"],
                        score["symbol"],
                        target,
                        score.get("model_version"),
                        score["record_id"],
                        score.get("snapshot_id"),
                        score["score"],
                    ),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO unchecked_score_targets VALUES (?,?)", (score["symbol"], target)
                )
        conn.execute("INSERT OR IGNORE INTO notice_indexed_messages VALUES (?)", (row["id"],))


def _correction_id(old):
    return digest(["score-correction", old["symbol"], old["target"], old["record_id"], old["snapshot_id"]])


def _remember(conn, old, proof, checked_at, *, scope='score'):
    # The same original score may legitimately have been mentioned twice.
    key = _correction_id(old)
    delivery = conn.execute("SELECT status FROM messages WHERE id=?", (old["message_id"],)).fetchone()
    notice = {
        "id": key,
        "kind": "correction",
        "symbol": old["symbol"],
        "target": old["target"],
        "score": old["score"],
        "record_id": old["record_id"],
        "original_message_id": old["message_id"],
        "proof": proof,
        "first_seen": checked_at,
        "last_confirmed_at": checked_at,
        "scopes": [scope],
        "original_delivery": delivery["status"],
    }
    conn.execute(
        """INSERT INTO score_corrections VALUES (?,?) ON CONFLICT(id) DO UPDATE SET payload=
           json_set(payload,'$.last_confirmed_at',json_extract(excluded.payload,'$.last_confirmed_at'),
                            '$.proof',json_extract(excluded.payload,'$.proof'))
           WHERE julianday(json_extract(excluded.payload,'$.last_confirmed_at')) >
                 julianday(coalesce(json_extract(payload,'$.last_confirmed_at'),json_extract(payload,'$.first_seen')))""",
        (key, json.dumps(notice, ensure_ascii=False)),
    )


DAMAGE_RULES = {"source_revision", "source_reread", "snapshot_recompute", "append_only"}


def _verified_again(conn, old, checked_at):
    """Stop a queued withdrawal when the exact original has passed a newer check."""
    key = _correction_id(old)
    row = conn.execute(
        "SELECT coalesce(json_extract(payload,'$.last_confirmed_at'),json_extract(payload,'$.first_seen')) FROM score_corrections WHERE id=?",
        (key,),
    ).fetchone()
    if row and datetime.fromisoformat(checked_at) >= datetime.fromisoformat(row[0]):
        conn.execute("DELETE FROM score_corrections WHERE id=?", (key,))


def _confirmed_verdict(source, old, now):
    row = source.execute("SELECT payload FROM score_records WHERE id=?", (old["record_id"],)).fetchone()
    if not row:
        return None
    original = json.loads(row[0])
    if (
        original.get("input_snapshot_id") != old["snapshot_id"]
        or original.get("model_version") != old["version"]
        or original.get("date") != old["target"]
        or original.get("score") != old["score"]
    ):
        return None

    def lookup(key):
        row = source.execute(
            "SELECT payload FROM score_records WHERE id=? AND observed_at<=?", (key, now.isoformat())
        ).fetchone()
        return json.loads(row[0]) if row else None

    receipts = sorted(
        _decisions(source, old["target"], old["version"], now=now),
        key=lambda r: datetime.fromisoformat(r["checked_at"]),
        reverse=True,
    )
    decision = record_admission(original, receipts, lookup)
    if not decision or refresh_transport(decision):
        return None
    if decision["status"] == "blocked":
        # A new fetch, login or cooldown can block a new run without
        # invalidating observations already adopted by the original.
        bound = decision.get("record_id") == old["record_id"] or bool(
            decision.get("snapshot_id") and decision["snapshot_id"] == old["snapshot_id"]
        )
        reasons = decision.get("reasons", [])
        damage = any((r.get("rule") or "").split(":")[0] in DAMAGE_RULES for r in reasons)
        missing_adopted = bound and any(
            r.get("rule") == "required_inputs"
            and (r.get("source_failure") or {}).get("classification") == "missing_required_values"
            for r in reasons
        )
        if missing_adopted or (damage and (bound or decision.get("model_version") == old["version"])):
            return "invalid", decision["id"], decision["checked_at"]
        return None
    if (
        decision["status"] == "passed"
        and decision.get("record_id") == old["record_id"]
        and decision.get("snapshot_id") == old["snapshot_id"]
    ):
        return "valid", decision["checked_at"]
    revised = lookup(decision.get("record_id"))
    if (
        decision["status"] == "passed"
        and revised
        and revised.get("record_kind") == "recomputed"
        and decision.get("snapshot_id") == revised.get("input_snapshot_id")
        and revised.get("model_version") == old["version"]
        and revised.get("date") == old["target"]
        and revised.get("symbol") == old["symbol"]
        and (
            revised.get("score") != original.get("score")
            or (
                original.get("factors")
                and revised.get("factors")
                and original["factors"] != revised["factors"]
            )
        )
    ):
        return "invalid", decision["id"], decision["checked_at"]
    return None


def _observe_ai_inputs(primary, conn, now):
    """Consume only new compact audit receipts. Confirm an exact previously communicated judgment."""
    from .brk_ai_inputs import active

    def input_scope(session):
        return 'brkb_pb' if active('BRK-B', session) else 'brkb_pb.display_p10'
    cursor = conn.execute("SELECT through_row FROM score_verdict_cursor WHERE symbol='BRK-B:ai'").fetchone()
    through = cursor[0] if cursor else 0

    def remember(old, row):
        _remember(conn, old, {'run_id': row['run_id'], 'field': input_scope(row['session']), 'reason': row['reason']},
                  row['checked_at'], scope='ai_score')

    try:
        with connection(primary, readonly=True) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='quality_brk_ai_input_verdicts'").fetchone():
                return set()
            for row in db.execute('SELECT rowid,* FROM quality_brk_ai_input_verdicts WHERE rowid>? ORDER BY rowid', (through,)):
                checked = datetime.fromisoformat(row['checked_at'])
                if checked > now:
                    break
                through = row['rowid']
                old = {'symbol': 'BRK-B', 'target': row['session'], 'record_id': row['record_id'], 'snapshot_id': input_scope(row['session'])}
                if row['status'] in {'used', 'omitted'}:
                    _verified_again(conn, old, row['checked_at'])
                    continue
                if row['status'] != 'invalid':
                    continue
                for msg in conn.execute("""SELECT id,payload FROM messages WHERE day>=?
                                          AND status IN ('accepted','ambiguous') ORDER BY day,id""", (row['session'],)):
                    payload = json.loads(msg['payload'])
                    for batch in payload.get('batches', ()):
                        scores = [*batch.get('evidence', {}).get('ai_scores', ()), *batch.get('late_scores', ())]
                        for score in scores:
                            if (score.get('symbol') == 'BRK-B' and score.get('score_kind') == 'ai'
                                    and score.get('record_id') == row['record_id'] and score.get('status') == 'current'
                                    and score.get('score') in (3, 5, 7)
                                    and (score.get('date') or score.get('target') or batch.get('session')) == row['session']):
                                remember({**old, 'message_id': msg['id'], 'score': score['score']}, row)
            # A rejected or in-flight frozen brief may be accepted after the audit cursor has advanced.
            # Only newly communicated originals need this reverse lookup.
            for sent in conn.execute('SELECT * FROM unchecked_ai_brief_inputs').fetchall():
                recent = db.execute("""SELECT * FROM quality_brk_ai_input_verdicts
                    WHERE record_id=? AND session=? AND rowid<=? AND status IN ('invalid','used','omitted')
                    ORDER BY rowid DESC LIMIT 1""", (sent['record_id'], sent['target'], through)).fetchone()
                if recent and recent['status'] == 'invalid':
                    remember({**dict(sent), 'symbol': 'BRK-B', 'snapshot_id': input_scope(recent['session'])}, recent)
                conn.execute('DELETE FROM unchecked_ai_brief_inputs WHERE message_id=? AND record_id=?',
                             (sent['message_id'], sent['record_id']))
            if not cursor or through != cursor[0]:
                conn.execute("INSERT OR REPLACE INTO score_verdict_cursor VALUES ('BRK-B:ai',?)", (through,))
        return set()
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return {'BRK-B:ai'}


def correction_verdict_key(item):
    return item['symbol'] + ':ai' if 'ai_score' in item.get('scopes', ()) else item['symbol']


def observe_corrections(primary, evidences, now):
    """Read changed verdicts by target, including revisions after a newer trading day."""
    from .market_notification_presentation import _groups

    with state(primary) as conn:
        ensure(conn)
        index_messages(conn)
        ai_unreadable = _observe_ai_inputs(primary, conn, now)
        report_targets = set()
        # A current verified score block may originate outside the admission table.
        for packet in evidences:
            blocked = {
                sym
                for g in _groups(packet)
                if g.get("status") != "recovered"
                and any(
                    c.get("status") == "action"
                    and c.get("target") == packet["session"]
                    and (c.get("rule") or "").split(":")[0] in DAMAGE_RULES
                    for c in g.get("checks", [])
                )
                for sym in (g.get("incident") or {}).get("score_assets", [])
            }
            for score in packet.get("scores", []):
                if (
                    score.get("status") != "blocked"
                    or score["symbol"] not in blocked
                    or not score.get("record_id")
                    or not score.get("snapshot_id")
                ):
                    continue
                found = conn.execute(
                    """SELECT s.*, coalesce(json_extract(m.payload,'$.score_brief_as_of'),
                         json_extract(m.receipt,'$.checked_at')) AS communicated_at
                       FROM communicated_scores s JOIN messages m ON m.id=s.message_id
                       WHERE symbol=? AND target=? AND record_id=? AND snapshot_id=?""",
                    (score["symbol"], packet["session"], score["record_id"], score["snapshot_id"]),
                ).fetchall()
                for old in found:
                    # The monitor may still be carrying the report which preceded
                    # this score's positive admission and publication.
                    if (
                        not packet.get("checked_at")
                        or not old["communicated_at"]
                        or datetime.fromisoformat(packet["checked_at"])
                        <= datetime.fromisoformat(old["communicated_at"])
                    ):
                        continue
                    report_targets.add((old["symbol"], old["target"]))
                    _remember(
                        conn, old, packet.get("report_id") or packet["fingerprint"], packet["checked_at"]
                    )
        symbols = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM communicated_scores")}
        if not symbols:
            return ai_unreadable
        try:
            routes = model_routes(primary)
        except (OSError, sqlite3.Error):
            return symbols | ai_unreadable
        unreadable = (symbols - routes.keys()) | ai_unreadable
        for symbol in sorted(symbols & routes.keys()):
            try:
                with connection(routes[symbol], readonly=True) as source:
                    if not source.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='score_admissions'"
                    ).fetchone():
                        continue
                    cursor = conn.execute(
                        "SELECT through_row FROM score_verdict_cursor WHERE symbol=?", (symbol,)
                    ).fetchone()
                    changes = source.execute(
                        "SELECT rowid,target,checked_at FROM score_admissions WHERE rowid>? ORDER BY rowid",
                        (cursor[0] if cursor else 0,),
                    )
                    targets = {
                        r[0]
                        for r in conn.execute(
                            "SELECT target FROM unchecked_score_targets WHERE symbol=?", (symbol,)
                        )
                    }
                    targets.update(target for s, target in report_targets if s == symbol)
                    through = cursor[0] if cursor else 0
                    for receipt in changes:
                        if datetime.fromisoformat(receipt["checked_at"]) > now:
                            break
                        through = receipt["rowid"]
                        targets.add(receipt["target"])
                    for target in targets:
                        for old in conn.execute(
                            "SELECT * FROM communicated_scores WHERE symbol=? AND target=?", (symbol, target)
                        ):
                            verdict = _confirmed_verdict(source, old, now)
                            if verdict and verdict[0] == "invalid":
                                _remember(conn, old, verdict[1], verdict[2])
                            elif verdict:
                                _verified_again(conn, old, verdict[1])
                        conn.execute(
                            "DELETE FROM unchecked_score_targets WHERE symbol=? AND target=?",
                            (symbol, target),
                        )
                    if through != (cursor[0] if cursor else 0):
                        conn.execute(
                            "INSERT OR REPLACE INTO score_verdict_cursor VALUES (?,?)", (symbol, through)
                        )
            except (OSError, sqlite3.Error):
                # No authoritative verdict from this model. Retry on the next observation.
                unreadable.add(symbol)
        return unreadable


RESERVED = """m.id!=? AND (m.status IN ('accepted','ambiguous','sending') OR
                             (m.day=? AND m.status IN ('pending','failed') AND m.attempts<3))"""


def available(conn, notices, day, *, retry_message=None):
    # Keep an explicitly rejected frozen claim reserved for its bounded retries.
    return [
        n
        for n in notices
        if not conn.execute(
            f"""SELECT 1 FROM message_notices n JOIN messages m ON m.id=n.message_id
                WHERE n.notice_id=? AND {RESERVED}""",
            (n["id"], retry_message or "", day),
        ).fetchone()
    ]


def pending(conn, day, *, retry_message=None):
    rows = conn.execute(
        f"""SELECT c.payload FROM score_corrections c WHERE NOT EXISTS
        (SELECT 1 FROM message_notices n JOIN messages m ON m.id=n.message_id
         WHERE n.notice_id=c.id AND {RESERVED}) ORDER BY c.rowid""",
        (retry_message or "", day),
    )
    return [json.loads(r[0]) for r in rows]


def reserve(conn, message_id, notices):
    conn.execute("DELETE FROM message_notices WHERE message_id=?", (message_id,))
    conn.executemany("INSERT INTO message_notices VALUES (?,?)", [(n["id"], message_id) for n in notices])


def _previous_source_notice(conn, semantic_id):
    from .data_reminder_content import source_notice_id
    keys = [source_notice_id(semantic_id, stage) for stage in ("brief", "persistent", "action")]
    return conn.execute("""SELECT 1 FROM message_notices n JOIN messages m ON m.id=n.message_id
        WHERE n.notice_id IN (?,?,?) AND m.status IN ('accepted','ambiguous','sending') LIMIT 1""",
        keys).fetchone() is not None


def outstanding_source_since(primary, market, *, now=None):
    """Follow only indexed source notices whose recovery has not appeared in a message."""
    try:
        with state(primary, readonly=True) as conn:
            last_brief = None
            if now is not None:
                zone = ZoneInfo("Asia/Shanghai")
                day = now.astimezone(zone).date().isoformat()
                # A market holiday/shutdown can be longer than the default source lookback.
                # Include recoveries since the last settled batch even if the warning was missed.
                settled = conn.execute("""SELECT day FROM batches WHERE market=? AND day<=?
                    AND phase='sent' ORDER BY rowid DESC LIMIT 1""", (market, day)).fetchone()
                activated = conn.execute("SELECT activated_at FROM policy WHERE id=1").fetchone()
                start = (datetime.fromisoformat(settled[0]).replace(tzinfo=zone) if settled else
                         datetime.fromisoformat(activated[0]) if activated else now)
                if start < now - timedelta(days=7):
                    last_brief = start
            if not conn.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                                AND name='message_notices'""").fetchone():
                return last_brief
            from .data_reminder_content import source_notice_id
            stem_length = len(source_notice_id(digest([]), ""))
            stamp = conn.execute("""SELECT min(json_extract(j.value,'$.first_seen'))
                FROM message_notices n CROSS JOIN messages m ON m.id=n.message_id
                CROSS JOIN json_each(m.payload,'$.rendered_notices') j
                WHERE n.notice_id GLOB 'source-notice-v1:*' AND
                substr(n.notice_id,?+1) IN ('brief','persistent','action')
                AND NOT EXISTS (SELECT 1 FROM message_notices c JOIN messages r ON r.id=c.message_id
                    WHERE c.notice_id=substr(n.notice_id,1,?)||'recovered'
                    AND r.status IN ('accepted','ambiguous','sending'))
                AND m.status IN ('accepted','ambiguous','sending')
                AND json_extract(j.value,'$.id')=n.notice_id AND json_extract(j.value,'$.market')=?""",
                (stem_length, stem_length, market)).fetchone()[0]
            if stamp:
                notified = datetime.fromisoformat(stamp)
                return min(notified, last_brief) if last_brief else notified
            return last_brief
    except FileNotFoundError:
        return None


def _first_brief_after_missed_notice(conn, notice, day, message_id, activated):
    """A verified recovery can still inform the first actual brief after a missed warning."""
    if notice["stage"] != "recovered":
        return False
    zone = ZoneInfo("Asia/Shanghai")
    trace = notice.get("transitions", ())
    recovery = next((datetime.fromisoformat(t["at"]) for t in reversed(trace)
                     if t.get("stage") == "recovered" and t.get("at")), None)
    if recovery is None:
        return False
    eligible = False
    brief_times = []
    for event in trace:
        if event.get("stage") not in {"action", "persistent", "brief"} or not event.get("at"):
            continue
        at = datetime.fromisoformat(event["at"]).astimezone(zone)
        if at < activated or at >= recovery:
            continue
        if event["stage"] == "brief":
            brief_times.append(at)
        else:
            morning = datetime.combine(at.date() + timedelta(days=at.hour >= 22), time(8), zone)
            eligible |= max(morning, at) < recovery
    if not (eligible or brief_times):
        return False
    start = min(brief_times, default=recovery)
    rows = conn.execute("""SELECT m.day,coalesce(json_extract(m.payload,'$.score_brief_as_of'),
            json_extract(m.receipt,'$.send_started_at'),json_extract(m.receipt,'$.checked_at')) AS stamp
        FROM messages m WHERE m.day BETWEEN ? AND ? AND m.id!=? AND m.attempts>0
        AND coalesce(json_extract(m.payload,'$.kind'),'daily')='daily'
        AND EXISTS (SELECT 1 FROM json_each(m.payload,'$.batches') b
                    WHERE json_extract(b.value,'$.market')=?)""",
        (start.astimezone(zone).date().isoformat(), day, message_id or "", notice["market"]))
    for row in rows:
        if not row["stamp"]:
            # An old attempted brief on a later day is certainly past the recovery.
            if row["day"] >= recovery.astimezone(zone).date().isoformat():
                return False
            continue
        frozen = datetime.fromisoformat(row["stamp"])
        if frozen >= recovery:
            return False
        if any(at <= frozen for at in brief_times):
            eligible = True
    return eligible


def eligible_notices(conn, notices, day, *, retry_message=None):
    policy = conn.execute("SELECT activated_at FROM exception_policy WHERE id=1").fetchone()
    if not policy:
        return []
    activated = datetime.fromisoformat(policy[0])
    eligible = []
    from .source_outages import announced_source
    for notice in available(conn, notices, day, retry_message=retry_message):
        if announced_source(conn,notice):
            continue
        first = notice.get("stage_first_seen") or notice.get("first_seen")
        if first and datetime.fromisoformat(first) < activated:
            continue
        if conn.execute("SELECT 1 FROM baseline_user_actions WHERE id=?", (notice["id"],)).fetchone():
            continue
        if (notice.get("stage") in {"partial", "recovered"}
                and not _previous_source_notice(conn, notice["semantic_id"])
                and not _first_brief_after_missed_notice(conn, notice, day, retry_message, activated)):
            continue
        if conn.execute("""SELECT 1 FROM message_notices n JOIN messages m ON m.id=n.message_id
                WHERE n.notice_id=? AND m.attempts>=3 AND m.status IN ('failed','expired')""", (notice["id"],)).fetchone():
            continue
        eligible.append(notice)
    return eligible
