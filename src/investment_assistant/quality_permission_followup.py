"""Reopen an originally denied index-history comparison after a verified source recovery."""

import json
import math
from datetime import UTC, datetime
from functools import lru_cache
from itertools import combinations

from .asset_catalog import LIXINGER_INDEX_FIELDS
from .pipeline import digest


@lru_cache(maxsize=32)
def _claim_scopes(week, deep_run_id, datasets):
    """Recover the exact original field set from the immutable quality writer ID."""
    from .weekly_inspection import _attempt_id

    return {
        _attempt_id(week, "restored-source:" + digest([deep_run_id, subset])): subset
        for n in range(1, len(datasets) + 1)
        for subset in combinations(datasets, n)
    }


def recovery_request(conn, report, pending, now, week, *, owned_id=None):
    """An admitted later publication permits one original-window probe, never closes it."""
    from .weekly_inspection import _attempt_id

    if not pending or not report or report.get("execution_status") != "partial":
        return None
    wanted = {p["key"] for p in pending}
    original = {
        c["dataset"]: c
        for c in report["checks"]
        if c.get("dataset") in LIXINGER_INDEX_FIELDS
        and c.get("source") == "lixinger"
        and c.get("rule") == "source_reread"
        and c.get("status") == "unknown"
        and c.get("evaluated_in_run", True)
        and c.get("comparison_basis")
        and isinstance(c.get("evidence"), dict)
        and (c["evidence"].get("failure") or {}).get("classification") == "permission"
    }
    if not any(c["key"] in wanted for c in original.values()):
        return None
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='dashboard_publications'").fetchone():
        return None
    # At most 255 scope IDs for the eight admitted metrics. A single primary-key query
    # sees committed claims, failed and interrupted runs, even after a lease timeout
    # overwrote its reason. Do not infer prior scope just from today's pending fields.
    scopes = _claim_scopes(week, report["run_id"], tuple(sorted(original)))
    markers = ",".join("?" for _ in scopes)
    claimed = list(
        conn.execute(
            f"""SELECT id,target,started_at,status,finished_at,reason FROM runs WHERE id IN ({markers})
                       AND mode='quality_light' AND started_at>=?""",
            (*scopes, report["started_at"]),
        )
    )
    reserved = {dataset for r in claimed for dataset in scopes[r["id"]]}
    resume = None
    from pathlib import Path

    from .quality_checkpoint_recovery import resume_ready

    db = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    for r in claimed:
        if (
            r["status"] == "complete"
            or conn.execute("SELECT 1 FROM quality_reports WHERE run_id=?", (r["id"],)).fetchone()
        ):
            continue
        if not all(original[k]["key"] in wanted for k in scopes[r["id"]]):
            continue
        progress = None
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='inspection_progress'").fetchone():
            row = conn.execute("SELECT stage,changed_at FROM inspection_progress WHERE run_id=?", (r["id"],)).fetchone()
            progress = dict(row) if row else None
        if r["id"] == owned_id or resume_ready(db, r, progress, now):
            resume = dict(r)
            break
    recovery, bases = {}, {}
    for dataset, check in original.items():
        if resume and dataset not in scopes[resume["id"]]:
            continue
        if (not resume and dataset in reserved) or check["key"] not in wanted:
            continue
        # Select the first admitted, successful response on exactly this source/metric since the denial.
        candidate = conn.execute(
            """SELECT p.run_id,p.published_at,p.revision,d.target FROM runs r
            CROSS JOIN dashboard_runs d ON d.run_id=r.id
            CROSS JOIN dashboard_publications p ON p.run_id=d.run_id AND p.key=d.key
            WHERE d.key=? AND r.finished_at>? AND r.finished_at<=? AND r.status='complete'
            AND r.revision=p.revision AND r.finished_at=p.published_at
            AND json_extract(p.payload,'$.source')=?
            AND json_extract(p.payload,'$.source_metric')=?
            AND json_extract(p.payload,'$.source_admission.binding')=?
            AND json_extract(p.payload,'$.observations[#-1].date')>=?
            AND json_type(p.payload,'$.observations[#-1].value') IN ('integer','real')
            ORDER BY r.rowid LIMIT 1""",
            (
                dataset,
                report["finished_at"],
                now.astimezone(UTC).isoformat(),
                check["source"],
                LIXINGER_INDEX_FIELDS[dataset],
                "dashboard/" + dataset,
                check["target"],
            ),
        ).fetchone()
        if not candidate:
            continue
        recovery[dataset] = {
            "run_id": candidate["run_id"],
            "revision": candidate["revision"],
            "published_at": candidate["published_at"],
            "target": candidate["target"],
        }
        bases[dataset] = digest([check["comparison_basis"], check["target"]])
    if not recovery:
        return None
    keys = sorted(recovery)
    request = {
        "mode": "light",
        "week": week,
        "base_run_id": report["run_id"],
        "reread_keys": keys,
        "attempt_id": _attempt_id(week, "restored-source:" + digest([report["run_id"], keys])),
        "comparison_bases": bases,
        "recovered_publications": recovery,
    }
    if resume:
        from .quality_checkpoint_recovery import checkpoint_round, original_writer

        if request["attempt_id"] != resume["id"]:
            return None
        try:
            resume = original_writer(db, resume)
            checkpoint_round(
                db,
                request,
                datetime.fromisoformat(resume["started_at"]),
                since=datetime.fromisoformat(report["finished_at"]),
                now=now,
            )
        except (OSError, ValueError, KeyError, TypeError):
            # Spent fields never return to the network even when the old response is missing.
            if len(wanted) > len(scopes[resume["id"]]):
                other = [p for p in pending if p["key"] not in {original[k]["key"] for k in scopes[resume["id"]]}]
                return recovery_request(conn, report, other, now, week, owned_id=owned_id)
            return None
        request["resume_claim"] = resume
    return request


