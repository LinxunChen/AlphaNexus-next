"""Daily native one-year score evidence for score-promotion-v4. No fitting or approval."""

import hashlib
import json
from collections.abc import Mapping
from datetime import date
from math import ceil, isfinite, sqrt

import numpy as np
import pandas as pd

from .forecast_research import GROUPS, groups
from .market_clock import sessions
from .score_history_evidence import daily_distribution
from .score_promotion_report import CONTRACTS, STANDARD

RULES = json.loads((CONTRACTS / f"{STANDARD}.json").read_text())
DAYS = RULES["support"]["min_days"]
MONTHS = RULES["support"]["min_months"]
REMAINING_MONTHS = RULES["support"]["remaining_months"]
PRINCIPAL_RISKS = ("loss_frequency", "loss_burden")
METRICS = ("excess", *PRINCIPAL_RISKS, "holding_drawdown")
RISK_NAMES = {
    "loss_frequency": "亏本金比例",
    "loss_burden": "平均本金损失",
    "holding_drawdown": "持有期平均最大回撤",
    "tail_drawdown": "最深5%买点的平均最大回撤",
}
NAMES = {"low": "低", "middle": "中", "high": "高"}
EPS = 1e-12


def _day(value):
    return date.fromisoformat(str(value)).isoformat()


def _input(rows, market, through):
    if market not in ("CN", "US"):
        raise ValueError("需指定标的自身的交易市场")
    frame = pd.DataFrame(rows)
    required = ("score", "open", "close", "cash_factor")
    if frame.empty or not {"date", *required}.issubset(frame):
        raise ValueError("缺少交易日、评分、复权开收价或现金因子")
    frame = frame.set_index(frame.date.map(_day)).loc[:, list(required)]
    cutoff = _day(through) if through is not None else max(frame.index)
    frame = frame.loc[frame.index <= cutoff].sort_index()
    if frame.empty or not frame.index.is_unique:
        raise ValueError("截止日前无数据或交易日重复")
    expected = sessions(frame.index[0], cutoff, market)
    if frame.index.tolist() != expected:
        raise ValueError("逐日记录必须覆盖原生交易日历，缺分日须保留")
    for key in required:
        values = frame[key]
        if any(isinstance(x, (bool, np.bool_)) for x in values):
            raise ValueError(f"{key} 必须是数值")
        # Correctly round-trip IEEE-754 CSV decimals so adjacent scores retain their order.
        frame[key] = values.where(values.ne(""), np.nan).astype(float)
        actual = frame[key].dropna()
        if not np.isfinite(actual).all():
            raise ValueError(f"{key} 存在无穷大")
        if key == "score" and not actual.between(0, 10).all():
            raise ValueError("评分超出 0 至 10")
        if key != "score" and (actual <= 0).any():
            raise ValueError(f"{key} 必须为正")
    frame.index = pd.DatetimeIndex(frame.index)
    return frame, cutoff


def _outcomes(frame):
    """Next native open to the first close on/after the entry anniversary."""
    dates = frame.index
    exits = dates.searchsorted(dates[1:] + pd.DateOffset(years=1))
    op, cl, cash = (frame[key].to_numpy() for key in ("open", "close", "cash_factor"))
    score = frame.score.to_numpy()
    result = []
    for i in np.flatnonzero((exits < len(dates)) & ~np.isnan(score[:-1])):
        buy, sell = i + 1, exits[i]
        prices = np.r_[op[buy], cl[buy : sell + 1]]
        factors = cash[buy + 1 : sell + 1]
        if not np.isfinite(prices).all() or not np.isfinite(factors).all():
            raise ValueError(f"{dates[i].date()} 买点已成熟，缺少价格或现金路径")
        gain = prices[-1] / prices[0] - 1
        dd = (1 - prices / np.maximum.accumulate(prices)).max()
        # Both holdings enter at the open. Cash starts accruing after the entry session.
        daily_excess = prices[1:] / prices[:-1] - np.r_[1.0, factors]
        volatility = daily_excess.std(ddof=1)
        sharpe = (
            daily_excess.mean() / volatility * sqrt(RULES["strategy"]["annual_sessions"])
            if volatility > EPS
            else np.nan
        )
        result.append((dates[i], score[i], gain - (factors.prod() - 1), float(gain < 0), max(0.0, -gain), dd, sharpe))
    out = pd.DataFrame(result, columns=("date", "score", *METRICS, "holding_sharpe")).set_index("date")
    out.index = pd.DatetimeIndex(out.index)
    return out


