"""Freeze, reconcile and archive the factor portion of the existing weekly inspection."""

import argparse
import fcntl
import gzip
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .asset_catalog import ASSETS
from .runtime import weekly_due
from .storage import connection

SCHEMA = "factor-weekly-v1"
LAYERS = ("L1", "L2", "L3")
STATUSES = ("passed", "failed", "insufficient", "not_applicable", "unchecked")
# The catalogue baseline is dated December 5. Historical receipts stay bound to their old contract.
FIRST_WEEK = "2026-12-08"


def required(at):
    return weekly_due(at).date().isoformat() >= FIRST_WEEK


def _bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def fingerprint(value):
    return hashlib.sha256(_bytes(value)).hexdigest()


def _put(path, value):
    """Atomic durable checkpoint; one writer owns this directory's advisory lock."""
    data = _bytes(value)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".factor-", delete=False) as tmp:
        name = tmp.name
        try:
            with gzip.GzipFile(filename="", fileobj=tmp, mode="wb", compresslevel=1, mtime=0) as stream:
                stream.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)


def _get(path):
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)


def _keys(entries):
    ids = [item["id"] if isinstance(item, dict) else item for item in entries]
    if any(not isinstance(i, str) or not i for i in ids) or len(ids) != len(set(ids)):
        raise ValueError("invalid or duplicate frozen factor ID")
    return ids


def expected(manifest):
    catalog = manifest["catalog"]["planned"]
    production = manifest["production"]
    return {
        "L1": _keys(catalog["L1"]),
        "L2": _keys(catalog["L2"]),
        "L3": _keys([*production["expected"], *production.get("missing_slots", [])]),
    }


def reconcile(plans, rows, layer):
    """Compare identities in both directions, including missing rows and extra observations."""
    planned = set(plans)
    found = set()
    normalized = []
    for item in rows:
        key = item["id"]
        if key in found or item["status"] not in STATUSES:
            raise ValueError("duplicate outcome or invalid status in " + layer)
        if not isinstance(key, str) or not key or not item.get("reason"):
            raise ValueError("factor check missing its identity or reason")
        found.add(key)
        if key not in planned:
            item = {**item, "unexpected": True, "status": "failed"}
        elif item.get("unexpected"):
            raise ValueError("expected item labelled unexpected")
        normalized.append(item)
    normalized.extend(
        {"id": key, "status": "unchecked", "reason": "本轮未取得该项检查回执"} for key in plans if key not in found
    )
    return normalized


def coverage_for(plans, rows):
    expected_ids = set(plans)
    result_ids = [item["id"] for item in rows]
    if len(set(result_ids)) != len(rows) or not expected_ids.issubset(result_ids):
        raise ValueError("factor result and planned denominator differ")
    for row in rows:
        if (
            row["status"] not in STATUSES
            or not row["reason"]
            or bool(row.get("unexpected")) != (row["id"] not in expected_ids)
            or row.get("unexpected")
            and row["status"] != "failed"
        ):
            raise ValueError("invalid factor outcome")
    counts = Counter(row["status"] for row in rows if row["id"] in expected_ids)
    return {
        "planned": len(plans),
        "checked": len(plans) - counts["unchecked"],
        **{key: counts[key] for key in STATUSES},
        "unexpected": len(rows) - len(plans),
    }


def validate_body(body, summary):
    """A delivered weekly report identifies all three layers and the exact denominator."""
    marker = summary.get("manifest_sha256") or "未冻结"
    if marker not in body or any(
        not re.search(r"(?<![A-Za-z0-9])" + layer + r"(?![A-Za-z0-9])", body) for layer in LAYERS
    ):
        raise ValueError("周报须逐层写明 L3、L2、L1 和本次冻结清单指纹；未取得清单时写明“未冻结”")


