"""Resumable, bounded research batches. No formal study, release or production side effects."""

import json
import os
from dataclasses import fields
from pathlib import Path
from time import perf_counter

import numpy as np
import pandas as pd

from . import score_promotion_metrics as m
from .artifact_jobs import job
from .artifact_store import store_root
from .factor_catalog import fingerprint
from .score_promotion_research import checked, reference
from .score_rolling import Recipe, blocks, cross_horizons, diagnose, rolling, targets, transfer
from .score_validation import ResearchCache, compare, phase_stats, waiting


def data(path):
    return json.loads(path.read_text())


def dump(path, obj):
    def scalar(x):
        if isinstance(x, np.generic):
            return x.item()
        raise TypeError(type(x))

    encoded = json.dumps(obj, ensure_ascii=False, indent=1, allow_nan=False, default=scalar)
    if path.exists():
        if path.read_text() != encoded:
            raise ValueError("冻结结果不可覆盖 " + str(path))
        return
    temp = path.with_suffix(".partial")
    temp.write_text(encoded)
    os.replace(temp, path)


def frame(path):
    return pd.read_csv(path, index_col="date", parse_dates=True, float_precision="round_trip")


def save(path, panel):
    if path.exists():
        pd.testing.assert_frame_equal(frame(path), panel, check_freq=False, check_dtype=False, check_exact=True)
    else:
        temp = path.with_suffix(".partial")
        panel.to_csv(temp, index_label="date", compression={"method": "gzip", "mtime": 0})
        os.replace(temp, path)


def budget(plan, inputs, previous):
    number = plan["round"]
    if plan.get("target") != "advantage" or plan.get("selection") != "evaluate_all_research_only":
        raise ValueError("研究筛选只支持登记的高组优势目标，不自动选择")
    if number != len(previous) + 1 or not 1 <= number <= 3:
        raise ValueError("轮次顺序或累计预算不符")
    if not plan.get("rationale") or not plan.get("stop") or not plan.get("cases"):
        raise ValueError("缺少新信息、停止条件或候选")
    seen = {x["id"] for r in previous for cases in r["cases"].values() for x in cases}
    expressions = {fingerprint([a, c["change"]]) for r in previous for a, seq in r["cases"].items() for c in seq}
    for a, cases in plan["cases"].items():
        if not 1 <= len(cases) <= 3 or number > inputs[a]["rounds"]:
            raise ValueError("每轮最多三个新单项，遵守标的原预算")
        for case in cases:
            change = case["change"]
            expr = fingerprint([a, change])
            if len(change) != 1 or case["id"] in seen or expr in expressions or not case.get("hypothesis"):
                raise ValueError("重复试验、多项变化或缺少假设")
            validate_change(change, inputs[a])
            if not case["id"].replace("_", "").isalnum():
                raise ValueError("非法编号")
            if "add" in change and len(inputs[a]["cols"]) >= inputs[a]["maximum"]:
                raise ValueError("超过因子数量上限")
            seen.add(case["id"])
            expressions.add(expr)


def validate_change(change, spec):
    key, option = next(iter(change.items()))
    if key == "method" and isinstance(option, str) and len(option) == 64 and bytes.fromhex(option).hex() == option:
        return
    choices = {
        "horizon": (3, 6, 24),
        "auxiliary": (3, 6),
        "sampling": ("uniform", "month_end", "regime"),
        "loss": ("huber", "rank", "pair", "direction"),
        "risk": ("loss_burden", "loss_frequency", "holding_drawdown"),
        "shape": ("hinge", "monotone", "stump"),
        "smooth": (63,),
        "pressure": ("soft", "remove"),
        "calibrate": ("earlier", "anchor"),
        "ablate": ("ppi", "funding", "drawdown"),
    }
    if key == "window" and type(option) is int and option >= spec["minimum"]:
        return
    if (
        key == "add"
        and option in spec.get("research_columns", ("slow", "spread", "ey800"))
        and option not in spec["cols"]
    ):
        return
    if key in choices and option in choices[key]:
        return
    raise ValueError("未登记或无效的实验变量")


def validate_panel(f, market):
    if (
        not f.index.is_unique
        or not f.index.is_monotonic_increasing
        or f.index.strftime("%Y-%m-%d").tolist() != m.sessions(str(f.index[0].date()), str(f.index[-1].date()), market)
    ):
        raise ValueError("数据缺失或错用交易日历")
    prices = f[["open", "close", "cash_factor"]].to_numpy()
    if not np.isfinite(prices).all() or (prices <= 0).any() or not f.score.dropna().between(0, 10).all():
        raise ValueError("无效行情、现金或量化评分")


