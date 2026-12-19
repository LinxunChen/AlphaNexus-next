"""One frozen, charged registration at a time. Evaluation is always host-side."""

import json

import numpy as np
from datetime import datetime
from pathlib import Path

from . import research_ledger as l
from . import research_workflow as shared
from . import score_validation_study as study
from .factor_candidate import check_fields
from .factor_catalog import fingerprint
from .factor_production import _active_route
from .research_bootstrap import BATCH, bootstrap
from .score_promotion_research import checked, read, reference, write_new

ASSETS = {"159209", "159361", "563020", "518850", "QQQM", "BRK-B"}
FIT = {"shape", "window", "loss", "risk", "method", "sampling", "horizon", "auxiliary"}


def universe(c, root, db, now):
    if not (root / "data/personal/installed.json").is_file():
        receipt = bootstrap(c, root, now)
        if not l.latest(c, "panels", "baseline"):
            l.event(c, "panels", "baseline", receipt["panel"], now)
    assets = {}
    for a in read(root / "research/assets/index.json")["assets"]:
        asset = a["product_asset"]
        current = root / a["current"]
        info = read(current)
        profile = root / info.get("active_profile", a["profile"])
        policy = read(profile)
        lessons = current.with_name("lessons.jsonl")
        for line in lessons.read_text().splitlines():
            if line.strip():
                value = json.loads(line)
                l.event(c, "lesson", asset + "-" + fingerprint(value), dict(asset=asset, value=value), now)
        route = _active_route(db, asset, now)
        if not route:
            raise ValueError("缺少在用模型 " + asset)
        identity = {k: route[k] for k in ("model_version", "model_definition_id")}
        state = dict(
            identity=identity,
            subject=a["research_asset"],
            profile=reference(profile),
            archive=reference(current),
            lessons=reference(lessons),
            rounds=min(3, policy["default_max_rounds"]),
            manual_rounds=policy["default_max_rounds"],
            maximum=policy["maximum_factors"],
            minimum=60 if asset in ("QQQM", "BRK-B") else 36,
        )
        if ((root / "data/personal/installed.json").is_file() and
                not l.latest(c, "history", "personal-" + asset)):
            l.event(c, "history", "personal-" + asset, dict(asset=asset, value={
                "identity":identity, "scope":"personal_initialization", "previous_experiments":0}), now)
        l.event(c, "asset", asset, state, now)
        assets[asset] = state
    if set(assets) != ASSETS:
        raise ValueError("六标的索引不全")
    return assets


def panel(c, asset, ref, now):
    """Re-validate the pinned panel, active policy and timing before every execution."""
    path = checked(Path.cwd(), ref)
    spec = read(path)[asset]
    a = l.latest(c, "asset", asset)
    if (
        spec["identity"] != a["identity"]
        or spec["profile"] != a["profile"]
        or any(spec[k] != a[k] for k in ("rounds", "minimum", "maximum"))
    ):
        raise ValueError("输入与实际部署、档案或预算不一致")
    cols = spec["cols"]
    if not cols or len(set(cols)) != len(cols) or len(cols) > a["maximum"] or spec["core"] not in cols:
        raise ValueError("特征集与预算不符")
    pinned = [reference(path.with_name(asset + "-library.json")), ref, spec["profile"]]
    if spec.get("deployment"):
        checked(path.parent, spec["deployment"])
    if spec.get("library") and spec["library"] != pinned[0]:
        raise ValueError("冻结时效和用途凭证已变更")
    book = read(path.with_name(asset + "-library.json"))
    sources = book["sources"]
    if not sources and l.latest(c, "import", BATCH) and ref == baseline(c):
        sources = l.latest(c, "import", BATCH)["native_sources"].get(asset, [])
    if datetime.fromisoformat(book["at"]) > now or not sources:
        raise ValueError("未来输入或缺少来源")
    proof = book["production"]
    checked_fields = check_fields(asset, "量化评分", proof["fields"], now, spec["identity"])
    if checked_fields["fields"] != proof["fields"]:
        raise ValueError("本次量化评分用途已有变化")
    for obj in sources:
        checked(path.parent, obj)
        pinned.append(obj)
    extra = spec.get("research_columns", [])
    if (
        not isinstance(extra, list)
        or any(not isinstance(name, str) or not name for name in extra)
        or len(set(extra)) != len(extra)
        or set(extra) != set(book.get("research_features", {}))
        or set(extra) & {"date", "open", "close", "cash_factor", "score", "excess", "target", *cols}
    ):
        raise ValueError("附加研究特征与冻结定义不符")
    dates = {}
    for k in ("native", "aux"):
        if not spec[k]:
            continue
        f = study.frame(checked(path.parent, spec[k]))
        from .market_clock import timing

        market = "US" if asset in ("QQQM", "BRK-B") else "CN"
        study.validate_panel(f, market)
        if (
            str(f.index[-1].date()) > timing(now, market)["closed_session"]
            or set(cols) - set(f)
            or (set(cols) & {"open", "close", "cash_factor", "score", "excess", "target"})
        ):
            raise ValueError("特征缺失、含标签或超出已结束交易日")
        required = f if k == "aux" else f.loc[f.score.notna()]
        if extra and (set(extra) - set(f) or required.empty or not np.isfinite(required[extra].to_numpy()).all()):
            raise ValueError("附加研究特征窗口不完整")
        pinned.append(spec[k])
        dates[k] = str(f.index[-1].date())
    return spec, pinned, dates