def _qualification_impact(qualification, production_rows, slots):
    """Bind a use to the recorded consumer and release at the time of that score."""
    release = qualification.get("evidence", {}).get("release")
    binding = qualification.get("production_binding", qualification)
    keys = ("field", "source", "source_version")
    if not binding or not all(binding.get(k) for k in keys):
        return [], False, False
    used = []
    blocked = False
    known_unused = bool(production_rows)
    for row in production_rows:
        evidence = row.get("evidence", {})
        admission = evidence.get("input_qualification") or {}
        if not release or (evidence.get("catalog_version") or admission.get("catalog_version")) != release:
            known_unused = False
            continue
        outcome = evidence.get("outcome")
        if outcome == "blocked" and row["status"] == "passed":
            slot = slots.get(row["id"], {})
            if slot.get("eligibility_history"):
                from .factor_production import _at_freeze, instant
                stamp = evidence.get("frozen_at")
                slot = _at_freeze(slot, instant(stamp)) if stamp else {}
            candidates = [r for r in slot.get("qualifications", []) if r["field"] == binding["field"]]
            if (binding["field"] in (evidence.get("missing_required") or []) and len(candidates) == 1
                    and slot.get("catalog_version") == release
                    and all(candidates[0].get(k) == binding[k] for k in keys)):
                blocked = True
            known_unused = False
            continue
        fields = evidence.get("fields_seen") or []
        received_inputs = outcome in {"scored", "insufficient_basis", "unexpected"}
        if received_inputs and any(
            f.get("record_id") == qualification.get("record_id") and all(f.get(k) == binding[k] for k in keys)
            for f in fields
        ):
            used.append(row["id"])
        elif not received_inputs or not fields or any(
            not f.get("record_id") or f.get("qualified") is None or not all(f.get(k) for k in keys) for f in fields
        ):
            known_unused = False
    return used, blocked, known_unused


def _headlines(manifest, items):
    production: defaultdict[str, Counter] = defaultdict(Counter)
    uses, reports, alerts = defaultdict(list), defaultdict(list), defaultdict(list)
    scoped = manifest.get("inspection_revision", 1) >= 2

    def alert(channel, asset, use, issue, session):
        alerts[channel, asset or "主体待核", use or "用途待核", issue].append(session)

    all_slots = [*manifest["production"]["expected"], *manifest["production"].get("missing_slots", [])]
    slots = {s["id"]: s for s in all_slots if isinstance(s, dict)}
    for row in items["L3"]:
        consumer = row.get("consumer") or slots.get(row["id"], {}).get("consumer", "unknown")
        evidence = row.get("evidence", {})
        asset = row.get("symbol") or slots.get(row["id"], {}).get("symbol")
        day = row.get("session") or slots.get(row["id"], {}).get("session")
        reports[asset, consumer, day].append(row if scoped else evidence)
        if scoped and row["status"] == "passed" and evidence.get("outcome") == "blocked":
            alert("strong", asset, consumer, "生产已暂停出分", day)
        if row["status"] in ("failed", "insufficient", "unchecked"):
            label = {"failed": "生产异常", "insufficient": "生产证据不足", "unchecked": "生产项未检查"}[row["status"]]
            alert("strong", asset, consumer, label, day)
        for field in evidence.get("fields_seen", []):
            if field.get("record_id"):
                uses[(field["record_id"], row["session"])].append(row["id"])
        counts = production[consumer]
        if row.get("unexpected"):
            counts["unexpected"] += 1
            continue
        if (row.get("purpose") or slots.get(row["id"], {}).get("purpose", "daily")) != "daily":
            counts["release_acceptance"] += 1
            continue
        counts[row["status"]] += 1
        counts["outcome_" + evidence.get("outcome", "unknown")] += 1
        counts["unqualified_inputs"] += len(evidence.get("unqualified", []))
        counts["undeclared_inputs"] += len(evidence.get("outside_field_contract", []))
    impacts = []
    for row in items["L2"]:
        problem = {"failed": "资格失效", "insufficient": "资格证据不足", "unchecked": "资格未检查"}
        if row["status"] not in problem:
            continue
        days = row.get("evidence", {}).get("sessions", []) or [{"status": row["status"], "session": None}]
        if scoped and not any(day["status"] == row["status"] for day in days):
            days = [*days, {"status": row["status"], "session": None}]
        for day in days:
            if day["status"] not in problem:
                continue
            asset, use = row.get("asset"), row.get("use")
            inspected = reports.get((asset, use, day["session"]), [])
            blocked = False
            if scoped:
                actual, blocked, certainly_unused = _qualification_impact(row, inspected, slots)
            else:
                # Archived v1 receipts are verified against their original summary.
                actual = uses.get((row.get("record_id"), day["session"]), [])
                certainly_unused = inspected and all(
                    e.get("outcome") in {"missing", "blocked"}
                    or (e.get("fields_seen") and all(f.get("qualified") is not None for f in e["fields_seen"]))
                    for e in inspected
                )
            channel = "strong" if actual or blocked else "weak" if certainly_unused else "impact_unconfirmed"
            alert(channel, asset, use, "必需输入阻断出分" if blocked else problem[day["status"]], day["session"])
            if actual:
                impacts.append(
                    dict(
                        qualification=row["id"],
                        session=day["session"],
                        status=day["status"],
                        production_checks=sorted(set(actual)),
                    )
                )
    groups: dict[str, list[dict]] = {k: [] for k in ("strong", "weak", "impact_unconfirmed")}
    for (channel, asset, use, issue), dates in sorted(alerts.items()):
        groups[channel].append(
            dict(asset=asset, use=use, issue=issue, count=len(dates), sessions=sorted({d for d in dates if d}))
        )
    summary = {
        "production_by_consumer": dict(production),
        "L2_production_impacts": impacts,
        "alerts": groups,
        "qualification_failures": dict(Counter(row["reason"] for row in items["L2"] if row["status"] == "failed")),
        "L1_review_state": dict(Counter(row["review_state"] for row in items["L1"] if row.get("review_state"))),
    }
    # Archived reports bind the full summary. Absence and a checked empty list are distinct.
    if "pending_ai_qualifications" in manifest["production"]:
        summary["pending_ai_qualifications"] = manifest["production"]["pending_ai_qualifications"]
    return summary