def snapshot(plan_path, folder):
    plan = data(plan_path)
    inputs_path = checked(plan_path.parent, plan["inputs"])
    inputs = data(inputs_path)
    pinned = [reference(plan_path), reference(inputs_path)]
    previous = []
    for i in range(1, plan["round"]):
        prior = folder.parent / f"r{i}"
        done = data(prior / "complete.json")
        checked(prior, done["registration"])
        for obj in done["files"]:
            checked(prior, obj)
        previous.append(data(prior / "registration.json")["plan"])
        if previous[-1]["inputs"] != plan["inputs"]:
            raise ValueError("本批输入不一致")
        pinned.append(reference(prior / "complete.json"))
    budget(plan, inputs, previous)
    for asset, series in plan["cases"].items():
        for item in series:
            if "auxiliary" in item["change"]:
                prereq = {"horizon": item["change"]["auxiliary"]}
                rows = [
                    data(folder.parent / f"r{i}" / (c["id"] + ".json"))
                    for i, prior_plan in enumerate(previous, 1)
                    for c in prior_plan["cases"].get(asset, [])
                    if c["change"] == prereq
                ]
                if prior := plan.get("prerequisites", {}).get(item["id"]):
                    done = data(checked(folder, prior["complete"]))
                    registration = data(checked(folder, done["registration"]))
                    row = data(checked(folder, prior["receipt"]))
                    if (
                        registration["plan"]["inputs"] != plan["inputs"]
                        or row["registration"] != done["registration"]["sha256"]
                        or prior["receipt"] not in done["files"]
                        or row["case"] not in registration["plan"]["cases"].get(asset, [])
                        or row["case"]["change"] != prereq
                    ):
                        raise ValueError("资格与短期目标前置登记不一致")
                    for ref in done["files"]:
                        checked(folder, ref)
                    pinned.extend([prior["complete"], prior["receipt"]])
                    rows.append(row)
                if not any(r["status"] == "有效" and r["eligible"] for r in rows):
                    raise ValueError("短期目标未独立通过，禁止混合学习")
    for a in plan["cases"]:
        item = inputs[a]
        for case in plan["cases"][a]:
            if "method" in case["change"]:
                pinned.append(reference(checked(Path.cwd(), case["method"])))
                pinned.append(reference(Path(__file__).with_name("research_sandbox.py")))
            if case.get("admission"):
                pinned.append(reference(checked(Path.cwd(), case["admission"])))
        for key in ["native", "aux", "profile"]:
            if item[key]:
                pinned.append(reference(checked(inputs_path.parent, item[key])))
        pinned.append(reference(inputs_path.parent / f"{a}-library.json"))
    for obj in plan["evidence"]:
        pinned.append(reference(checked(plan_path.parent, obj)))
    for name in [
        "score_validation_study",
        "score_rolling",
        "score_validation",
        "score_promotion_metrics",
        "replay",
        "score_feature_review",
        "score_investigation",
        "forecast_research",
        "market_clock",
        "factor_candidate",
        "factor_catalog",
        "score_promotion_research",
        "score_history_evidence",
    ]:
        pinned.append(reference(Path(__file__).with_name(name + ".py")))
    pinned.append(reference(m.CONTRACTS / f"{m.STANDARD}.json"))
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / "registration.json").exists() and "registration" in plan:
        # A trusted background recovery may run from another immutable copy of the same release.
        saved = data(folder / "registration.json")["pinned"]
        if len(pinned) != len(saved):
            raise ValueError("恢复时冻结文件数量发生变化")
        for original, current in zip(saved, pinned, strict=True):
            if original != current and (
                original["sha256"] != current["sha256"] or Path(original["path"]).name != Path(current["path"]).name
            ):
                raise ValueError("恢复时实现或输入发生变化")
            checked(folder, original)
        pinned = saved
    dump(
        folder / "registration.json",
        dict(
            plan=plan,
            pinned=pinned,
            standard=m.STANDARD,
            policy="limited-score-research-v1",
            selection="evaluate_all_research_only",
            selected=None,
            cumulative=sum(len(v) for r in [*previous, plan] for v in r["cases"].values()),
        ),
    )
    return plan, inputs


def predictor(case, spec):
    change = case["change"]
    cols = spec["cols"]
    if "method" in change:
        from .research_sandbox import Method

        return cols, Method(checked(Path.cwd(), case["method"]).read_text(), change["method"])
    if "add" in change:
        return cols + [change["add"]], Recipe()
    if not set(change) <= {f.name for f in fields(Recipe)}:
        raise ValueError("未注册的实验类型")
    return cols, Recipe(**change)


