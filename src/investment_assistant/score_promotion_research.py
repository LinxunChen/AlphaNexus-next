"""Version-bound daily score research. No pricing feed, live route or approval writes."""

import csv
import hashlib
import json
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from .factor_candidate import check_fields
from .market_clock import session_close_at, sessions
from .pipeline import digest
from .score_promotion_metrics import EPS, RULES, STANDARD


def reference(path):
    path = Path(path).resolve(strict=True)
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def checked(base, ref):
    path = (base / ref["path"]).resolve(strict=True)
    if reference(path)["sha256"] != ref["sha256"]:
        raise ValueError(f"冻结文件已改变：{path.name}")
    return path


def read(path):
    return json.loads(Path(path).read_text())


def write_new(path, data):
    import os
    from tempfile import NamedTemporaryFile

    from .artifact_store import write_json

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if read(path) == data:
            return
        raise ValueError(f"已冻结的记录不能覆盖：{path}")
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        write_json(tmp, data)
        os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def strategy_execution(market):
    """The execution actually implemented by strategy_replay and replay_daily."""
    if market not in ("US", "CN"):
        raise ValueError("未知策略市场")
    from .replay import target_weights

    floor, midpoint, ceiling = target_weights(np.array([0.0, 5.0, 10.0]))
    if not np.isclose(midpoint, (floor + ceiling) / 2) or midpoint != 0.75:
        raise ValueError("当前回放器不支持此仓位映射或固定75%基准")
    return {
        "market": market,
        "signal": "native_month_end_close",
        "execution": "next_native_open",
        "budget": "signal_close_nav",
        "model_weight": {"intercept": float(floor), "slope": float((ceiling - floor) / 10)},
        "benchmark_weight": 0.75,
        "one_way_fee": RULES["strategy"]["fee"],
        "cash": "native_daily_factor",
    }


def _window(plan):
    window = plan["evaluation_window"]
    start, end = (date.fromisoformat(window[key]).isoformat() for key in ("start", "end"))
    calendar = sessions(start, end, plan["market"])
    if not calendar or (start, end) != (calendar[0], calendar[-1]):
        raise ValueError("主评价窗口必须固定原生首尾交易日")
    return start, end


def _holdout_sessions(window, market):
    start, end = (pd.Period(window[k], freq="M") for k in ("start", "end"))
    months = RULES["strategy"]["min_independent_months"]
    if (
        str(start.start_time.date()) != window["start"]
        or str(end.end_time.date()) != window["end"]
        or end.ordinal - start.ordinal + 1 < months
    ):
        raise ValueError(f"独立调仓验证须登记至少 {months} 个连续完整自然月的起止日期")
    return sessions(window["start"], window["end"], market)


def _prior_calendar(rows, market, start, end):
    expected = sessions(start, end, market)
    if not expected or [r["date"] for r in rows] != expected:
        raise ValueError("旧版原生日期不完整、重复或被裁剪；缺分日须显式保留")
    scores: dict[str, float | None] = {}
    for row in rows:
        day, raw = row["date"], row["score"]
        if raw == "" or pd.isna(raw):
            scores[day] = None
            continue
        value = float(raw)
        if np.isnan(value):
            scores[day] = None
            continue
        if not np.isfinite(value) or not 0 <= value <= 10:
            raise ValueError("旧版分数超出有效范围")
        scores[day] = value
    return scores


def _prior_source(origin, proof, plan, dataset, start, end):
    source = checked(origin.parent, proof["score_source"])
    identity = read(source)
    if (
        identity.get("subject") != plan["asset"]
        or identity.get("model_version") != plan["prior_version"]
        or identity.get("model_definition_id") != plan["prior_definition_id"]
        or not all(isinstance(identity.get(k), str) and identity[k].strip() for k in ("source", "source_version"))
    ):
        raise ValueError("旧版原生来源与登记的标的、版本或模型定义不同")
    native = checked(origin.parent, proof["observations"])
    if native.samefile(dataset):
        raise ValueError("旧版对照表不能同时充当旧版原件")
    scores = _prior_calendar(_rows(dataset), plan["market"], start, end)
    expected = {}
    seen = set()
    for row in _rows(native):
        day = row["date"]
        if not start <= day <= end:
            continue
        if day in seen:
            raise ValueError("旧版原始评分日期重复")
        seen.add(day)
        if row["score"] not in ("", None) and not np.isnan(float(row["score"])):
            expected[day] = float(row["score"])
    if {day: value for day, value in scores.items() if value is not None} != expected:
        raise ValueError("旧版完整日期与可用分数必须和原始评分记录逐日一致")
    return reference(source), scores


