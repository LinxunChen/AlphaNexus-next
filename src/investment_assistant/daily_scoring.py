"""Current-input admission and daily R006 observation, separate from display metrics."""

import json
import math
from datetime import UTC, datetime
from pathlib import Path

import exchange_calendars as xcals
import numpy as np
import pandas as pd

from .pipeline import digest
from .r006_model import algorithm_definition
from .refresh_policy import MISSING_PRICE_BATCH, check_due, due_at
from .research import verify_bundle
from .score_admission import confirmed_input_issues, protection_issues, save_admission
from .score_refresh import data_revision, input_freshness, unchanged_score
from .scoring import SCORE_SCHEMA, save_score
from .storage import assert_symbol, connection

UNITS = {
    "adj_close": "USD/份",
    "pe_ratio": "倍",
    "pb_ratio": "倍",
    "pe_percentile_5y": "ratio",
    "DGS1MO": "percent",
    "DGS2": "percent",
    "DGS5": "percent",
    "T10YIE": "percent",
}


def load_admission(path: Path) -> dict:
    admission = json.loads(path.read_text())
    if admission.get("scope") == "method_only":
        from .personal_install import admission as personal_admission
        return personal_admission(path)
    from .qqqm_models import for_version
    model=for_version(admission.get('model_version'),strict=True)
    if hasattr(model,'load_admission'):
        return model.load_admission(path)
    if admission["model_definition_id"] != digest(algorithm_definition()) or admission["symbol"] != "QQQM":
        raise ValueError("research admission model identity mismatch")
    manifest = json.loads((path.parent / "manifest.json").read_text())
    if admission.get("input_manifest_digest") != digest(manifest):
        raise ValueError("admitted frozen input manifest changed")
    verify_bundle(path.parent)
    for name in ["reproduction", "adaptation"]:
        report_path = path.parent / admission[name]["path"]
        report = json.loads(report_path.read_text())
        if digest(report) != admission[name]["digest"]:
            raise ValueError("research admission evidence changed")
        if name == "reproduction" and (
            not report["reproduction"]["passed"] or not all(report["economic"]["checks"].values())
        ):
            raise ValueError("frozen reproduction/economic gates not passed")
        if name == "adaptation" and (report["status"] != "passed" or not all(report["checks"].values())):
            raise ValueError("QQQM adaptation not admitted")
    return admission