def baseline(c):
    ref = l.latest(c, "panels", "baseline") or (l.latest(c, "import", BATCH) or {}).get("panel")
    if not ref:
        raise ValueError("等待本机首次评分与完整账户行情")
    return ref


def prepare(c, home, asset, manifest, now):
    """Register newer panels in the common format after independent source checks."""
    ref = reference(manifest)
    spec, refs, dates = panel(c, asset, ref, now)
    src = read(checked(home, l.latest(c, "panels", asset) or baseline(c)))[asset]
    if spec["subject"] != src["subject"] or bool(spec["aux"]) != bool(src["aux"]):
        raise ValueError("辅助和原生身份发生变化")
    matured = False
    for k in dates:
        old = study.frame(checked(home, src[k]))
        new = study.frame(checked(home, spec[k]))
        if not new.index[: len(old)].equals(old.index) or not new.loc[old.index, old.columns].equals(old):
            raise ValueError("历史发生变化，需单独复核")
        if k == "native" and len(new) > len(old):
            matured = len(study.m._outcomes(new)) > len(study.m._outcomes(old))
    awakened = []
    if matured:
        for key, task in l.items(c, "task").items():
            if task["asset"] == asset and task["kind"] == "experiment" and task["state"] == "waiting_sample":
                l.event(c, "task", key, dict(task, state="recheck", inputs=ref), now)
                awakened.append(key)
    l.event(c, "panels", asset, ref, now)
    return dict(asset=asset, through=dates, inputs=refs, awakened=awakened)


def evidence_key(home, spec, extra):
    # Compression, row serialization and unused columns are not new information.
    columns = sorted({"open", "close", "cash_factor", "score", *spec["cols"], *extra})
    tables = []
    for k in ("native", "aux"):
        if spec[k]:
            f = study.frame(checked(home, spec[k]))
            used = f.reindex(columns=columns).astype(float)
            tables.append(fingerprint(used.to_csv(float_format="%.17g", na_rep="NA")))
    return fingerprint([spec["identity"], tables])


def prerequisites(c, home, asset, cases, ref):
    result = {}
    for case in cases:
        if case["id"].casefold() in {"registration", "complete"}:
            raise ValueError("保留的实验编号")
        if "auxiliary" not in case["change"]:
            continue
        goal = dict(horizon=case["change"]["auxiliary"])
        for t in l.items(c, "trial").values():
            if t["asset"] != asset or t.get("change") != goal or not t.get("eligible") or t["state"] != "有效":
                continue
            done = l.latest(c, "batch", t["batch"])
            if not done:
                continue
            receipt = read(checked(home, done))
            plan = read(checked(home, receipt["registration"]))["plan"]
            if plan["inputs"] == ref and t["receipt"] in receipt["files"]:
                result[case["id"]] = dict(complete=done, receipt=t["receipt"])
                break
        else:
            raise ValueError("短期目标未在同一输入上独立通过，禁止混合学习")
    return result


