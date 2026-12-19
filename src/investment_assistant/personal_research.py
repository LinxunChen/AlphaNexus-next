"""在个人工作区核对模型、绑定本机调度，或独立核验备用资格。不会创建定时任务或切换量化评分模型。"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta

from . import personal_services as services
from . import research_ledger as ledger
from .artifact_store import write_json
from .personal_install import PRIMARY, SYMBOLS, write_new
from .runtime import weekly_due

HOME = PRIMARY.parent / "local-artifacts/research-cycle"


def first_dates(now):
    day = (weekly_due(now) + timedelta(days=7)).date()
    return dict(first_review=day.isoformat(), first=(day + timedelta(days=1)).isoformat())


def enable(home, automation_id, now):
    if not automation_id or not re.fullmatch(r"[\w.-]{1,128}", automation_id):
        raise ValueError("请提供本机周三任务的 --automation-id")
    binding = services.binding(PRIMARY)
    current = services.activation(PRIMARY)
    schedule = home / "schedule.json"
    expected = {"automation_id": automation_id}
    if schedule.resolve() != schedule:
        raise ValueError("拒绝链接到外部调度")
    if schedule.exists():
        if json.loads(schedule.read_bytes()) != expected:
            raise ValueError("调度身份与原登记不同，不能覆盖")
    elif current:
        raise ValueError("已登记任务的调度证据缺失")
    else:
        write_new(schedule, expected)
    if current and current["release"] == binding["release"]:
        return current
    if current:
        archive = home / "activations" / (now.strftime("%Y%m%dT%H%M%S%f") + ".json")
        write_new(archive, current)
    previous = current or dict(scope="personal", primary=str(PRIMARY), **first_dates(now))
    row = dict(
        previous,
        release=binding["release"],
        enabled_at=now.isoformat(),
        schedule_sha256=hashlib.sha256(schedule.read_bytes()).hexdigest(),
    )
    write_json(home / "enabled.json", row)
    return row


def verify():
    from check_runtime_bindings import check
    from setup_local import verify_install

    models = check(PRIMARY, all_source_methods=True)["models"]
    local = {name: row["version"] for name, row in verify_install().items()}
    if set(models) != SYMBOLS or models != local:
        raise ValueError("研究模型与当前安装不一致")
    return models


def run(args):
    if not services.installed(PRIMARY):
        raise ValueError("请在已完成 init 的个人工作区执行，托管运行库请查阅维护说明")
    if HOME.resolve() != HOME:
        raise ValueError("研究记录路径不能是链接")
    current = services.activation(PRIMARY)
    if args.action == "status":
        return dict(
            registered=bool(current),
            current=bool(current and current["release"] == services.identity()),
            first_review=current and current["first_review"],
            first=current and current["first"],
        )
    models = verify()
    if args.action in ("stage", "test"):
        return dict(models=models, scope="local_preflight", registered=bool(current), scheduled_run_verified=False)
    now = datetime.now(UTC)
    with ledger.claim(HOME):
        if args.action == "apply":
            row = enable(HOME, args.automation_id, now)
            return dict(first_review=row["first_review"], first=row["first"], scheduled_run_verified=False)
        from .personal_standby import publish

        return publish(HOME, now)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "stage", "test", "apply", "standby"))
    parser.add_argument("--automation-id", help="自己创建的周三 Codex 自动化 ID，仅用于 apply")
    args = parser.parse_args()
    if args.automation_id and args.action != "apply":
        parser.error("--automation-id 仅用于 apply")
    try:
        print(json.dumps(run(args), ensure_ascii=False, indent=2))
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, sqlite3.Error) as exc:
        detail = (
            str(exc)
            if type(exc) is ValueError
            and str(exc).startswith(
                ("请", "调度", "拒绝", "研究", "本机", "网页", "后台", "已登记", "缺少同周", "尚未启用")
            )
            else type(exc).__name__
        )
        raise SystemExit(f"本机研究检查未完成，{detail}") from None