def profile_native(f, panel, market, cache, target):
    # Respect a registered warmup. Never omit a hole inside the evaluable window.
    if not panel.index.equals(f.index):
        raise ValueError("日历不一致")
    base = f.score
    if not all(s.isna().equals(base.isna()) for _, s in panel.items()):
        raise ValueError("缺少同日预测")
    y = cache.outcomes(f)
    result = {}
    nav = []
    for k, s in panel.items():
        z = f.assign(score=s)
        t = y.assign(score=s)
        dist = m._distribution(z[["open", "close", "cash_factor", "score"]], market, str(z.index[-1].date()), None)
        row = dict(
            rank=m._quality(t, "rank"),
            value=m._quality(t, "value"),
            distribution=dist,
            phase=phase_stats(f, t, s),
            waiting=waiting(z),
        )
        if k != "current":
            row["vs_current"] = compare(y, base, s, target if k == "trial" else "advantage")
        if k == "trial":
            row["vs_control"] = compare(y, panel.control, s, target)
        try:
            row["accounts"], path = cache.portfolios(z, base, market)
        except ValueError as ex:
            if "月末缺分" not in str(ex):
                raise
            row["account_gap"] = str(ex)
        else:
            nav.append(path.add_prefix(k + "_"))
        result[k] = row
    return result, pd.concat([panel, y.excess, *nav], axis=1)


def evaluate(case, spec, x, t, native, market, cache):
    if "add" in case["change"]:
        key = case["change"]["add"]
        holes = native.loc[native.score.notna() & native[key].isna()].index
        if len(holes) or x[key].isna().any():
            return dict(
                case=case,
                status="数据阻塞",
                eligible=False,
                reason=[f"{key} 缺少 {len(holes)} 个原生信号日、{x[key].isna().sum()} 个开发日，不缩窗训练"],
                missing=[str(d.date()) for d in holes],
            ), {}
    if set(case["change"]) & {"smooth", "ablate", "calibrate", "pressure"}:
        return fixed_case(case, spec, x, t, native, market, cache)
    lag = 24 if "horizon" in case["change"] else 12
    minimum = spec["minimum"]
    preds = {"control": (spec["cols"], Recipe()), "trial": predictor(case, spec), "core": ([spec["core"]], Recipe())}
    periods = list(blocks(t, minimum, lag))
    if case["change"].get("sampling") == "month_end":
        ends = x.groupby(x.index.to_period("M")).tail(1).index
        if periods and len(t[(t.exit12 < periods[0][0]) & t.index.isin(ends)]) < minimum:
            periods = [
                (b + pd.DateOffset(months=1), e + pd.DateOffset(months=1))
                for b, e in periods
                if e + pd.DateOffset(months=1) <= t.index[-1]
            ]
    if not periods:
        return {"case": case, "status": "证据不足", "reason": "无完整验证段", "eligible": False}, {}
    rolling_panel, fits = rolling(x, t, periods, preds, minimum, lag)
    diagnostic = diagnose(t, rolling_panel, periods)
    if "risk" in case["change"]:
        key = case["change"]["risk"]
        r = diagnostic["pair"]["high_group_comparison"]
        if r["new"][key] is None or r["new"][key] >= r["old"][key] - m.EPS:
            diagnostic.update(status="无效", reason="高组登记风险未降低")
    diagnostic["fits"] = fits
    if spec["aux"]:
        panel, info = transfer(x, t, native, minimum, lag, preds)
        diagnostic["transfer"] = info
        native_eval = native
    else:
        # Keep the post-fold market tail for the last anniversary and account.
        # No shortening of hold periods and no extra selection on that tail.
        native_eval = native.loc[rolling_panel.index[0] :]
        panel, info = transfer(x, t, native_eval, minimum, lag, preds)
        diagnostic["transfer"] = info
        np.testing.assert_allclose(panel.loc[rolling_panel.index], rolling_panel, atol=1e-12, rtol=0)
    return summarize(spec, case, x, t, rolling_panel, native_eval, panel, diagnostic, market, cache, "advantage")