def registration(c, home, request, now, *, manual=False, root=None):
    asset = request["asset"]
    plan = l.latest(c, "manual_plan", asset) if manual else l.latest(c, "plan", l.week(now))
    if not plan or asset not in plan["available"] or request["plan"] != fingerprint(plan):
        raise ValueError("缺少同周有效计划或该方向已阻断")
    a = l.latest(c, "asset", asset)
    if plan["assets"][asset] != a:
        raise ValueError("研究档案或部署变化，须重排")
    for field in ("new_information", "mechanism", "failure", "stop", "history"):
        if not request.get(field):
            raise ValueError("缺少研究依据 " + field)
    records = {**l.items(c, "history"), **l.items(c, "lesson"), **l.items(c, "trial")}
    if any(records[k]["asset"] != asset for k in request["history"]):
        raise ValueError("历史引用与标的不符")
    for key in request["history"]:
        previous = records[key]
        source = previous.get("value", previous)
        if isinstance(source, dict) and source.get("batch") and shared.on_hold(c, source["batch"]):
            raise ValueError("引用的研究仍处于暂停状态")
    ref = l.latest(c, "panels", asset) or baseline(c)
    if plan.get("panel_refs") and plan["panel_refs"].get(asset) != ref:
        raise ValueError("本轮冻结数据已改变，须重排")
    spec, refs, dates = panel(c, asset, ref, now)
    old = read(checked(home, l.latest(c, "first_panel", asset) or baseline(c)))[asset]
    cases = request["cases"]
    deps = request.get("dependencies", [])
    if not isinstance(deps, list) or any(
        not (dep := l.latest(c, "task", k)) or dep["asset"] != asset or dep["kind"] != "factor" for k in deps
    ):
        raise ValueError("必须引用同标的已登记因子需求")
    extra = {case["change"]["add"] for case in cases if "add" in case["change"]}
    if extra - set(spec.get("research_columns", ("slow", "spread", "ey800"))):
        raise ValueError("新特征缺少同版完整窗口，需先核对用途和来源")
    evidence = evidence_key(home, spec, extra)
    prior = evidence_key(home, old, extra) if spec != old else evidence
    guides = shared.freeze_guides(root or Path(__file__).resolve().parents[2], home)
    if plan.get("guides") != guides:
        raise ValueError("研究指南已更新，须重新核对计划")
    pinned = [*refs, *guides, *(shared.snapshot(home, checked(home, a[k])) for k in ("archive", "lessons"))]
    families = set()
    for case in cases:
        key, option = next(iter(case["change"].items()))
        families.add(key)
        for k in ("method", "admission"):
            if case.get(k):
                f = checked(home, case[k])
                if not f.is_relative_to(home.resolve() / "drafts") or case[k]["path"] != str(f):
                    raise ValueError("只接收本研究目录内的冻结文件")
                pinned.append(case[k])
        if key == "method":
            study.predictor(case, spec)
        if case.get("admission"):
            if not study.has_admission(case, dict(spec, asset=asset)):
                raise ValueError("候选准入回执不完整")
            goal = case.get("promotion", {})
            window = goal.get("evaluation_window", {})
            targets = {"middle_error", "repair"} if key == "calibrate" else {"advantage", "spread"}
            if (
                goal.get("target") not in targets
                or not goal.get("algorithm_definition_id")
                or (goal["target"] == "repair" and not goal.get("repair"))
                or goal.get("candidate_budget") != len(cases)
                or not window.get("start")
                or not window.get("end")
                or not window["start"] <= window["end"] <= dates["native"]
            ):
                raise ValueError("须在实验前确定换版目标、算法、候选预算和已收盘的原生窗口")
        for h in records.values():
            if h["asset"] != asset:
                continue
            same = h.get("change") == case["change"] or h.get("original", {}).get("formula") == str(option)
            if same and h.get("batch") in (BATCH, "six-score-study-20261213"):
                if prior == evidence:
                    task = l.latest(c, "task", "resume-" + h.get("original", {}).get("id", ""))
                    if not (task and task["state"] == "recheck" and case.get("admission")):
                        raise ValueError("已完成的历史公式没有新证据")
    if len(families) != 1:
        raise ValueError("一次登记限同一方向")
    family = families.pop()
    if family == "window" and any(
        abs(row[0] - case["change"]["window"]) <= 2
        for case in cases
        for row in c.execute(
            "SELECT json_extract(payload,'$.change.window') FROM latest WHERE category='trial' AND json_extract(payload,'$.asset')=? AND json_extract(payload,'$.change.window') IS NOT NULL",
            (asset,),
        )
    ):
        raise ValueError("仅微调窗口，不能重新探索")
    batch = fingerprint([l.week(now), asset, request, evidence])
    study_plan = dict(
        inputs=ref,
        evidence=pinned,
        round=1,
        target="advantage",
        selection="evaluate_all_research_only",
        rationale=request["new_information"],
        stop=request["stop"],
        cases={asset: cases},
        registration=request,
    )
    study.budget(study_plan, {asset: spec}, [])
    study_plan["prerequisites"] = prerequisites(c, home, asset, cases, ref)
    return dict(
        asset=asset,
        batch=batch,
        evidence_key=evidence,
        study=study_plan,
        cases=cases,
        family=family,
        week=l.week(now),
        identity=a["identity"],
        limits=a["manual_rounds"] if manual else a["rounds"],
        origin="manual" if manual else "auto",
        authorization=plan.get("authorization"),
        guides=guides,
        case_evidence={
            case["id"]: evidence_key(home, spec, [case["change"]["add"]]) if "add" in case["change"] else evidence
            for case in cases
        },
        code=evaluator(),
    )