def _bands(scores):
    return pd.Series(
        np.select(
            [scores < RULES["distribution"]["low"], scores > RULES["distribution"]["high"]],
            ["low", "high"],
            default="middle",
        ),
        index=scores.index,
    )


def _support(labels):
    support = {}
    for group in GROUPS:
        dates = labels.index[labels.eq(group)]
        n, months = len(dates), len(dates.to_period("M").unique())
        support[group] = {
            "days": n,
            "months": months,
            "missing_days": max(0, DAYS - n),
            "missing_months": max(0, MONTHS - months),
        }
    return support


def _gaps(support, prefix="", unit="笔"):
    messages = []
    for group, counts in support.items():
        missing = []
        if counts["missing_days"]:
            missing.append(f"{counts['missing_days']}{unit}")
        if counts["missing_months"]:
            missing.append(f"{counts['missing_months']}个月")
        if missing:
            messages.append(
                f"{prefix}{NAMES[group]}档{counts['days']}{unit}、{counts['months']}个月，缺{'、'.join(missing)}"
            )
    return messages


def _enough(support, *keys):
    return all(not support[k]["missing_days"] and not support[k]["missing_months"] for k in keys)


def _record(failures, gaps, pending=(), **data):
    if failures:
        status = "failed"
    elif gaps:
        status = "insufficient"
    elif pending:
        status = "pending"
    else:
        status = "passed"
    return dict(status=status, passed=status == "passed", reasons=[*failures, *gaps, *pending], **data)


def _means(frame, labels):
    result = {}
    for key in (*GROUPS, "all"):
        part = frame if key == "all" else frame[labels.eq(key)]
        result[key] = {k: float(part[k].mean()) if len(part) else None for k in METRICS}
        tail_n = ceil(len(part) * RULES["risk"]["tail_fraction"])
        result[key]["tail_n"] = tail_n
        result[key]["tail_drawdown"] = float(part.holding_drawdown.nlargest(tail_n).mean()) if tail_n else None
        # A mean of only the non-constant paths would silently select a different cohort.
        sharpes = part.holding_sharpe
        result[key]["holding_sharpe"] = float(sharpes.mean()) if len(part) and np.isfinite(sharpes).all() else None
        result[key]["undefined_sharpes"] = int(sharpes.isna().sum())
    return result


def _deltas(means):
    lo, mid, hi, all_mean = [means[k]["excess"] for k in (*GROUPS, "all")]

    def diff(a, b):
        return None if a is None or b is None else a - b

    return {
        "high": hi,
        "advantage": diff(hi, all_mean),
        "spread": diff(hi, lo),
        "middle_low": diff(mid, lo),
        "high_middle": diff(hi, mid),
        "middle_bias": diff(mid, all_mean),
    }


def _month_totals(frame, labels):
    # Preserve the original groups through every deletion, including ties.
    data = frame.assign(group=labels, month=frame.index.strftime("%Y-%m"))
    totals = data.groupby(["month", "group"]).excess.agg(["sum", "count"])
    months = sorted(set(data.month))
    grid = pd.MultiIndex.from_product([months, GROUPS], names=["month", "group"])
    a = totals.reindex(grid, fill_value=0).to_numpy().reshape(len(months), 3, 2)
    return months, a