def _save_attempt(path: Path, result: dict, now: datetime, writer_id: str | None) -> dict:
    """A reclaimed writer cannot publish even an unchanged-data receipt."""
    with connection(path) as conn:
        conn.executescript(SCORE_SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        if writer_id is not None:
            active = conn.execute("SELECT status FROM runs WHERE id=?", (writer_id,)).fetchone()
            if active is None or active["status"] != "running":
                return {"status": "interrupted", "target": result["target"],
                        "reason": "score writer lease no longer active"}
        conn.execute(
            "INSERT INTO score_attempts(target,attempted_at,status,reason,payload) VALUES (?,?,?,?,?)",
            (result["target"], now.isoformat(), result["status"], result["reason"],
             json.dumps(result, ensure_ascii=False, allow_nan=False)),
        )
    return result


def score_day(
    path: Path, publication: dict, source, now: datetime, admission: dict, *, clock=None, writer_id=None
) -> dict:
    with connection(path, readonly=True) as conn:
        assert_symbol(conn, "QQQM")
    target = publication["rows"][-1]["date"]
    result: dict = {"status": "missing", "target": target, "reason": None}
    full_snapshot = None
    try:
        from . import qqqm_models
        model = qqqm_models.for_version(admission.get("model_version"), strict=True)
        definition = model.algorithm_definition()
        required_series = model.REQUIRED_SERIES
        if (
            admission.get("model_definition_id") != digest(definition)
            or admission.get("symbol") != publication["symbol"]
        ):
            raise ValueError("model admission identity mismatch")
        if not admission.get("research_checks_passed"):
            raise ValueError("model research admission not complete")
        from .market_notifications import score_deadline
        if (target >= '2026-12-14' and now > score_deadline("US", target)
                and not (publication.get("revision_assessment") or {}).get("blocked")):
            from .score_admission import admitted_original
            with connection(path, readonly=True) as conn:
                original = admitted_original(conn, "QQQM", target, admission["model_version"], now)
                if original and not protection_issues(conn):
                    frozen = json.loads(conn.execute("SELECT payload FROM score_snapshots WHERE id=?",
                                        (original["input_snapshot_id"],)).fetchone()[0])
                    if (original["model_definition_id"] == admission["model_definition_id"]
                            and frozen.get("prices") == publication["rows"]
                            and frozen.get("price_source") == publication["source"]
                            and frozen.get("price_source_version") == publication["source_version"]):
                        return dict(status="already_attempted", target=target, reason=None,
                                    record_id=original["record_id"], score=original["score"])
        snapshot = source.fetch(target)
        now = (clock or (lambda: datetime.now(UTC)))()
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("series"), dict):
            raise ValueError("model input snapshot must contain a series object")
        if set(snapshot["series"]) != required_series - {"adj_close"}:
            raise ValueError("missing mandatory model input series")
        from .source_admission import admit_model, recheck_all
        source_proofs = admit_model({**snapshot, 'symbol': publication['symbol']}, publication=publication)
        inputs = {}
        for key, item in snapshot["series"].items():
            if not isinstance(item, dict) or not isinstance(item.get("observations"), list):
                raise ValueError("model input series/observations schema invalid")
            if item["unit"] != UNITS[key] or item["object"] != (
                ".NDX" if key in {"pe_ratio", "pb_ratio", "pe_percentile_5y"} else key
            ):
                raise ValueError(f"{key}: object/unit mismatch")
            captured = datetime.fromisoformat(item["collected_at"])
            if captured.tzinfo is None or captured > now:
                raise ValueError("input collected_at is unknown or future")
            values = {}
            for row in item["observations"]:
                if not isinstance(row, dict):
                    raise ValueError("model observation must be an object")
                date = row["date"]
                if not isinstance(date, str) or datetime.fromisoformat(date).date().isoformat() != date:
                    raise ValueError("canonical raw observation date required")
                value = row.get("value")
                if value is not None and (
                    isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                ):
                    raise ValueError("finite numeric raw model input required; explicit missing value may be null")
                if date in values or date > target:
                    raise ValueError("duplicate/future raw model input date")
                available = row.get("source_available_at")
                if available is not None:
                    stamp = datetime.fromisoformat(available)
                    if stamp.tzinfo is None or stamp > now:
                        raise ValueError("mandatory input not yet available")
                if isinstance(row["value"], bool):
                    raise ValueError("boolean raw model input")
                if value is not None and (key in {'pe_ratio', 'pb_ratio'} and value <= 0
                                          or key == 'pe_percentile_5y' and not 0 <= value <= 1):
                    raise ValueError(f'{key}: value outside declared numeric domain')
                values[date] = row["value"]
            inputs[key] = pd.Series(values, dtype=float)
            inputs[key].index = pd.DatetimeIndex(inputs[key].index)
            inputs[key] = inputs[key].sort_index()
        days = xcals.get_calendar("XNYS", start=publication["history_start"], end=target).sessions_in_range(
            publication["history_start"], target
        )
        price_dates = pd.DatetimeIndex([row["date"] for row in publication["rows"]])
        if not price_dates.equals(days):
            raise ValueError("own native price history has missing trading days")
        inputs["adj_close"] = pd.Series([row["adj_close"] for row in publication["rows"]], index=days, dtype=float)
        if hasattr(model, 'bind_capture'):
            with connection(path, readonly=True) as conn:
                receipts = model.past_receipt(conn, days)
            snapshot = dict(snapshot, rate_endpoint_receipts=receipts)
            model.bind_capture(inputs, snapshot, target)
        mapped = qqqm_models.map_inputs(model, inputs, days)
        if not np.isfinite(mapped.loc[pd.Timestamp(target)].to_numpy()).all():
            invalid = mapped.loc[pd.Timestamp(target)].index[mapped.loc[pd.Timestamp(target)].isna()].tolist()
            raise ValueError("mandatory inputs stale/incomplete or own prewarm insufficient: " + ", ".join(invalid))
        full_snapshot = {
            **snapshot,
            "kind": snapshot.get("kind", "current_capture"),
            "price_revision": publication["revision"],
            **({"price_receipt": {"consumption": "existing_publication", **publication["source_receipt"]}}
               if publication.get("source_receipt") else {}),
            "price_source": publication["source"],
            "price_source_version": publication["source_version"],
            "price_identity": {k: publication[k] for k in ('symbol', 'market', 'currency', 'unit')},
            "prices": publication["rows"],
            'price_revision_assessment': publication.get('revision_assessment'),
            "symbol": publication["symbol"],
            "model_version": admission["model_version"],
            "source_visibility": "unknown publication time; actual capture time retained; not historical PIT",
        }
        factors = qqqm_models.explain(model, inputs, days, mapped, target)
        revision = publication.get('revision_assessment', {})
        with connection(path, readonly=True) as conn:
            blockers = confirmed_input_issues(conn, snapshot=full_snapshot, publication=publication, now=now,
                                             price_proof_at=now) + protection_issues(conn)
        if revision.get('blocked'):
            blockers.append({'dataset': 'price:QQQM', 'rule': 'source_revision',
                             'reason': revision['reason'], 'evidence': revision})
        if blockers:
            result['admission'] = save_admission(path, target, admission['model_version'], now,
                                                snapshot=full_snapshot, reasons=blockers, writer_id=writer_id)
            raise ValueError('当期暂停出分：' + '；'.join(b['reason'] for b in blockers))
        identity = {
            "symbol": publication["symbol"],
            "date": target,
            "model_version": admission["model_version"],
            "model_definition_id": admission["model_definition_id"],
            "evaluation_version": "qqq-score-evaluation-v1",
            "record_kind": "controlled" if snapshot.get("kind") == "controlled" else "original",
            "reference_contract": digest(definition["mapping"]),
            "historical_pit": "unverified",
            "independent_evidence": "unverified",
            "formal_promotion": False,
        }
        if admission.get("notification_baseline_session") == target:
            identity["notification_baseline"] = True
        if hasattr(model,'score_metadata'):
            identity.update(model.score_metadata(mapped,target))
        from .scoring_input_guard import require_quant
        require_quant({**identity, 'factors': factors}, full_snapshot, now)
        with connection(path, readonly=True) as conn:
            explanation = unchanged_score(conn, target, admission["model_version"], full_snapshot)
        if explanation is None:
            explanation = save_score(path, identity, factors, full_snapshot, now, writer_id=writer_id, quality_checked=True,
                                     source_proofs=source_proofs)
        from .score_admission import read_admission
        with connection(path) as conn:
            conn.execute('BEGIN IMMEDIATE')
            recheck_all(source_proofs)
            if writer_id:
                lease = conn.execute('SELECT status FROM runs WHERE id=?', (writer_id,)).fetchone()
                if lease is None or lease['status'] != 'running':
                    raise ValueError('score writer lease no longer active')
            # Fresh raw evidence survives even when its causal prefix reuses an
            # original observation. Its receipt is distinct from score identity.
            conn.execute('INSERT OR IGNORE INTO score_snapshots VALUES (?,?,?)',
                         (digest(full_snapshot), now.isoformat(), json.dumps(full_snapshot, ensure_ascii=False, allow_nan=False)))
            decision = read_admission(conn, target, admission['model_version'])
            bound_snapshot = json.loads(conn.execute('SELECT payload FROM score_snapshots WHERE id=?',
                                                     (explanation['input_snapshot_id'],)).fetchone()[0])
        if decision is None or decision['status'] != 'passed' or decision['record_id'] != explanation['record_id']:
            decision = save_admission(path, target, admission['model_version'], now, snapshot=bound_snapshot,
                                      record_id=explanation['record_id'], writer_id=writer_id, price_assessment=revision)
        result = {
            "status": "complete",
            "target": target,
            "record_id": explanation["record_id"],
            "score": explanation["score"],
            "reason": None,
            "record_kind": explanation["record_kind"],
            'admission': decision,
            'source_admission': [proof for proof, _ in source_proofs],
            "input_refresh": {**input_freshness(snapshot, target, now=now), "checked_at": now.isoformat(),
                              "input_snapshot_id": digest(full_snapshot),
                              "data_revision": data_revision(full_snapshot)},
        }
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, OverflowError) as exc:
        from .source_inputs import FredCaptureFailure
        result["reason"] = str(exc)[:500]
        if not result['reason'].startswith('当期暂停出分'):
            result['reason'] = '当期暂停出分：' + result['reason']
        if writer_id:
            with connection(path, readonly=True) as conn:
                lease = conn.execute('SELECT status FROM runs WHERE id=?', (writer_id,)).fetchone()
            if lease is None or lease[0] != 'running':
                return {'status': 'interrupted', 'target': target, 'reason': 'score writer lease no longer active'}
        if 'admission' not in result:
            result['admission'] = save_admission(path, target, admission.get('model_version'), now,
                                                snapshot=full_snapshot, input_qualification=getattr(exc, 'input_qualification', None),
                                                reasons=[{'rule': 'required_inputs', 'reason': result['reason'],
                                                    **({'dataset': exc.evidence['series_id'], 'source_failure': exc.evidence,
                                                        'evidence_id': exc.evidence_id} if isinstance(exc, FredCaptureFailure) else {})}], writer_id=writer_id)
    result.update(
        qualification=("research_observation" if result["status"] == "complete" else "research_ready")
        if admission.get("research_checks_passed")
        else "unverified",
        model_version=admission.get("model_version"),
    )
    return _save_attempt(path, result, now, writer_id)


