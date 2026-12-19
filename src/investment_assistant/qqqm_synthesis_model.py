"""Frozen EWPRICE_MACRO4 observation formula, with explicit causal macro state."""
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from .market_clock import sessions
from .pipeline import digest

VERSION = "QQQM-EWPRICE-MACRO4-v1"
REQUIRED_SERIES = {"adj_close", "DGS1MO", "DGS2", "DGS5", "T10YIE"}
MOM = "slow_momentum_252_030::high"
MA = "slow_ma_200_020::high"
RISK = "ewrisk_21_020_010::low"
STATE = "macro_state20::high"
MACRO = {
    "macro_DGS2_rank252::low": .25,
    "macro_T10YIE_change20_rank1260::high": .6,
    "macro_DGS1MO_change20_q1260_floor010::low": .6,
    "macro_SLOPE_change20_q1260_floor010::high": .675,
}
COEFFICIENTS = {MOM: 2/9, MA: 2/9, RISK: 2/9, STATE: 1/3}
MAPPING = {
    "semantics": "ewprice-macro4-synthesis-v1",
    "price": {"momentum_sessions": 252, "momentum_log_scale": .30,
              "ma_sessions": 200, "ma_log_scale": .20,
              "risk": "sqrt(EWMA(log_return^2)*252)", "risk_halflife": 21,
              "risk_min_returns": 126, "risk_center": .20, "risk_scale": .10,
              "ewm_adjust": False, "ewm_seed": "first actual squared log return"},
    "macro_coefficients": MACRO,
    "lag": {"valuation_and_rates": 2, "inflation_level": 1, "carry_sessions": 5},
    "macro_calendar_start": "2001-01-02",
    "macro": {"rate_rank_window": 252, "change_sessions": 20,
              "rank_quantile_window": 1260, "rank_method": "average;pct=True;complete",
              "quantile_reference": "previous changes;shift1", "width_floor": .10,
              "slope": "DGS5-DGS2", "inflation": "aligned(lag2,aligned(lag1,raw).diff20)"},
    "state": {"span": 20, "alpha": 2/21, "seed": 5.,
              "warmup": "20 consecutive valid sessions", "missing": "unknown and reset to5",
              "order": "centered macro sum, clip0-10, then EWMA"},
    "fusion": {"price_fraction": 2/3, "macro_fraction": 1/3, "center": 5,
               "bounds": [0, 10]},
}


def algorithm_definition():
    return json.loads(json.dumps({"coefficients": COEFFICIENTS, "mapping": MAPPING,
                                  "raw_expression_count": 7}))


def aligned(series, calendar, lag=2):
    valid = series.dropna()
    positions = calendar.searchsorted(valid.index, side="right") + lag-1
    inside = positions < len(calendar)
    effective = pd.Series(valid.to_numpy()[inside], index=calendar[positions[inside]])
    effective = effective[~effective.index.duplicated(keep="last")]
    values = effective.reindex(calendar).ffill()
    age = pd.Series(np.arange(len(calendar)), index=calendar).where(calendar.isin(effective.index)).ffill()
    return values.where(np.arange(len(calendar))-age <= 5)


def smooth(values):
    valid = np.isfinite(values.to_numpy())
    starts = np.flatnonzero(valid & ~np.r_[False, valid[:-1]])
    ends = np.flatnonzero(valid & ~np.r_[valid[1:], False])+1
    output = np.full(len(values), np.nan)
    for start, end in zip(starts, ends, strict=True):
        block = pd.Series(np.r_[5., values.iloc[start:end].to_numpy()]).ewm(span=20, adjust=False).mean().to_numpy()[1:]
        output[start+19:end] = block[19:]
    return pd.Series(output, index=values.index)