def _forward_prefix(base, plan, registered, start, end):
    if session_close_at(end, plan["market"]) <= registered:
        if plan.get("forward_extension"):
            raise ValueError("前瞻扩展只用于预登记时尚未结束的窗口")
        return None
    extension = plan["forward_extension"]
    through = extension["through"]
    calendar = sessions(start, registered.date().isoformat(), plan["market"])
    closed = [d for d in calendar[-3:] if session_close_at(d, plan["market"]) <= registered]
    if not closed or closed[-1] != through or through >= end:
        raise ValueError("前瞻扩展须冻结登记时已收盘的原生历史前缀")
    frozen = {k: reference(checked(base, extension[k])) for k in ("algorithm", "mapped", "point_in_time")}
    for key in ("algorithm", "mapped"):
        rows = _rows(Path(frozen[key]["path"]))
        if [r["date"] for r in rows] != sessions(start, through, plan["market"]):
            raise ValueError("前瞻研究冻结的日线前缀不完整")
    pit = Path(frozen["point_in_time"]["path"])
    checked(pit.parent, read(pit)["observations"])
    return {**frozen, "through": through}


def _verify_prefix(prefix, stage, rows, pit):
    expected = _rows(Path(prefix[stage]["path"]))
    actual = [r for r in rows if r["date"] <= prefix["through"]]
    fields = ["score", "open", "close", "cash_factor"]

    def data(series):
        return pd.DataFrame(series).set_index("date")[fields].replace("", np.nan).astype(float)

    if not data(actual).equals(data(expected)):
        raise ValueError("前瞻扩展改变了已冻结的历史价格、现金或评分")

    def signals(path):
        source = read(path)
        days = {r["date"]: r for r in source["days"] if r["date"] <= prefix["through"]}
        ids = {i for r in days.values() for i in r["inputs"]}
        raw = read(checked(path.parent, source["observations"]))
        return days, {r["id"]: r for r in raw["observations"] if r["id"] in ids}

    if signals(Path(prefix["point_in_time"]["path"])) != signals(pit):
        raise ValueError("前瞻扩展改变了登记前已用因子的原值或可见时间")


def _frozen_study_sources(base, plan, registered):
    """Recheck original artifacts, including the fixed cohort and retired score path."""
    start, end = _window(plan)
    if digest(read(checked(base, plan["algorithm_definition"]))) != plan["algorithm_definition_id"]:
        raise ValueError("算法定义与预登记指纹不符")
    sources = {
        k: reference(checked(base, plan["native_sources"][k])) for k in ("point_in_time", "adjusted_prices", "cash")
    }
    forward = _forward_prefix(base, plan, registered, start, end)
    old = None
    if plan["upgrade_mode"] != "initial":
        prior = plan["prior_scores"]
        if prior["subject"] != plan["asset"] or prior["model_definition_id"] != plan["prior_definition_id"]:
            raise ValueError("预登记旧版来源身份不符")
        first, last = prior["start"], prior["end"]
        if first != start or last != (forward["through"] if forward else end):
            raise ValueError("旧版须覆盖与新版相同的登记窗口，旧版无分的日期显式留空")
        origin = checked(base, prior["provenance"])
        provenance = read(origin)
        if any(provenance.get(k) != prior[k] for k in ("subject", "model_definition_id", "start", "end")):
            raise ValueError("旧版冻结范围与来源不符")
        dataset = checked(base, prior)
        if provenance.get("daily_sha256") != prior["sha256"]:
            raise ValueError("旧版冻结来源与评分路径指纹不符")
        source, _ = _prior_source(origin, provenance, plan, dataset, first, last)
        old = {**reference(dataset), "source": source}
    if plan.get("strategy_scope") == "activate_strategy":
        window = plan["holdout"]
        if plan["upgrade_mode"] != "initial" and plan.get("prior_strategy_execution_id") != digest(
            strategy_execution(plan["market"])
        ):
            raise ValueError("当前回放器只能核验采用已支持执行合同的旧策略")
        if window["start"] <= registered.date().isoformat():
            _verify_historical_holdout(base, plan, registered)
    return {"native": sources, "prior": old, "forward": forward}