def _changes(db, end, items):
    previous = read_latest_factor_review(db, detail=True, before=end)
    if not previous:
        return {"basis": "首次盘点，无前周可比回执"}
    if previous["execution_status"] != "complete":
        return {"basis": "前周分母未核齐，未进行变动统计", "previous_run_id": previous["run_id"]}

    def records(rows):
        # A release can retire midweek; compare registration identities at the latest applicable version.
        indexed = {}
        for row in rows:
            key = row["id"].partition("/")[2] or row["id"]
            ev = row.get("evidence", {})
            indexed[key] = (
                row["status"],
                row.get("review_state"),
                row.get("reason"),
                row.get("dimensions"),
                tuple(ev.get(k) for k in ("catalog_id", "field", "source", "original")),
            )
        return indexed

    result = {
        "basis": "与前次已归档周检逐项对比",
        "previous_run_id": previous["run_id"],
        "previous_manifest_sha256": previous.get("manifest_sha256"),
    }
    for layer in ("L1", "L2"):
        old, new = records(previous["items"][layer]), records(items[layer])
        result[layer] = {
            "added": sorted(new.keys() - old.keys()),
            "removed": sorted(old.keys() - new.keys()),
            "changed": sorted(k for k in old.keys() & new.keys() if old[k] != new[k]),
        }

    def issues(rows):
        return Counter(
            (row.get("symbol") or "主体待核", row.get("consumer") or "用途待核", row["status"], row["reason"])
            for row in rows
            if row["status"] in ("failed", "insufficient", "unchecked")
        )

    old, new = issues(previous["items"]["L3"]), issues(items["L3"])
    result["L3"] = [
        dict(asset=k[0], use=k[1], status=k[2], reason=k[3], previous=old[k], current=new[k])
        for k in sorted(old.keys() | new.keys())
        if old[k] != new[k]
    ]
    return result


