"""Local research orchestration. Weekly historical research and recovery share an isolated ledger."""

import argparse
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import research_delivery as delivery
from . import research_experiments as experiments
from . import research_factors, weekly_cases, weekly_runtime, weekly_watch
from . import research_ledger as l
from . import research_workflow as shared
from .artifact_jobs import job
from .artifact_store import store_root
from .factor_catalog import fingerprint
from .notification_store import state
from .score_promotion_research import checked, read, reference, write_new

ROOT = Path(__file__).resolve().parents[2]
DB = (ROOT / "data/runtime.sqlite").resolve()
HOME = DB.parent / "local-artifacts/research-cycle"


def full_receipts(result, expected, *, accepted=False):
    if (
        result["week"] != expected
        or result["review"] != "started"
        or result["delivery"] != "complete"
        or result["errors"]
    ):
        return []
    return [
        s["receipt_sha256"]
        for s in result["summaries"]
        if s.get("verified_complete") and (not accepted or s["state"] == "accepted")
    ]


def quality(db, now, *, seal=False):
    from . import research_recovery

    result = weekly_watch.inspect(db, db.parent / "codex-quality-reviews", now)
    actual = (datetime.fromisoformat(l.week(now)) - timedelta(days=1)).date().isoformat()
    receipts = full_receipts(result, actual)
    supplement = None
    if not receipts:
        supplement = research_recovery.recover(db, result, actual, now, seal=seal)
    recovered = {}
    if supplement:
        receipts = [supplement["original"]]
        for item in supplement["historical"]:
            try:
                research_recovery.current_score(db, item["asset"], item["day"], now)
                recovered[item["asset"]] = item["day"]
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
                continue
    blocked = {}
    for summary in result["summaries"]:
        if summary.get("receipt_sha256") in receipts:
            for a, status in summary.get("score_issues", {}).items():
                if status == "insufficient" and a in recovered:
                    continue
                if a in experiments.ASSETS:
                    blocked.setdefault(a, []).append("周二原分核验 " + status)
    with state(db, readonly=True) as conn:
        for case in weekly_cases.current(conn):
            if (
                case["stage"] in weekly_cases.CLOSED
                or case["severity"] not in weekly_cases.URGENT
                or case["origin"] == "research"
            ):
                continue
            for a in set(case["asset"].split(",")) & experiments.ASSETS:
                if (
                    a in recovered
                    and case["origin"] == "deep"
                    and case["asset"] == a
                    and case["target"] == recovered[a]
                    and case["evidence"].get("rule") == "current_score"
                    and case["evidence"].get("run_id") == supplement["run"]
                    and case["evidence"].get("dataset") == a + ":model"
                ):
                    continue
                blocked.setdefault(a, []).append(case["id"])
    return dict(
        expected=actual,
        verified=bool(receipts),
        observed=result["week"],
        status=result["delivery"],
        receipts=receipts,
        supplement=fingerprint(supplement) if supplement else None,
        blocked=blocked,
    )


def runtime_revision(db):
    if weekly_runtime.managed(db):
        return weekly_runtime.sha(ROOT / "release-files.json")
    from .personal_services import installed, identity
    return identity() if installed(db) else None


