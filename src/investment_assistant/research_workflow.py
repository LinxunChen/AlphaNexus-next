"""Shared research context, handoff controls and immutable per-asset closeout."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from . import research_ledger as l
from .factor_catalog import fingerprint
from .score_promotion_research import checked, reference, write_new

GUIDES = (
    ".agents/skills/score-research/SKILL.md",
    ".agents/skills/score-research/references/research-procedure.md",
    "research/contracts/research-workflow.md",
    "research/contracts/score-promotion-v4.md",
    "research/contracts/score-promotion-v4.json",
    "research/contracts/research-visual-review-v1.md",
)


def snapshot(home, path):
    path = Path(path)
    ref = reference(path)
    dest = home / "frozen" / ref["sha256"] / path.name
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as f:
            f.write(path.read_bytes())
    return reference(checked(home, dict(path=str(dest.resolve()), sha256=ref["sha256"])))


def freeze_guides(root, home):
    return [snapshot(home, root / name) for name in GUIDES]


def ensure_manual():
    """Scheduled local threads must not select the manual allowance."""
    thread = os.getenv("CODEX_THREAD_ID")
    if not thread:
        return
    db = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sqlite/codex.db"
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if conn.execute("SELECT 1 FROM automation_runs WHERE thread_id=? LIMIT 1", (thread,)).fetchone():
            raise ValueError("定时任务必须走自动额度和周报检查")


def manual_plan(c, root, home, db, now, request):
    from . import research_experiments as ex

    asset = request["asset"]
    scope = request.get("authorization")
    if asset not in ex.ASSETS or not isinstance(scope, str) or not scope.strip():
        raise ValueError("请明确手工研究标的和本次授权")
    from . import research_panels, weekly_runtime

    info = ex.universe(c, root, db, now)[asset]
    refs = {}
    if (root / "data/personal/installed.json").is_file():
        from .personal_panels import refresh
        try:
            _, refs[asset] = refresh(c, home, db, now, asset, info)
        except ValueError as exc:
            if not str(exc).endswith(("尚无同版可用原分", "同版账户行情未齐", "等待本机账户与评分记录")):
                raise
            return dict(state="waiting", asset=asset, available=[], reason=str(exc),
                        next_step="在数据总览核对当日原分和账户行情，齐备后再建立研究计划")
    elif weekly_runtime.managed(db):
        _, refs[asset] = research_panels.refresh(c, home, db, now, asset, info)
    obj = dict(
        asset=asset,
        assets={asset: info},
        panel_refs=refs,
        available=[asset],
        authorization=scope,
        guides=freeze_guides(root, home),
        origin="manual",
    )
    l.event(c, "manual_plan", asset, obj, now)
    return dict(plan=fingerprint(obj), **obj)


def control(c, request, now):
    batch = request["batch"]
    state = request["state"]
    if (
        not l.latest(c, "intake", batch)
        or state not in {"allowed", "paused", "needs_user", "unsupported"}
        or not request.get("reason")
    ):
        raise ValueError("缺少原批次、状态或变更原因")
    record = dict(state=state, reason=request["reason"])
    l.event(c, "control", batch, record, now)
    return record


def on_hold(c, batch):
    state = (l.latest(c, "control", batch) or {}).get("state", "allowed")
    return state if state != "allowed" else None


def unfinished(c, asset=None):
    """Expose work requiring a human or Codex judgement after the computation finished."""
    out = {}
    for key, trial in l.items(c, "trial").items():
        if (asset and trial["asset"] != asset) or not trial.get("receipt") or l.latest(c, "closeout", key):
            continue
        batch = trial["batch"]
        intake = l.latest(c, "intake", batch) or {}
        out[key] = dict(
            asset=trial["asset"],
            batch=batch,
            state=trial["state"],
            origin=intake.get("origin", "auto"),
            authorization=intake.get("authorization"),
            hold=on_hold(c, batch),
        )
    return out


def blocked(c, reg, now, manual):
    batch = reg["batch"]
    if reason := on_hold(c, batch):
        return reason
    if not manual:
        if reg.get("origin") == "manual" and not reg.get("authorization"):
            return "needs_user"
        taken = l.participants(c, l.week(now))
        if reg["asset"] not in taken and len(taken) >= 2:
            return "weekly_limit"
    return None


def record_executor(c, reg, now, manual):
    reason = blocked(c, reg, now, manual)
    if reason:
        raise ValueError("当前不能继续 " + reason)
    if not manual and not l.participate(c, reg["asset"], now):
        raise ValueError("自动研究标的额度已满")
    l.event(
        c,
        "executor",
        reg["batch"],
        dict(origin=reg.get("origin", "auto"), actor="manual" if manual else "auto", week=l.week(now)),
        now,
    )


def chart(home, asset, key, result):
    """Show the sealed native series, preserving the dates of missing and immature observations."""
    from .score_iteration_plot import render
    from .score_validation_study import frame

    native = result.get("files", {}).get("native")
    if not native:
        return None
    panel = frame(checked(home, native)).rename_axis("date").reset_index()
    panel["date"] = panel.date.dt.strftime("%Y-%m-%d")
    output = home / "charts" / native["sha256"] / (key + ".png")
    if not output.exists():
        daily = panel[["date", "trial"]].rename(columns={"trial": "score"})
        baseline = panel[["date", "current"]].rename(columns={"current": "score"})
        outcomes = panel[["date", "excess"]].rename(columns={"date": "signal_date", "excess": "simple_excess"})
        render(output, daily, baseline, outcomes, title=f"{asset} · base = opt · exp {key}", status=result["status"])
    return reference(output)


def closeout(c, home, request, now):
    key = request["trial"]
    trial = l.latest(c, "trial", key)
    if not trial or trial["state"] == "reserved" or request.get("asset") != trial["asset"]:
        raise ValueError("须先完成同标的研究")
    if not all(request.get(k) for k in ("conclusion", "next_steps", "restart_conditions", "finding")):
        raise ValueError("缺少结论、经验、下一步或重启条件")
    if trial.get("chart"):
        checked(home, trial["chart"])
        if request.get("chart") != trial["chart"] or not request.get("visual_review"):
            raise ValueError("请实际审阅同版图表并记录发现")
    if trial.get("receipt"):
        checked(home, trial["receipt"])
    asset = trial["asset"]
    doc = dict(trial=key, asset=asset, result=trial, conclusions=request)
    path = home / "assets" / asset / fingerprint(key) / "closeout.json"
    write_new(path, doc)
    archive = dict(asset=asset, trial=key, record=reference(path))
    if l.latest(c, "closeout", key) == archive:
        return archive
    l.event(c, "closeout", key, archive, now)
    l.event(
        c,
        "lesson",
        "closeout-" + key,
        dict(asset=asset, value=dict(**archive, finding=request["finding"], restart=request["restart_conditions"])),
        now,
    )
    l.event(c, "asset_activity", asset, archive, now)
    return archive


def summary(c, asset=None):
    def select(category):
        return {k: v for k, v in l.items(c, category).items() if not asset or v.get("asset") == asset}

    intake = select("intake")
    return dict(
        latest=select("asset_activity"),
        history=select("history") if asset else list(select("history")),
        lessons=select("lesson") if asset else list(select("lesson")),
        intake=intake,
        unfinished=unfinished(c, asset),
        controls={k: v for k, v in l.items(c, "control").items() if k in intake},
        executors={k: v for k, v in l.items(c, "executor").items() if k in intake},
        candidates=select("candidate"),
        trials=select("trial"),
        closeouts=select("closeout"),
        evaluations=select("evaluation"),
    )


def asset_activity(home, asset):
    if not (home / "ledger.sqlite").is_file():
        return None
    with l.ledger(home) as c:
        return l.latest(c, "asset_activity", asset)