def verify_recovery(conn, dataset, recovery, baseline, *, live=True):
    from .source_admission import _hash, recheck

    row = conn.execute(
        """SELECT p.payload FROM dashboard_publications p JOIN runs r ON r.id=p.run_id
        JOIN dashboard_runs d ON d.run_id=p.run_id AND d.key=p.key
        WHERE p.run_id=? AND p.key=? AND p.published_at=? AND p.revision=? AND d.target=?
        AND r.revision=p.revision AND r.finished_at=p.published_at AND r.status='complete'""",
        (recovery["run_id"], dataset, recovery["published_at"], recovery["revision"], recovery["target"]),
    ).fetchone()
    if not row:
        raise ValueError("授权恢复没有对应成功取数记录")
    publication = json.loads(row[0])
    admission = publication.pop("source_admission")
    if admission["binding"] != "dashboard/" + dataset or any(
        publication.get(k) != baseline.get(k)
        for k in ("key", "source", "source_version", "subject", "source_metric", "source_url", "unit")
    ):
        raise ValueError("授权恢复回执不是原数据来源和字段")
    if _hash(publication) != admission["payload_sha256"]:
        raise ValueError("授权恢复源响应指纹不匹配")
    if live:
        recheck(admission, publication)


def scheduled_request(db, now):
    from .quality_store import deep_followup
    from .runtime import weekly_due
    from .storage import connection

    due = weekly_due(now)
    with connection(db, readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
            return None
        row = conn.execute(
            """SELECT payload FROM quality_reports WHERE mode='deep'
            AND finished_at>=? ORDER BY rowid DESC LIMIT 1""",
            (due.astimezone(UTC).isoformat(),),
        ).fetchone()
        if not row:
            return None
        report = json.loads(row[0])
        if report["execution_status"] != "partial":
            return None
        progress = deep_followup(conn, report, include_pending=True, as_of=now) or {}
        return recovery_request(conn, report, progress.get("pending_checks", []), now, due.date().isoformat())


def original_inputs(db, report, request, current_definition):
    """Read the immutable capture only for an actually claimed targeted check."""
    from .quality import reread_basis
    from .weekly_review import _capture

    if report["run_id"] != request["base_run_id"] or report["model_definition_id"] != current_definition:
        raise ValueError("深检运行或模型定义已变化")
    frozen = _capture(db, report)
    checks = {c["dataset"]: c for c in report["checks"] if c["rule"] == "source_reread" and c.get("evaluated_in_run")}
    inputs, links = {}, {}
    for key, recovery in request["recovered_publications"].items():
        old = checks[key]
        original = frozen["datasets"][key]
        basis = reread_basis(original)
        target = old["target"]
        if (
            old["status"] != "unknown"
            or basis != old.get("comparison_basis")
            or original["target"] != target
            or key != original["key"]
            or original["source"] != old["source"]
            or request["comparison_bases"][key] != digest([basis, target])
        ):
            raise ValueError("原始比较日期、来源或基准无法核验")
        index_rows(key, original, original, live=False)
        from .storage import connection

        with connection(db, readonly=True) as conn:
            verify_recovery(conn, key, recovery, original)
        inputs[key] = original
        links[key] = {
            "deep_run_id": report["run_id"],
            "deep_snapshot_sha256": report["snapshot_sha256"],
            "check_key": old["key"],
            "target": target,
            "comparison_basis": basis,
            "recovery": recovery,
        }
    return inputs, links


def index_rows(key, item, original, *, live=True):
    """Verify the original window, raw issuer/metric, and normalized rows without merging vintages."""
    from .asset_catalog import DATASETS
    from .source_admission import admit

    if (
        key not in LIXINGER_INDEX_FIELDS
        or not isinstance(item, dict)
        or any(
            item.get(k) != original.get(k)
            for k in (
                "subject",
                "unit",
                "market",
                "source",
                "source_version",
                "source_url",
                "source_metric",
                "requested_start",
            )
        )
        or not original.get("requested_start")
    ):
        raise ValueError("历史重读不是原比较窗口或接口")
    if live:
        admit("dashboard/" + key, item)
    rows = item["observations"]
    metric, subject = LIXINGER_INDEX_FIELDS[key], DATASETS[key]["subject"]
    raw = (item.get("raw_response") or {}).get("data") or []
    values = {}
    for row in raw:
        day = row["date"][:10]
        value = row.get(metric)
        if (
            row.get("stockCode") != subject
            or day in values
            or not original["requested_start"] <= day <= original["target"]
            or (value is not None and (type(value) not in (int, float) or not math.isfinite(value)))
        ):
            raise ValueError("历史重读缺少同标的同周期原始响应")
        values[day] = value
    if (
        not rows
        or not raw
        or len(rows) != len(values)
        or [r["date"] for r in rows] != sorted(values)
        or any(r["value"] != values[r["date"]] for r in rows)
        or not any(value is not None for value in values.values())
    ):
        raise ValueError("原始响应与历史观察不一致")
    return values


def revision_impact(key, current, original, fresh, changed, missing):
    """A historical revision already included in the live series does not alter today's calculation."""
    evidence = {"current_calculation_affected": True, "current_publication_id": (current or {}).get("run_id")}
    if (
        not current
        or not current.get("run_id")
        or current.get("target", "") <= original["target"]
        or any(current.get(k) != original.get(k) for k in ("key", "source", "source_version", "subject", "unit"))
    ):
        return evidence
    try:
        live = index_rows(key, current, current)
    except (KeyError, TypeError, ValueError):
        return evidence
    first, last = min(live), max(live)
    current_matches = all(d in live and live[d] == fresh[d]["value"] for d in changed) and all(
        first <= d <= last and d not in live for d in missing
    )
    return {
        **evidence,
        "current_calculation_affected": not current_matches,
        "revision_already_in_current_publication": current_matches,
    }


def verify_bound_comparison(conn, original_report, original_capture, later, captured, old, check):
    """A newer program may attest only this explicitly recomputed source-history rule."""
    from .quality import reread_basis

    key = old["dataset"]
    proof = captured["historical_source_followups"][key]
    baseline = original_capture["datasets"][key]
    fresh = captured["external"][key]
    receipt = captured["source_rereads"][key]
    if (
        proof != later["historical_source_followups"][key]
        or proof["deep_run_id"] != original_report["run_id"]
        or proof["deep_snapshot_sha256"] != original_report["snapshot_sha256"]
        or proof["check_key"] != old["key"]
        or proof["target"] != old["target"]
        or old["target"] != baseline["target"]
        or proof["comparison_basis"] != old["comparison_basis"]
        or reread_basis(baseline) != old["comparison_basis"]
        or receipt["basis"] != digest([old["comparison_basis"], old["target"]])
        or receipt["key"] != key
        or receipt["source_run_id"] == original_report["run_id"]
        or not datetime.fromisoformat(original_report["finished_at"])
        < datetime.fromisoformat(proof["recovery"]["published_at"])
        <= datetime.fromisoformat(later["started_at"])
        or datetime.fromisoformat(receipt["received_at"]) < datetime.fromisoformat(proof["recovery"]["published_at"])
    ):
        raise ValueError("原深检与后续原窗口回源回执不匹配")
    verify_recovery(conn, key, proof["recovery"], baseline, live=False)
    values = index_rows(key, fresh, baseline, live=False)
    before = {r["date"]: r["value"] for r in baseline["observations"]}
    missing = sorted(before.keys() - values.keys())
    changed = sorted(d for d in before.keys() & values.keys() if before[d] != values[d])
    actual = check["actual"]
    if (
        actual["missing_dates"] != missing
        or actual["changed_dates"] != changed
        or actual["checked_rows"] != len(before.keys() & values.keys())
        or not actual["checked_rows"]
        or actual["fresh_sha256"] != digest(fresh)
        or check["expected"]["saved_rows"] != len(before)
        or check["status"] != ("action" if missing or changed else "pass")
    ):
        raise ValueError("补检统计与原始响应逐行比对不符")