def plan(c, root, home, db, now, live):
    period = l.week(now)
    assets = experiments.universe(c, root, db, now)
    from . import research_panels

    revision = runtime_revision(db)
    q = quality(db, now, seal=True) if live and revision else quality(db, now)
    checks = research_factors.survey(c, db, home, now, assets)
    panels = {}
    refs = {}
    panel_errors = {}
    for a in assets:
        try:
            if (root / "data/personal/installed.json").is_file():
                from .personal_panels import refresh
                dates, refs[a] = refresh(c, home, db, now, a, assets[a])
            elif weekly_runtime.managed(db):
                dates, refs[a] = research_panels.refresh(c, home, db, now, a, assets[a])
            else:
                _, _, dates = experiments.panel(c, a, l.latest(c, "panels", a) or experiments.baseline(c), now)
            panels[a] = dates
        except (
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            ArithmeticError,
            OSError,
            sqlite3.Error,
            RuntimeError,
        ) as exc:
            panel_errors[a] = "冻结输入核对失败 " + (
                str(exc)[:160] if isinstance(exc, ValueError) else type(exc).__name__
            )
    tasks = l.items(c, "task")
    due = [key for key, t in tasks.items() if t["state"] in ("recheck", "publishable", "conflict")]
    queue = list(dict.fromkeys(tasks[k]["asset"] for k in due))
    available = [
        a
        for a in queue + sorted(set(assets) - set(queue))
        if a in panels and a not in q["blocked"] and (not live or q["verified"])
    ]
    obj = dict(
        week=period,
        assets=assets,
        guides=shared.freeze_guides(root, home),
        quality=q,
        panels=panels,
        panel_refs=refs,
        release=revision,
        panel_errors=panel_errors,
        factors=checks,
        available=available,
        due=due,
        rehearsal=not live,
        carry=[p["batch"] for p in experiments.pending(c)],
        unfinished=shared.unfinished(c),
    )
    l.event(c, "plan", period, obj, now)
    return dict(plan=fingerprint(obj), **obj)


def verify(c):
    for ref in l.items(c, "batch").values():
        path = checked(Path.cwd(), ref)
        done = read(path)
        checked(path.parent, done["registration"])
        for f in done["files"]:
            checked(path.parent, f)
    if c.execute(
        f"SELECT count(*) FROM trials WHERE {l.AUTOMATIC} GROUP BY week,asset HAVING count(*)>3"
    ).fetchone() or any(
        len(l.participants(c, p[0])) > 2
        for p in c.execute(
            "SELECT DISTINCT week FROM trials UNION SELECT json_extract(payload,'$.week') FROM latest WHERE category='participation'"
        )
    ):
        raise ValueError("台账预算不一致")


def reviewed_plan(c, home, now, current):
    key = l.week(now)
    plan = l.latest(c, "plan", key)
    run = l.latest(c, "run", key) or {}
    ref = l.latest(c, "review", key)
    if (
        not plan
        or plan["rehearsal"]
        or not run.get("live")
        or run["state"] != "complete"
        or not ref
        or not current["verified"]
        or not plan["quality"]["verified"]
        or plan["quality"]["receipts"] != current["receipts"]
        or plan["quality"].get("supplement") != current.get("supplement")
    ):
        raise ValueError("缺少同周完整研究与原周报回执")
    saved = read(checked(home, ref))
    if (
        saved["week"] != key
        or saved["plan"] != fingerprint(plan)
        or saved["quality"] != plan["quality"]
        or saved["reviewed"] != sum(map(len, plan["factors"]["focus"].values()))
    ):
        raise ValueError("审阅封存与当周计划不一致")
    return plan


def scheduled_run(home, root, now):
    """A live invocation by itself is not proof of a scheduled Codex run."""
    thread = os.getenv("CODEX_THREAD_ID")
    if not thread:
        return None
    codex = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
    try:
        schedule = read(home / "schedule.json")
        uri = (codex / "sqlite/codex.db").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as c:
            row = c.execute(
                "SELECT source_cwd,created_at FROM automation_runs WHERE thread_id=? AND automation_id=?",
                (thread, schedule["automation_id"]),
            ).fetchone()
        if not row or not row[0] or Path(row[0]).resolve() != root.resolve():
            return None
        at = datetime.fromtimestamp(row[1] / 1000, l.LOCAL)
        due = l.scheduled_at(l.week(now))
        if due - timedelta(minutes=15) <= at <= now <= due + timedelta(minutes=30):
            return dict(thread=thread, automation=schedule["automation_id"], created=at.isoformat())
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        pass
    return None


def monitor(c, now, first):
    today = now.astimezone(l.LOCAL)
    due = l.scheduled_at(first) + timedelta(minutes=30)
    alerts = {}
    while due <= today:
        key = due.date().isoformat()
        run = l.latest(c, "run", key)
        if not run:
            alerts[key] = "missing"
        elif run["state"] not in ("complete", "waiting"):
            last = datetime.fromisoformat(run["heartbeat"])
            if last + timedelta(minutes=60) < now or run["state"] == "interrupted":
                alerts[key] = "interrupted"
        elif due.day <= 7 and not l.latest(c, "month", key[:7]):
            alerts[key] = "monthly_missing"
        due = l.scheduled_at((due.date() + timedelta(days=7)).isoformat()) + timedelta(minutes=30)
    return alerts


