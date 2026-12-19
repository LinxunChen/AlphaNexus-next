"""Append a factor-only program inspection to a weekly snapshot made by the previous worker."""

import fcntl
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from . import factor_weekly as fw
from .runtime import weekly_due
from .storage import connection

ORIGIN = "independent_factor_supplement"


def eligible(report):
    return (
        report.get("mode") == "deep"
        and report.get("execution_status") in {"complete", "partial"}
        and "factor_library" not in report
        and fw.required(datetime.fromisoformat(report["started_at"]))
    )


def _folder(db, report):
    key = fw.fingerprint([str(Path(db).resolve()), report["run_id"], report["snapshot_sha256"]])
    return Path(db).resolve().parent / "quality-snapshots" / "factor-supplements" / key


def archive_path(db, report, ref):
    stamp = datetime.fromisoformat(ref["finished_at"]).astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return _folder(db, report) / ("receipt-" + stamp + "-" + ref["sha256"] + ".json.gz")


def read(db, report, now, *, expected=None, detail=False):
    """Each dated proof is immutable. Historical delivery can identify its exact archived attempt."""
    if not eligible(report):
        return None
    folder = _folder(db, report)
    candidates = sorted(folder.glob("receipt-*.json.gz"), reverse=True)
    bound = expected.get("sha256") if expected else None
    for path in candidates:
        if bound and not path.name.endswith("-" + bound + ".json.gz"):
            continue
        stamp = path.name.split("-")[1]
        if stamp > now.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ"):
            continue
        archived = fw._get(path)
        digest = fw.fingerprint(archived)
        ref = {**archived["binding"], "sha256": digest}
        if (
            not path.name.endswith("-" + digest + ".json.gz")
            or expected
            and ref != expected
            or ref["base_run_id"] != report["run_id"]
            or ref["base_snapshot_sha256"] != report["snapshot_sha256"]
            or ref["origin"] != ORIGIN
        ):
            raise ValueError("因子补检与原始运行不匹配")
        end = weekly_due(datetime.fromisoformat(report["started_at"]))
        if (
            not datetime.fromisoformat(report["finished_at"])
            <= datetime.fromisoformat(ref["started_at"])
            <= datetime.fromisoformat(ref["finished_at"])
            <= now
        ):
            raise ValueError("因子补检运行时间不符")
        if stamp != datetime.fromisoformat(ref["finished_at"]).astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ"):
            raise ValueError("因子补检回执时间不符")
        summary, checked = archived["summary"], archived["detail"]
        if summary.get("as_of") != end.isoformat():
            raise ValueError("因子补检截止不符")
        if checked is None:
            if (
                summary != fw._error((summary.get("errors") or {}).get("manifest"), end)
                or not summary["errors"]["manifest"]
            ):
                raise ValueError("无清单的补检必须明确缺口")
        else:
            manifest = checked["manifest"]
            if (
                manifest["origin"] != ORIGIN
                or manifest["database"] != fw.fingerprint(str(Path(db).resolve()))
                or summary != fw.summarize(checked)
            ):
                raise ValueError("因子补检清单与逐项结果不符")
            if summary["execution_status"] == "complete" and (
                any(
                    checked.get("stage_receipts", {}).get(k, {}).get("run_id") != ref["run_id"]
                    for k in ("catalog", "production")
                )
                or not checked.get("stage_receipts", {}).get("promotion", {}).get("run_id")
            ):
                raise ValueError("因子补检未取得可验证的全部程序回执")
        output = {"factor_supplement": ref, "factor_library": summary}
        if detail:
            output["detail"] = checked
        return output
    if expected:
        raise ValueError("归档的因子补检回执缺失")
    return None


def check_base(db, report, captured, writer):
    from .weekly_review import _writer_matches

    if (
        not eligible(report)
        or not _writer_matches(writer, report)
        or Path(report["snapshot_path"]).name != report["run_id"] + ".json.gz"
        or "factor_library" in captured
        or "factor_library_summary" in captured
    ):
        raise ValueError("仅可补检真实旧版深检缺少的三层依据")


def run(db, base_id, digest, *, clock):
    """Run in the independent reviewer, without fetching sources or changing business rows."""
    from .weekly_review import _capture_base, _read_report

    started = clock()
    with connection(db, readonly=True) as conn:
        base = _read_report(conn, base_id)
        writer = conn.execute("SELECT * FROM runs WHERE id=?", (base_id,)).fetchone()
        check_base(db, base, _capture_base(db, base), writer)
    end = weekly_due(started)
    if (
        base["snapshot_sha256"] != digest
        or not end
        <= datetime.fromisoformat(base["started_at"])
        <= datetime.fromisoformat(base["finished_at"])
        <= started
    ):
        raise ValueError("待补检的基准不在本周或快照已变更")
    folder = _folder(db, base)
    folder.mkdir(exist_ok=True, parents=True)
    with (folder / "writer.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"decision": "factor_supplement_busy"}
        existing = read(db, base, started)
        if existing and existing["factor_library"]["execution_status"] == "complete":
            return {"decision": "reuse_factor_supplement", "factor_supplement": existing["factor_supplement"]}
        run_id = "factor-followup-" + folder.name
        try:
            fw.run_round(db, end, folder, origin=ORIGIN, run_id=run_id, yield_requested=lambda: fw._pending(db))
            summary, detail = fw._collect(folder, end)
        except (OSError, KeyError, ValueError, TypeError, RuntimeError, sqlite3.Error) as exc:
            summary, detail = fw._error("独立因子补检未完成：" + type(exc).__name__, end), None
        finished = clock()
        binding = dict(
            origin=ORIGIN,
            run_id=run_id,
            base_run_id=base_id,
            base_snapshot_sha256=digest,
            started_at=started.isoformat(),
            finished_at=finished.isoformat(),
        )
        archived = {"binding": binding, "summary": summary, "detail": detail}
        sha = fw.fingerprint(archived)
        name = "receipt-" + finished.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ") + "-" + sha + ".json.gz"
        fw._put(folder / name, archived)
        checked = read(db, base, finished, expected=binding | {"sha256": sha})
        return {
            "decision": "factor_supplement_" + checked["factor_library"]["execution_status"],
            "factor_supplement": checked["factor_supplement"],
        }