def evaluator():
    return {
        n: reference(Path(__file__).with_name(n + ".py"))["sha256"]
        for n in (
            "research_experiments",
            "research_workflow",
            "research_panels",
            "score_study_evidence",
            "score_iteration_plot",
            "research_sandbox",
            "score_validation_study",
            "score_rolling",
            "score_validation",
            "score_promotion_metrics",
        )
    }


def matches(db, reg, now):
    route = _active_route(db, reg["asset"], now)
    return route and all(route.get(k) == v for k, v in reg["identity"].items())


def execute(c, home, db, now, reg):
    asset = reg["asset"]
    if not matches(db, reg, now) or reg["code"] != evaluator():
        raise ValueError("执行版本变化，不可沿用旧登记")
    base = home / "batches" / reg["batch"]
    if reg["batch"] != fingerprint([reg["week"], asset, reg["study"]["registration"], reg["evidence_key"]]):
        raise ValueError("批次指纹错误")
    spec, *_ = panel(c, asset, reg["study"]["inputs"], now)
    for obj in reg["study"]["evidence"]:
        checked(base, obj)
    plan = base / "plan.json"
    write_new(plan, reg["study"])
    out = base / "results"
    study.run(plan, out)
    for case in reg["cases"]:
        key = case["id"]
        path = out / (key + ".json")
        result = read(path)
        state = result["status"]
        t = dict(
            asset=asset,
            batch=reg["batch"],
            change=case["change"],
            state=state,
            reason=result.get("reason"),
            hypothesis=case["hypothesis"],
            receipt=reference(path),
            seal=reference(out / (key + ".seal.json")),
            restart=reg["study"]["registration"]["stop"],
            eligible=result["eligible"],
            chart=shared.chart(home, asset, key, result),
        )
        l.event(c, "trial", key, t, now)
        l.event(c, "lesson", "trial-" + key, dict(asset=asset, value=t), now)
        if state in ("数据阻塞", "证据不足"):
            deps = reg["study"]["registration"].get("dependencies", [])
            l.event(
                c,
                "task",
                "resume-" + key,
                dict(
                    asset=asset,
                    kind="experiment",
                    trial=key,
                    dependencies=deps,
                    state="waiting_data" if state == "数据阻塞" else "waiting_sample",
                    restart=t["reason"],
                ),
                now,
            )
        for history in reg["study"]["registration"]["history"]:
            source = l.latest(c, "history", history) or l.latest(c, "trial", history)
            old = l.latest(c, "task", "resume-" + history)
            if old and old["state"] == "recheck" and source and source.get("change") == case["change"]:
                l.event(c, "task", "resume-" + history, dict(old, state="closed", successor=key), now)
    l.event(c, "batch", reg["batch"], reference(out / "complete.json"), now)
    c.commit()


def run(c, home, db, now, request, *, manual=False, root=None):
    reg = registration(c, home, request, now, manual=manual, root=root)
    if not matches(db, reg, now):
        raise ValueError("在用模型已切换，请重新安排研究")
    c.commit()
    l.reserve(c, now, reg, limit=reg["limits"])
    shared.record_executor(c, reg, now, manual)
    c.commit()
    execute(c, home, db, now, reg)
    return reg["batch"]


def pending(c):
    done = {**l.items(c, "batch"), **l.items(c, "exhausted")}
    return [
        json.loads(row[1])
        for row in c.execute("SELECT DISTINCT batch,plan FROM trials ORDER BY rowid")
        if row[0] not in done
    ]