def map_inputs(inputs, days):
    if set(inputs) != REQUIRED_SERIES or not isinstance(days, pd.DatetimeIndex) or days.empty:
        raise ValueError("exact synthesis input series and own calendar required")
    for values in inputs.values():
        if (not isinstance(values, pd.Series) or not isinstance(values.index, pd.DatetimeIndex)
                or values.index.has_duplicates or not values.index.is_monotonic_increasing
                or values.index.tz is not None):
            raise ValueError("unique increasing raw dates required")
        known = values.dropna().to_numpy()
        if not np.isfinite(known).all():
            raise ValueError("finite source values required")
    if days.has_duplicates or not days.is_monotonic_increasing or days.tz is not None:
        raise ValueError("unique increasing own sessions required")
    prices = inputs["adj_close"].reindex(days)
    if prices.isna().any() or (prices <= 0).any():
        raise ValueError("complete positive own prices required")
    calendar = pd.DatetimeIndex(sessions(str(MAPPING["macro_calendar_start"]), str(days[-1].date()), "US"))
    source = {key: aligned(inputs[key], calendar) for key in REQUIRED_SERIES-{"adj_close"}}
    macro = pd.DataFrame(index=calendar)
    keys = list(MACRO)
    macro[keys[0]] = 10-10*source["DGS2"].rolling(252, min_periods=252).rank(pct=True)
    change = aligned(aligned(inputs["T10YIE"], calendar, lag=1).diff(20), calendar)
    macro[keys[1]] = 10*change.rolling(1260, min_periods=1260).rank(pct=True)
    for key, levels in ((keys[2], source["DGS1MO"]), (keys[3], source["DGS5"]-source["DGS2"])):
        change = levels.diff(20)
        past = change.shift(1).rolling(1260, min_periods=1260)
        median = past.median()
        width = pd.Series(np.where(change >= median, past.quantile(.9)-median,
                                   median-past.quantile(.1)), index=calendar).clip(lower=.10)
        z = (change-median)/width
        macro[key] = 5-5*np.tanh(z) if key == keys[2] else (5+4*z).clip(0, 10)
    macro["macro_raw"] = (5+sum(w*(macro[k]-5) for k, w in MACRO.items())).clip(0, 10)
    macro[STATE] = smooth(macro["macro_raw"])
    result = macro.reindex(days).copy()
    logs = np.log(prices)
    result[MOM] = 5+5*np.tanh(np.log(prices/prices.shift(252))/.30)
    result[MA] = 5+5*np.tanh(np.log(prices/prices.rolling(200, min_periods=200).mean())/.20)
    risk = np.sqrt(logs.diff().pow(2).ewm(halflife=21, adjust=False, min_periods=126).mean()*252)
    result[RISK] = 5+5*np.tanh((.20-risk)/.10)
    result["annual_risk"] = risk
    result["price_score"] = result[[MOM, MA, RISK]].mean(axis=1).where(result[[MOM, MA, RISK]].notna().all(axis=1))
    result["score"] = (result["price_score"]*2/3+result[STATE]/3).clip(0, 10)
    return result


def _source_row(key, inputs, days, target):
    valid = inputs[key].dropna()
    positions = days.searchsorted(valid.index, side="right")+1
    i = int(days.get_loc(pd.Timestamp(target)))
    positions_valid = np.flatnonzero(positions <= i)
    if not len(positions_valid):
        raise ValueError("macro provenance unavailable")
    j = positions_valid[-1]
    return {"series_id": key, "label": key, "value": float(valid.iloc[j]), "unit": "percent",
            "observation_date": str(valid.index[j].date()), "adopted_session": target,
            "lag_sessions": 2, "carry_sessions": int(i-positions[j])}


