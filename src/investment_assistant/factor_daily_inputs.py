"""Read the frozen inputs for one market session without running a collector or scorer."""

import json
from functools import lru_cache
from pathlib import Path

from . import ai_observation_store
from .factor_production import AI, QUANT, _active_route, _has
from .factor_production_inputs import ai_fields, instant, quant_fields
from .pipeline import digest
from .storage import connection


def _empty(status, reason=""):
    return {"status": status, "reason": reason, "fields": []}


def ai_input(db, symbol, day, now):
    with ai_observation_store._db(db) as conn:
        row = (
            conn.execute(
                "SELECT * FROM judgments WHERE symbol=? AND session=? AND julianday(enqueued_at)<=julianday(?)",
                (symbol, day, now.isoformat()),
            ).fetchone()
            if conn
            else None
        )
        if row is None:
            return _empty("未见原始回复")
    snapshot, metadata = json.loads(row["snapshot"]), json.loads(row["metadata"])
    proof = metadata.get("input_qualification") or {}
    if row["state"] != "saved" or not row["result"] or not row["generated_at"] or instant(row["generated_at"]) > now:
        if row["state"] == "failed" and not row["attempts"] and not row["result"] and not row["generated_at"]:
            if proof.get("status") == "blocked" and proof.get("snapshot_sha256") == digest(snapshot):
                return _empty("已暂停", "、".join(proof.get("missing_required", [])))
            if fact := ai_observation_store.blocked_input_fact(db, row):
                return _empty("已暂停" if fact["status"] == "blocked" else "证据不足", fact["reason"])
        return _empty("未见原始回复")
    if not row["attempts"] or (snapshot.get("symbol"), snapshot.get("session")) != (symbol, day):
        return _empty("证据不足", "原始回复缺少对应的调用或冻结输入")
    reply = json.loads(row["result"])
    frozen = instant(snapshot["as_of"])
    snapshot_id = digest(snapshot)
    packet = snapshot
    if "model_input" in metadata or metadata.get("model_input_version"):
        from .ai_model_packet import verify
        try:
            packet = verify(snapshot, proof, metadata.get("model_input"))
        except (ValueError, KeyError, TypeError):
            return _empty("证据不足", "AI 实际发送包与冻结资格记录不一致")
    fields = ai_fields(packet)
    bound = (
        proof.get("status") == "passed"
        and proof.get("consumer") == AI
        and proof.get("snapshot_sha256") == snapshot_id
        and instant(proof.get("checked_at")) == frozen
        and frozen <= instant(row["enqueued_at"]) <= instant(row["generated_at"])
    )
    for field in fields:
        field["witnessed"] = bool(
            bound and field["field"] in proof.get("used", ()) and field["field"] in proof.get("evidence", {})
        )
    return dict(
        status="已出分" if reply.get("score") is not None else "依据不足留空",
        fields=fields,
        frozen=frozen,
        snapshot_id=snapshot_id,
        record_id=digest(reply),
        model=metadata.get("model"),
        proof_version=proof.get("catalog_version"),
    )


@lru_cache(maxsize=12)
def _quant_original(record_json, snapshot_json, record_id, snapshot_id):
    # Cache only immutable bytes. A changed original or snapshot must be checked afresh.
    record, snapshot = json.loads(record_json), json.loads(snapshot_json)
    bound = digest(snapshot) == snapshot_id == record.get("input_snapshot_id") and digest(
        {k: v for k, v in record.items() if k != "record_id"}
    ) == record_id == record.get("record_id")
    return (
        quant_fields(record, snapshot),
        snapshot.get("captured_at") or snapshot.get("collected_at"),
        bound,
        (record["symbol"], record["date"], record["model_version"], record["record_kind"]),
        (snapshot.get("symbol"), snapshot.get("requested_target"), snapshot.get("kind")),
    )