def summarize(report):
    manifest = report["manifest"]
    planned = expected(manifest)
    numbers = {layer: coverage_for(planned[layer], report["items"][layer]) for layer in LAYERS}
    missing = dict(report.get("errors", {}))
    if not manifest["catalog"].get("version") or not planned["L1"]:
        missing["catalog_scope"] = "当周没有可验证的 L1 目录版本"
    sessions = manifest["production"].get("sessions", {})
    both_markets_closed = set(sessions) == {"CN", "US"} and all(days == [] for days in sessions.values())
    if manifest["production"].get("scope_error"):
        missing["production_calendar"] = manifest["production"]["scope_error"]
    if not planned["L3"] and not both_markets_closed:
        missing["production_scope"] = "未取得两类评分的当周应查清单或无交易日依据"
    state = "partial" if missing or any(n["unchecked"] for n in numbers.values()) else "complete"
    from .feature_clock_review import weekly_review

    delivery = [r["delivery"] for r in report["items"]["L2"] if r.get("delivery")]
    return {
        **weekly_review(report["items"]["L3"]),
        **({"delivery": {
            "qualifications": len(delivery),
            "methods": {method: sum(r["join_method"] == method for r in delivery)
                        for method in ("same_session", "asof", "lagged")},
            **{k: sum(r[k] for r in delivery) for k in ("checked","passed","failed","unknown")}
        }} if delivery else {}),
        "schema": SCHEMA,
        "week": manifest["week"],
        "as_of": manifest["as_of"],
        "window_start": manifest["window_start"],
        "catalog_sha256": manifest["catalog"]["rule_sha256"],
        "manifest_sha256": fingerprint(manifest),
        "details_sha256": fingerprint(report),
        "coverage": numbers,
        "execution_status": state,
        "headlines": _headlines(manifest, report["items"]),
        "errors": missing,
        "changes": report.get("changes", {}),
        "stage_receipts": report.get("stage_receipts", {}),
    }


def _directory(db, end):
    return Path(db).parent / "quality-snapshots" / "factor-working" / Path(db).name / end.date().isoformat()


def freeze(db, end, *, origin="controlled"):
    from .factor_catalog import freeze_catalog, load_catalog
    from .factor_production import freeze_production

    start = end - timedelta(days=7)
    catalog = freeze_catalog(db, end)
    production = freeze_production(db, end, load_catalog(end), start=start)
    # An entire idle consumer is still owed on every open session, even if its model route vanished.
    if (sessions := production.get("sessions")) is not None:
        daily = Counter(
            (slot["symbol"], slot["consumer"], slot["session"])
            for slot in production["expected"]
            if slot.get("purpose", "daily") == "daily"
        )
        schedule = {
            (asset["symbol"], consumer, day)
            for asset in ASSETS
            for day in sessions[asset["market"]]
            for consumer in ("AI评分", "量化评分")
        }
        if gaps := sorted(schedule - daily.keys()):
            production["missing_slots"] = [
                dict(id=f"L3|{consumer}|{asset}|{day}", symbol=asset, consumer=consumer, session=day)
                for asset, consumer, day in gaps
            ]
        if set(daily) - schedule or any(n != 1 for n in daily.values()):
            production["scope_error"] = "交易日历与评分清单存在多余或重复应查项"
    plan = {
        "schema": SCHEMA,
        "inspection_revision": 2,
        "origin": origin,
        "database": fingerprint(str(Path(db).resolve())),
        "week": end.date().isoformat(),
        "as_of": end.isoformat(),
        "window_start": start.isoformat(),
        "catalog": catalog,
        "production": production,
    }
    expected(plan)
    return plan


