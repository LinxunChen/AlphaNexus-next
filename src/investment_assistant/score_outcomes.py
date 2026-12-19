"""Business-day score decisions. The cutoff and later progress reference separate immutable facts."""

import json
from datetime import UTC, datetime

from .pipeline import digest


def write(conn, symbol, consumer, session, model, instant, fact):
    from .market_notifications import score_deadline

    if not model:
        return
    at = datetime.fromisoformat(instant)
    if at.utcoffset() is None:
        raise ValueError("评分结论缺少时区")
    market = "US" if symbol in ("BRK-B", "QQQM") else "CN"
    cutoff = score_deadline(market, session)
    conn.execute("""CREATE TABLE IF NOT EXISTS score_business_outcomes(
        symbol TEXT,consumer TEXT,session TEXT,model TEXT,cutoff TEXT NOT NULL,
        deadline_fact TEXT,followup TEXT, PRIMARY KEY(symbol,consumer,session,model))""")
    key = (symbol, consumer, session, model)
    fact = dict(fact, at=at.astimezone(UTC).isoformat())
    slot = "deadline_fact" if at <= cutoff else "followup"
    conn.execute("""CREATE TABLE IF NOT EXISTS score_business_events(
        symbol TEXT,consumer TEXT,session TEXT,model TEXT,slot TEXT,at TEXT,id TEXT,fact TEXT,
        PRIMARY KEY(symbol,consumer,session,model,slot,at,id))""")
    conn.execute(
        "INSERT OR IGNORE INTO score_business_events VALUES(?,?,?,?,?,?,?,?)",
        (*key, slot, fact["at"], digest(fact), json.dumps(fact, ensure_ascii=False)),
    )
    conn.execute(
        """INSERT OR IGNORE INTO score_business_outcomes(symbol,consumer,session,model,cutoff)
                    VALUES(?,?,?,?,?)""",
        (*key, cutoff.isoformat()),
    )
    conn.execute(
        f"""UPDATE score_business_outcomes SET {slot}=?
        WHERE symbol=? AND consumer=? AND session=? AND model=?
        AND ({slot} IS NULL OR json_extract({slot},'$.at') <= ?)""",
        (json.dumps(fact, ensure_ascii=False), *key, fact["at"]),
    )


def read(conn, symbol, consumer, session, model, now):
    if not model or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_business_outcomes'").fetchone():
        return None
    row = conn.execute(
        """SELECT cutoff,deadline_fact,followup FROM score_business_outcomes
        WHERE symbol=? AND consumer=? AND session=? AND model=?""",
        (symbol, consumer, session, model),
    ).fetchone()
    if not row:
        return None
    result = {"cutoff": row[0]}
    for label, raw in zip(("deadline_fact", "followup"), row[1:], strict=False):
        if raw:
            fact = json.loads(raw)
            if datetime.fromisoformat(fact["at"]) <= now:
                result[label] = fact
            else:
                prior = conn.execute(
                    """SELECT fact FROM score_business_events WHERE symbol=? AND consumer=?
                    AND session=? AND model=? AND slot=? AND at<=? ORDER BY at DESC,rowid DESC LIMIT 1""",
                    (symbol, consumer, session, model, label, now.astimezone(UTC).isoformat()),
                ).fetchone()
                if prior:
                    result[label] = json.loads(prior[0])
    return result if len(result) > 1 else None


def quant(conn, decision):
    qualification = decision.get("input_qualification") or {}
    symbol = (qualification.get("candidate") or {}).get("symbol")
    if not symbol and conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_origin'").fetchone():
        row = conn.execute("SELECT symbol FROM quality_origin LIMIT 1").fetchone()
        symbol = row[0] if row else None
    if not symbol:
        row = (
            conn.execute("SELECT symbol FROM dataset_identity LIMIT 1").fetchone()
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='dataset_identity'").fetchone()
            else None
        )
        symbol = row[0] if row else "QQQM"
    write(
        conn,
        symbol,
        "quant",
        decision["target"],
        decision["model_version"],
        decision["checked_at"],
        dict(
            status=decision["status"],
            admission=decision["id"],
            snapshot=decision["snapshot_id"],
            record=decision["record_id"],
            reasons=decision["reasons"],
        ),
    )
    from .source_outages import capture, endpoint, failed_read

    for field in qualification.get("fields", []):
        if not field.get("qualified") or field.get("kind") == "computed" or not field.get("observation_date"):
            continue
        source, version = field.get("source"), field.get("source_version") or ""
        if source == "lixinger" and version.split(";")[0] in ("cn/index/fundamental", "us/index/fundamental"):
            scope = endpoint(source, version.split(";")[0], field.get("field"))
            capture(
                conn,
                scope=scope,
                key=symbol + "量化评分",
                target=decision["target"],
                stamp=decision["checked_at"],
                event_id=digest([decision["id"], scope, "accepted"]),
                kind="ok",
            )
    for reason in decision["reasons"]:
        if failure := reason.get("source_failure"):
            failed_read(
                conn,
                symbol + "量化评分",
                decision["target"],
                digest([decision["id"], failure]),
                decision["checked_at"],
                failure,
            )


def ai(conn, symbol, session, snapshot, metadata, stamp, status, *, result=None, reason=None):
    identity = [metadata.get(k) for k in ("model", "effort", "skill_version")]
    if not all(identity):
        return
    from .ai_evidence import judgment_version

    version = judgment_version(metadata, snapshot.get("currency"), snapshot.get("index"))
    record = digest(["ai-observation", symbol, session, version, stamp, result]) if result else None
    write(
        conn,
        symbol,
        "ai",
        session,
        version,
        stamp,
        dict(
            status=status,
            snapshot=digest(snapshot),
            inputs=(metadata.get("input_qualification") or {}).get("packet_sha256"),
            record=record,
            score=result.get("score") if result else None,
            reason=reason,
        ),
    )