def _quant_input(conn, row, symbol, day):
    stored = conn.execute(
        "SELECT collected_at,payload FROM score_snapshots WHERE id=?", (row["snapshot_id"],)
    ).fetchone()
    if not stored:
        return _empty("证据不足", "原分缺少冻结快照")
    raw_fields, frozen, bound, identity, capture = _quant_original(
        row["payload"], stored["payload"], row["id"], row["snapshot_id"]
    )
    stamp = instant(frozen or stored["collected_at"])
    if (
        not bound
        or identity != (symbol, day, row["model_version"], "original")
        or capture != (symbol, day, "current_capture")
        or stamp > instant(row["observed_at"])
    ):
        return _empty("证据不足", "原分与冻结快照的身份或时间不符")
    saved = (
        conn.execute(
            """SELECT id,payload FROM score_admissions WHERE record_id=? AND snapshot_id=?
           AND julianday(checked_at)<=julianday(?) ORDER BY rowid LIMIT 1""",
            (row["id"], row["snapshot_id"], row["observed_at"]),
        ).fetchone()
        if _has(conn, "score_admissions")
        else None
    )
    admission = json.loads(saved["payload"]) if saved else {}
    proof = admission.get("input_qualification") or {}
    bound = (
        saved
        and digest({k: v for k, v in admission.items() if k != "id"}) == saved["id"] == admission.get("id")
        and (admission.get("record_id"), admission.get("snapshot_id"), admission.get("status"))
        == (row["id"], row["snapshot_id"], "passed")
        and (
            proof.get("consumer"),
            proof.get("model_version"),
            proof.get("target"),
            proof.get("status"),
            proof.get("snapshot_sha256"),
        )
        == (QUANT, row["model_version"], day, "passed", row["snapshot_id"])
    )
    witnessed = (
        {
            digest({k: v for k, v in field.items() if k not in ("qualified", "record_id")})
            for field in proof.get("fields", [])
            if field.get("qualified")
        }
        if bound
        else set()
    )
    fields = [{**f, "witnessed": digest(f) in witnessed} for f in raw_fields]
    return dict(
        status="已出分",
        fields=fields,
        frozen=stamp,
        record_id=row["id"],
        snapshot_id=row["snapshot_id"],
        model=row["model_version"],
        proof_version=proof.get("catalog_version"),
    )


def quant_inputs(db, symbol, day, now, cutoff, paths):
    records = {}
    versions = set()
    for path in paths:
        with connection(Path(path), readonly=True) as conn:
            if not _has(conn, "score_records"):
                continue
            rows = conn.execute(
                """SELECT * FROM score_records WHERE symbol=? AND date=? AND record_kind='original'
                   AND julianday(observed_at)<=julianday(?) ORDER BY observed_at,id""",
                (symbol, day, now.isoformat()),
            )
            for row in rows:
                versions.add(row["model_version"])
                if row["id"] not in records:
                    records[row["id"]] = _quant_input(conn, row, symbol, day)
    results = list(records.values())
    route = _active_route(db, symbol, cutoff)
    if not route:
        return results or [_empty("未见生效模型")]
    if route["model_version"] in versions:
        return results
    with connection(Path(route["path"]), readonly=True) as conn:
        block = (
            conn.execute(
                """SELECT payload FROM score_admissions WHERE target=? AND model_version=?
               AND julianday(checked_at)<=julianday(?) ORDER BY julianday(checked_at) DESC,rowid DESC LIMIT 1""",
                (day, route["model_version"], now.isoformat()),
            ).fetchone()
            if _has(conn, "score_admissions")
            else None
        )
        decision = json.loads(block[0]) if block else {}
        if decision.get("status") == "blocked":
            names = (decision.get("input_qualification") or {}).get("invalid") or []
            reasons = [r.get("message") or r.get("reason") for r in decision.get("reasons", []) if isinstance(r, dict)]
            status = _empty("已暂停", "、".join(names or [s for s in reasons if s]))
        else:
            status = _empty("未见原分")
    return [*results, dict(status, model=route["model_version"])]