def watch(c, home, db, now, live):
    first = read(home / "enabled.json")["first"] if live else l.week(now)
    gaps = monitor(c, now, first)
    verify(c)
    for key, reason in gaps.items():
        gap = l.latest(c, "gap", key)
        if not gap or (gap.get("resolved") and key == l.week(now)):
            l.event(c, "gap", key, dict(reason=reason, found=now.isoformat()), now)
    for key, gap in l.items(c, "gap").items():
        if key < l.week(now) and l.latest(c, "review", l.week(now)) and key in gaps:
            gaps.pop(key)
            gap = dict(gap, carried_to=l.week(now))
        if key not in gaps and not gap.get("resolved"):
            l.event(c, "gap", key, dict(gap, resolved=now.isoformat()), now)
    return dict(gaps=gaps, pending=[p["batch"] for p in experiments.pending(c)])


def resume(c, home, db, now, live, *, manual=False, batch=None):
    pending = experiments.pending(c)
    if manual:
        if not batch:
            raise ValueError("请指定要恢复的批次")
        pending = [r for r in pending if r["batch"] == batch]
    if not pending:
        return dict(remaining=[])
    q = quality(db, now) if live else None
    for reg in pending:
        if live and ((not manual and not q["verified"]) or reg["asset"] in q["blocked"]):
            continue
        if shared.blocked(c, reg, now, manual):
            continue
        if live and "identity" in reg and not experiments.matches(db, reg, now):
            shared.control(c, dict(batch=reg["batch"], state="unsupported", reason="在用模型已切换，保留原登记"), now)
            continue
        if "code" in reg and reg["code"] != experiments.evaluator():
            shared.control(
                c, dict(batch=reg["batch"], state="unsupported", reason="评价版本已变化，请恢复冻结程序"), now
            )
            continue
        shared.record_executor(c, reg, now, manual)
        retry = l.latest(c, "retry", reg["batch"])
        attempts = (retry or {}).get("attempts", 0)
        if attempts < 2:
            attempts += 1
            l.event(c, "retry", reg["batch"], dict(attempts=attempts), now)
            c.commit()
            try:
                experiments.execute(c, home, db, now, reg)
                c.commit()
                continue
            except Exception as exc:
                c.rollback()
                reason = str(exc)[:160] if isinstance(exc, ValueError) else type(exc).__name__
                l.event(c, "retry", reg["batch"], dict(attempts=attempts, reason=reason), now)
        else:
            reason = "末次执行中断，保留原登记和预算"
        if attempts >= 2:
            l.event(c, "exhausted", reg["batch"], dict(asset=reg["asset"], reason=reason), now)
            for case in reg["cases"]:
                key = case["id"]
                outcome = dict(
                    asset=reg["asset"],
                    batch=reg["batch"],
                    state="执行失败",
                    reason=reason,
                    change=case["change"],
                    hypothesis=case["hypothesis"],
                    eligible=False,
                )
                l.event(c, "trial", key, outcome, now)
                l.event(c, "lesson", "trial-" + key, dict(asset=reg["asset"], value=outcome), now)
        c.commit()
    return dict(remaining=[x["batch"] for x in experiments.pending(c)])


def screen(c, obj, now):
    plan = l.latest(c, "plan", l.week(now))
    for key, result in obj["findings"].items():
        task = l.latest(c, "task", key)
        if key not in plan["factors"]["focus"][task["kind"]] or not all(
            result.get(k) for k in ("mechanism", "overlap", "coverage", "evidence", "restart")
        ):
            raise ValueError("筛查结论不完整或超出范围")
        checked(Path.cwd(), result["evidence"])
        l.event(c, "screen", key, dict(result, week=l.week(now)), now)
        if task["kind"] != "factor":
            l.event(c, "task", key, dict(task, state="waiting_data", restart=result["restart"]), now)
    return len(obj["findings"])


