"""Read actual mapped intermediates and input dates; never invert a subscore."""

import numpy as np
import pandas as pd

from .r006_model import COEFFICIENTS, MAPPING, _aligned

LABELS = {
    "pe_absolute_25_60::high": "PE绝对水平",
    "v4_0_percentile_5y::high": "PE五年历史分位",
    "v4_1_absolute_3_12::high": "PB绝对水平",
    "macd_histogram_pct_12_26_9::low": "MACD动能",
    "pchip_drawdown_v1::high": "模型内部252日回撤",
    "v4_6_high_curve::low": "两年期利率水平",
    "us_inflation_expectation_change_20d::high": "通胀预期20日变化",
    "quantile_tanh_rates_DGS1MO_change20::low": "一个月期利率20日变化",
    "quantile_linear_rates_5y_2y_change20::high": "五年减两年利差20日变化",
}
INPUT_NAMES = {
    "adj_close": "自身前复权收盘价",
    "pe_ratio": "纳斯达克100 PE TTM",
    "pb_ratio": "纳斯达克100 PB",
    "pe_percentile_5y": "纳斯达克100 PE五年历史分位",
    "DGS1MO": "一个月期美国国债利率",
    "DGS2": "两年期美国国债利率",
    "DGS5": "五年期美国国债利率",
    "T10YIE": "十年期通胀预期",
}