def run_round(db, end, folder, *, yield_requested=None, origin="controlled", run_id=None):
    """Caller owns the writer lock. Durable independent stage checkpoints survive interruption."""
    from .factor_catalog import audit_catalog, load_catalog
    from .factor_production import audit_production

    plan_path = folder / "plan.json.gz"
    if plan_path.is_file():
        manifest = _get(plan_path)
        if (
            manifest["schema"] != SCHEMA
            or manifest["as_of"] != end.isoformat()
            or manifest["origin"] != origin
            or manifest["database"] != fingerprint(str(Path(db).resolve()))
        ):
            raise ValueError("factor manifest cutoff mismatch")
    else:
        if yield_requested and yield_requested():
            return None
        manifest = freeze(db, end, origin=origin)
        _put(plan_path, manifest)
    planned, completed, errors, changes = expected(manifest), {}, {}, {}
    binding = fingerprint(manifest)
    receipts = {}
    ledger = (
        Path(db).resolve().parent / "local-artifacts/factor-library/promotion.sqlite"
        if origin in {"program", "independent_factor_supplement"}
        else folder / "promotion.sqlite"
    )
    for section, layers in [("catalog", ("L1", "L2")), ("production", ("L3",))]:
        checkpoint = folder / (section + ".json.gz")
        output = None
        if checkpoint.is_file():
            part = _get(checkpoint)
            if part["manifest_sha256"] != binding or fingerprint(part["content"]) != part["content_sha256"]:
                raise ValueError("factor checkpoint does not match frozen scope")
            output = part["content"]
            if section == "catalog" and part.get("promotion"):
                receipts["promotion"] = part["promotion"]
            if all(row["status"] != "unchecked" for layer in layers for row in output[layer]):
                receipts[section] = {**part["receipt"], "reused_checkpoint": True}
        if section not in receipts:
            if yield_requested and yield_requested():
                return None
            try:
                if section == "catalog":
                    from .factor_catalog_review import review_candidates

                    try:
                        promotion = review_candidates(db, ledger, end)
                        receipts["promotion"] = {**promotion, "manifest_sha256": binding}
                    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError) as exc:
                        errors["promotion"] = "增量升层审查未完成：" + type(exc).__name__
                    output = audit_catalog(db, manifest["catalog"], end, promotion_ledger=ledger)
                    if manifest.get("inspection_revision", 1) >= 2:
                        from .factor_weekly_qualifications import audit_qualifications

                        output["L2"] = audit_qualifications(manifest["catalog"], output["L2"], db=db)
                else:
                    output = {"L3": audit_production(db, manifest["production"], end, load_catalog(end))}
                output = {
                    **{layer: reconcile(planned[layer], output[layer], layer) for layer in layers},
                    "changes": output.get("changes", {}),
                }
                for layer in layers:
                    coverage_for(planned[layer], output[layer])
                receipt = {
                    "run_id": run_id,
                    "evaluated_at": datetime.now(UTC).isoformat(),
                    "as_of": end.isoformat(),
                    "manifest_sha256": binding,
                    "content_sha256": fingerprint(output),
                }
                if section != "catalog" or "promotion" not in errors:
                    _put(
                        checkpoint,
                        {
                            "manifest_sha256": binding,
                            "content": output,
                            "content_sha256": receipt["content_sha256"],
                            "receipt": receipt,
                            "promotion": receipts.get("promotion") if section == "catalog" else None,
                        },
                    )
                receipts[section] = {**receipt, "reused_checkpoint": False}
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError, RuntimeError) as exc:
                errors[section] = "本次检查未完成：" + type(exc).__name__
                output = (
                    part["content"]
                    if checkpoint.is_file()
                    else {layer: reconcile(planned[layer], [], layer) for layer in layers}
                )
        if output is None:
            raise ValueError("巡检缺少结果")
        completed.update({layer: output[layer] for layer in layers})
        changes.update(output.get("changes", {}))
    if not errors and all(all(row["status"] != "unchecked" for row in completed[layer]) for layer in ("L1", "L2")):
        try:
            changes.update(_changes(db, end, completed))
        except (ValueError, KeyError, sqlite3.Error, OSError, EOFError):
            errors["changes"] = "既有周报未能回读，变动范围未核实"
    report = {
        "manifest": manifest,
        "items": completed,
        "errors": errors,
        "changes": changes,
        "stage_receipts": receipts,
    }
    summary = summarize(report)
    _put(folder / "result.json.gz", report)
    _put(folder / "summary.json.gz", summary)
    return summary


def _pending(db):
    # A read-only child must yield its remaining work to active business writers and due openings.
    with connection(db, readonly=True) as conn:
        if conn.execute(
            "SELECT 1 FROM runs WHERE status='running' AND mode NOT IN ('quality_deep','quality_light') LIMIT 1"
        ).fetchone():
            return True
    from .opening_schedule import pending

    return bool(pending(db, datetime.now().astimezone()))


def _error(kind, end):
    return {
        "schema": SCHEMA,
        "week": end.date().isoformat(),
        "as_of": end.isoformat(),
        "window_start": (end - timedelta(days=7)).isoformat(),
        "coverage": {},
        "execution_status": "partial",
        "errors": {"manifest": kind},
    }


def missing_report_scope(at):
    if required(at):
        return _error("本周尚无可绑定三层分母与检查结果的程序报告", weekly_due(at))
    return None


