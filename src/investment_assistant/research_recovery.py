"""A separate, reproducible research handoff. Never relabel a partial delivery."""

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from . import weekly_project
from .artifact_store import sha
from .pipeline import digest
from .quality_store import deep_followup
from .score_admission import admitted_original, read_admission
from .score_gap_evidence import dated_review
from .storage import connection


def _need(ok, reason):
    if not ok:
        raise ValueError(reason)


def _disposition(db, primary, missing, at):
    """An absent original is never an evaluated comparison. Require its independent dated disposition."""
    raw = missing.get("actual") or {}
    asset = raw.get("symbol")
    target = missing["target"]
    version = raw.get("model_version")
    _need(
        missing["field"] == "comparison_baseline"
        and missing["rule"] == "evaluation"
        and missing["dataset"] == f"{asset}:model"
        and raw.get("target") == target
        and version
        and missing["assets"] == [asset]
        and not raw.get("error_type"),
        "不是已登记的原分缺口",
    )
    found = []
    for row in primary.execute("SELECT DISTINCT path FROM observation_model_history WHERE symbol=?", (asset,)):
        with connection(Path(row[0]), readonly=True) as archive:
            decision = read_admission(archive, target, version, now=at)
            if not decision or decision.get("model_version") != version:
                continue
            _need(
                not archive.execute(
                    "SELECT 1 FROM score_records WHERE date=? AND model_version=? AND record_kind='original'",
                    (target, version),
                ).fetchone(),
                "原始记录与缺口结论冲突",
            )
            fact = dated_review(db, archive, asset, decision, at)
            _need(fact and fact.get("admission_id") == decision["id"], "没有核实的历史处置")
            found.append(dict(asset=asset, day=target, version=version, admission=decision["id"], disposition=fact))
    _need(len(found) == 1, "没有唯一的历史证据")
    return found[0]


def evidence(db, summary, at):
    from .weekly_review import _read_report

    root = db.parent / "codex-quality-reviews"
    path = Path(summary["receipt"])
    _need(sha(path) == summary["receipt_sha256"] and not path.is_symlink(), "周报已变化")
    saved = json.loads(path.read_bytes())
    source = saved["evidence"]
    delivered = datetime.fromisoformat(saved["delivered_at"])
    _need(
        delivered <= at
        and saved["trigger"] == "scheduled"
        and source["kind"] == "partial"
        and source["execution_status"] in ("complete", "partial"),
        "非本次定时部分审阅",
    )
    ref = source["project"]
    project = weekly_project.verify(root, ref, source, delivered)
    _need(ref["coverage"]["unexpected"] == 0, "周审出现清单外检查")
    unchecked = {r["id"] for r in project["rows"] if r["status"] == "unchecked"}
    supplements = []
    if unchecked:
        extra = weekly_project.directory(root) / source["week"] / "supplements" / (sha(path) + "-research.json")
        _need(not extra.is_symlink(), "补查文件无效")
        obj = json.loads(extra.read_bytes())
        _need(
            obj.pop("sha256") == digest(obj)
            and obj["receipt_sha256"] == sha(path)
            and obj["project_sha256"] == ref["sha256"]
            and obj["original_run"] == source["run_id"]
            and obj["snapshot"] == source["snapshot_sha256"]
            and obj["target"] == source["target"]
            and delivered <= datetime.fromisoformat(obj["at"]) <= at,
            "周报与补检未对应",
        )
        release = project["frozen"]["scope"]["runtime"]["release"]
        research = weekly_project.research_evidence(weekly_project.work(root, source["week"], release), release)
        _need(
            research == obj["research"]
            and research.get("complete")
            and project["research_manifest"] == research["manifest"],
            "补检与冻结清单不符",
        )
        _need(all(r["status"] != "unchecked" and not r.get("unexpected") for r in research["rows"]), "仍有未核研究")
        covered = {"research/" + row["id"] for row in research["rows"]}
        _need(
            covered == {k for k in project["planned"] if k.startswith("research/")}
            and unchecked <= covered | {"research"},
            "补查未覆盖原清单",
        )
        supplements.append(sha(extra))
    historical = []
    with connection(db, readonly=True) as primary:
        report = _read_report(primary, source["run_id"])
        _need(
            all(report[k] == source[k] for k in ("snapshot_sha256", "target", "version", "execution_status"))
            and report["factor_library"]["execution_status"] == "complete",
            "原始深检不完整",
        )
        if source["execution_status"] == "partial":
            result = deep_followup(primary, report, include_pending=True, as_of=at)
            _need(
                result and not result.get("unaccounted_external") and not result.get("unaccounted_factor_scope"),
                "外部或因子检查有缺项",
            )
            unresolved = result.get("pending_checks", [])
            _need(result.get("resolved_checks") or unresolved, "缺同源检查回执")
            for item in unresolved:
                rows = [c for c in report["checks"] if c["key"] == item["key"] and c["target"] == item["target"]]
                _need(len(rows) == 1 and rows[0]["status"] == "unknown", "缺口与原检查不符")
                historical.append(_disposition(db, primary, rows[0], at))
            supplements.append(digest(result))
    return dict(
        week=source["week"],
        original=sha(path),
        run=source["run_id"],
        supplements=supplements,
        historical=historical,
        original_status="partial",
        checked_at=at.isoformat(),
    )