def explain_factors(inputs, days, mapped, target):
    row = mapped.loc[pd.Timestamp(target)]
    if not np.isfinite(row[list(COEFFICIENTS)].to_numpy()).all():
        raise ValueError("complete mapped state required")
    result = []
    labels = {MOM: "一年动量", MA: "200日均线趋势", RISK: "指数记忆风险"}
    formulas = {MOM: "5+5*tanh(log(P/P[-252])/0.30)",
                MA: "5+5*tanh(log(P/SMA200)/0.20)",
                RISK: "5+5*tanh((0.20-sqrt(EWMA(log_return²)*252))/0.10)"}
    for key in (MOM, MA, RISK):
        result.append({"id": key, "label": labels[key], "subscore": float(row[key]),
                       "coefficient": COEFFICIENTS[key], "mapping": formulas[key],
                       "presentation_group": "价格信号（合计2/3）",
                       "inputs": [{"series_id": "adj_close", "label": "QQQM自身复权收盘", "value": float(inputs["adj_close"].loc[target]),
                                   "unit": "USD/份", "observation_date": target, "adopted_session": target}],
                       "reference": {"window": 252 if key == MOM else 200 if key == MA else 126,
                                     **({"halflife": 21} if key == RISK else {})}})
    macro_days = pd.DatetimeIndex(sessions(str(MAPPING["macro_calendar_start"]), target, "US"))
    provenance = [_source_row(k, inputs, macro_days, target) for k in ("DGS1MO", "DGS2", "DGS5")]
    from .score_usage import inflation_usage
    observed = {"series": {"T10YIE": {"observations": [
        {"date": str(d.date()), "value": float(v)} for d, v in inputs["T10YIE"].dropna().items()]}}}
    inflation = inflation_usage(observed, target)
    if inflation is None:
        raise ValueError("inflation two-stage provenance unavailable")
    for item in inflation:
        value = (inputs["T10YIE"].loc[item["observation_date"]] if item["series_id"] == "T10YIE"
                 else aligned(inputs["T10YIE"], macro_days, lag=1).diff(20).loc[item["observation_date"]])
        provenance.append({**item, "value": float(value), "unit": "percent" if item["series_id"] == "T10YIE" else "百分点"})
    names = ["两年期利率水平", "通胀预期20期变化", "短端利率20期变化", "5年减2年利差20期变化"]
    components = [{"id": k, "label": label, "subscore": float(row[k]), "coefficient": w,
                   "centered_contribution": float(w*(row[k]-5))}
                  for (k, w), label in zip(MACRO.items(), names, strict=True)]
    result.append({"id": STATE, "label": "平滑宏观信号", "subscore": float(row[STATE]),
                   "coefficient": 1/3, "presentation_group": "宏观信号（1/3）",
                   "mapping": "四项按固定内部系数居中合成，clip0—10，再按20日指数平滑；不是四项最终贡献的直接相加",
                   "inputs": provenance, "components": components,
                   "reference": {"raw_macro_score": float(row["macro_raw"]), "span": 20, "alpha": 2/21,
                                 "seed": 5, "warmup": "20个连续有效交易日", "missing": "未知并重置到5",
                                 "inflation_pipeline": "水平延迟1日→20期变化→再延迟2日；之后进入宏观平滑"}})
    return result


def load_admission(path):
    admission = json.loads(path.read_text())
    if (admission.get("model_version") != VERSION or admission.get("symbol") != "QQQM"
            or admission.get("model_definition_id") != digest(algorithm_definition())):
        raise ValueError("synthesis model identity mismatch")
    manifest = json.loads((path.parent/"manifest.json").read_text())
    if admission.get("input_manifest_digest") != digest(manifest):
        raise ValueError("synthesis manifest changed")
    root = Path(__file__).resolve().parents[2]
    for name, expected in manifest.get("implementation_files", {}).items():
        if hashlib.sha256((root/name).read_bytes()).hexdigest() != expected:
            raise ValueError("synthesis implementation changed; observation re-admission required")
    for name, expected in manifest["files"].items():
        candidate = (path.parent/name).resolve()
        if not candidate.is_relative_to(path.parent.resolve()) or hashlib.sha256(candidate.read_bytes()).hexdigest() != expected:
            raise ValueError("synthesis frozen evidence changed")
    for name in ("reproduction", "adaptation"):
        report = json.loads((path.parent/admission[name]["path"]).read_text())
        if digest(report) != admission[name]["digest"] or report.get("status") != "passed":
            raise ValueError("synthesis observation evidence not admitted")
    if not admission.get("research_checks_passed"):
        raise ValueError("synthesis observation admission incomplete")
    return admission
