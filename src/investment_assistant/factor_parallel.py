"""Run one isolated daily comparison. The production worker never imports this module."""

from __future__ import annotations

import argparse
import fcntl
import json
import multiprocessing
import os
import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from queue import Empty
from zoneinfo import ZoneInfo

from .asset_catalog import ASSETS
from .factor_ai_shadow import _store, record_shadow
from .factor_catalog import fingerprint, load_catalog
from .factor_production import AI, QUANT, _audit_ai, _audit_quant, freeze_production
from .factor_production_inputs import instant
from .factor_weekly import _pending
from .notification_store import model_routes
from .storage import connection

BEIJING = ZoneInfo("Asia/Shanghai")
SCHEMA = "factor-parallel-v1"
ERRORS = (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError, KeyError, IndexError)


def _busy(db):
    if _pending(db):
        return True
    primary = Path(db).resolve()
    for path in set(model_routes(primary).values()):
        if path.resolve() == primary or not path.is_file():
            continue
        with connection(path, readonly=True) as conn:
            if conn.execute(
                "SELECT 1 FROM runs WHERE status='running' AND mode NOT IN ('quality_deep','quality_light') LIMIT 1"
            ).fetchone():
                return True
    return False


def _read(path):
    data = json.loads(path.read_bytes())
    if fingerprint(data["content"]) != data["sha256"]:
        raise ValueError("影子对照回执指纹不符")
    return data["content"]


def _save(path, content):
    _store(path, {"sha256": fingerprint(content), "content": content})
    return _read(path)


def _scope(asof, day, qualified_at):
    asof = instant(asof)
    if asof is None:
        raise ValueError("缺少检查时点")
    local = asof.astimezone(BEIJING)
    day = date.fromisoformat(day) if isinstance(day, str) else day or local.date()
    start = datetime.combine(day, time(), BEIJING)
    if start > asof:
        raise ValueError("不能提前检查未来的简报日")
    mode = "controlled_replay" if qualified_at else "shadow"
    return start, min(start + timedelta(days=1), local), mode


def _folder(out, asof, day, qualified_at):
    start, _, mode = _scope(asof, day, qualified_at)
    stamp = asof.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return (
        out
        / "factor-parallel"
        / start.date().isoformat()
        / mode
        / (stamp + ("-" + fingerprint(qualified_at.isoformat())[:16] if qualified_at else ""))
    )


def _manifest(db, asof, start, end, mode, qualified_at):
    prod = (
        freeze_production(db, end, load_catalog(end), start=start) if end > start else {"expected": [], "sessions": {}}
    )
    slots: dict[str, dict] = {}
    for item in prod["expected"]:
        if item.get("purpose", "daily") != "daily":
            continue
        slots.setdefault(item["symbol"], {})[item["consumer"]] = item
    return {
        "schema": SCHEMA,
        "mode": mode,
        "primary": str(Path(db).resolve()),
        "delivery_day": start.date().isoformat(),
        "as_of": asof.isoformat(),
        "qualification_asof": qualified_at.isoformat() if qualified_at else None,
        "markets": prod["sessions"],
        "slots": slots,
        "not_due": [a["symbol"] for a in ASSETS if a["symbol"] not in slots],
    }


def _strategies(report):
    scores = report["production"]
    return {
        "symbol": report["symbol"],
        "session": report["session"],
        "quant": scores[QUANT]["evidence"].get("outcome"),
        "quant_check": scores[QUANT]["status"],
        "quant_original": scores[QUANT]["evidence"].get("score"),
        "quant_recomputed": scores[QUANT]["evidence"].get("recomputed"),
        "old_ai": scores[AI]["evidence"].get("outcome"),
        "old_ai_score": scores[AI]["evidence"].get("score"),
        "l2_ai": report["l2_packet"]["outcome"],
        "l2_ai_fields": report["l2_packet"]["included"],
        "l2_missing_required": report["l2_packet"]["missing_required"],
        "shadow_judgment": "not_requested",
    }