def current_score(db, asset, day, now):
    """Check a real later score, its frozen L2 receipt and all nine live account paths."""
    from .factor_production import _active_route
    from .notification_store import model_routes

    route = _active_route(db, asset, now)
    with connection(model_routes(db)[asset], readonly=True) as c:
        version = route["model_version"]
        row = c.execute(
            "SELECT max(date) FROM score_records WHERE symbol=? AND model_version=? AND record_kind='original'",
            (asset, version),
        ).fetchone()
        _need(row[0] and row[0] > day, "未取得更新的原分")
        record = admitted_original(c, asset, row[0], version, now)
        _need(record and record["model_definition_id"] == route["model_definition_id"], "当前原分未通过")
        rows = c.execute(
            """SELECT a.strategy,a.friction,a.payload FROM tracking_accounts a
          JOIN tracking_versions t ON t.id=a.version WHERE a.date=?
          AND json_extract(t.payload,'$.model_definition_id')=?""",
            (row[0], route["model_definition_id"]),
        ).fetchall()
        _need(
            len(rows) == len({(r[0], r[1]) for r in rows}) == 9 and not any(json.loads(r[2]).get("gap") for r in rows),
            "账户未核实",
        )
        return dict(day=row[0], version=version, record=record["record_id"], accounts=9)


def receipt(home, summary):
    return home / "recoveries" / (summary["receipt_sha256"] + ".json")


def accept(db, summary, now, *, seal=False):
    path = receipt(db.parent / "local-artifacts/research-cycle", summary)
    if seal and not path.exists():
        from .score_promotion_research import write_new
        from .weekly_review_delivery import verify_delivery

        _need(
            verify_delivery(db, db.parent / "codex-quality-reviews", now, summary["receipt"])["state"]
            == "delivery_verified",
            "原报告验签未通过",
        )
        doc = evidence(db, summary, now)
        for item in doc["historical"]:
            current_score(db, item["asset"], item["day"], now)
        path.parent.mkdir(exist_ok=True)
        write_new(path, doc)
    _need(not path.is_symlink(), "研究补证路径异常")
    obj = json.loads(path.read_bytes())
    at = datetime.fromisoformat(obj["checked_at"])
    _need(at <= now and obj == evidence(db, summary, at), "研究补证回读失败")
    return obj


def recover(db, result, expected, now, *, seal=False):
    """Keep the weekly receipt immutable. Only use independently checked addenda."""
    if (
        result["week"] != expected
        or result["review"] != "started"
        or result["errors"]
        or result["delivery"] != "partial"
        or len(result["summaries"]) != 1
    ):
        return None
    summary = result["summaries"][0]
    try:
        extra = accept(db, summary, now, seal=seal)
        _need(extra["week"] == expected, "补证周次不符")
        return extra
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
        return None