def summarize(spec, case, x, t, rolled, native, panel, diagnostic, market, cache, target):
    panel["current"] = native.score
    panel["date_only"] = pd.Series(np.linspace(10, 0, len(native)), index=native.index).where(native.score.notna())
    outcome, paths = profile_native(native, panel, market, cache, target)
    trial = outcome["trial"]
    pairing = trial["vs_current"]
    control = trial["vs_control"]
    metrics = t.loc[t.index.intersection(rolled.index)]
    cross = cross_horizons(metrics, rolled)
    # Time-order diagnostic, never a deployable control.
    dates = pd.Series(np.linspace(10, 0, len(metrics)), index=metrics.index)
    rolled = rolled.copy()
    rolled["date_only"] = dates
    rolled["excess"] = metrics.excess
    rolled["reference"] = x.score
    reason = []
    if diagnostic["status"] != "有效":
        reason.append(diagnostic["reason"] or "滚动验证未通过")
    if not trial["rank"]["passed"]:
        reason.extend(trial["rank"]["reasons"])
    if not pairing["passed"]:
        reason.extend(pairing["reasons"])
    if not control["passed"]:
        reason.extend(control["reasons"])
    status = diagnostic["status"]
    if target == "middle_error" and not trial["value"]["passed"]:
        reason.extend(trial["value"]["reasons"])
    if status == "有效" and reason:
        status = "无效" if "failed" in [trial["rank"]["status"], pairing["status"], control["status"]] else "证据不足"
    if "add" in case["change"] and not case.get("admission"):
        reason.append("尚未取得新增字段的量化用途资格")
    if status == "有效" and (not has_admission(case, spec) or reason):
        status = "数据阻塞"
        reason.append("尚缺同版用途、可见时间或归因回执")
    return dict(
        case=case,
        status=status,
        reason=reason,
        eligible=status == "有效",
        development=diagnostic,
        native=outcome,
        gain=diagnostic.get("gain"),
        cross=cross,
        complexity=len(spec["cols"]),
        subject=spec["subject"],
    ), dict(rolling=rolled, native=paths)


def run(plan_path, folder):
    with job(store_root(folder), "score-validation", 256 * 1024**2):
        plan, inputs = snapshot(plan_path, folder)
        if (folder / "complete.json").exists():
            done = data(folder / "complete.json")
            checked(folder, done["registration"])
            for ref in done["files"]:
                checked(folder, ref)
        cache = ResearchCache()
        files = []
        for a, cases in plan["cases"].items():
            spec = {**inputs[a], "asset": a}
            market = "US" if a in ("BRK-B", "QQQM") else "CN"
            native = frame(Path(spec["native"]["path"]))
            validate_panel(native, market)
            x = frame(Path(spec["aux"]["path"])) if spec["aux"] else native
            validate_panel(x, market)
            # Missing *reference* scores before the benchmark existed do not erase observed raw inputs.
            t = targets(x.assign(score=5.0) if spec["aux"] else x)
            for case in cases:
                name = case["id"]
                receipt = folder / f"{name}.json"
                if not (folder / f"{name}.seal.json").exists():
                    start = perf_counter()
                    result, tables = evaluate(case, spec, x, t, native, market, cache)
                    refs = {}
                    for tag, panel in tables.items():
                        out = folder / f"{name}-{tag}.csv.gz"
                        save(out, panel)
                        refs[tag] = reference(out)
                    if receipt.exists():
                        interrupted = data(receipt)
                        if any(
                            interrupted.get(k) != json.loads(json.dumps(v, default=lambda z: z.item()))
                            for k, v in result.items()
                        ):
                            raise ValueError("未完成的回执与复算不一致")
                        start = perf_counter() - interrupted["elapsed"]
                    dump(
                        receipt,
                        dict(
                            **result,
                            files=refs,
                            elapsed=interrupted["elapsed"] if receipt.exists() else perf_counter() - start,
                            registration=reference(folder / "registration.json")["sha256"],
                        ),
                    )
                    dump(folder / f"{name}.seal.json", reference(receipt))
                checked(folder, data(folder / f"{name}.seal.json"))
                files.append(reference(folder / f"{name}.seal.json"))
                res = data(receipt)
                if (
                    res.get("case", case) != case
                    or res["registration"] != reference(folder / "registration.json")["sha256"]
                ):
                    raise ValueError("恢复目录与本轮登记不匹配")
                for obj in res["files"].values():
                    files.append(reference(checked(folder, obj)))
                files.append(reference(receipt))
                print(name, res["status"], res.get("gain"), flush=True)
        dump(folder / "complete.json", dict(files=files, registration=reference(folder / "registration.json")))
        return dict(directory=str(folder), files=len(files), status="limited_research_complete", selected=None)