def _remaining(totals, remove):
    kept = np.delete(totals, list(remove), axis=0)
    remaining = (kept[:, :, 1] > 0).sum(axis=0)
    sums, counts = kept.sum(axis=0).T
    vals = np.divide(sums, counts, out=np.full(3, np.nan), where=counts > 0)
    avg = sums.sum() / counts.sum() if counts.sum() else np.nan
    lo, mid, hi = vals
    return remaining, {
        "high": hi,
        "advantage": hi - avg,
        "spread": hi - lo,
        "middle_low": mid - lo,
        "high_middle": hi - mid,
    }


def _stress(frame, labels, prior=None, target=None):
    months, totals = _month_totals(frame, labels)
    previous = _month_totals(frame, prior)[1] if prior is not None else None
    selectors = ["advantage", "middle_low", "high_middle"]
    if previous is not None:
        selectors.append("gain")

    def check(indices):
        remaining, result = _remaining(totals, indices)
        if previous is not None:
            old_remaining, old = _remaining(previous, indices)
            remaining = np.minimum(remaining, old_remaining)
            result["gain"] = result[target] - old[target]
        return remaining, result

    cases: dict[tuple[int, ...], dict] = {(i,): check([i]) for i in range(len(months))}
    singles = list(cases)
    size = max(1, len(months) // 20)
    for metric in selectors:
        ordered = sorted(
            (k for k in singles if np.isfinite(cases[k][1][metric])), key=lambda k: (cases[k][1][metric], k)
        )
        if len(ordered) >= size:
            indices = tuple(sorted(k[0] for k in ordered[:size]))
            if indices not in cases:
                cases[indices] = check(indices)
    failed, unsupported = [], []
    minima: dict[str, dict] = {}
    for indices, (remaining, values) in cases.items():
        omitted = [months[i] for i in indices]
        if min(remaining) < REMAINING_MONTHS:
            unsupported.append({"removed": omitted, "remaining_months": remaining.tolist()})
            continue
        hard = ("gain",) if previous is not None else ("high", "advantage", "spread")
        for k in hard:
            value = float(values[k])
            if k not in minima or value < minima[k]["value"]:
                minima[k] = {"value": value, "removed": omitted}
            if value <= 0:
                failed.append({"metric": k, "value": value, "removed": omitted})
    return {
        "checks": len(cases),
        "supported": len(cases) - len(unsupported),
        "unsupported": unsupported,
        "failures": failed,
        "minima": minima,
    }


def _stress_reasons(stress, failures, gaps):
    if stress["failures"]:
        x = min(stress["failures"], key=lambda r: r["value"])
        metric = {"advantage": "高组相对整体", "spread": "高低组差", "high": "高组超现金收益", "gain": "新旧改善"}
        failures.append(
            f"剔除{'、'.join(x['removed'])}后{metric[x['metric']]}为{x['value'] * 100:.2f}个百分点，要求大于0"
        )
    if stress["unsupported"]:
        gaps.append(f"有{len(stress['unsupported'])}项删月后每组未满{REMAINING_MONTHS}个月")


def _risk_failures(means, against, *, reference="全体买点", metrics=RISK_NAMES):
    return [
        f"高组{RISK_NAMES[k]}为{means[k]:.2%}，超过{reference}{against[k]:.2%}"
        for k in metrics
        if means[k] > against[k] + EPS
    ]


def _quality(frame, mode):
    labels = groups(frame.score) if mode == "rank" else _bands(frame.score)
    support = _support(labels)
    means = _means(frame, labels)
    d = _deltas(means)
    failures, gaps = [], _gaps(support)
    for required, key, description in [
        (("low", "middle"), "middle_low", "中组相对低组"),
        (("middle", "high"), "high_middle", "高组相对中组"),
    ]:
        if _enough(support, *required) and d[key] <= 0:
            failures.append(f"{description}收益差{d[key] * 100:.2f}个百分点，要求大于0")
    if _enough(support, "low", "high") and d["spread"] < RULES["economics"]["spread"] - EPS:
        failures.append(f"高低组收益差{d['spread'] * 100:.2f}个百分点，要求至少2")
    if _enough(support, "high"):
        failures.extend(_risk_failures(means["high"], means["all"]))
        if mode == "rank":
            for key, label in [("high", "现金"), ("advantage", "全部买点")]:
                if d[key] <= 0:
                    failures.append(f"高组相对{label}收益差{d[key] * 100:.2f}个百分点，要求大于0")
    if (
        mode == "value"
        and _enough(support, "middle")
        and abs(d["middle_bias"]) > RULES["economics"]["middle_error"] + EPS
    ):
        failures.append(f"中档收益偏差{d['middle_bias'] * 100:+.2f}个百分点，允许范围为±3")
    extra = {}
    if mode == "rank":
        stress = _stress(frame, labels)
        _stress_reasons(stress, failures, gaps)
        extra["stress"] = stress
    return _record(failures, gaps, support=support, metrics=means, differences=d, **extra)


def _distribution_window(scores):
    points = [{"date": str(day.date()), "score": None if pd.isna(val) else float(val)} for day, val in scores.items()]
    result = daily_distribution(points)
    result["support"] = _support(_bands(scores.dropna()))
    return result


def _distribution(frame, market, cutoff, investigation):
    scores = frame.score
    full = _distribution_window(scores)
    recent = _distribution_window(scores.loc[scores.index > pd.Timestamp(cutoff) - pd.DateOffset(years=1)])
    triggers = []
    for key, window in (("full", full), ("recent", recent)):
        if window["n"] and window["peak"]["n"] / window["n"] > RULES["distribution"]["investigate_above"]:
            triggers.append(key + "_concentration")
    for group in ("low", "high"):
        if recent["support"][group]["months"] <= RULES["distribution"]["sparse_months"]:
            triggers.append("recent_" + group + "_sparse")
    if full["missing_n"]:
        triggers.append("missing_scores")
    fingerprint = hashlib.sha256(json.dumps([STANDARD, market, cutoff], separators=(",", ":")).encode())
    fingerprint.update(np.asarray(frame.index.to_numpy(dtype="datetime64[D]"), dtype="<i8").tobytes())
    fingerprint.update(np.asarray(frame, dtype="<f8").tobytes())
    evidence_id = fingerprint.hexdigest()
    from .score_investigation import BoundReview

    review = investigation or {}
    verified = (
        (isinstance(review, BoundReview) or review.get("status") == "failed")
        and review.get("evidence_id") == evidence_id
        and isinstance(review.get("resolved_triggers"), list)
        and all(isinstance(t, str) for t in review["resolved_triggers"])
        and all(isinstance(review.get(k), str) and review[k].strip() for k in ("evidence", "conclusion"))
    )
    if verified and review.get("status", "passed") not in ("passed", "failed"):
        verified = False
    open_triggers = [k for k in triggers if not verified or k not in review["resolved_triggers"]]
    failures = [review["conclusion"]] if verified and review.get("status") == "failed" else []
    pending = ["分布调查未完成：" + "、".join(open_triggers)] if open_triggers else []
    return _record(
        failures,
        _gaps(full["support"], unit="天"),
        pending,
        support=full["support"],
        full=full,
        recent=recent,
        triggers=triggers,
        unresolved_triggers=open_triggers,
        evidence_id=evidence_id,
    )


def evaluate_daily_promotion(rows, *, market, through=None, investigation=None):
    """Evaluate one native model/version. Bind external investigations to evidence_id."""
    frame, cutoff = _input(rows, market, through)
    mature = _outcomes(frame)
    return {
        "standard_id": STANDARD,
        "as_of": cutoff,
        "mature_days": len(mature),
        "rank": _quality(mature, "rank"),
        "value": _quality(mature, "value"),
        "distribution": _distribution(frame, market, cutoff, investigation),
    }


def _prior_series(prior_scores):
    if isinstance(prior_scores, Mapping):
        items = list(prior_scores.items())
    else:
        items = [(row["date"], row["score"]) for row in prior_scores]
    scores = {}
    for day, value in items:
        when = pd.Timestamp(_day(day))
        if when in scores:
            raise ValueError("旧版评分日期重复")
        if value is None or value == "" or pd.isna(value):
            scores[when] = np.nan
        else:
            if isinstance(value, (bool, np.bool_)) or not isfinite(float(value)) or not 0 <= float(value) <= 10:
                raise ValueError("旧版评分须为0到10的有限数")
            scores[when] = float(value)
    return pd.Series(scores, dtype=float)


def _preserves_order(pairs):
    ordered = pairs.sort_values(["old", "new"])
    by_old = ordered.groupby("old", sort=True)["new"]
    return bool(by_old.nunique().le(1).all() and by_old.first().diff().dropna().gt(0).all())


def _repair_check(pairs, repair):
    """A fix must cross its preregistered failure boundary on the same native days."""
    spec = repair or {}
    kind = spec.get("kind")
    if kind == "coverage":
        bands = [spec["band"]] if "band" in spec else GROUPS
        if not all(g in GROUPS for g in bands):
            raise ValueError("修复对象须为低、中或高档")
        measures = {k: _support(_bands(pairs[k])) for k in ("old", "new")}
        before, after = (_enough(measures[k], *bands) for k in ("old", "new"))
    elif kind == "band_share":
        lo, hi = spec["lower"], spec["upper"]
        if not 0 <= lo < hi <= 10:
            raise ValueError("需预登记有效的分数区间")
        if "minimum" not in spec and "maximum" not in spec:
            raise ValueError("需预登记该区间的占比目标")
        low, high = spec.get("minimum", 0), spec.get("maximum", 1)
        if not 0 <= low <= high <= 1:
            raise ValueError("区间占比目标须在0至1之间")
        inclusive = "both" if spec.get("upper_inclusive", hi == 10) else "left"
        measures = {k: float(pairs[k].between(lo, hi, inclusive=inclusive).mean()) for k in ("old", "new")}
        before, after = (low <= measures[k] <= high for k in ("old", "new"))
    elif kind == "concentration":
        maximum = spec["maximum"]
        if not 0 <= maximum <= 1:
            raise ValueError("需预登记有效集中比例")
        measures = {}
        for k in ("old", "new"):
            hist = _distribution_window(pairs[k])
            measures[k] = hist["peak"]["n"] / hist["n"]
        before, after = (measures[k] <= maximum for k in ("old", "new"))
    else:
        raise ValueError("刻度修复须预登记可计算的 coverage、band_share 或 concentration 目标")
    return {"old_new": measures, "old_met_target": bool(before), "new_met_target": bool(after)}


def evaluate_replacement(rows, prior_scores, *, market, mode, target, through=None, repair=None):
    """Compare frozen scores on common native dates, using exactly the same return labels."""
    if (mode, target) not in (
        ("ranking", "advantage"),
        ("ranking", "spread"),
        ("mapping", "middle_error"),
        ("mapping", "repair"),
    ):
        raise ValueError("必须按预登记的排序改善或刻度修复目标比较")
    frame, _ = _input(rows, market, through)
    pairs = pd.concat([frame.score.rename("new"), _prior_series(prior_scores).rename("old")], axis=1)
    pairs = pairs.dropna().sort_index()
    return _compare_pairs(_outcomes(frame), pairs, mode, target, repair)


def _compare_pairs(outcomes, pairs, mode, target, repair=None):
    """Shared arithmetic for native replacement and isolated rolling diagnostics."""
    mature = outcomes.join(pairs[["old"]], how="inner")
    scores = {"old": mature.old, "new": mature.score}
    labels = {k: (groups(s) if mode == "ranking" else _bands(s)) for k, s in scores.items()}
    support = {k: _support(series) for k, series in labels.items()}
    details = {"common_days": len(pairs), "common_mature_days": len(mature), "mode": mode, "target": target}
    failures, gaps = [], []
    if pairs.empty:
        gaps.append("两版没有共同的有效评分日")
    if mode == "ranking":
        for key, prefix in (("old", "旧版"), ("new", "新版")):
            gaps.extend(_gaps(support[key], prefix))
        means = {k: _means(mature, v) for k, v in labels.items()}
        deltas = {k: _deltas(v) for k, v in means.items()}
        details["differences"] = deltas
        for metric, required in (("advantage", ("high",)), ("spread", ("high", "low"))):
            if all(_enough(support[k], *required) for k in labels):
                gain = deltas["new"][metric] - deltas["old"][metric]
                details[metric + "_gain"] = gain
                if metric == target and gain <= RULES["economics"]["improvement"] + EPS:
                    failures.append(f"选定收益差改善{gain * 100:.2f}个百分点，要求超过0.50")
                if metric != target and gain < -EPS:
                    failures.append(f"另一项收益差下降{-gain * 100:.2f}个百分点")
        high, old_high, all_points = means["new"]["high"], means["old"]["high"], means["new"]["all"]
        details["high_group_comparison"] = {"old": old_high, "new": high, "all": all_points}
        details["drawdown_compensation_required"] = None
        if _enough(support["new"], "high"):
            failures.extend(_risk_failures(high, all_points))
        if all(_enough(support[k], "high") for k in labels):
            failures.extend(_risk_failures(high, old_high, reference="旧版高组", metrics=PRINCIPAL_RISKS))
            deeper = high["holding_drawdown"] > old_high["holding_drawdown"] + EPS
            details["drawdown_compensation_required"] = deeper
            if deeper:
                if high["excess"] <= old_high["excess"] + EPS:
                    failures.append(
                        f"高组回撤加深，一年平均超现金收益{high['excess']:.2%}须高于旧版{old_high['excess']:.2%}"
                    )
                current, prior = high["holding_sharpe"], old_high["holding_sharpe"]
                if current is None or prior is None:
                    gaps.append(
                        f"高组回撤加深，逐笔持有夏普缺值（新版{high['undefined_sharpes']}笔，旧版{old_high['undefined_sharpes']}笔）"
                    )
                elif current <= prior + EPS:
                    failures.append(f"高组回撤加深，逐笔平均持有夏普{current:.4f}须高于旧版{prior:.4f}")
        details["stress"] = _stress(mature, labels["new"], labels["old"], target)
        _stress_reasons(details["stress"], failures, gaps)
    else:
        details["order_and_ties_preserved"] = bool(len(pairs) and _preserves_order(pairs))
        if not pairs.empty and not details["order_and_ties_preserved"]:
            failures.append("共同评分日存在排序反转、拆开原并列或引入新并列")
        if target == "middle_error":
            for key, prefix in (("old", "旧版"), ("new", "新版")):
                gaps.extend(_gaps({"middle": support[key]["middle"]}, prefix))
            middle = {k: _deltas(_means(mature, v))["middle_bias"] for k, v in labels.items()}
            details["middle_bias"] = middle
            if all(_enough(support[k], "middle") for k in labels):
                gain = abs(middle["old"]) - abs(middle["new"])
                details["middle_error_reduction"] = gain
                if gain <= RULES["economics"]["improvement"] + EPS:
                    failures.append(f"中档误差缩小{gain * 100:.2f}个百分点，要求超过0.50")
        elif not pairs.empty:
            coverage = _support(_bands(pairs["new"]))
            gaps.extend(_gaps(coverage, "共同日期新版", unit="天"))
            details["repair"] = _repair_check(pairs, repair)
            if details["repair"]["old_met_target"]:
                failures.append("旧版已达到预登记目标，未证实原缺陷")
            if not details["repair"]["new_met_target"] and not gaps:
                failures.append("新版仍未修好预登记的刻度缺陷")
    return _record(failures, gaps, support=support, **details)