def _checked_report(path, directory, binding):
    report = _read(path)
    if report["manifest_sha256"] != binding:
        raise ValueError("逐标的对照与冻结范围不一致")
    packet_file = (directory / report["l2_packet"]["inputs"]).resolve()
    if not packet_file.is_relative_to(directory.resolve()):
        raise ValueError("隔离输入回执路径不符")
    packet = json.loads(packet_file.read_bytes())
    if (
        fingerprint(packet) != report["l2_packet"]["record_sha256"]
        or fingerprint(packet["packet"]) != report["l2_packet"]["packet_sha256"]
    ):
        raise ValueError("独立输入回读指纹不符")
    return report


def _yield_result(folder, symbol=None):
    return {"status": "yielded", "directory": str(folder), "next_symbol": symbol}


def _pair(db, folder, slot, symbol, asof, qualified_at, mode, binding, must_yield):
    quant, ai = slot[QUANT], slot[AI]
    path = folder / (symbol + ".json")
    if not path.is_file():
        q = _audit_quant(quant, asof, db)
        if must_yield():
            return None
        old = _audit_ai(db, ai, asof)
        # Keep the trial deadline independent of when the old AI happened to run.
        deadline = instant(ai["due"])
        if qualified_at and qualified_at < deadline:
            raise ValueError("受控回放资格不得早于冻结截止")
        if must_yield():
            return None
        archive, shadow = record_shadow(db, folder, symbol, ai["session"], deadline, qualification_asof=qualified_at)
        saved = archive / "inputs.json"
        legacy_fields = {f["field"] for f in old["evidence"].get("fields_seen", [])}
        new_fields = {f["id"] for f in shadow["packet"]["fields"]}
        comparison = {
            "same": sorted(legacy_fields & new_fields),
            "only_legacy": sorted(legacy_fields - new_fields),
            "only_l2": sorted(new_fields - legacy_fields),
            "old_ai_snapshot_at": old["evidence"].get("frozen_at"),
            "l2_snapshot_at": deadline.isoformat(),
        }
        content = {
            "schema": SCHEMA,
            "mode": mode,
            "symbol": symbol,
            "session": ai["session"],
            "manifest_sha256": binding,
            "shadow_cutoff": deadline.isoformat(),
            "production": {QUANT: q, AI: old},
            "input_comparison": comparison,
            "l2_packet": {
                "inputs": str(saved.relative_to(folder)),
                "record_sha256": fingerprint(shadow),
                "packet_sha256": shadow["packet_sha256"],
                "included": len(shadow["packet"]["fields"]),
                "outcome": shadow["outcome"],
                "missing_required": shadow["missing_required"],
                "omitted": shadow["omitted"],
            },
            "shadow_judgment": "not_requested",
        }
        _save(path, content)
    return _strategies(_checked_report(path, folder, binding))