def _collect(folder, end):
    if not (folder / "summary.json.gz").is_file():
        plan_path = folder / "plan.json.gz"
        if not plan_path.is_file():
            return _error("尚未取得冻结清单及逐项检查回执", end), None
        manifest = _get(plan_path)
        plan = expected(manifest)
        if manifest["as_of"] != end.isoformat():
            raise ValueError("unexpected unfinished round cutoff")
        items, errors, receipts = {}, {}, {}
        for section, layers in [("catalog", ("L1", "L2")), ("production", ("L3",))]:
            checkpoint = folder / (section + ".json.gz")
            if checkpoint.is_file():
                part = _get(checkpoint)
                if part["manifest_sha256"] != fingerprint(manifest) or part["content_sha256"] != fingerprint(
                    part["content"]
                ):
                    raise ValueError("invalid unfinished round checkpoint")
                items.update({layer: part["content"][layer] for layer in layers})
                receipts[section] = part["receipt"]
                if section == "catalog" and part.get("promotion"):
                    receipts["promotion"] = part["promotion"]
            else:
                errors[section] = "该阶段尚未完成"
                items.update({layer: reconcile(plan[layer], [], layer) for layer in layers})
        detail = {"manifest": manifest, "items": items, "errors": errors, "changes": {}, "stage_receipts": receipts}
        return summarize(detail), detail
    summary = _get(folder / "summary.json.gz")
    if "details_sha256" not in summary:
        return summary, None
    detail = _get(folder / "result.json.gz")
    if summary != summarize(detail) or summary["as_of"] != end.isoformat():
        raise ValueError("factor working evidence fingerprint mismatch")
    return summary, detail


def launch(db, end, folder, run_id):
    """Run offline checks with low OS priority outside the business worker. Never wait on its lock."""
    folder.mkdir(parents=True, exist_ok=True)
    summary_path = folder / "summary.json.gz"
    if summary_path.is_file() and _get(summary_path).get("execution_status") == "complete":
        return
    handle = (folder / "writer.lock").open("a")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        attempt = folder / ("attempt-" + str(run_id) + ".json.gz")
        _put(attempt, {"run_id": run_id, "cutoff": end.isoformat(), "started_at": datetime.now(UTC).isoformat()})
        # The normal scripts/run_qqqm.py entry adds src to sys.path inside the parent interpreter.
        src = str(Path(__file__).resolve().parents[1])
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, (src, os.environ.get("PYTHONPATH"))))}
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                __name__,
                "--db",
                str(db),
                "--as-of",
                end.isoformat(),
                "--output",
                str(folder),
                "--run-id",
                str(run_id),
                "--worker-lock-fd",
                str(handle.fileno()),
            ],
            env=env,
            pass_fds=(handle.fileno(),),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        # Child inherits the open file description. Closing our copy cannot release its lock.
        import threading

        threading.Thread(target=proc.wait, daemon=True, name="factor-audit-reaper").start()
    finally:
        handle.close()


def start_inspection(db, at, run_id):
    end = weekly_due(at)
    folder = _directory(db, end)
    try:
        launch(db, end, folder, run_id)
    except (OSError, ValueError, EOFError, KeyError, TypeError):
        pass  # The old inspection proceeds. collect_inspection reports the missing evidence.
    return folder


def collect_inspection(db, at):
    end = weekly_due(at)
    try:
        summary, detail = _collect(_directory(db, end), end)
        if detail and (
            detail["manifest"].get("origin") != "program"
            or detail["manifest"].get("database") != fingerprint(str(Path(db).resolve()))
        ):
            raise ValueError("unexpected source for program inspection")
        return summary, detail
    except (OSError, ValueError, TypeError, KeyError, EOFError) as exc:
        return _error("因子周检查验失败：" + type(exc).__name__, end), None


def verify_capture(report, captured):
    """Historical snapshots predate the factor contract; future ones must prove all three scopes."""
    if report.get("mode") != "deep":
        return
    at = datetime.fromisoformat(report["started_at"])
    if not required(at):
        return
    summary, detail = report.get("factor_library"), captured.get("factor_library")
    if not isinstance(summary, dict) or summary.get("as_of") != weekly_due(at).isoformat():
        raise ValueError("缺少对应本周的因子库核验回执")
    if summary != captured.get("factor_library_summary"):
        raise ValueError("因子库周检摘要未绑定快照")
    if detail is None:
        reason = (summary.get("errors") or {}).get("manifest")
        if not reason or summary != _error(reason, weekly_due(at)):
            raise ValueError("因子库明细缺失")
    elif detail["manifest"].get("origin") != "program" or summary != summarize(detail):
        raise ValueError("因子库分母、逐项结果或指纹不一致")
    if report.get("execution_status") == "complete" and summary["execution_status"] != "complete":
        raise ValueError("因子覆盖不完整的报告不能交付为完整周报")


