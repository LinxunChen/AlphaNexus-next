"""Attribute the shape of a frozen US score path to its dated model inputs."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import brkb_calibrated_model as brk
from . import fixed_score_shape, fixed_score_warp, qqqm_calibrated_model
from . import qqqm_rd_model as rd
from .pipeline import digest

REVIEWED = Path(__file__).resolve().parents[2] / "research/tiingo-score-quality/reviewed-distributions.json"


def _qqqm_drivers(clock, bars, model):
    prices = bars.adj_close
    grid = prices.index
    obs = pd.DataFrame(model["DGS2"]["observations"]).dropna(subset=["value"])
    effective = grid.searchsorted(pd.to_datetime(obs.date), side="right") + (2 if clock == "rate_extra1" else 1)
    # As-of lookup by effective session, carrying at most the approved 5
    # sessions. Keep both endpoints of each 63-session comparison.
    i = np.arange(len(grid))
    idx = np.searchsorted(effective, i, side="right") - 1
    known = (idx >= 0) & (i - effective[idx] <= 5)
    rate = pd.Series(obs.value.to_numpy()[idx], index=grid).where(known)
    dates = pd.Series(obs.date.to_numpy()[idx], index=grid).where(known)
    peak = prices.rolling(252, min_periods=252).max()
    rate_change = -(rate - rate.shift(63)) / 100
    dd = -np.log(prices / peak)
    forecast = rd.MEAN + rd.BETA[0] * (rate_change - rd.CENTER[0]) / rd.SCALE[0]
    forecast += rd.BETA[1] * (dd - rd.CENTER[1]) / rd.SCALE[1]
    raw_score = 5 + 5 * np.tanh((forecast - rd.NORMAL) / rd.WIDTH)
    score = raw_score.copy()
    ok = raw_score.notna()
    score.loc[ok] = fixed_score_warp.map_scores(raw_score[ok], qqqm_calibrated_model.WARP)
    return pd.DataFrame(dict(adjusted_close=prices, rolling_peak=peak, rate=rate,
        rate_date=dates, prior_rate=rate.shift(63), prior_rate_date=dates.shift(63),
        rate_change=rate_change, drawdown=dd, forecast=forecast, score=score))


def _brk_drivers(clock, bars, model):
    reports = sorted(model["financials"]["reports"], key=lambda r: r["effective_date"])
    periods = pd.PeriodIndex([r["report_date"] for r in reports], freq="Q")
    if not periods.is_unique or not periods.is_monotonic_increasing:
        raise ValueError("financial vintages must contain unique consecutive reported quarters")
    # Reconstruct each stand-alone quarterly operating amount from year-to-date
    # disclosures. Average twelve actual quarters, preserving the model's
    # thirteen-quarter input requirement.
    flows = pd.Series([r["reported_operating_ytd_million"] - r["investment_income_aftertax_ytd_million"]
                       for r in reports], index=periods).reindex(pd.period_range(periods[0], periods[-1], freq="Q"))
    quarter = flows.where(flows.index.quarter == 1, flows.diff())
    earnings = (quarter.rolling(12).sum() * 1e6 / 3).where(flows.shift(12).notna()).reindex(periods)
    effective = bars.index.searchsorted(pd.to_datetime([r["effective_date"] for r in reports]))
    if clock == "financial_extra10":
        effective = effective + 10
    i = np.searchsorted(effective, np.arange(len(bars)), side="right") - 1
    days = pd.to_datetime([reports[j]["report_date"] for j in i])
    valid = (i >= 0) & ((bars.index - days).days <= 180)
    core = pd.Series(earnings.to_numpy()[i], index=bars.index).where(valid)
    shares = pd.Series([reports[j]["equivalent_b_shares"] for j in i], index=bars.index).where(valid)
    y = core / (shares * bars.close)
    score = y.copy()
    ok = y.notna() & (y.index > brk.calibration()["latest_available"])
    score.loc[~ok] = np.nan
    score.loc[ok] = fixed_score_shape.map_scores(y[ok], brk.calibration()["parameters"])
    return pd.DataFrame(dict(close=bars.close, shares=shares, core_usd=core, earnings_yield=y,
        report_date=days.strftime("%Y-%m-%d"), accession=[reports[j]["accession"] for j in i],
        effective_date=[bars.index[effective[j]].date().isoformat() if j >= 0 else None for j in i],
        score=score))


def drivers(symbol, clock, rows, nonprice):
    bars = pd.DataFrame(rows).set_index("date")
    bars.index = pd.DatetimeIndex(bars.index)
    frame = (_qqqm_drivers if symbol == "QQQM" else _brk_drivers)(clock, bars, nonprice)
    frame.index = frame.index.strftime("%Y-%m-%d")
    return frame


def _driver_medians(frame, fields):
    return {key: float(frame[key].median()) for key in fields}


def _streak(frame, mask):
    runs = []
    for _, group in frame.groupby(mask.ne(mask.shift()).cumsum()):
        if mask.loc[group.index[0]]:
            runs.append(dict(start=group.index[0], end=group.index[-1], n=len(group)))
    return max(runs, key=lambda r:r["n"], default=None)


def diagnostic_facts(symbol, curve, inputs, shape):
    inputs = inputs.loc[curve.index]
    if inputs.isna().any().any() or not np.isfinite(inputs.select_dtypes("number")).all().all():
        raise ValueError("missing prices, financial or rate input on a reviewed session")
    # The independent per-session calculation uses a different observation
    # join and financial aggregation. Floating-point order may vary by a few
    # units in the last place, never by an economically meaningful amount.
    np.testing.assert_allclose(inputs.score, curve, atol=2e-12, rtol=0)
    inputs = inputs.copy()
    inputs["score"] = curve
    cols = ["rate_change", "drawdown", "forecast"] if symbol == "QQQM" else ["earnings_yield"]
    full, rules = shape["full_period"], shape["rules"]
    lo, hi = full["most_crowded_interval"]
    inside = curve.between(lo, hi)
    lower, upper = rules["near_endpoint_bounds"]
    step = curve.diff().abs()
    peak_day = step.idxmax()
    prev_day = curve.index[curve.index.get_loc(peak_day)-1]
    jump = dict(previous=dict(day=prev_day, **inputs.loc[prev_day].to_dict()),
                current=dict(day=peak_day, **inputs.loc[peak_day].to_dict()))
    endpoints = {}
    for name, mask, longest in [("low", curve <= lower, "longest_near_lower_run"),
                                ("high", curve >= upper, "longest_near_upper_run")]:
        extreme = curve.idxmin() if name == "low" else curve.idxmax()
        endpoints[name] = dict(n=int(mask.sum()), longest=_streak(inputs, mask),
            extreme=dict(day=extreme, **inputs.loc[extreme].to_dict()), medians=_driver_medians(inputs[mask], cols)
            if mask.any() else None)
        if (endpoints[name]["longest"] or {"n":0})["n"] != full[longest]:
            raise ValueError("near-endpoint duration disagrees with distribution checker")
    ends: dict = dict(exact=int((curve.eq(0) | curve.eq(10)).sum()), **endpoints)
    mass = int(inside.sum()) / len(curve)
    np.testing.assert_allclose([mass, ends["exact"]/len(curve), step.max()],
        [full["maximum_sliding_interval_mass"], full["exact_endpoint_mass"], full["maximum_daily_step"]],
        rtol=0, atol=1e-12)
    peak = dict(lo=lo, hi=hi, n=int(inside.sum()), share=mass,
        review_triggered=mass > rules["maximum_sliding_interval_mass"],
        group_medians=_driver_medians(inputs[inside], cols), all_medians=_driver_medians(inputs, cols),
        bands=dict(low=int((curve<4).sum()), middle=int(curve.between(4,6).sum()), high=int((curve>6).sum())))
    def extremes(windows, annual):
        complete = {d:w for d,w in windows.items() if w["complete_calendar_year" if annual else "complete_calendar_window"]}
        if not complete:
            raise ValueError("no complete window for drift investigation")
        result = {}
        for label, select in (("lowest",min),("highest",max)):
            end = select(complete, key=lambda d:complete[d]["median"])
            if annual:
                part = inputs.loc[end+"-01-01":end+"-12-31"]
            else:
                cutoff = (pd.Timestamp(end) - pd.DateOffset(months=12)).date().isoformat()
                part = inputs.loc[(inputs.index>cutoff) & (inputs.index<=end)]
            np.testing.assert_allclose(part.score.median(),complete[end]["median"],atol=1e-12,rtol=0)
            result[label] = dict(start=part.index[0], end=part.index[-1], n=len(part),
                                 median=float(part.score.median()), factors=_driver_medians(part,cols))
        return result
    return dict(start=curve.index[0], end=curve.index[-1], n=len(curve),
        driver_path_sha256=digest(inputs.reset_index(names="day").to_dict("records")),
        jumps=jump, concentration=peak, endpoints=ends,
        drift=dict(annual=extremes(shape["annual"], True), rolling=extremes(shape["rolling_12_month"], False)))


def investigate(symbol, role, facts, shape, evidence, reviewed_path=REVIEWED):
    # Reviewed fingerprints bind the actual independent factor path AND
    # every observation below. A new anomaly must be investigated explicitly.
    expected = json.loads(reviewed_path.read_bytes()).get(symbol, {}).get(role)
    observed = digest(facts)
    state = "explained" if expected == observed else "unresolved"
    peak, ends = facts["concentration"], facts["endpoints"]
    jump, drift = facts["jumps"], facts["drift"]
    old, new = jump["previous"], jump["current"]
    annual, rolling = drift["annual"], drift["rolling"]
    low, high = annual["lowest"], annual["highest"]
    if symbol == "QQQM":
        central = f"该区间的252日对数回撤中位数为 {peak['group_medians']['drawdown']:.4f}，模型预测中位数为 {peak['group_medians']['forecast']:.2%}"
        event = (f"复权收盘 {old['adjusted_close']:.4f}→{new['adjusted_close']:.4f}，252日对数回撤 "
                 f"{old['drawdown']:.4f}→{new['drawdown']:.4f}。已可用两年期利率的63日负变化 "
                 f"{old['rate_change']:.4f}→{new['rate_change']:.4f}。当期利率 {old['rate']:.2f}%→{new['rate']:.2f}%，"
                 f"窗口起点从 {old['prior_rate_date']} 的 {old['prior_rate']:.2f}% 移到 {new['prior_rate_date']} 的 {new['prior_rate']:.2f}%")
        regime = f"两年各自的252日对数回撤中位数为 {low['factors']['drawdown']:.4f}、{high['factors']['drawdown']:.4f}，预测中位数为 {low['factors']['forecast']:.2%}、{high['factors']['forecast']:.2%}"
        driver = "forecast"
    else:
        central = f"区间内按已披露经营盈利、实际股数和当日收盘价计算的收益率中位数为 {peak['group_medians']['earnings_yield']:.3%}"
        event = (f"生效财报 {old['report_date']}→{new['report_date']}，三年年化经营盈利扣除保险投资收入后 "
                 f"{old['core_usd']/1e8:.2f}→{new['core_usd']/1e8:.2f} 亿美元，收盘价 {old['close']:.2f}→{new['close']:.2f} 美元，"
                 f"新财报于本时钟的 {new['effective_date']} 生效")
        regime = f"两个年度对应的盈利收益率中位数为 {low['factors']['earnings_yield']:.3%}、{high['factors']['earnings_yield']:.3%}"
        driver = "earnings_yield"
    edge_details=[]
    for name,side in [("low","低端"),("high","高端")]:
        edge=ends[name]
        if edge["n"]:
            edge_details.append(f"{side} {edge['n']} 日，最长 {edge['longest']['n']} 日，驱动值中位数 {edge['medians'][driver]:.3%}")
        else:
            edge_details.append(f"{side} 0 日")
    trigger = "超过35%调查线" if peak["review_triggered"] else "未超过35%调查线"
    messages = dict(
        concentration=f"最密区间 [{peak['lo']:.4f}, {peak['hi']:.4f}] 包含 {peak['n']}/{facts['n']} 日（{peak['share']:.2%}，{trigger}）。{central}。",
        endpoints=f"评分恰好为 0 或 10 共 {ends['exact']} 日。靠近端点（≤0.5 或 ≥9.5）中，{'；'.join(edge_details)}。驱动值采用{'模型的预测超现金收益' if symbol=='QQQM' else '经营盈利收益率'}。",
        jumps=f"最大单日变动为 {old['day']} 的 {old['score']:.4f} 分到 {new['day']} 的 {new['score']:.4f} 分。{event}。",
        drift=f"完整年度中位数最低为 {low['end'][:4]} 年 {low['median']:.3f} 分，最高为 {high['end'][:4]} 年 {high['median']:.3f} 分。{regime}。滚动12个月中位数最低／最高分别截至 {rolling['lowest']['end']}、{rolling['highest']['end']}。")
    return dict(full_period_sha256=digest(shape["full_period"]), reviewed_input_sha256=observed,
        findings={k:dict(status=state, reason=(v if state=="explained" else "原调查与现输入不匹配，需重新调查。"+v),
                         evidence=evidence) for k,v in messages.items()})
