"""Decision packets come only from an independent v4 recomputation. No approval writer here."""

from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from . import research_ledger as l
from . import score_promotion_report as reports
from . import score_promotion_research as v4
from . import score_validation_study as study
from . import weekly_cases
from .factor_candidate import check_fields
from .factor_catalog import fingerprint
from .factor_production import _active_route
from .market_clock import session_close_at
from .notification_store import state
from .research_experiments import evaluator


def publish_case(db, now, key, asset, version, summary, action, *, closed=False):
    with state(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = dict(
            origin="research",
            key=key,
            asset=asset,
            target=key,
            version=version,
            severity="P1",
            stage="recovered" if closed else "needs_user",
            evidence={"id": key},
            owner="持续研究",
            summary=summary,
            action=action,
            recheck="回读正式台账和原始回执",
        )
        if closed and not any(x["origin"] == "research" and x["key"] == key for x in weekly_cases.current(conn)):
            return
        weekly_cases.update(conn, row, now)


def freeze(c, home, db, request, now):
    trial = request["trial"]
    t = l.latest(c, "trial", trial)
    if not t or not t.get("eligible") or t["state"] != "有效":
        raise ValueError("未通过有限研究")
    root = home / "batches" / t["batch"]
    done = v4.read(v4.checked(root, l.latest(c, "batch", t["batch"])))
    for obj in done["files"]:
        v4.checked(root, obj)
    reg = v4.read(v4.checked(root, done["registration"]))
    for ref in reg["pinned"]:
        v4.checked(root, ref)
    result = v4.read(v4.checked(root, t["receipt"]))
    if v4.read(v4.checked(root, t["seal"])) != t["receipt"] or not result["eligible"] or result["case"]["id"] != trial:
        raise ValueError("封存实验不符")
    case = result["case"]
    if (
        t["receipt"] not in done["files"]
        or t["seal"] not in done["files"]
        or result["registration"] != done["registration"]["sha256"]
        or result["status"] != "有效"
        or case not in reg["plan"]["cases"][t["asset"]]
    ):
        raise ValueError("候选与原实验登记不一致")
    asset = t["asset"]
    spec = {**v4.read(v4.checked(root, reg["plan"]["inputs"]))[asset], "asset": asset}
    if not study.has_admission(case, spec):
        raise ValueError("缺少入选证据")
    admission = v4.read(v4.checked(root, case["admission"]))
    grant = check_fields(asset, "量化评分", admission["factor_inputs"], now, admission)
    # Fixed interventions (including calibration) do not have a daily prediction recipe.
    cols = list(spec["cols"])
    if "add" in case["change"]:
        cols.append(case["change"]["add"])
    mapping = request["columns"]
    if set(mapping) != set(cols) or sorted(mapping.values()) != sorted(q["qualification_id"] for q in grant["fields"]):
        raise ValueError("列映射必须覆盖同版全部字段")
    route = _active_route(db, asset, now)
    if not route or any(route[k] != v for k, v in spec["identity"].items()):
        raise ValueError("原模型已变化")
    definition = v4.read(v4.checked(root, admission["model_definition"]))
    path = v4.checked(root, request["study"])
    plan = v4.read(path)
    market = "US" if asset in ("QQQM", "BRK-B") else "CN"
    end = plan["evaluation_window"]["end"]
    if (
        plan.get("forward_extension")
        or end > now.date().isoformat()
        or not (close := session_close_at(end, market))
        or close > now
    ):
        raise ValueError("持续研究须选用已收盘的历史评价窗口")
    mode = "mapping" if "calibrate" in case["change"] else "algorithm"
    if (
        plan["upgrade_mode"] != mode
        or plan.get("strategy_scope", "score_only") != "score_only"
        or plan["asset"] != asset
        or plan["market"] != market
        or plan["asset_type"] != ("equity" if asset == "BRK-B" else "etf")
        or plan["prior_version"] != route["model_version"]
        or plan["prior_definition_id"] != route["model_definition_id"]
        or definition["columns"] != mapping
        or definition["evaluator"] != evaluator()
        or any(plan[k] != admission[k] for k in ("model_version", "model_definition_id", "factor_inputs"))
    ):
        raise ValueError("历史回测须绑定同一实验、列映射和部署基准")
    goal = case.get("promotion")
    if not goal or any(
        plan.get(k) != goal.get(k)
        for k in ("target", "repair", "evaluation_window", "algorithm_definition_id", "candidate_budget")
    ):
        raise ValueError("目标、算法、预算或窗口与实验前登记不符")
    trial_path = result.get("files", {}).get("native")
    if not trial_path or trial_path not in done["files"]:
        raise ValueError("缺少原生实验日线")
    key = fingerprint([asset, trial, t["receipt"]["sha256"]])
    formal = v4.register(path, home / "candidates" / key / "formal", trial_path=trial_path)
    obj = dict(
        asset=asset,
        trial=trial,
        version=admission["model_version"],
        definition=admission["model_definition_id"],
        mode=mode,
        incumbent=route,
        formal=formal,
        end=end,
        state="registered",
    )
    previous = l.latest(c, "candidate", key)
    if previous and previous != obj:
        raise ValueError("登记内容已变化")
    l.event(c, "candidate", key, obj, now)
    return key


def gate(raw, candidate, *, require_pass=True):
    if (
        raw["report_kind"] != "formal_candidate"
        or raw["standard_id"] != reports.STANDARD
        or raw["upgrade_mode"] != candidate["mode"]
        or raw.get("strategy_scope") != "score_only"
        or raw["research_registration"] != candidate["formal"]
        or raw["as_of"] != candidate["end"]
        or raw["prior_version"] != candidate["incumbent"]["model_version"]
        or raw["prior_definition_id"] != candidate["incumbent"]["model_definition_id"]
        or (raw["asset"], raw["model_version"], raw["model_definition_id"])
        != (candidate["asset"], candidate["version"], candidate["definition"])
        or (require_pass and reports._decision(raw) != "eligible")
    ):
        raise ValueError("报告与历史登记不符或 v4 五项核验未通过")


def propose(c, home, db, now, key, path, live):
    candidate = l.latest(c, "candidate", key)
    if not candidate or candidate.get("state") != "registered":
        raise ValueError("缺少同版历史回测登记")
    raw = v4.build_report(path, primary=db)
    gate(raw, candidate, require_pass=False)
    asset = raw["asset"]
    if _active_route(db, asset, now) != candidate["incumbent"]:
        raise ValueError("基准版本已变化")
    reg = v4.read(v4.checked(home, candidate["formal"]))
    plan = v4.read(v4.checked(home, reg["study"]))
    current = check_fields(asset, "量化评分", plan["factor_inputs"], now, plan)
    if current["fields"] != reg["factor_qualification"]["fields"]:
        raise ValueError("量化评分用途资格在预登记后发生变化")
    target = reports.ledger_path(db) if live else home / "mock-promotions.sqlite"
    rid, report = v4.archive_report(raw, target, home / "decisions", shared=True)
    decision = reports._decision(raw)
    issues = {k: r for k, r in raw["checks"].items() if r["status"] not in ("passed", "not_applicable")}
    result = dict(candidate=key, asset=asset, trial=candidate["trial"], report=report, decision=decision, issues=issues)
    l.event(c, "evaluation", rid, result, now)
    if decision != "eligible":
        restart = [r["detail"] for r in issues.values()]
        l.event(c, "lesson", "evaluation-" + rid, dict(asset=asset, value=dict(result, restart=restart)), now)
        return rid
    if existing := l.latest(c, "decision", rid):
        if existing["candidate"] != key or existing["report"] != report:
            raise ValueError("报告已绑定其他登记")
        return rid
    pkg = reports.candidate_package(target, rid)
    v4.write_new(home / "decisions" / rid / "request.json", dict(candidate=key, package=pkg, report=raw))
    l.event(
        c,
        "decision",
        rid,
        dict(
            asset=asset,
            candidate=key,
            version=raw["model_version"],
            definition=raw["model_definition_id"],
            report=report,
            state="pending",
        ),
        now,
    )
    c.commit()
    return rid


def reconcile(c, home, db, now, live):
    target = reports.ledger_path(db) if live else home / "mock-promotions.sqlite"
    for rid, d in l.items(c, "decision").items():
        saved = reports.get_report(target, rid)
        v4.checked(home, d["report"])
        if (
            not saved
            or saved["decision"] != "eligible"
            or saved["standard_id"] != reports.STANDARD
            or (saved["asset"], saved["model_version"], saved["model_definition_id"])
            != (d["asset"], d["version"], d["definition"])
        ):
            raise ValueError("审批对象或报告变化")
        route = _active_route(db, d["asset"], now)
        newest = reports.latest_report(target, d["asset"], d["version"], d["definition"])
        if saved["approval"]:
            d["approval"] = fingerprint(saved["approval"])
        if (
            saved["approval"]
            and route
            and route["model_definition_id"] == d["definition"]
            and route["model_version"] == d["version"]
        ):
            d["state"] = "deployed"
        elif not newest or newest["report_id"] != rid or route != l.latest(c, "candidate", d["candidate"])["incumbent"]:
            d["state"] = "superseded"
        else:
            d["state"] = "approved" if saved["approval"] else "pending"
        l.event(c, "decision", rid, d, now)
        if live:
            publish_case(
                db,
                now,
                rid,
                d["asset"],
                d["version"],
                "量化评分候选已通过 v4 历史回测与五项晋升检查。",
                "请在 Codex 核对报告 " + rid[:12] + " 并决定是否切换。",
                closed=d["state"] != "pending",
            )


def monthly(c, home, now):
    start = datetime.fromisoformat(l.week(now)).replace(tzinfo=l.LOCAL)
    month = start.strftime("%Y-%m")
    if start.day > 7:
        return None
    if old := l.latest(c, "month", month):
        v4.checked(home, old["file"])
        return old
    last = (start.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    tasks = l.items(c, "task")
    outcomes = {
        r["identity"]: value
        for r in c.execute("SELECT * FROM latest WHERE category='trial' AND strftime('%Y-%m',at,'+8 hours')=?", (last,))
        if (value := l.read(r))["state"] != "reserved"
    }
    runs = l.items(c, "run")
    results = Counter(v["state"] for v in outcomes.values())
    decisions = l.items(c, "decision")
    pending = sum(d["state"] == "pending" for d in decisions.values())
    grants = sum(t["state"] == "published" for t in tasks.values())
    msg = (
        f"研究月报 {last}，六标的复核。上月完成 {len(outcomes)} 项实验，有限研究有效 {results['有效']} 项。"
        f"截至复盘已登记备用 {grants} 项，待审批量化评分报告 {pending} 份。"
    )
    file = home / "reports" / (month + ".json")
    v4.write_new(
        file,
        dict(
            period=last,
            summary=msg,
            assets=l.items(c, "asset"),
            trials=outcomes,
            decisions=decisions,
            next_actions={k: v for k, v in tasks.items() if v["state"] != "closed"},
            operating={k: v for k, v in runs.items() if k.startswith(last)},
        ),
    )
    doc = dict(summary=msg, file=v4.reference(file), week=(start.date() + timedelta(days=6)).isoformat())
    l.event(c, "month", month, doc, now)
    return doc


def supplement(db, week):
    home = Path(db).resolve().parent / "local-artifacts/research-cycle"
    if not (home / "ledger.sqlite").exists():
        return None
    with l.ledger(home) as c:
        for obj in l.items(c, "month").values():
            if obj["week"] == week:
                return v4.read(v4.checked(home, obj["file"]))["summary"]
    return None