def _review_rows(db, *, limit=1, before=None, run_id=None, detail=False):
    from .factor_weekly_supplement import read as supplement

    path = Path(db)
    if not path.is_file():
        return []
    with connection(path, readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
            return []
        filters = ["mode='deep'", "julianday(finished_at)>=julianday(?)"]
        args = [FIRST_WEEK + "T10:30:00+08:00"]
        if before:
            filters.append("julianday(finished_at)<julianday(?)")
            args.append(before.isoformat())
        if run_id is not None:
            filters.append("run_id=?")
            args.append(run_id)
        rows = conn.execute(
            "SELECT run_id,snapshot_sha256,finished_at,json_extract(payload,'$.factor_library') summary, "
            "json_extract(payload,'$.snapshot_path') path,json_extract(payload,'$.execution_status') execution_status, "
            "json_extract(payload,'$.scheduled') scheduled,json_extract(payload,'$.started_at') started_at "
            "FROM quality_reports WHERE " + " AND ".join(filters) + " ORDER BY rowid DESC",
            args,
        )
        results = []
        for row in rows:
            info = dict(row)
            factor = None
            if row["summary"]:
                summary = json.loads(row["summary"])
            else:
                source = {**info, "mode": "deep"}
                # Program supplements retain the original writer identity, start time and snapshot.
                factor = supplement(path, source, datetime.max.replace(tzinfo=UTC), detail=detail)
                if not factor:
                    continue
                summary = factor["factor_library"]
            if before and summary["week"] >= before.date().isoformat():
                continue
            result = {**{k: info[k] for k in ("run_id", "started_at", "scheduled")}, **summary}
            if factor:
                result["factor_supplement"] = factor["factor_supplement"]
            if detail and summary.get("details_sha256"):
                if factor:
                    part = factor["detail"]
                else:
                    from .quality_snapshot_archive import read_snapshot

                    bound = Path(info["path"])
                    if (
                        bound.parent.resolve() != path.resolve().parent / "quality-snapshots"
                        or bound.name != row["run_id"] + ".json.gz"
                    ):
                        raise ValueError("invalid factor snapshot path")
                    snap = read_snapshot(bound, expected_sha256=row["snapshot_sha256"], include_history=False)
                    part = snap["factor_library"]
                    if summarize(part) != summary:
                        raise ValueError("factor evidence failed readback")
                result.update(manifest=part["manifest"], items=part["items"])
            results.append(result)
            if len(results) >= limit:
                break
    return results


def list_factor_reviews(db, limit=26):
    return [
        {k: r[k] for k in ("run_id", "week", "execution_status", "started_at", "scheduled")}
        for r in _review_rows(db, limit=max(1, min(int(limit), 260)))
    ]


def read_latest_factor_review(db, *, detail=False, before=None, run_id=None):
    rows = _review_rows(db, detail=detail, before=before, run_id=run_id)
    return rows[0] if rows else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run-id", help=argparse.SUPPRESS)
    parser.add_argument("--worker-lock-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.as_of.tzinfo or not args.db.is_file():
        parser.error("requires an existing business database and a timezone-aware cutoff")
    args.output.mkdir(parents=True, exist_ok=True)
    worker = args.worker_lock_fd is not None
    with os.fdopen(args.worker_lock_fd, "a") if worker else (args.output / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if worker:
            os.nice(10)
        try:
            summary = run_round(
                args.db,
                args.as_of,
                args.output,
                origin="program" if worker else "controlled",
                run_id=args.run_id,
                yield_requested=(lambda: _pending(args.db)) if worker else None,
            )
        except (OSError, ValueError, TypeError, KeyError, IndexError, sqlite3.Error) as exc:
            summary = _error("冻结分母或核验证据失败：" + type(exc).__name__, args.as_of)
            _put(args.output / "summary.json.gz", summary)
        print(json.dumps(summary or {"execution_status": "yielded"}, ensure_ascii=False))
        if not summary or summary["execution_status"] != "complete":
            raise SystemExit(2)


if __name__ == "__main__":
    main()