def _verify_historical_holdout(base, study, registered):
    window = study["holdout"]
    seal_path = checked(base, window["sealed_evidence"])
    receipt = read(seal_path)
    expected = {
        "subject": study["asset"],
        "model_definition_id": study["model_definition_id"],
        "start": window["start"],
        "end": window["end"],
        "strategy_execution_id": digest(strategy_execution(study["market"])),
    }
    if any(receipt.get(k) != v for k, v in expected.items()):
        raise ValueError("历史留出记录与标的、候选、执行规则或区间不符")
    seal_time = datetime.fromisoformat(receipt["sealed_at"])
    selection_time = datetime.fromisoformat(receipt["selection_started_at"])
    if not seal_time.tzinfo or not selection_time.tzinfo or not seal_time <= selection_time <= registered:
        raise ValueError("历史留出须在选版开始前已有独立封存凭据")
    if not str(window.get("independence_basis", "")).strip():
        raise ValueError("历史留出期须说明封存和选型隔离方法")
    records = [checked(seal_path.parent, receipt[k]) for k in ("seal_record", "selection_record")]
    if len({seal_path, *records}) != 3:
        raise ValueError("需独立可追溯的封存记录和选型起始记录")
    seal, selection = (read(p) for p in records)
    sealed = {**expected, "event": "holdout_sealed", "recorded_at": receipt["sealed_at"]}
    selected = {
        "event": "selection_started",
        "subject": expected["subject"],
        "model_definition_id": expected["model_definition_id"],
        "recorded_at": receipt["selection_started_at"],
        "excluded_holdout_sha256": receipt["seal_record"]["sha256"],
    }
    if any(seal.get(k) != v for k, v in sealed.items()) or any(selection.get(k) != v for k, v in selected.items()):
        raise ValueError("原始封存、选版记录须核对身份、时间及已排除的留出区间")


def register(plan_path, directory, *, trial_path=None):
    plan_path = Path(plan_path).resolve(strict=True)
    plan = read(plan_path)
    for key in (
        "asset",
        "model_version",
        "model_definition_id",
        "algorithm_definition_id",
        "purpose",
        "selection_rule",
        "stop_rule",
        "market",
    ):
        if not isinstance(plan.get(key), str) or not plan[key].strip():
            raise ValueError(f"研究预登记缺少 {key}")
    if (
        plan.get("standard_id") != STANDARD
        or plan["market"] not in ("CN", "US")
        or plan.get("asset_type") not in ("etf", "equity")
        or plan.get("upgrade_mode") not in ("initial", "algorithm", "mapping")
        or type(plan.get("candidate_budget")) is not int
        or plan["candidate_budget"] < 1
    ):
        raise ValueError("研究预登记缺少标的、研究预算或换版类型")
    mode = plan["upgrade_mode"]
    targets = {"algorithm": ("advantage", "spread"), "mapping": ("middle_error", "repair")}
    if mode != "initial" and (
        not plan.get("prior_definition_id")
        or not plan.get("prior_version")
        or plan["prior_definition_id"] == plan["model_definition_id"]
        or plan.get("target") not in targets[mode]
    ):
        raise ValueError("替换旧版须在研究前指定旧版本、定义和改进目标")
    if plan.get("target") == "repair" and not isinstance(plan.get("repair"), dict):
        raise ValueError("刻度修复须预登记缺陷、边界和目标")
    definition = read(checked(plan_path.parent, plan["model_definition"]))
    if digest(definition) != plan["model_definition_id"]:
        raise ValueError("模型定义与登记指纹不符")
    if plan.get("strategy_scope", "score_only") not in ("score_only", "activate_strategy"):
        raise ValueError("须明确是否同时启用仓位策略")
    if plan.get("strategy_scope") == "activate_strategy":
        window = plan["holdout"]
        held = _holdout_sessions(window, plan["market"])
        first, last = _window(plan)
        if first >= held[0] or last < held[-1]:
            raise ValueError("主窗口须覆盖整个策略留出期及前一期月末信号")
    out = Path(directory) / "registration.json"
    now = datetime.now(UTC)
    previous = None
    if out.exists():
        previous = read(out)
        if previous["study"] != reference(plan_path) or previous.get("trial_path") != trial_path:
            raise ValueError("此预登记目录已有其他版本")
        now = datetime.fromisoformat(previous["registered_at"])
    sources = _frozen_study_sources(plan_path.parent, plan, now)
    model = plan if not previous or previous.get("model_bound_l2") else None
    qualification = check_fields(plan["asset"], "量化评分", plan["factor_inputs"], now, model)
    if previous:
        if previous["frozen_sources"] != sources or previous["factor_qualification"] != qualification:
            raise ValueError("冻结研究来源或因子库准入与首次登记不同")
        return reference(out)
    write_new(
        out,
        {
            "standard_id": STANDARD,
            "registered_at": now.isoformat(),
            **({"trial_path": trial_path} if trial_path else {}),
            "model_bound_l2": True,
            "distribution_review": "per-trigger-v1",
            "study": reference(plan_path),
            "factor_qualification": qualification,
            "frozen_sources": sources,
        },
    )
    return reference(out)