def explain_factors(inputs: dict, days: pd.DatetimeIndex, atoms: pd.DataFrame, date: str) -> list[dict]:
    target = pd.Timestamp(date)
    index = days.get_loc(target)
    aligned = {key: _aligned(values, days) for key, values in inputs.items() if key != "adj_close"}

    def adopted(key, day=target, lag=2):
        values = inputs[key].dropna()
        effective = days.searchsorted(values.index, side="right") + lag - 1
        usable = (effective < len(days)) & (effective <= days.get_loc(day))
        if not usable.any():
            raise ValueError("actual adopted input unavailable")
        position = np.flatnonzero(usable)[-1]
        observed = values.index[position]
        return {
            "series_id": key,
            "label": INPUT_NAMES[key],
            "value": float(values.iloc[position]),
            "unit": "倍" if key in {"pe_ratio", "pb_ratio"} else "0—1比例" if key == "pe_percentile_5y" else "百分数",
            "observation_date": str(observed.date()),
            "adopted_session": str(day.date()),
            "source_available_at": None,
            "visibility": "历史PIT未验证；实际采集时间见输入快照",
            "lag_sessions": lag,
            "carry_sessions": int(days.get_loc(day) - effective[position]),
        }

    close = inputs["adj_close"]
    fast = close.ewm(span=12, adjust=False, min_periods=12).mean()
    slow = close.ewm(span=26, adjust=False, min_periods=26).mean()
    macd = fast - slow
    signal = macd.ewm(span=9, adjust=False, min_periods=9).mean()
    histogram = ((macd - signal) / close).reindex(days)
    inflation = _aligned(_aligned(inputs["T10YIE"], days, lag=1).diff(20), days)
    contexts = {}

    def rank_reference(values, window):
        reference = values.loc[:target].tail(window)
        current = float(values.loc[target])
        return {
            "window_sessions": window,
            "samples": int(reference.notna().sum()),
            "includes_today": True,
            "start": str(reference.index[0].date()),
            "end": date,
            "less": int((reference < current).sum()),
            "ties": int((reference == current).sum()),
            "method": "average rank / complete window ×10",
            "mapped_input": current,
            "input_unit": "直方图/前复权价比例" if values is histogram else "百分数或百分点",
        }

    for key, name, bounds in [
        ("pe_absolute_25_60::high", "pe_ratio", [25, 60]),
        ("v4_1_absolute_3_12::high", "pb_ratio", [3, 12]),
    ]:
        contexts[key] = {
            "inputs": [adopted(name)],
            "mapping": f"clip(({bounds[1]}−采用值)/({bounds[1]}−{bounds[0]})×10,0,10)",
            "reference": {"bounds": bounds, "direction": "采用值越低子分越高"},
        }
    contexts["v4_0_percentile_5y::high"] = {
        "inputs": [adopted("pe_percentile_5y")],
        "mapping": "10×(1−供应商五年PE分位比例)",
        "reference": {"window": "供应商五年mcw.cvpos；非本地经验分位", "direction": "low"},
    }
    contexts["macd_histogram_pct_12_26_9::low"] = {
        "inputs": [
            {
                "series_id": "adj_close",
                "label": INPUT_NAMES["adj_close"],
                "value": float(close.loc[target]),
                "unit": "USD/份",
                "observation_date": date,
                "adopted_session": date,
                "source_available_at": None,
            }
        ],
        "mapping": "EMA12−EMA26；MACD−EMA9(MACD)；除以自身前复权收盘价；10−1260交易日经验分位子分",
        "reference": {
            **rank_reference(histogram, 1260),
            "ema12": float(fast.loc[target]),
            "ema26": float(slow.loc[target]),
            "signal_ema9": float(signal.loc[target]),
            "ema_adjust": False,
            "direction": "low",
        },
    }
    window = close.loc[:target].tail(252)
    peak = float(window.max())
    peak_day = window[window == peak].index[-1]
    contexts["pchip_drawdown_v1::high"] = {
        "inputs": [
            {
                "series_id": "adj_close",
                "label": INPUT_NAMES["adj_close"],
                "value": float(close.loc[target]),
                "unit": "USD/份",
                "observation_date": date,
                "adopted_session": date,
                "source_available_at": None,
            },
            {
                "series_id": "adj_close",
                "label": "最近252交易日最高自身前复权价",
                "value": peak,
                "unit": "USD/份",
                "observation_date": str(peak_day.date()),
                "adopted_session": date,
                "source_available_at": None,
            },
        ],
        "mapping": "P/252交易日高点−1，裁剪[−0.4,0]后按冻结节点PCHIP；不是单调加分",
        "reference": {
            "window_sessions": 252,
            "samples": len(window),
            "includes_today": True,
            "drawdown_ratio": float(close.loc[target] / peak - 1),
            "x": MAPPING["drawdown"]["x"],
            "y": MAPPING["drawdown"]["y"],
        },
    }
    contexts["v4_6_high_curve::low"] = {
        "inputs": [adopted("DGS2")],
        "mapping": "10−两年期利率252交易日经验分位子分；原历史名字curve实际为DGS2水平",
        "reference": {**rank_reference(aligned["DGS2"], 252), "direction": "low"},
    }
    # Frozen inflation feature is evaluated two sessions after its 20-session level change.
    effective_day = days[index - 2]
    previous_day = days[index - 22]
    contexts["us_inflation_expectation_change_20d::high"] = {
        "inputs": [adopted("T10YIE", effective_day, 1), adopted("T10YIE", previous_day, 1)],
        "mapping": "通胀水平延迟1交易日，20交易日差，额外延迟2交易日；1260交易日经验分位×10",
        "reference": {**rank_reference(inflation, 1260), "change_unit": "百分点", "direction": "high"},
    }
    for key, raw, keys, low in [
        ("quantile_tanh_rates_DGS1MO_change20::low", aligned["DGS1MO"].diff(20), ["DGS1MO"], True),
        (
            "quantile_linear_rates_5y_2y_change20::high",
            (aligned["DGS5"] - aligned["DGS2"]).diff(20),
            ["DGS5", "DGS2"],
            False,
        ),
    ]:
        past = raw.iloc[:index].tail(1260)
        lo, mid, hi = map(float, [past.quantile(0.1), past.median(), past.quantile(0.9)])
        current = float(raw.loc[target])
        width = max(0.1, hi - mid if current >= mid else mid - lo)
        z = (current - mid) / width
        contexts[key] = {
            "inputs": [adopted(name, day) for day in [target, days[index - 20]] for name in keys],
            "mapping": "20交易日差（百分点），z=(变化−历史中位数)/方向侧宽度；"
            + ("10−(5+5×tanh(z))" if low else "clip(5+4×z,0,10)"),
            "reference": {
                "window_sessions": 1260,
                "samples": int(past.notna().sum()),
                "includes_today": False,
                "start": str(past.index[0].date()),
                "end": str(past.index[-1].date()),
                "quantile10": lo,
                "median": mid,
                "quantile90": hi,
                "width_floor": 0.1,
                "width": width,
                "z": z,
                "mapped_input": current,
                "change_unit": "百分点",
                "direction": "low" if low else "high",
            },
        }
    return [
        {
            "id": key,
            "label": LABELS[key],
            "subscore": float(atoms.loc[target, key]),
            "coefficient": coefficient,
            "subscore_unit": "0—10分",
            "presentation_group": "估值"
            if key in {"pe_absolute_25_60::high", "v4_0_percentile_5y::high", "v4_1_absolute_3_12::high"}
            else "技术"
            if key in {"macd_histogram_pct_12_26_9::low", "pchip_drawdown_v1::high"}
            else "宏观",
            **contexts[key],
        }
        for key, coefficient in COEFFICIENTS.items()
    ]
