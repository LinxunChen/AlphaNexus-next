"""Run one pre-authorized post-close work order independently of a chat or worker queue."""

import argparse
import fcntl
import hashlib
import json
import os
import plistlib
import pwd
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

STAGES = ("collect", "prepare", "apply", "verify", "complete")
TERMINAL = {"complete", "expired", "exhausted", "failed", "unverified"}
DOMAIN = f"gui/{os.getuid()}"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_plan(path, fingerprint):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != fingerprint:
        raise ValueError("发布单指纹变化")
    return json.loads(raw)


def save(path, content):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as out:
        json.dump(content, out, ensure_ascii=False, indent=2)
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, path)


def step(directory, plan, now, execute):
    """Persist the claim before I/O. Only a new, explicitly allowed collection may retry."""
    with (directory / "job.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
        path = directory / "state.json"
        state = json.loads(path.read_bytes()) if path.exists() else dict(stage="collect", attempts=0, events=[])
        stage = state["stage"]
        if stage in TERMINAL:
            return stage

        def record(result, *, running=False):
            state.update(stage=result, running=running)
            state["events"].append([now.isoformat(), result, "started" if running else "saved"])
            save(path, state)
            return result

        if state.get("running"):
            # No second handover after a lost acknowledgment. Inspect the live deployment.
            if stage == "apply":
                return record("verify")
            if stage != "collect":
                return record("unverified" if stage == "verify" else "failed")
        if stage != "verify" and now >= datetime.fromisoformat(plan["deadline"]):
            return record("expired")
        if now < datetime.fromisoformat(plan["start"]):
            return "waiting"
        if stage == "collect":
            if state["attempts"] >= plan["attempts"]:
                return record("exhausted")
            if state.get("next") and now < datetime.fromisoformat(state["next"]):
                return "waiting"
            state["attempts"] += 1
            state["next"] = (now + timedelta(seconds=plan["retry_seconds"])).isoformat()
        record(stage, running=True)
        try:
            result = execute(stage)
        except Exception as exc:
            state["error"] = type(exc).__name__
            result = "failed"
        if result == "retry" and stage == "collect":
            if state["attempts"] >= plan["attempts"]:
                return record("exhausted")
            record("collect")
            return "waiting"
        if result != "ok":
            if stage == "apply":
                return record("verify")
            return record("unverified" if stage == "verify" else "failed")
        return record(STAGES[STAGES.index(stage) + 1])


def agent(label, args, cwd):
    return plistlib.dumps(
        dict(
            Label=label,
            ProgramArguments=list(map(str, args)),
            WorkingDirectory=str(cwd),
            RunAtLoad=True,
            ThrottleInterval=10,
            KeepAlive={"SuccessfulExit": False},
            ProcessType="Standard",
            EnvironmentVariables={"PYTHONDONTWRITEBYTECODE": "1"},
        )
    )


def bootstrap(path):
    subprocess.run(["/bin/launchctl", "bootstrap", DOMAIN, str(path)], check=True, timeout=30)


def policy(plan, db, *, register=False, collecting=False):
    from investment_assistant import score_release_workflow as flow
    from investment_assistant.market_clock import calendar, session_close_at
    from investment_assistant.market_notifications import score_deadline
    from investment_assistant.score_promotion_report import get_report, ledger_path, validate_package

    package = flow.read(flow.check_ref(plan["package"]))
    if (
        plan["schema"] != "score-release-job-v1"
        or package["asset"] != plan["asset"]
        or package["promotion_report_id"] != plan["report_id"]
        or not calendar(package["market"]).is_session(plan["target"])
    ):
        raise ValueError("发布单与批准的报告或交易日不一致")
    start, end = (datetime.fromisoformat(plan[k]) for k in ("start", "deadline"))
    if not (
        session_close_at(plan["target"], package["market"])
        <= start
        < end
        <= score_deadline(package["market"], plan["target"])
        and 1 <= plan["attempts"] <= 8
        and plan["retry_seconds"] >= 60
    ):
        raise ValueError("收件窗口或请求上限不符")
    if register and datetime.now(UTC) >= start:
        raise ValueError("必须在窗口开始前登记")
    for ref in [plan["adapter"], *plan["dependencies"]]:
        path = flow.check_ref(ref)
        if not Path(ref["path"]).is_absolute() or not path.is_relative_to(db.parent / "local-artifacts"):
            raise ValueError("使用本地冻结的发布脚本与依赖")
    if collecting:
        # Full reproduction was done before registration. Keep it off the collection clock.
        report = get_report(ledger_path(db), plan["report_id"])
        if not report or not report["approval"]:
            raise ValueError("同版批准已不可核验")
    else:
        validate_package(package, ledger_path(db), require_approval=True)
    return package


def verify_live(db, plan, package):
    from investment_assistant.factor_production import _active_route
    from investment_assistant.product import read_product
    from investment_assistant.score_admission import admitted_original
    from investment_assistant.score_release_status import read_acceptance
    from investment_assistant.storage import connection
    from investment_assistant.weekly_runtime import binding

    now = datetime.now(UTC)
    symbol = plan["asset"]
    current = Path(binding(db)["root"])
    route = _active_route(db, symbol, now)
    if not route or any(route[k] != package[k] for k in ("model_version", "model_definition_id")):
        raise ValueError("正式路由未采用批准版本")
    with connection(Path(route["path"]), readonly=True) as conn:
        original = admitted_original(conn, symbol, plan["target"], route["model_version"], now)
    (asset,) = [a for a in read_product(db, now, asset_symbol=symbol)["assets"] if a["symbol"] == symbol]
    acceptance = read_acceptance(asset, root=current)
    if (
        not original
        or not acceptance
        or acceptance["status"] != "passed"
        or asset["score"]["status"] != "current"
        or asset["score"]["explanation"]["record_id"] != original["record_id"]
    ):
        raise ValueError("当班原分、实际采用或八项验收未确认")


def perform(stage, plan, db):
    from investment_assistant import score_release_workflow as flow
    from investment_assistant.factor_production import _active_route
    from investment_assistant.weekly_runtime import binding

    package = flow.read(flow.check_ref(plan["package"]))
    if stage != "verify":
        if (
            binding(db)["release"] != plan["release"]
            or _active_route(db, plan["asset"], datetime.now(UTC)) != plan["prior"]
        ):
            raise ValueError("正式程序或原路由发生变化")
        if stage in ("collect", "apply"):
            package = policy(plan, db, collecting=stage == "collect")
        if stage == "apply":
            ready = Path(plan["readiness"])
            receipt = flow.read(ready)
            if (
                receipt["identity"]["target"] != plan["target"]
                or receipt["promotion"]["report_id"] != plan["report_id"]
            ):
                raise ValueError("工程回执与发布单不符")
            flow.verify_ready(
                ready,
                primary=db,
                package=flow.check_ref(plan["package"]),
                stage=receipt["identity"]["stage"],
                now=datetime.now(UTC),
                applying=True,
            )
    for ref in plan["dependencies"]:
        flow.check_ref(ref)
    adapter = flow.check_ref(plan["adapter"])
    remaining = (datetime.fromisoformat(plan["deadline"]) - datetime.now(UTC)).total_seconds()
    if stage != "verify" and remaining <= 0:
        raise ValueError("实际收件或切换窗口已关闭")
    # Reviewed adapter owns the model-specific collection, rollback and the official
    # run_score_release.py --apply invocation under the existing operator lock.
    # Never kill a writer while it may be switching or rolling back.
    timeout = None if stage == "apply" else (600 if stage == "verify" else remaining)
    result = subprocess.run(
        [sys.executable, "-B", adapter, stage],
        cwd=adapter.parent,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        timeout=timeout,
        check=False,
    )
    if stage == "collect" and result.returncode == 75:
        return "retry"
    result.check_returncode()
    if stage == "verify":
        verify_live(db, plan, package)
    return "ok"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("arm", "run"))
    parser.add_argument("order", type=Path)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    order = args.order.resolve(strict=True)
    plan = read_plan(order, args.sha256)
    db = (ROOT / "data/runtime.sqlite").resolve(strict=True)
    symbol, day = plan["asset"], plan["target"]
    if not symbol.replace("-", "").isalnum() or datetime.fromisoformat(day).date().isoformat() != day:
        raise ValueError("标的或日期不合法")
    label = f"com.{pwd.getpwuid(os.getuid()).pw_name}.alphanexus-next.release.{symbol}.{day}"
    directory = db.parent / "local-artifacts/score-release-jobs" / label
    registration = directory / "armed.json"
    plist = Path.home() / "Library/LaunchAgents" / (label + ".plist")
    identity = dict(order=str(order), sha256=args.sha256, script=sha(Path(__file__)))
    if args.action == "arm":
        from investment_assistant.factor_production import _active_route
        from investment_assistant.weekly_runtime import binding

        package = policy(plan, db, register=True)
        site = binding(db)
        if (
            site["root"] != str(ROOT)
            or plan["release"] != site["release"]
            or not plan["prior"]
            or plan["prior"] != _active_route(db, symbol, datetime.now(UTC))
            or plan["prior"]["model_version"] == package["model_version"]
        ):
            raise ValueError("正式运行环境、原路由或候选版本不符")
        directory.mkdir(parents=True, exist_ok=False)
        save(registration, identity | dict(armed_at=datetime.now(UTC).isoformat()))
        args = [sys.executable, "-B", Path(__file__).resolve(), "run", order, "--sha256", args.sha256]
        with plist.open("xb") as out:
            out.write(agent(label, args, ROOT))
        bootstrap(plist)
        for _ in range(50):
            if (directory / "started.json").is_file():
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("调度已登记，尚未取得启动回执")
        print(registration)
        return
    armed = json.loads(registration.read_bytes())
    if not identity.items() <= armed.items() or datetime.fromisoformat(armed["armed_at"]) >= datetime.fromisoformat(
        plan["start"]
    ):
        raise ValueError("未提前登记此发布单")
    save(directory / "started.json", dict(pid=os.getpid(), started=datetime.now(UTC).isoformat()))
    while True:
        state = step(directory, plan, datetime.now(UTC), lambda stage: perform(stage, plan, db))
        if state in TERMINAL:
            # Retire only this one-shot order. The independent journal stays available.
            argv = [sys.executable, "-B", Path(__file__).resolve(), "run", order, "--sha256", args.sha256]
            if plist.is_file() and plist.read_bytes() == agent(label, argv, ROOT):
                plist.unlink()
            return
        if state in {"waiting", "busy"}:
            time.sleep(5)


if __name__ == "__main__":
    main()