def review(c, home, db, now, live, monthly=True):
    verify(c)
    delivery.reconcile(c, home, db, now, live)
    key = l.week(now)
    plan = l.latest(c, "plan", key)
    pending = experiments.pending(c)
    if not plan or any(r["asset"] in plan["available"] and not shared.blocked(c, r, now, False) for r in pending):
        raise ValueError("暂无本周计划或仍有可执行的未封存实验")
    if live:
        for trial_id, t in l.items(c, "trial").items():
            executed = l.latest(c, "executor", t["batch"]) or {}
            if (
                executed.get("actor") == "auto"
                and executed.get("week") == l.week(now)
                and t.get("receipt")
                and not shared.on_hold(c, t["batch"])
                and not l.latest(c, "closeout", trial_id)
            ):
                raise ValueError("研究未完成审图与收尾 " + trial_id)
    findings = l.items(c, "screen")
    focus = sum(plan["factors"]["focus"].values(), [])
    missing = [k for k in focus if findings.get(k, {}).get("week") != key]
    if live and plan["quality"]["verified"]:
        if missing:
            raise ValueError("未交回计划内筛查结论")
        if quality(db, now) != plan["quality"]:
            raise ValueError("本周数据质量证据发生变化，须复核计划")
    result = dict(
        plan=fingerprint(plan),
        week=key,
        deferred=[r["batch"] for r in pending],
        exhausted=l.items(c, "exhausted"),
        quality=plan["quality"],
        reviewed=len(focus) - len(missing),
        trials=l.items(c, "trial"),
        candidates=l.items(c, "candidate"),
        decisions=l.items(c, "decision"),
        waiting={
            k: t["state"] for k, t in l.items(c, "task").items() if t["state"] in ("waiting_sample", "waiting_data")
        },
    )
    path = home / "reviews" / key / (fingerprint(result) + ".json")
    write_new(path, result)
    receipt = reference(path)
    l.event(c, "review", key, receipt, now)
    return dict(review=receipt, month=delivery.monthly(c, home, now) if monthly else None)


def process(c, root, home, db, now, live, action, request, *, manual=False):
    if manual:
        if action == "plan":
            return shared.manual_plan(c, root, home, db, now, request)
        if action == "control":
            return shared.control(c, request, now)
        if action == "resume":
            return resume(c, home, db, now, live, manual=True, batch=request["batch"])
        if action not in {"prepare", "run", "freeze", "propose", "closeout", "need"}:
            raise ValueError("手工研究不能操作周调度")
    if action == "closeout":
        trial = l.latest(c, "trial", request["trial"])
        if not trial or trial["asset"] != request["asset"]:
            raise ValueError("缺少同标的实验")
        if not l.latest(c, "closeout", request["trial"]):
            reg = l.latest(c, "intake", trial["batch"])
            if not reg:
                raise ValueError("缺少批次登记")
            shared.record_executor(c, dict(reg, batch=trial["batch"]), now, manual)
        return shared.closeout(c, home, request, now)
    if action == "plan":
        return plan(c, root, home, db, now, live)
    if action == "resume":
        return resume(c, home, db, now, live)
    if action == "watch":
        return watch(c, home, db, now, live)
    if action == "review":
        return review(c, home, db, now, live)
    if action == "report":
        delivery.reconcile(c, home, db, now, live)
        return dict(month=delivery.monthly(c, home, now), decisions=l.items(c, "decision"))
    if action == "need":
        return research_factors.need(c, request["identity"], request["missing"], request["reason"], now)
    if action == "screen":
        return screen(c, request, now)
    if action == "prepare":
        return experiments.prepare(c, home, request["asset"], checked(home, request["inputs"]), now)
    if action in ("run", "freeze", "propose"):
        if live:
            current = quality(db, now)
            if (not manual and not current["verified"]) or request["asset"] in current["blocked"]:
                raise ValueError("未取得本周完整审阅回执或该标的仍受阻")
        if action == "run":
            return experiments.run(c, home, db, now, request, manual=manual, root=root)
        trial_id = request["trial"] if action == "freeze" else l.latest(c, "candidate", request["candidate"])["trial"]
        trial = l.latest(c, "trial", trial_id)
        if not trial or trial["asset"] != request["asset"]:
            raise ValueError("标的不符")
        registration = c.execute("SELECT plan FROM trials WHERE id=?", (trial_id,)).fetchone()
        if not registration:
            raise ValueError("缺少原始实验登记")
        shared.record_executor(c, json.loads(registration[0]), now, manual)
        if action == "propose" and trial.get("chart"):
            checked(home, trial["chart"])
            if request.get("chart") != trial["chart"] or not request.get("visual_review"):
                raise ValueError("交付前须核实同版图表并记录发现")
        if action == "freeze":
            if l.latest(c, "trial", request["trial"])["asset"] != request["asset"]:
                raise ValueError("标的不符")
            return delivery.freeze(c, home, db, request, now)
        candidate = request["candidate"]
        if l.latest(c, "candidate", candidate)["asset"] != request["asset"]:
            raise ValueError("标的不符")
        rid = delivery.propose(c, home, db, now, candidate, checked(home, request["evaluation"]), live)
        delivery.reconcile(c, home, db, now, live)
        return rid
    raise ValueError("未知操作")