def _study(path):
    evaluation = read(path)
    reg = read(checked(path.parent, evaluation["registration"]))
    study_path = checked(path.parent, reg["study"])
    study = read(study_path)
    if study["standard_id"] != STANDARD or reg["standard_id"] != STANDARD:
        raise ValueError("晋升规范版本不符")
    instant = datetime.fromisoformat(reg["registered_at"])
    if digest(read(checked(study_path.parent, study["model_definition"]))) != study["model_definition_id"]:
        raise ValueError("冻结模型定义已改变")
    sources = _frozen_study_sources(study_path.parent, study, instant)
    if sources != reg["frozen_sources"]:
        raise ValueError("登记的冻结行情或旧版来源身份已变化")
    start, end = _window(study)
    if evaluation["as_of"] != end or (close := session_close_at(end, study["market"])) is None or close > datetime.now(UTC):
        raise ValueError("报告截止日须为预先登记的尾日，且行情已发生")
    study = {**study, "_frozen_sources": sources, "_trial_path": reg.get("trial_path")}
    if (
        instant > datetime.now(UTC)
        or check_fields(study["asset"], "量化评分", study["factor_inputs"], instant,
                        study if reg.get("model_bound_l2") else None) != reg["factor_qualification"]
    ):
        raise ValueError("因子库预登记回执不匹配")
    return evaluation, reg, study