def has_admission(case, spec):
    """Screening cannot mint its own L2 eligibility."""
    from datetime import UTC, datetime

    from .factor_candidate import check_fields
    from .factor_catalog import fingerprint

    doc = case.get("admission")
    if not doc:
        return False
    proof = data(checked(Path.cwd(), doc))
    expected = fingerprint(dict(inputs=spec, change=case["change"]))
    definition = proof["model_definition_id"]
    if proof.get("model_definition"):
        # The formal v4 definition uses a different serialization from the limited study.
        from .pipeline import digest

        model = data(checked(Path.cwd(), proof["model_definition"]))
        if digest(model) != definition:
            raise ValueError("正式模型定义与预登记不符")
        definition = model["limited_definition_id"]
    if proof["asset"] != spec["asset"] or definition != expected:
        raise ValueError("研究输入与准入绑定不符")
    for item in ("asof_inputs", "windows", "ablation"):
        if not proof.get(item):
            return False
        evidence = data(checked(Path.cwd(), proof[item]))
        if evidence.get("model_definition_id") != proof["model_definition_id"] or evidence.get("passed") is not True:
            return False
    check_fields(proof["asset"], "量化评分", proof["factor_inputs"], datetime.now(UTC), proof)
    return True


def calibrator(y, old, minimum):
    """Single monotone anchor estimated once on earlier held-out forecasts."""
    u = old.loc[y.index]
    if u.isna().any() or u.index.to_period("M").nunique() < minimum:
        raise ValueError("校准缺早期验证预测")
    x = u.to_numpy()
    z = y.excess.to_numpy()
    slope = np.mean((x - x.mean()) * (z - z.mean())) / np.var(x)
    if not np.isfinite(slope) or slope <= 0:
        raise ValueError("无正向校准依据")
    return dict(
        center=float(x.mean()), mean=float(z.mean()), slope=float(slope), n=len(u), last_exit=str(y.exit12.max().date())
    )


def fixed_case(case, spec, x, t, native, market, cache):
    """Pre-existing single interventions. Do not refit other coefficients."""
    op, arg = next(iter(case["change"].items()))
    target = "advantage"
    params = {}
    if op == "calibrate" and arg == "earlier":
        prior = x.loc[x.score.first_valid_index() :]
        y = targets(prior)
        native_start = native.score.first_valid_index()
        earlier = y[y.exit12 < native_start]
        months = earlier.index.to_period("M").nunique()
        if months < spec["minimum"]:
            return dict(
                case=case,
                status="证据不足",
                eligible=False,
                n=len(earlier),
                reason=[f"早期未参与初训的已退出买点覆盖{months}月，少于{spec['minimum']}月"],
            ), {}
        params = calibrator(earlier, prior.score, spec["minimum"])
        params["cutoff"] = str(native_start.date())
    if op in ("smooth", "pressure") or arg == "earlier":
        # Validate transformations against the deployed signal on native days.
        x = native
        t = targets(native)
        start = t.index[0].to_period("M") + 1
        periods = []
        while start + 12 <= t.index[-1].to_period("M"):
            periods.append((start.start_time, (start + 12).start_time))
            start += 12
        # These interventions use the native asset, regardless of the experiment name.
        spec = {**spec, "subject": spec["asset"]}
    else:
        periods = list(blocks(t, spec["minimum"]))
    if not periods:
        return dict(status="证据不足", reason="完整段不足", eligible=False), {}
    if op == "calibrate":
        target = "middle_error"
        if not params:
            until = min(native.score.first_valid_index(), periods[0][0])
            params = calibrator(t[t.exit12 < until], x.score, spec["minimum"])
            params["cutoff"] = str(until.date())

    def compute(z):
        old = z.score
        if op == "ablate":
            trial = old - {"drawdown": 0.5, "funding": 0.25, "ppi": 0.25}[arg] * (z[arg] - 5)
        elif op == "smooth":
            trial = 0.5 * (old + old.ewm(span=arg, adjust=False).mean())
        elif op == "calibrate":
            trial = 5 + 5 * np.tanh((old - params["center"]) * params["slope"] / 0.10)
        else:
            trial = (
                z["without_stress"]
                if arg == "remove"
                else 5 + 5 * np.tanh(np.arctanh(z["without_stress"] / 5 - 1) - 2 * np.tanh(z["stress_gap"] / 0.05))
            )
        core = z[spec["core"]]
        # Raw inputs like a log drawdown are not on a 0–10 scale.
        if spec["core"] == "DD252":
            core = 5 + 5 * np.tanh((core - 0.03) / 0.10)
        return pd.DataFrame(dict(control=old, trial=trial, core=core)).where(old.notna())

    all_scores = compute(x)
    rolled = all_scores.loc[(x.index >= periods[0][0]) & (x.index < periods[-1][1])]
    diag = diagnose(t, rolled, periods, target)
    diag["parameters"] = params
    return summarize(spec, case, x, t, rolled, native, compute(native), diag, market, cache, target)