def active(home, now):
    binding = weekly_runtime.binding(DB)
    root = Path(binding["root"])
    if weekly_runtime.managed(DB) and root.resolve() != ROOT.resolve():
        raise ValueError("正式运行版本已切换，请从项目入口重新开始")
    if not (home / "enabled.json").is_file():
        raise ValueError("尚未启用联合研究")
    from .personal_services import activation, installed
    if installed(DB):
        enabled = activation(DB)
        if not enabled or enabled["release"] != binding["release"]:
            raise ValueError("本机研究版本已变更，请重新核验后启用")
    code = experiments.evaluator()
    for name in (
        "research_cycle",
        "research_recovery",
        "score_promotion_research",
        "score_promotion_report",
        "research_ledger",
        "research_factors",
        "research_delivery",
        "research_bootstrap",
        "weekly_watch",
    ):
        code[name] = weekly_runtime.sha(ROOT / "src/investment_assistant" / (name + ".py"))
    for name, digest in code.items():
        if weekly_runtime.sha(root / "src/investment_assistant" / (name + ".py")) != digest:
            raise ValueError("评价程序与正式版本不同")
    if weekly_runtime.sha(ROOT / "config/factor-library/versions.json") != weekly_runtime.sha(
        root / "config/factor-library/versions.json"
    ):
        raise ValueError("工作区和在用因子目录不同")
    return binding


