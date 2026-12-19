"""Verify the processes in one standalone checkout, without using another Mac's launch agents."""

import fcntl
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PRIMARY = ROOT / "data/runtime.sqlite"
LOCAL = PRIMARY.parent / "personal"


def installed(db):
    marker = LOCAL / "installed.json"
    if (ROOT / "release-id.json").exists() or db is None or Path(db).resolve() != PRIMARY:
        return False
    if not marker.is_file():
        if os.path.lexists(LOCAL):
            raise ValueError("个人安装标记缺失")
        return False
    if (
        marker.resolve() != marker
        or PRIMARY.resolve() != PRIMARY
        or json.loads(marker.read_bytes()).get("primary") != str(PRIMARY)
    ):
        raise ValueError("个人安装位置不符")
    return True


def identity():
    sources = [p for folder in ("src", "scripts") for p in (ROOT / folder).rglob("*.py")]
    sources += [
        ROOT / n
        for n in (
            "requirements.lock",
            "config/methods/index.json",
            "config/source-admission.json",
            "config/factor-library/versions.json",
        )
    ]
    gateway = LOCAL.parent / "private/tushare.json"
    if gateway.exists():
        sources.append(gateway)
    manifest = {}
    for path in sorted(sources):
        if path.resolve() != path:
            raise ValueError("运行文件不能是链接")
        manifest[str(path.relative_to(ROOT))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def lock_path(role):
    if role not in ("web", "worker"):
        raise ValueError("未知服务")
    return LOCAL / (role + ".session")


def announce(db, role, *, port=None):
    """Hold a kernel lock for this process. A leftover PID file is never evidence of liveness."""
    if not installed(db):
        return None
    path = lock_path(role)
    handle = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+")
    try:
        if os.fstat(handle.fileno()).st_nlink != 1:
            raise ValueError("服务记录存在其他链接")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        row = dict(
            pid=os.getpid(), database=str(PRIMARY), role=role, port=port, interpreter=sys.executable, release=identity()
        )
        handle.seek(0)
        handle.truncate()
        json.dump(row, handle)
        handle.flush()
        return handle
    except BaseException:
        handle.close()
        raise


def session(role):
    path = lock_path(role)
    if not path.is_file() or path.resolve() != path:
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW)) as handle:
        if os.fstat(handle.fileno()).st_nlink != 1:
            raise ValueError("服务记录存在其他链接")
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            row = json.load(handle)
            if row["role"] != role or row["database"] != str(PRIMARY) or row["pid"] <= 0:
                raise ValueError("服务记录与安装不符")
            os.kill(row["pid"], 0)
            return row
        return None


def binding(db):
    if not installed(db):
        raise ValueError("当前工作区尚未初始化")
    release = identity()
    for role in ("web", "worker"):
        row = session(role)
        if not row:
            raise ValueError(f"请先在同一目录启动 {role}")
        if row["release"] != release or row["interpreter"] != sys.executable:
            raise ValueError("网页、后台和当前代码版本不一致，请重启两项服务")
        if role == "web":
            port = row["port"]
            if type(port) is not int or not 0 < port <= 65535:
                raise ValueError("网页端口不符")
        else:
            from datetime import UTC, datetime
            from .worker_liveness import independent_heartbeat

            if not independent_heartbeat(PRIMARY, row["pid"], datetime.now(UTC)):
                raise ValueError("后台心跳尚未就绪")
    return dict(
        root=str(ROOT), database=str(PRIMARY), release=release, manifest=release, interpreter=sys.executable, port=port
    )


def activation(db):
    if not installed(db):
        return None
    path = PRIMARY.parent / "local-artifacts/research-cycle/enabled.json"
    if not path.exists():
        return None
    if path.resolve() != path:
        raise ValueError("研究凭证不能是链接")
    row = json.loads(path.read_bytes())
    if not isinstance(row, dict) or row.get("primary") != str(PRIMARY) or row.get("scope") != "personal":
        raise ValueError("研究启用凭证与本机不符")
    from datetime import date, timedelta

    day = date.fromisoformat(row.get("first_review", ""))
    if day.weekday() != 1 or (day + timedelta(days=1)).isoformat() != row.get("first") or not row.get("release"):
        raise ValueError("研究首周或版本不符")
    schedule = path.with_name("schedule.json")
    if schedule.resolve() != schedule or not schedule.is_file():
        raise ValueError("调度登记缺失或不属于本机")
    if hashlib.sha256(schedule.read_bytes()).hexdigest() != row.get("schedule_sha256"):
        raise ValueError("调度登记已变更")
    return row