def _rows(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def _input(path, spec, study, *, stage):
    if (
        spec.get("subject") != study["asset"]
        or spec.get("kind") != "native"
        or spec.get("model_definition_id") != study["model_definition_id"]
    ):
        raise ValueError("正式判断需要候选同版标的自身评分与复权行情")
    dataset = checked(path.parent, spec)
    origin = checked(path.parent, spec["provenance"])
    manifest = read(origin)
    if (
        manifest.get("subject") != study["asset"]
        or manifest.get("daily_sha256") != spec["sha256"]
        or manifest.get("model_definition_id") != study["model_definition_id"]
    ):
        raise ValueError("来源证据与自身评分、模型或日线指纹不符")
    if manifest.get("algorithm_definition_id") != study["algorithm_definition_id"]:
        raise ValueError("逐日评分来源使用了未冻结的算法")
    frozen = study["_frozen_sources"]
    inputs = {k: checked(origin.parent, manifest[k]) for k in frozen["native"]}
    for key, registered in frozen["native"].items():
        if frozen["forward"]:
            manifest_data = read(inputs[key])
            definition = read(registered["path"])
            fields = ["subject", "market"]
            if key != "point_in_time":
                fields += ["kind", "currency", "source", "source_version"]
            if key == "adjusted_prices":
                fields.append("price_basis")
            if manifest_data.get("source_definition_sha256") != registered["sha256"] or any(
                not definition.get(field) or definition[field] != manifest_data.get(field) for field in fields
            ):
                raise ValueError("前瞻研究的实际取数与登记来源定义不同：" + key)
        elif reference(inputs[key]) != registered:
            raise ValueError("逐日数据使用了与预登记不同的来源：" + key)
    rows = _rows(dataset)
    start, end = _window(study)
    if [row["date"] for row in rows] != sessions(start, end, study["market"]):
        raise ValueError("自身评价日期与预登记窗口不同或被裁剪")
    if frozen["forward"]:
        _verify_prefix(frozen["forward"], stage, rows, inputs["point_in_time"])
    from .score_promotion_provenance import verify_daily_factors, verify_daily_market

    from .score_study_evidence import check_trial

    check_trial(rows, study, stage)
    verify_daily_factors(inputs["point_in_time"], rows, study, stage=stage)
    verify_daily_market(inputs["adjusted_prices"], inputs["cash"], rows, study, score_path=dataset)
    return rows


def _prior(path, plan, study):
    if study["upgrade_mode"] == "initial":
        return {}
    ref = plan["prior_scores"]
    if ref.get("model_definition_id") != study["prior_definition_id"] or ref.get("subject") != study["asset"]:
        raise ValueError("旧版共同日期比较身份不符")
    dataset = checked(path.parent, ref)
    frozen = study["_frozen_sources"]
    archive = frozen["prior"]
    prior = study["prior_scores"]
    forward = frozen["forward"]
    if forward and prior["end"] == forward["through"]:
        origin = checked(path.parent, ref["provenance"])
        proof = read(origin)
        end = study["evaluation_window"]["end"]
        if (
            proof.get("start") != prior["start"]
            or proof.get("end") != end
            or proof.get("subject") != study["asset"]
            or proof.get("model_definition_id") != study["prior_definition_id"]
            or proof.get("daily_sha256") != ref["sha256"]
            or reference(checked(origin.parent, proof["score_source"])) != archive["source"]
        ):
            raise ValueError("前版新增评分须有同一已登记来源及完整起止日期")
        _, scores = _prior_source(origin, proof, study, dataset, prior["start"], end)
        old = _prior_calendar(_rows(Path(archive["path"])), study["market"], prior["start"], prior["end"])
        if old != {d: v for d, v in scores.items() if d <= prior["end"]}:
            raise ValueError("旧版前瞻追加改写了原有日分")
        return scores
    if reference(dataset)["sha256"] != archive["sha256"]:
        raise ValueError("比较所用旧版须为预登记冻结的完整日分")
    return _prior_calendar(_rows(dataset), study["market"], prior["start"], prior["end"])


def _compare(rows, old, study, cutoff):
    from .score_promotion_metrics import evaluate_replacement

    if study["upgrade_mode"] == "initial":
        return {"status": "not_applicable", "reasons": ["首版，无旧版"]}
    result = evaluate_replacement(
        rows,
        old,
        market=study["market"],
        through=cutoff,
        mode="ranking" if study["upgrade_mode"] == "algorithm" else "mapping",
        target=study["target"],
        repair=study.get("repair"),
    )
    if "exception_review" in study:
        from .gold_treasury_consent import replacement

        return replacement(study, result)
    return result


def _detail(metric, fallback):
    status = metric["status"]
    reasons = metric.get("reasons") or []
    return {
        "status": "unverified" if status == "pending" else status,
        "detail": "；".join(reasons) if reasons else fallback,
    }


def quality_checks(metrics):
    checks = {}
    for key in ("rank", "value", "distribution"):
        item = metrics[key]
        unit = "天" if key == "distribution" else "笔"
        counts = "、".join(
            f"{item['support'][group]['days']}{unit}/{item['support'][group]['months']}个月"
            for group in ("low", "middle", "high")
        )
        detail = f"低、中、高依次为 {counts}"
        if key != "distribution":
            for field, label in (("spread", "高低收益差"), ("middle_bias", "中档偏差")):
                if field == "middle_bias" and key != "value":
                    continue
                value = item["differences"].get(field)
                if value is not None:
                    detail += f"，{label} {value * 100:.2f} 个百分点"
        checks[key] = _detail(item, detail)
    return checks


def algorithm_review(plan_path):
    from .score_promotion_metrics import evaluate_daily_promotion

    path = Path(plan_path).resolve(strict=True)
    plan, reg, study = _study(path)
    rows = _input(path, plan["native"], study, stage="algorithm")
    metrics = evaluate_daily_promotion(rows, market=study["market"], through=plan["as_of"])
    comparison = (
        _compare(rows, _prior(path, plan, study), study, plan["as_of"])
        if study["upgrade_mode"] == "algorithm"
        else None
    )
    return {
        "standard_id": STANDARD,
        "registration": plan["registration"]["sha256"],
        "source_plan": reference(path),
        "algorithm_definition_id": study["algorithm_definition_id"],
        "as_of": plan["as_of"],
        "rank": metrics["rank"],
        "upgrade": comparison,
        "passed": bool(metrics["rank"]["passed"] and (not comparison or comparison["passed"])),
    }


def strategy_replay(rows, market, old=None, holdout=None):
    """Use native month-end signals, next open, equal fees and common trading days."""
    from .frozen_inputs import ResearchInputs
    from .replay import replay_daily
    from .tracking_statistics import interval_sharpe

    frame = pd.DataFrame(rows).set_index("date").sort_index().replace("", np.nan).astype(float)
    if frame.empty or not frame.index.is_unique:
        raise ValueError("账户回测没有唯一交易日历")
    calendar = pd.Index(sessions(frame.index[0], frame.index[-1], market)).astype(str)
    if not frame.index.equals(calendar):
        raise ValueError("账户回测与真实交易日历不符")
    if old is not None:
        if not len(old):
            return {"status": "insufficient", "detail": "旧策略没有登记的逐日评分区间"}
        # Use the declared calendar, including explicit missing scores at either edge.
        frame = frame.loc[min(old) : max(old)]
        if frame.empty:
            return {"status": "insufficient", "detail": "两版没有共同的交易日"}
        prior_days = sorted(day for day in old if frame.index[0] <= day <= frame.index[-1])
        if prior_days != frame.index.tolist():
            return {"status": "insufficient", "detail": "旧策略登记区间的原生交易日历不完整，缺分日须显式保留"}
    if holdout:
        frame = frame.loc[: holdout["end"]]
        expected = _holdout_sessions(holdout, market)
        if frame.empty or frame.index[0] >= expected[0] or frame.index[-1] != expected[-1]:
            return {"status": "insufficient", "detail": "留出期缺少前一月末信号或完整交易日"}
    days = frame.index
    month = pd.to_datetime(days).to_period("M")
    changes = np.flatnonzero(month[:-1] != month[1:])
    if holdout:
        changes = changes[days[changes + 1] >= holdout["start"]]
    if not len(changes):
        return {"status": "insufficient", "detail": "尚无可执行的完整月末信号"}
    first = changes[0] + 1
    f = frame.iloc[first:]
    if len(f) < 2 or (holdout and f.index.tolist() != expected):
        return {"status": "insufficient", "detail": "所评区间缺少可完整复算的交易日"}
    if (
        not np.isfinite(f[["open", "close", "cash_factor"]]).all().all()
        or (f[["open", "close", "cash_factor"]] <= 0).any().any()
    ):
        raise ValueError("账户回测缺真实开收价或同期现金")
    scores = frame.score.iloc[changes].to_numpy()
    if not np.isfinite(scores).all():
        return {"status": "insufficient", "detail": "应调仓月末缺分，无法按登记规则完成回测"}
    execute = changes + 1 - first
    x = ResearchInputs(
        f.index.to_numpy(),
        f.open.to_numpy(),
        f.close.to_numpy(),
        f.cash_factor.to_numpy(),
        days[changes].to_numpy(),
        execute,
        np.r_[execute[1:] - 1, len(f) - 1],
        np.empty(0),
        scores,
        market,
    )
    controls = {"model": scores, "fixed75": np.full(len(scores), 5.0)}
    if old is not None:
        paired = pd.to_numeric(pd.Series([old[day] for day in days[changes]], index=days[changes]))
        missing = paired.index[paired.isna()]
        if len(missing):
            return {"status": "insufficient", "detail": "旧策略缺应执行的月末评分 " + "、".join(missing)}
        if not np.isfinite(paired).all() or not paired.between(0, 10).all():
            raise ValueError("旧版月末分数超出有效范围")
        controls["old"] = paired.to_numpy(dtype=float)
    execution = strategy_execution(market)
    # replay_daily starts from one unit of cash and accrues the first session's cash factor.
    cash_ledger = [
        {"date": day, "cash": float(value), "trades": []}
        for day, value in zip(f.index, np.cumprod(x.cash_daily_factor), strict=True)
    ]
    accounts = {}
    for name, series in controls.items():
        run = replay_daily(x, series, friction=execution["one_way_fee"])
        nav = np.r_[1.0, run.daily_nav]
        if not np.isfinite(nav).all() or np.min(nav) <= 0:
            raise ValueError("账户复算缺少有效净值")
        points = [{"date": day, "nav": float(value)} for day, value in zip(f.index, run.daily_nav, strict=True)]
        sharpe = interval_sharpe(points, cash_ledger, market=market, initial_capital=1.0)
        accounts[name] = {
            "net_return": float(nav[-1] - 1),
            "max_drawdown": float((1 - nav / np.maximum.accumulate(nav)).max()),
            "sharpe": sharpe["value"],
            "sharpe_status": sharpe["status"],
        }
    model = accounts["model"]
    cap = accounts["fixed75"]["max_drawdown"]
    gains = {}
    labels = {"model": "候选", "fixed75": "固定75%", "old": "旧策略"}
    values, failures, gaps = [], [], []
    for name, account in accounts.items():
        sharpe = account["sharpe"]
        display = f"{sharpe:.3f}" if sharpe is not None else "无法计算"
        values.append(f"{labels[name]} {display}／{account['net_return']:.2%}／{account['max_drawdown']:.2%}")
        if sharpe is None:
            gaps.append(f"{labels[name]}夏普无法计算（{account['sharpe_status']}）")
        if name != "model":
            gain = None if model["sharpe"] is None or sharpe is None else model["sharpe"] - sharpe
            gains[name] = gain
            if gain is not None and gain <= EPS:
                failures.append(f"费后夏普较{labels[name]}差 {gain:+.3f}，要求大于0")
    if model["max_drawdown"] > cap + EPS:
        failures.append(f"候选最大回撤 {model['max_drawdown']:.2%} 超过固定75%风险上限 {cap:.2%}")
    status = "insufficient" if gaps else "passed"
    detail = "费后夏普、累计净收益和最大回撤依次为 " + "，".join(values)
    diffs = [f"相对{labels[k]} {v:+.3f}" for k, v in gains.items() if v is not None]
    if diffs:
        detail += "。夏普" + "，".join(diffs)
    if holdout:
        status = "failed" if failures else "insufficient" if gaps else "passed"
        detail += "。留出期" + ("，".join(failures + gaps) or "费后夏普与固定75%回撤上限均达标")
    elif gaps:
        detail += "。" + "，".join(gaps)
    return {
        "status": status,
        "detail": detail,
        "strategy_execution_id": digest(execution),
        "first": str(f.index[0]),
        "last": str(f.index[-1]),
        "accounts": accounts,
        "sharpe_gain": gains,
        "drawdown_limit": cap,
    }


def build_report(plan_path, *, primary=None):
    from .score_promotion_metrics import evaluate_daily_promotion

    path = Path(plan_path).resolve(strict=True)
    plan, reg, study = _study(path)
    cutoff = plan["as_of"]
    rows = _input(path, plan["native"], study, stage="mapped")
    if not rows or max(r["date"] for r in rows) != cutoff:
        raise ValueError("原生回测尾日必须与报告截止日一致")
    investigation = None
    if plan.get("investigation"):
        investigation = read(checked(path.parent, plan["investigation"]))
        checked(path.parent, investigation["source"])
    if investigation and reg.get("distribution_review") == "per-trigger-v1":
        from .score_investigation import verified_review

        investigation = verified_review(investigation, study["model_definition_id"], plan["native"]["sha256"],
                                        cutoff, path.parent)
    elif investigation and "distribution_review" not in reg:
        from .score_investigation import BoundReview

        investigation = BoundReview(investigation)  # frozen pre-upgrade registrations
    metrics = evaluate_daily_promotion(rows, market=study["market"], through=cutoff, investigation=investigation)
    old = _prior(path, plan, study)
    upgrade = _compare(rows, old, study, cutoff)
    strategy = strategy_replay(rows, study["market"])
    if study["upgrade_mode"] != "initial":
        paired = strategy_replay(rows, study["market"], old)
        strategy["paired_old"] = paired
        if paired["status"] != "passed":
            strategy.update(status=paired["status"], detail=paired["detail"])
        elif strategy["status"] == "passed":
            strategy["detail"] = f"共同期 {paired['first']} 至 {paired['last']}。{paired['detail']}"
    stage = read(checked(path.parent, plan["algorithm_review"]))
    stage_plan = checked(path.parent, stage["source_plan"])
    if (
        stage != algorithm_review(stage_plan)
        or stage["registration"] != plan["registration"]["sha256"]
        or stage["as_of"] != cutoff
    ):
        raise ValueError("算法阶段身份、截止日期或复算结果不同")
    original = _input(stage_plan, read(stage_plan)["native"], study, stage="algorithm")
    a, b = (pd.DataFrame(x).set_index("date").sort_index().replace("", np.nan).astype(float) for x in (original, rows))
    if not a[["open", "close", "cash_factor"]].equals(b[["open", "close", "cash_factor"]]) or not a.score.rank().equals(
        b.score.rank()
    ):
        raise ValueError("映射改变了算法阶段的收益队列、评分顺序或并列，须回到算法阶段")
    checks = quality_checks(metrics)
    checks["upgrade"] = _detail(upgrade, "达到事前登记的旧版改进目标")
    if (
        not stage["passed"]
        and checks["rank"]["status"] == "passed"
        and checks["upgrade"]["status"] in ("passed", "not_applicable")
    ):
        raise ValueError("算法阶段仍有不合格项")
    checks["strategy"] = {"status": strategy["status"], "detail": strategy["detail"]}
    scope = study.get("strategy_scope", "score_only")
    validation = {"status": "not_applicable", "detail": "量化评分晋升，独立策略效果单列"}
    if scope == "activate_strategy":
        window = study["holdout"]
        validation = strategy_replay(rows, study["market"], old if study["upgrade_mode"] != "initial" else None, window)
        if strategy["status"] == "passed" or validation["status"] != "passed":
            checks["strategy"] = {"status": validation["status"], "detail": validation["detail"]}
    sources = {
        "native_backtest": {
            **reference(checked(path.parent, plan["native"])),
            "subject": study["asset"],
            "detail": f"{study['asset']} 自身日线 {min(r['date'] for r in rows)} 至 {cutoff}，"
            f"{metrics['mature_days']} 笔已持满一年。",
        }
    }
    for key in ("index_backtest", "live_observation"):
        source = plan["sources"][key]
        if key == "live_observation":
            from .score_study_evidence import observation
            from .score_promotion_report import DEFAULT_DB

            sources[key] = observation(path.parent, source, study, primary or DEFAULT_DB, plan["native"])
            continue
        if isinstance(source, dict):
            checked(path.parent, source)
        elif not isinstance(source, str) or not source.strip():
            raise ValueError("指数和实盘观察须分别提供证据或说明缺口")
        if isinstance(source, dict):
            source = {**source, **reference(checked(path.parent, source))}
        sources[key] = source
    return {
        **{key: study[key] for key in ("standard_id", "asset", "model_version", "model_definition_id", "upgrade_mode")},
        "as_of": cutoff,
        "report_kind": "formal_candidate",
        "source_plan": reference(path),
        "factor_qualification": reg["factor_qualification"],
        "checks": checks,
        "sources": sources,
        "research_registration": plan["registration"],
        "metrics": metrics,
        "replacement": upgrade,
        "strategy_replay": strategy,
        "strategy_scope": scope,
        "strategy_execution": strategy_execution(study["market"]),
        "strategy_execution_id": strategy.get("strategy_execution_id"),
        "prior_strategy_execution_id": study.get("prior_strategy_execution_id"),
        "strategy_validation": validation,
        "prior_version": study.get("prior_version"),
        "prior_definition_id": study.get("prior_definition_id"),
    }


def render_report(report, report_id):
    labels = {
        "passed": "通过",
        "failed": "未通过（实测失败）",
        "insufficient": "未通过（样本不足）",
        "unverified": "未通过（待核）",
        "not_applicable": "不适用",
    }

    def clean(value):
        return str(value).replace("|", "／").replace("\n", " ")

    def source(item):
        if isinstance(item, str):
            return item
        return item.get("detail") or item.get("path") or "待核"

    keys = ("rank", "value", "distribution", "strategy", "upgrade")
    checks = report["checks"]
    eligible = all(
        checks[k]["status"] == "passed" or (k == "upgrade" and checks[k]["status"] == "not_applicable") for k in keys
    )
    cells = [labels[checks[k]["status"]] + "。" + clean(checks[k]["detail"]) for k in keys]
    lines = [
        f"# {report['asset']} 量化评分晋升报告",
        "",
        f"版本 `{report['model_version']}`，截止 {report['as_of']}，规范 `{report.get('standard_id', STANDARD)}`。",
        "",
        "| 研究结论 | 序准 | 值准 | 每日分布 | 调仓回测 | 比旧版改进 |",
        "|---|---|---|---|---|---|",
        "| " + " | ".join(["可提出晋升" if eligible else "不晋升", *cells]) + " |",
        "",
    ]
    if report.get("upgrade_mode") == "timing":
        from .score_timing_research import timing_summary
        lines[0] += "（仅改特征时效）"
        lines[4] = lines[4].replace("研究结论", "相对变化")
        lines[6] = lines[6].replace("可提出晋升", "可申请同资格切换")
        lines.extend(timing_summary(report))
    for k, label in (
        ("index_backtest", "指数回测"),
        ("native_backtest", "标的自身回测"),
        ("live_observation", "实盘观察（模拟账户）"),
    ):
        lines.append(f"- {label}：{source(report['sources'][k])}")
    lines.extend(["", f"报告指纹 `{report_id}`。此研究报告不含用户的上线批准。", ""])
    return "\n".join(lines)


def archive_report(report, database, directory, *, shared=False):
    """Only the common report ledger determines eligibility and supersession."""
    from .score_promotion_report import save_report

    rid = save_report(database, report)
    folder = Path(directory) / rid if shared else Path(directory)
    write_new(folder / "report.json", report)
    output = folder / ("report.md" if shared else "REPORT.md")
    rendered = render_report(report, rid)
    if shared:
        rendered += (
            f"\n本轮 base 与 opt 相同，为 {report['prior_version']}。exp 为 {report['model_version']}。\n"
            "仅评价量化评分，策略不变。达标后须由用户批准同版报告，再执行正式发布和八项验收。\n"
        )
    if not output.exists():
        with output.open("x") as stream:
            stream.write(rendered)
    if output.read_text() != rendered:
        raise ValueError("晋升报告正文与归档版本不同")
    return rid, reference(output)
