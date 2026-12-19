"""Live service health is independent of the immutable full-chain completion receipt."""

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from .asset_catalog import ASSETS
from .market_clock import timing
from .storage import connection

_READY = {"complete", "already_recorded"}
_SCORED = {"complete", "already_attempted"}


def budget_exhausted(leg):
    # Older workers used already_attempted for this failure as well as for successful reuse.
    return leg.get("budget_exhausted") is True or leg.get("reason") == "本交易日采集预算已用完"


def _inspection_header(conn, now):
    from .web_read_cache import pinned_reader

    fields = """SELECT run_id, json_extract(payload,'$.execution_status'),
        json_extract(payload,'$.daily_health.targets') FROM quality_reports """
    visible = "WHERE julianday(finished_at)<=julianday(?) ORDER BY rowid DESC LIMIT 1"
    stamp = (now.isoformat(),)
    if not pinned_reader(conn):
        return conn.execute(fields + visible, stamp).fetchone()
    # Resolve visibility on every request. The second query can reuse the
    # header only for this exact report and transactionally tracked generation.
    row = conn.execute("SELECT rowid FROM quality_reports " + visible, stamp).fetchone()
    return conn.execute(fields + "WHERE rowid=?", (row[0],)).fetchone() if row else None


def _inspection(conn, targets, now):
    """Never turn an integrity or account finding into a historical score exception."""
    from .inspection_recovery import _originals_guard_passed

    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
        return "unverified"
    report = _inspection_header(conn, now)
    if not report:
        return "unverified"
    checks = [
        json.loads(r[0])
        for r in conn.execute(
            """SELECT j.value FROM quality_reports r,
        json_each(diagnostic_checks(r.payload)) j WHERE r.run_id=?
        AND json_extract(j.value,'$.rule') IN ('append_only','current_accounts','heartbeat')""",
            (report[0],),
        )
    ]
    if any(c["status"] == "action" for c in checks):
        return "abnormal"
    if (
        report[1] != "complete"
        or json.loads(report[2] or "null") != targets
        or not _originals_guard_passed(checks)
        or any(c["status"] != "pass" for c in checks)
    ):
        return "unverified"
    return "normal"


def _review(primary, symbol, day, model, finished, now):
    """Use the latest actual attempt, including when the worker merely reported a retry delay."""
    from .notification_store import model_routes
    from .score_gap_evidence import automatic_review

    with connection(model_routes(primary)[symbol], readonly=True) as source:
        row = source.execute(
            """SELECT status,attempted_at,payload FROM score_attempts
            WHERE target=? AND julianday(attempted_at)<=julianday(?) ORDER BY rowid DESC LIMIT 1""",
            (day, now.isoformat()),
        ).fetchone()
        if not row or row[0] != "missing" or datetime.fromisoformat(row[1]) > finished:
            return None
        attempt = json.loads(row[2])
        decision = attempt.get("admission") or {}
        if (
            attempt.get("target") != day
            or attempt.get("status") != "missing"
            or attempt.get("source_failure")
            or attempt.get("symbol", symbol) != symbol
            or decision.get("target") != day
            or attempt.get("model_version", decision.get("model_version")) != decision.get("model_version")
            or attempt.get("reason") not in {r["reason"] for r in decision.get("reasons", [])}
            or model.get("target", day) != day
            or model.get("symbol", symbol) != symbol
            or model.get("model_version", decision.get("model_version")) != decision.get("model_version")
            or model.get("admission", decision) != decision
            or model.get("source_failure")
            or model.get("reason") not in (None, attempt.get("reason"), "本交易日有限重试等待或已耗尽")
        ):
            return None
        return automatic_review(primary, source, symbol, decision, now)


def _reviewed_gaps(conn, tick, payload, now):
    targets = tick["target"]
    finished = datetime.fromisoformat(tick["finished_at"])
    if (
        payload.get("runtime_status") != "degraded"
        or payload.get("dashboard", {}).get("status") != "complete"
        or any(q.get("execution_status") != "complete" for q in payload["quality"])
        or payload.get("status") not in _SCORED
        or payload.get("source_failure")
        or targets != {market: timing(now, market)["expected_session"] for market in ("CN", "US")}
    ):
        return []
    primary = Path(next(r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"))
    reviews = []
    for asset in ASSETS:
        symbol = asset["symbol"]
        day = targets[asset["market"]]
        leg = payload if symbol == "QQQM" else payload[symbol]
        account = leg.get("tracking") or {}
        if (
            leg.get("target") != day
            or account.get("status") not in _READY
            or not account.get("tracking_id")
            or leg.get("source_failure")
            or budget_exhausted(leg)
        ):
            return []
        if symbol == "QQQM":
            model = payload.get("score") or {}
            if payload.get("daily_status") == "complete" and model.get("status", "complete") in _SCORED:
                continue
            if payload.get("daily_status") != "failed" or model.get("status") not in (None, "missing"):
                return []
            if not payload.get("daily_reason") or model.get("reason") not in (None, payload["daily_reason"]):
                return []
            model = {**model, "reason": payload["daily_reason"]}
        else:
            if leg.get("status") in _SCORED:
                continue
            if leg.get("status") != "missing":
                return []
            model = leg
        review = _review(primary, symbol, day, model, finished, now)
        if not review:
            return []
        reviews.append({k: review[k] for k in ("symbol", "day", "model_version", "admission_id", "basis")})
    return reviews


def live_health(conn, status, latest, finished, now):
    """A running worker must not erase the outcome of the most recent finished cycle."""
    if status in ("interrupted", "overdue", "failed"):
        return "abnormal", []
    if not finished or status not in ("running", "complete", "degraded"):
        return "unverified", []
    try:
        age = now - datetime.fromisoformat(finished["finished_at"])
        if (
            not timedelta() <= age <= timedelta(minutes=10)
            or latest["target"] != finished["target"]
            or finished["status"] not in ("complete", "degraded")
        ):
            return "unverified", []
        payload = finished.get("payload")
        if payload is None:
            row = conn.execute("SELECT payload FROM runtime_ticks WHERE id=?", (finished["id"],)).fetchone()
            payload = json.loads(row[0])
        for asset in ASSETS:
            leg = payload if asset["symbol"] == "QQQM" else payload.get(asset["symbol"], {})
            account = leg.get("tracking") or {}
            if account.get("status") in ("failed", "blocked", "interrupted", "invalid", "gap") or account.get("gap"):
                return "abnormal", []
        protection = _inspection(conn, finished["target"], now)
        if protection == "abnormal":
            return "abnormal", []
        if any(budget_exhausted(payload.get(asset["symbol"], {})) for asset in ASSETS):
            return "degraded", []
        if finished["status"] == "complete":
            return "normal", []
        if protection == "normal":
            reviews = _reviewed_gaps(conn, finished, payload, now)
            if reviews:
                return "normal", reviews
    except (AttributeError, KeyError, TypeError, ValueError, OSError, RuntimeError, sqlite3.Error):
        # Unavailable evidence cannot clear a degraded run.
        pass
    return "degraded", []