def run_one(db, out, asof, *, delivery_day=None, qualification_asof=None, busy=None, now=None):
    """Idempotent for this caller's exact cutoff; each finished symbol is an immutable checkpoint."""
    db, out, asof = Path(db), Path(out), instant(asof)
    qualified_at = instant(qualification_asof) if qualification_asof else None
    now = instant(now) if now else datetime.now(UTC)
    if not asof or asof > now or (qualified_at and qualified_at > now):
        raise ValueError("不能提前冻结未来输入或使用未来资格")
    start, end, mode = _scope(asof, delivery_day, qualified_at)
    folder = _folder(out, asof, delivery_day, qualified_at)
    paused = out / "factor-parallel" / "PAUSED"

    def must_yield():
        return paused.is_file() or (busy() if busy else _busy(db))

    if must_yield():
        return _yield_result(folder)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "writer.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "already_running", "directory": str(folder)}
        plan_path = folder / "manifest.json"
        if plan_path.exists():
            plan = _read(plan_path)
        else:
            plan = _save(plan_path, _manifest(db, asof, start, end, mode, qualified_at))
        if (plan["schema"], plan["primary"], instant(plan["as_of"]), plan["qualification_asof"]) != (
            SCHEMA,
            str(db.resolve()),
            asof,
            qualified_at.isoformat() if qualified_at else None,
        ):
            raise ValueError("存档与请求的对照范围不符")
        binding = fingerprint(plan)
        rows = []
        errors = {}
        for symbol, slot in sorted(plan["slots"].items()):
            if must_yield():
                return _yield_result(folder, symbol)
            try:
                row = _pair(db, folder, slot, symbol, asof, qualified_at, mode, binding, must_yield)
                if row is None:
                    return _yield_result(folder, symbol)
                rows.append(row)
            except ERRORS as exc:
                errors[symbol] = {"error": type(exc).__name__, "reason": str(exc)}
        result = {
            "schema": SCHEMA,
            "manifest_sha256": binding,
            "mode": mode,
            "status": "partial" if errors else "complete",
            "errors": errors,
            "delivery_day": plan["delivery_day"],
            "as_of": plan["as_of"],
            "not_due": plan["not_due"],
            "expected": len(plan["slots"]),
            "checked": len(rows),
            "assets": rows,
        }
        name = "comparison-partial-" + fingerprint(errors) + ".json" if errors else "comparison.json"
        _save(folder / name, result)
        return {**result, "directory": str(folder)}


def _child(args, queue):
    try:
        try:
            os.nice(10)
        except PermissionError:
            # Some hosts restrict renicing. The parent still preempts for production work.
            pass
        answer = run_one(
            args.db, args.out, args.as_of, delivery_day=args.delivery_day, qualification_asof=args.qualification_asof
        )
        queue.put(("ok", answer))
    except ERRORS as exc:
        queue.put(("error", type(exc).__name__ + " " + str(exc)))


def main():
    parser = argparse.ArgumentParser(
        description="按简报日隔离核对量化原分、旧 AI 原始回复与新 L2 输入。只读，不调用模型。"
    )
    parser.add_argument("--db", type=Path)
    parser.add_argument("--out", type=Path, required=True, help="隔离归档根目录")
    parser.add_argument("--as-of", help="检查时点，须含时区，默认当前时刻")
    parser.add_argument("--delivery-day", help="北京时间简报日，默认检查时点所在日期")
    parser.add_argument("--qualification-asof", help="仅供受控回放：以明确日期的资格检验历史输入")
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--pause", action="store_true", help="暂停此归档目录所有并行对照")
    choice.add_argument("--resume", action="store_true", help="解除此归档目录暂停")
    args = parser.parse_args()
    flag = args.out / "factor-parallel" / "PAUSED"
    if args.pause or args.resume:
        if args.pause:
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.touch()
        else:
            flag.unlink(missing_ok=True)
        print("已暂停隔离对照" if args.pause else "已恢复隔离对照")
        return
    if not args.db:
        parser.error("运行对照需要 --db")
    args.as_of = instant(args.as_of) if args.as_of else datetime.now(UTC)
    args.qualification_asof = instant(args.qualification_asof) if args.qualification_asof else None
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    child = ctx.Process(target=_child, args=(args, queue))
    child.start()
    try:
        while child.is_alive():
            try:
                state, answer = queue.get(timeout=2)
                break
            except Empty:
                if flag.is_file() or _busy(args.db):
                    child.terminate()
                    state, answer = (
                        "ok",
                        _yield_result(_folder(args.out, args.as_of, args.delivery_day, args.qualification_asof)),
                    )
                    break
        else:
            try:
                state, answer = queue.get(timeout=1)
            except Empty:
                state, answer = "error", "隔离进程结束，未写入完成回执；可按原截止时间重试"
    finally:
        if child.is_alive():
            child.terminate()
        child.join()
        queue.close()
    if state == "error":
        parser.exit(1, str(answer) + "\n")
    print(json.dumps(answer, ensure_ascii=False))


if __name__ == "__main__":
    main()