def dispatch(root, home, db, action, request, *, live=False, manual=False):
    now = datetime.now(UTC)
    key = l.week(now)
    if action == "observe":
        return dict(
            status="retired",
            collected=False,
            next_step="已取消候选采集，按当前 score-research 流程继续，正常收尾只需 review",
        )
    if action == "context":
        if not (home / "ledger.sqlite").is_file():
            return dict(state="uninitialized")
        with l.ledger(home) as c:
            return shared.summary(c, request.get("asset"))
    if action == "status":
        if not (home / "ledger.sqlite").is_file():
            return dict(state="uninitialized")
        with l.ledger(home) as c:
            return dict(
                l.status(c, now),
                exhausted=l.items(c, "exhausted"),
                gaps=l.items(c, "gap"),
                latest_review=l.latest(c, "review", key),
                month=delivery.supplement(db, now.astimezone(l.LOCAL).date().isoformat()) if live else None,
            )
    if live:
        if manual and not weekly_runtime.managed(db) and (root / "data/personal/installed.json").is_file():
            from .personal_install import verified
            for symbol in sorted(experiments.ASSETS):
                verified(symbol)
        else:
            active(home, now)
        if manual:
            shared.ensure_manual()
        elif key < read(home / "enabled.json")["first"] and action != "watch":
            raise ValueError("联合计划尚未到期")
    with l.claim(home), l.ledger(home, write=True) as c:
        if manual:
            with job(store_root(home), "research-cycle", 128 * 1024**2):
                return process(c, root, home, db, now, live, action, request, manual=True)
        previous = l.latest(c, "run", key) or {}
        if action == "plan" and previous.get("state") in ("running", "interrupted"):
            prior = l.latest(c, "plan", key)
            if (
                prior
                and prior.get("guides") == shared.freeze_guides(root, home)
                and (
                    not (revision := runtime_revision(db))
                    or (
                        prior.get("release") == revision
                        and prior.get("assets") == experiments.universe(c, root, db, now)
                        and not prior.get("panel_errors")
                        and all(l.latest(c, "panels", a) == ref for a, ref in prior.get("panel_refs", {}).items())
                    )
                )
                and (not live or quality(db, now) == prior["quality"])
            ):
                return dict(plan=fingerprint(prior), resumed=True, **prior)
        if live and action == "review" and previous.get("state") in ("complete", "waiting"):
            return dict(already_reviewed=True, review=l.latest(c, "review", key))
        if action == "plan" and previous.get("state") in ("complete", "waiting"):
            original = l.latest(c, "plan", key)
            if previous["state"] == "complete" or not quality(db, now)["verified"]:
                return dict(plan=fingerprint(original), already_reviewed=True, **original)
            previous = {}
        tracked = action in {"plan", "screen", "run", "review", "prepare", "freeze", "propose"} and previous.get(
            "state"
        ) not in ("complete", "waiting")
        if live and tracked and action != "plan" and not previous:
            raise ValueError("请先执行当周联合计划")
        if live and previous.get("state") in ("complete", "waiting") and action in ("screen", "run", "prepare"):
            raise ValueError("本周已收尾，禁止追加查找")
        if (
            live
            and action == "plan"
            and (
                key < read(home / "enabled.json")["first"]
                or now.astimezone(l.LOCAL) < l.scheduled_at(key) - timedelta(minutes=15)
            )
        ):
            raise ValueError("联合计划尚未到期")
        schedule = (
            previous.get("schedule") if previous else (scheduled_run(home, root, now) if live and tracked else None)
        )
        started = time.monotonic()

        def heartbeat(state):
            at = datetime.now(UTC)
            l.event(
                c,
                "run",
                key,
                dict(
                    state=state,
                    schedule=schedule,
                    step=action,
                    started=previous.get("started", now.isoformat()),
                    heartbeat=at.isoformat(),
                    seconds=round(time.monotonic() - started, 2),
                    live=live,
                ),
                at,
            )
            c.commit()

        if tracked:
            heartbeat("running")
        stop = threading.Event()

        def pulse():
            while not stop.wait(300):
                with l.ledger(home, write=True) as other:
                    row = l.latest(other, "run", key)
                    if not row or row["state"] != "running":
                        return
                    at = datetime.now(UTC)
                    l.event(other, "run", key, dict(row, heartbeat=at.isoformat()), at)

        if tracked:
            threading.Thread(target=pulse, daemon=True).start()
        try:
            with job(store_root(home), "research-cycle", 128 * 1024**2):
                result = process(c, root, home, db, now, live, action, request)
            if tracked:
                completed = (
                    "complete" if (l.latest(c, "plan", key) or {}).get("quality", {}).get("verified") else "waiting"
                )
                heartbeat(completed if action == "review" else "running")
            return result
        except BaseException:
            c.rollback()
            if tracked:
                heartbeat("interrupted")
            raise
        finally:
            stop.set()


def main(argv=None, *, manual=False):
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=(
            "status context plan need prepare run resume control freeze propose closeout"
            if manual
            else "status context plan screen need prepare run resume review report watch freeze propose closeout observe"
        ).split(),
    )
    parser.add_argument("--input", type=Path)
    parser.add_argument("--rehearsal", type=Path)
    args = parser.parse_args(argv)
    home = HOME if not args.rehearsal else args.rehearsal.resolve()
    if args.rehearsal and (not home.is_relative_to(HOME.parent / "autonomous-research") or home.is_relative_to(HOME)):
        raise ValueError("演练目录须位于 data/local-artifacts/autonomous-research 内")
    os.nice(15)
    workspace = DB.parent.parent if weekly_runtime.managed(DB) else ROOT
    result = dispatch(
        workspace, home, DB, args.action, read(args.input) if args.input else {}, live=not args.rehearsal, manual=manual
    )
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
