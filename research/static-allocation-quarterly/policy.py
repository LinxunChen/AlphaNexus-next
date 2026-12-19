"""Quarter boundaries and decisions are independent of writing and market access."""

import calendar
import hashlib
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Asia/Shanghai")
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
LOCAL = ROOT / "data/local-artifacts"
HOME = LOCAL / "static-allocation-quarterly"
REFERENCE = LOCAL / "static-allocation-full/core-20261213"
SEED = "2026-12-13"
FIRST = "2026Q4"
BASE = "经验规则化base"
ACTIVE = "当前线上opt方案"
EXP = "六维均衡exp方案"
MONITOR = "重点观察"
HOLD = "维持现有配置"
REVIEW = "建议重新评估"
PENDING = "验证证据不足"


def settings_path():
    """Keep the original sealed installation on its existing, ignored settings."""
    path = HERE / "settings.json"
    if path.is_symlink():
        raise ValueError("季度配置不能是链接")
    if (HOME / "initial").exists():
        if not path.is_file():
            raise ValueError("已有季度账本，请从本机备份恢复原季度配置")
        return path
    return HERE / "settings.example.json"


def archive_text():
    path = ROOT / "data/private/quarterly-archive.json"
    if not path.is_file() or path.resolve() != path:
        raise ValueError("旧研究原文仅保存在本机，请核对本机归档")
    archive = read(path)
    for name in ("notebook", "workspace"):
        if not isinstance(archive.get(name), str) or not archive[name].strip():
            raise ValueError("本机季度归档缺少发布目标")
    return archive


def exp_name(research_period):
    return f"{research_period} {EXP}"


def now():
    return datetime.now(ZONE).isoformat(timespec="seconds")


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False, ensure_ascii=False).encode()).hexdigest()


def read(p):
    return json.loads(p.read_bytes())


def write(p, content):
    p.parent.mkdir(parents=True, exist_ok=True)
    part = p.with_suffix(p.suffix + ".part")
    part.write_text(content)
    part.replace(p)


def save(p, data):
    write(p, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False, default=str) + "\n")


def period(d):
    return f"{d.year}Q{(d.month + 2) // 3}"


def bounds(q):
    if not re.fullmatch(r"20\d\dQ[1-4]", q):
        raise ValueError("expected YYYYQn")
    m = 3 * int(q[-1])
    year = int(q[:4])
    return date(year, m - 2, 1), date(year, m, calendar.monthrange(year, m)[1])


def after(q):
    return period(bounds(q)[1] + timedelta(days=1))


def before(q):
    return period(bounds(q)[0] - timedelta(days=1))


def due(today):
    q = FIRST
    while bounds(q)[1] < today:
        yield q
        q = after(q)


def compare(a, b):
    return {key: a[key] - b[key] for key in ("net", "dd")}


def record(previous, q, frozen, metrics, reference, complete=True):
    full = complete and date.fromisoformat(frozen[:10]) < bounds(q)[0] and metrics is not None and reference is not None
    delta = compare(metrics, reference) if metrics is not None and reference is not None else None
    win = full and min(delta.values()) >= -1e-12 and max(delta.values()) > 1e-12
    streak = previous.get("streak", 0) if previous.get("quarter") == before(q) else 0
    return dict(
        quarter=q,
        full=full,
        delta=delta,
        win=win,
        streak=streak + 1 if win else 0,
        completed=previous.get("completed", 0) + int(full),
        status=("达标" if win else "未达标") if full else PENDING,
    )


def decide(current, tracks, qualified):
    if not current:
        return dict(level=PENDING, reasons=[PENDING])
    reasons = []
    for k, passed in current["configuration_checks"].items():
        if not passed:
            reasons.append("配置约束失效 " + k)
    if not current["hard_robustness_passed"]:
        reasons.append("当前线上opt方案未通过硬风险检查")
    for key, t in tracks.items():
        if t["result"]["streak"] >= 2 and t["result"]["full"] and qualified.get(key, False):
            reasons.append(exp_name(t["origin"]) + "连续两季达标，并通过本季度完整复核")
    if reasons:
        return dict(level=REVIEW, reasons=reasons)
    if not current["strong_recommendation_passed"]:
        return dict(level=MONITOR, reasons=["当前线上opt方案仍在硬风险线内，未通过更严格的主选检查"])
    if any(t["result"]["win"] for t in tracks.values()):
        return dict(level=MONITOR, reasons=["已有 exp 在完整季度优于 opt，连续验证或本季度完整复核尚未全部通过"])
    return dict(level=HOLD, reasons=["当前线上opt方案通过风险复核，暂时没有足够证据支持更换配置"])


def completed_step(folder, name, outputs, call):
    """A marker is committed last. A completed step cannot be silently overwritten."""
    marker = folder / "steps" / (name + ".json")
    if marker.exists():
        hashes = read(marker)
        if set(hashes) != set(outputs) or any(sha(folder / k) != v for k, v in hashes.items()):
            raise ValueError("阶段产物已改变 " + name)
        return
    call()
    save(marker, {k: sha(folder / k) for k in outputs})