def update_score(
    path: Path, source, now: datetime, admission_path: Path, *, scheduled: bool = True, pause=None, clock=None
) -> dict:
    """A leased single writer and bounded retries, using the already completed price batch."""
    import sqlite3
    import time
    import uuid

    from .market_clock import timing
    from .storage import latest

    pause = pause or time.sleep
    target = timing(now)["expected_session"]
    run_id = str(uuid.uuid4())
    mode = "score-scheduled" if scheduled else "score-manual"
    with connection(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert_symbol(conn, "QQQM")
        if conn.execute("SELECT 1 FROM runs WHERE status='running'").fetchone():
            return {'status': 'busy', 'target': target}
        publication = latest(conn)
        tiingo_core = publication is not None and publication.get("source") == "tiingo"
        if tiingo_core:
            from .us_core_schedule import core_target, tiingo_score_due
            target = core_target(now)
        if publication and publication["rows"][-1]["date"] > target:
            return {'status': 'already_attempted', 'target': target, 'reason': 'newer price already published'}
        if publication is None or publication["rows"][-1]["date"] != target:
            missing = {
                "status": "missing",
                "target": target,
                "reason": MISSING_PRICE_BATCH,
            }
            from .score_admission import make_admission, persist_admission, read_admission
            previous_decision = read_admission(conn, target)
            if (previous_decision and previous_decision['status'] == 'blocked'
                    and previous_decision['snapshot_id'] is None
                    and previous_decision['reasons'][0].get('reason') == missing['reason']):
                missing['admission'] = previous_decision
                return missing
            decision = make_admission(target, None, now, reasons=[{'dataset': 'price:QQQM', 'rule': 'required_inputs', 'reason': missing['reason']}])
            conn.execute("INSERT INTO runs(id,target,started_at,status,mode) VALUES (?,?,?,'running',?)",
                         (run_id, target, now.isoformat(), mode))
            persist_admission(conn, decision, run_id)
            for statement in SCORE_SCHEMA.split(';'):
                if statement.strip():
                    conn.execute(statement)
            missing['admission'] = decision
            conn.execute('INSERT INTO score_attempts(target,attempted_at,status,reason,payload) VALUES (?,?,?,?,?)',
                         (target, now.isoformat(), 'missing', missing['reason'], json.dumps(missing, ensure_ascii=False)))
            conn.execute("UPDATE runs SET status='failed',finished_at=?,attempts=1,reason=? WHERE id=?",
                         (now.isoformat(), missing['reason'], run_id))
            return missing
        if scheduled:
            from .notification_repair import shared_budget_available
            if not shared_budget_available(path, 'model:QQQM', target):
                return {'status': 'already_attempted', 'target': target}
            runs = [dict(row) for row in conn.execute("SELECT started_at FROM runs WHERE target=? AND mode=? AND reason IS NOT ?", (target, mode, MISSING_PRICE_BATCH))]
            attempt = None
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='score_attempts'").fetchone():
                attempt = conn.execute("SELECT payload FROM score_attempts WHERE target=? ORDER BY id DESC LIMIT 1", (target,)).fetchone()
            last = json.loads(attempt[0]) if attempt else {}
            pending = last.get("status") != "complete" or last.get("input_refresh", {}).get("status") != "current"
            due = due_at(target)
            available = (tiingo_score_due(target, now, runs, pending=pending) if tiingo_core
                         else check_due(due, now, runs, pending=pending))
            if not available:
                return {"status": "already_attempted", "target": target}
        try:
            conn.execute(
                "INSERT INTO runs(id,target,started_at,status,mode) VALUES (?,?,?,'running',?)",
                (run_id, target, now.isoformat(), mode),
            )
        except sqlite3.IntegrityError:
            return {"status": "busy", "target": target}
    try:
        admission = load_admission(admission_path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        result = {"status": "missing", "target": target, "reason": f"research admission unavailable: {str(exc)[:300]}"}
        result = _save_attempt(path, result, now, run_id)
        if result["status"] == "interrupted":
            return {**result, "run_id": run_id, "attempts": 1}
        with connection(path) as conn:
            conn.execute(
                "UPDATE runs SET status='failed',attempts=1,finished_at=?,reason=? WHERE id=? AND status='running'",
                (now.isoformat(), result["reason"], run_id),
            )
        return {**result, "run_id": run_id, "attempts": 1}
    result = {}
    for attempt in range(1, 4):
        result = score_day(path, publication, source, now, admission, clock=clock, writer_id=run_id)
        if result["status"] in {"complete", "interrupted", "already_attempted"}:
            break
        if attempt < 3:
            pause(2 ** (attempt - 1))
    finished = (clock or (lambda: datetime.now(UTC)))()
    with connection(path) as conn:
        updated = conn.execute(
            "UPDATE runs SET status=?,attempts=?,finished_at=?,reason=? WHERE id=? AND status='running'",
            (
                "complete" if result["status"] in ("complete", "already_attempted") else "failed",
                attempt,
                finished.isoformat(),
                result["reason"],
                run_id,
            ),
        ).rowcount
    if not updated:
        result = {"status": "interrupted", "target": target, "reason": "score writer lease no longer active"}
    return {**result, "run_id": run_id, "attempts": attempt}
