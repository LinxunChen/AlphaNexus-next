"""Bound interruptions independently of inspection frequency and audit history."""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .daily_health import daily_events
from .pipeline import digest

BEIJING = ZoneInfo("Asia/Shanghai")
DAILY_LIMIT = 2
MIN_INTERVAL = timedelta(hours=1)


def notification_budget_available(conn, now):
    """Persisted claims/unknowns consume budget too; restarting cannot reset it."""
    local = now.astimezone(BEIJING)
    if not 8 <= local.hour < 22:
        return False
    times = []
    for row in conn.execute(
        "SELECT status,next_at,receipt FROM quality_outbox WHERE status IN ('accepted','ambiguous','sending')"
    ):
        receipt = json.loads(row["receipt"] or "{}")
        # Older interrupted claims have no checked_at. next_at is their claim time.
        at = datetime.fromisoformat(receipt.get("checked_at", row["next_at"]))
        times.append(at)
    if sum(at.astimezone(BEIJING).date() == local.date() for at in times) >= DAILY_LIMIT:
        return False
    return not times or now - max(times) >= MIN_INTERVAL


def prepare_notification(conn, now):
    """Coalesce unsent transitions against the last possibly delivered snapshot.

    Caller holds BEGIN IMMEDIATE through preparation and claim. Immutable reports
    keep their original events; the actual digest snapshot goes in the receipt.
    """
    if not notification_budget_available(conn, now):
        return None
    pending = conn.execute(
        "SELECT * FROM quality_outbox WHERE status IN ('pending','failed') ORDER BY rowid"
    ).fetchall()
    if not pending:
        return None
    latest = conn.execute("SELECT payload FROM quality_reports ORDER BY rowid DESC LIMIT 1").fetchone()
    report = json.loads(latest[0])
    summary = deepcopy(report.get("daily_health"))
    # Wait for a fresh report instead of presenting stale data as current.
    if summary is None or now - datetime.fromisoformat(report["finished_at"]) > timedelta(hours=26):
        return None
    baseline = conn.execute(
        """SELECT o.receipt,r.payload FROM quality_outbox o JOIN quality_reports r ON r.run_id=o.run_id
           WHERE o.status IN ('accepted','ambiguous','sending') ORDER BY o.rowid DESC LIMIT 1"""
    ).fetchone()
    previous: dict[str, Any] = {}
    if baseline:
        receipt = json.loads(baseline["receipt"] or "{}")
        previous = receipt.get("daily_health") or json.loads(baseline["payload"]).get("daily_health") or {}
    summary["events"] = daily_events(previous, summary)
    # More audit fields alone should not mean more interruptions. New affected
    # datasets, a publication block, or a confirmed larger discrepancy still do.
    old = {i["id"]: i for i in previous.get("incidents", [])}
    summary["events"] = [e for e in summary["events"] if not (
        e["transition"] == "worsened"
        and e["incident"]["id"] in old
        and _same_impact(old[e["incident"]["id"]], e["incident"])
    )]
    chosen = next((row for row in pending if row["run_id"] == report["run_id"]), None)
    if summary["events"] and chosen is None:
        event_id = digest(["quality-digest-v1", report["run_id"]])
        conn.execute(
            "INSERT OR IGNORE INTO quality_outbox(id,run_id,status,next_at) VALUES (?,?,'pending',?)",
            (event_id, report["run_id"], now.isoformat()),
        )
        chosen = conn.execute("SELECT * FROM quality_outbox WHERE id=?", (event_id,)).fetchone()
    for row in pending:
        if summary["events"] and chosen and row["id"] == chosen["id"]:
            continue
        conn.execute("UPDATE quality_outbox SET status='suppressed',receipt=? WHERE id=?",
                     (json.dumps({
                         "acceptance": "not_sent",
                         "reason": "coalesced_into_latest_state" if summary["events"] else "no_net_change",
                         "latest_run_id": report["run_id"],
                         "previous_receipt": json.loads(row["receipt"]) if row["receipt"] else None,
                     }), row["id"]))
    if (not summary["events"] or not chosen or chosen["status"] not in {"pending", "failed"}
            or chosen["attempts"] >= 3 or datetime.fromisoformat(chosen["next_at"]) > now):
        return None
    report["daily_health"] = summary
    return chosen, report


def _same_impact(before, after):
    if (set(after.get("datasets", [])) - set(before.get("datasets", []))
            or set(after.get("assets", [])) - set(before.get("assets", []))
            or bool(before.get("admission_id")) != bool(after.get("admission_id"))
            or before.get("severity") != after.get("severity")
            or before.get("verification") != after.get("verification")):
        return False
    # An expanded source-reread discrepancy is material evidence, unlike a
    # second raw-date/display check of the same unavailable dataset.
    material = {"source_reread", "source_revision", "append_only", "snapshot_recompute", "contribution_sum", "tracking_availability"}
    def problems(issue):
        # Raw-date and display failures commonly describe the same late source.
        return {(c["dataset"], "freshness" if c["rule"] in {"raw_catchup", "display_eligibility"} else c["rule"])
                for c in issue["checks"]}
    return not (problems(after) - problems(before) or any(c["rule"] in material for c in after["checks"])
                and after["extent"] > before["extent"])
