"""Append score snapshots and observations; public reads never calculate or write."""

import json
from datetime import datetime
from pathlib import Path

from .explanation import additive_explanation, change_explanation, summary
from .market_clock import sessions
from .pipeline import digest
from .storage import assert_symbol, connection

SCORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS score_snapshots (id TEXT PRIMARY KEY, collected_at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS score_records (id TEXT PRIMARY KEY, symbol TEXT NOT NULL, date TEXT NOT NULL,
 model_version TEXT NOT NULL, record_kind TEXT NOT NULL, observed_at TEXT NOT NULL, snapshot_id TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS score_attempts (id INTEGER PRIMARY KEY, target TEXT NOT NULL, attempted_at TEXT NOT NULL,
 status TEXT NOT NULL, reason TEXT, payload TEXT NOT NULL);
"""


def save_score(
    path: Path, identity: dict, factors: list[dict], snapshot: dict, now: datetime, *, writer_id: str | None = None,
    quality_checked: bool = False,
    admission_event: str | None = None,
    source_proofs=None,
) -> dict:
    if now.tzinfo is None:
        raise ValueError("aware observation time required")
    snapshot_id = digest(snapshot)
    if identity.get("input_snapshot_id") not in (None, snapshot_id):
        raise ValueError("score identity does not bind actual input snapshot")
    identity = {**identity, "input_snapshot_id": snapshot_id}
    if identity["date"] > now.date().isoformat():
        raise ValueError("future score date")
    if identity["record_kind"] == "original" and snapshot.get("kind") != "current_capture":
        raise ValueError("archived/controlled inputs cannot be original observations")
    explanation = additive_explanation(identity, factors)
    from .scoring_input_guard import require_quant
    qualification = (require_quant(explanation, snapshot, now)
                     if identity['record_kind'] in ('original', 'recomputed')
                     and snapshot.get('kind') == 'current_capture' else None)
    with connection(path) as conn:
        assert_symbol(conn, identity["symbol"])
        conn.executescript(SCORE_SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        from .source_admission import admit_model, recheck_all
        own_proofs = None
        if identity['record_kind'] == 'original' or (identity['record_kind'] == 'recomputed' and snapshot.get('kind') != 'controlled'):
            # Supplied proofs never replace validation of the actual saved input.
            own_proofs = admit_model(snapshot)
            recheck_all(own_proofs)
        if source_proofs is not None:
            recheck_all(source_proofs)
        if writer_id is not None:
            active = conn.execute("SELECT status FROM runs WHERE id=?", (writer_id,)).fetchone()
            if active is None or active["status"] != "running":
                raise ValueError("score writer lease no longer active")
        old = conn.execute(
            "SELECT payload FROM score_records WHERE symbol=? AND date=? AND model_version=? AND record_kind='original' ORDER BY rowid LIMIT 1",
            (identity["symbol"], identity["date"], identity["model_version"]),
        ).fetchone()
        if (
            old
            and identity["record_kind"] == "original"
            and json.loads(old["payload"])["input_snapshot_id"] != snapshot_id
        ):
            identity = {
                **identity,
                "record_kind": "recomputed",
                "reason": "same-date input revision; original preserved",
            }
            explanation = additive_explanation(identity, factors)
            qualification = require_quant(explanation, snapshot, now)
        if quality_checked:
            from .score_admission import make_admission, persist_admission
            decision = make_admission(identity['date'], identity['model_version'], now, snapshot=snapshot,
                                      record_id=explanation['record_id'], price_assessment=snapshot.get('price_revision_assessment'))
            if qualification:
                decision['input_qualification'] = qualification
            if admission_event is not None:
                decision['event_id'] = admission_event
            if qualification or admission_event is not None:
                decision['id'] = digest({k: v for k, v in decision.items() if k != 'id'})
            persist_admission(conn, decision, writer_id)
            from .source_vintages import snapshot_receipts
            snapshot_receipts(conn,snapshot,decision)
        conn.execute(
            "INSERT OR IGNORE INTO score_snapshots VALUES (?,?,?)",
            (snapshot_id, now.isoformat(), json.dumps(snapshot, ensure_ascii=False, allow_nan=False)),
        )
        conn.execute(
            "INSERT OR IGNORE INTO score_records VALUES (?,?,?,?,?,?,?,?)",
            (
                explanation["record_id"],
                identity["symbol"],
                identity["date"],
                identity["model_version"],
                identity["record_kind"],
                now.isoformat(),
                snapshot_id,
                json.dumps(explanation, ensure_ascii=False, allow_nan=False),
            ),
        )
        if quality_checked and admission_event is None:
            # Only the legacy primary workflow opts into the independent score notification queue.
            from .score_notifications import enqueue_score
            enqueue_score(conn, explanation, now)
        if own_proofs is not None:
            recheck_all(own_proofs)
        if source_proofs is not None:
            recheck_all(source_proofs)
    return explanation


def read_scores(conn, *, include_snapshots: bool = True) -> dict:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='score_records'").fetchone():
        return {"records": [], "snapshots": [], "attempts": []}
    output: dict = {}
    for key, table in [("records", "score_records"), ("snapshots", "score_snapshots"), ("attempts", "score_attempts")]:
        if key == "snapshots" and not include_snapshots:
            output[key] = []
            continue
        # Decode as the cursor advances: historical input snapshots can dwarf
        # the score rows, so never retain all raw JSON beside all decoded data.
        rows = []
        for saved in conn.execute(f"SELECT * FROM {table} ORDER BY rowid"):
            row = dict(saved)
            row["payload"] = json.loads(row["payload"])
            rows.append(row)
        output[key] = rows
    return output


def public_score(saved: dict, symbol: str, expected: str, now: datetime) -> dict:
    candidates = [
        row["payload"]
        for row in saved["records"]
        if row["symbol"] == symbol
        and row["record_kind"] != "recomputed"
        and row["date"] <= expected
        and datetime.fromisoformat(row["observed_at"]) <= now
    ]
    candidates.sort(key=lambda row: row["date"])
    latest = candidates[-1] if candidates else None
    # This attempt table is written only by the QQQM admission/scoring path.
    # A payload cannot admit another asset; legacy rows without a symbol also
    # remain QQQM-only. Never borrow future attempt metadata for an earlier read.
    attempts = [row for row in saved["attempts"] if symbol in {"QQQM", "563020", "518850", "BRK-B", "159361", "159209"} and row["target"] == expected
                and row["payload"].get("symbol", "QQQM") == symbol
                and datetime.fromisoformat(row["attempted_at"]) <= now]
    if symbol == "QQQM" and latest and latest["date"] == expected:
        from .score_admission import effective_entries

        attempts = list(effective_entries(reversed(attempts), lambda a: a["payload"].get("admission")))
        attempts.reverse()
    checked = attempts[-1] if attempts else None
    refresh = ({**checked["payload"].get("input_refresh", {}), "checked_at": checked["attempted_at"],
                "status": "failed" if checked["status"] != "complete" else checked["payload"].get("input_refresh", {}).get("status", "unverified"),
                "reason": checked["reason"]} if checked else None)
    admission = checked['payload'].get('admission') if checked else None
    if latest is None:
        attempt = attempts[-1] if attempts else None
        raw_reason = attempt["reason"] if attempt else "尚无已准入模型和真实分数。"
        reason = (
            "估值来源尚未配置，当期必需输入不可用。"
            if raw_reason and "LIXINGER_API_TOKEN" in raw_reason
            else raw_reason
        )
        return {
            "status": "missing",
            "value": None,
            "reason": reason,
            "qualification": attempt["payload"].get("qualification") if attempt else None,
            "model_version": attempt["payload"].get("model_version") if attempt else None,
            "explanation": None,
            "change": {"status": "unavailable", "reason": "暂无可比分数"},
            "refresh": refresh, "latest_revision": None,
            'admission': admission,
        }
    previous = next((row for row in reversed(candidates[:-1]) if row["date"] < latest["date"]), None)
    days = sessions(previous["date"] if previous else latest["date"], latest["date"], "CN" if symbol in {"563020", "518850", "159361", "159209"} else "US")
    change = change_explanation(latest, previous, days)
    revisions = [row for row in saved["records"] if row["symbol"] == symbol
                 and row["record_kind"] == "recomputed" and row["date"] == latest["date"]
                 and row["model_version"] == latest["model_version"]
                 and datetime.fromisoformat(row["observed_at"]) <= now]
    if admission and latest['date'] == expected:
        from .score_admission import record_admission
        decisions = (a['payload']['admission'] for a in reversed(attempts)
                     if a['payload'].get('admission') and a['payload']['admission'].get('model_version')
                     in (None, latest['model_version']))
        by_id = {r['payload']['record_id']: r['payload'] for r in revisions}
        admission = record_admission(latest, decisions, by_id.get) or admission
    revised_original = admission and admission['status'] == 'passed' and (admission.get('record_id') != latest['record_id'] or admission.get('snapshot_id') != latest['input_snapshot_id'])
    return {
        "status": "current" if latest["date"] == expected and not revised_original and not (admission and admission['status'] == 'blocked') else "stale",
        "value": latest["score"],
        "date": latest["date"],
        "model_version": latest["model_version"],
        "record_kind": latest["record_kind"],
        "observed_at": next(row["observed_at"] for row in reversed(saved["records"])
                            if row["symbol"] == symbol and row["record_kind"] != "recomputed"
                            and datetime.fromisoformat(row["observed_at"]) <= now and row["payload"] == latest),
        "qualification": "controlled" if latest["record_kind"] == "controlled" else latest.get("qualification", "research_observation"),
        "reason": '当期输入已修订；原始评分保留，重算结果另存，账户不回写。' if revised_original else attempts[-1]["reason"] if attempts and attempts[-1]["status"] != "complete" and not (admission and admission["status"] == "passed") else None,
        "summary": summary(latest),
        "explanation": latest,
        "change": change,
        "change_summary": summary(change) if change["status"] == "available" else change["reason"],
        "refresh": refresh,
        'admission': admission,
        "latest_revision": {**revisions[-1]["payload"], "observed_at": revisions[-1]["observed_at"]} if revisions else None,
    }


def save_rule_score(
    path: Path, identity: dict, conditions: list[dict], branches: list[dict], snapshot: dict, now: datetime
) -> dict:
    """Structural controlled rule example, not a second admitted investment model."""
    import operator

    operations = {">=": operator.ge, "<=": operator.le, ">": operator.gt, "<": operator.lt, "==": operator.eq}
    if identity["record_kind"] != "controlled" or snapshot.get("kind") != "controlled":
        raise ValueError("only controlled rule examples are admitted in this release")
    evaluated = []
    for row in conditions:
        evaluated.append({**row, "matched": bool(operations[row["operator"]](row["value"], row["threshold"]))})
    flags = {row["id"]: row["matched"] for row in evaluated}
    branch = next(row for row in branches if all(flags[key] for key in row["all"]))
    score = float(branch["score"])
    if not 0 <= score <= 10:
        raise ValueError("rule output outside score bounds")
    snapshot_id = digest(snapshot)
    explanation = {
        **identity,
        "input_snapshot_id": snapshot_id,
        "kind": "exact_rule",
        "conditions": evaluated,
        "active_branch": branch,
        "score": score,
        "explanation_version": "exact-rule-v1",
    }
    explanation["record_id"] = digest(explanation)
    with connection(path) as conn:
        assert_symbol(conn, identity["symbol"])
        conn.executescript(SCORE_SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR IGNORE INTO score_snapshots VALUES (?,?,?)",
            (snapshot_id, now.isoformat(), json.dumps(snapshot, ensure_ascii=False, allow_nan=False)),
        )
        conn.execute(
            "INSERT OR IGNORE INTO score_records VALUES (?,?,?,?,?,?,?,?)",
            (
                explanation["record_id"],
                identity["symbol"],
                identity["date"],
                identity["model_version"],
                identity["record_kind"],
                now.isoformat(),
                snapshot_id,
                json.dumps(explanation, ensure_ascii=False, allow_nan=False),
            ),
        )
    return explanation
