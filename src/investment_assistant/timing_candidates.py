"""Timing-only variants. Historical windows and capture replay share the same period selector and formulas."""

from bisect import bisect_right
from copy import deepcopy
from datetime import date, timedelta

import numpy as np
import pandas as pd

from . import brkb_calibrated_model as brk
from . import dividend_quality_model as div
from . import qqqm_calibrated_model as qm
from . import sg041_center45_model as sg
from .feature_timing import instant, resolve_features
from .market_clock import sessions
from .market_notifications import session_brief_time
from .pipeline import digest

MODELS = {"BRK-B": brk, "563020": sg, "159209": div, "QQQM": qm}
VERSIONS = {
    "BRK-B": "BRK-B-X-CAL-v3",
    "563020": "563020-SG041-CENTER45-OBS-v2",
    "159209": "159209-PCDD-RESEARCH-OBS-v3",
    "QQQM": "QQQM-RD-CAL-v3",
}
INPUTS = {"BRK-B": (), "563020": ("dy",), "159209": ("ppi", "cd1y", "cn1y"), "QQQM": ("DGS2",)}
CLOCKS = {
    "BRK-B": "申报日当班已验证完整 SEC、发行人财报和股数时可提前采用，未核实的历史沿用原生效日。",
    "563020": "当日复权收盘价、连续250日均线和当日股息率，缺项等待，不向前填充。",
    "159209": "当日全收益指数及完整峰值。PPI按已知发布日期，两项利率按最新共同可用日期，最多延用45和7个交易日，利率不再固定滞后。",
    "QQQM": "最新已收DGS2，最多延用5个交易日，63日变化两端分别核对。复权价到当天，连续252日。",
}


def definition(asset, *, prior=False):
    old = MODELS[asset]
    value = deepcopy(old.algorithm_definition() if old is qm else old.definition())
    if prior:
        return value
    if old is qm:
        value["mapping"]["lag"].update(valuation_and_rates=0)
        value["mapping"]["feature_definition"]["RATE2_D63"] = "-diff63(asof(DGS2,carry5))/100"
    else:
        value["version"] = VERSIONS[asset]
        if old is brk:
            value["mapping"]["financial_clock"] = CLOCKS[asset]
        elif old is sg:
            value["mapping"].update(valuation_macro_lag=0, carry=0)
        else:
            value["availability"] = CLOCKS[asset]
    return value


def identities(asset):
    return dict(
        asset=asset,
        model_version=VERSIONS[asset],
        prior_version=MODELS[asset].VERSION,
        model_definition_id=digest(definition(asset)),
        prior_definition_id=digest(definition(asset, prior=True)),
    )


def keyed(s, fields):
    result = {}
    for key in fields:
        rows = s["series"][key]["observations"]
        by_day = {r["date"]: r for r in rows}
        if not by_day or len(rows) != len(by_day) or sorted(by_day) != list(by_day):
            raise ValueError("日期缺失、重复或逆序")
        result[key] = by_day
    if "cd1y" in result:
        common = result["cd1y"].keys() & result["cn1y"].keys()
        for key in ("cn1y", "cd1y"):
            result[key] = {d: result[key][d] for d in sorted(common)}
    return result


def _first(key, day, row):
    if row.get("first_available_at"):
        return row["first_available_at"]
    # Domestic paired rates and DGS2 had no same-session supply in the archived in-window samples.
    # A dated live receipt always takes precedence over this historical assumption.
    if key in ("cd1y", "cn1y", "DGS2"):
        nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        return nxt + ("T09:00:00-05:00" if key == "DGS2" else "T00:00:00+08:00")
    return day + "T18:00:00+08:00"


def aligned(asset, rules, snapshot, days, *, frozen_at, actual):
    """Use actual eligibility when known. Revisions only replace the value within the eligible economic period."""
    fields = INPUTS[asset]
    qs = {q["field"]: q for q in rules if q["field"] in fields and q["source"] != "模型计算"}
    if set(qs) != set(fields):
        raise ValueError("缺少候选原值规则")
    market = "US" if asset == "QQQM" else "CN"
    data = keyed(snapshot, fields)
    grid = {k: list(v) for k, v in data.items()}
    values = []
    for d in days:
        actual_row = actual.get(d)
        at = actual_row["at"] if actual_row else session_brief_time(market, d)
        if instant(at) > instant(frozen_at):
            raise ValueError("冻结后样本")
        snap = actual_row["snapshot"] if actual_row else None
        seen = keyed(snap, fields) if snap else None
        record = {"date": d, "basis": "received" if snap else "inferred"}
        for k in fields:
            q = qs[k]
            item = (snap or snapshot)["series"][k]
            if any(item[x] != q[x] for x in ("source", "source_version")):
                raise ValueError("特征来源版本不符")
            if snap:
                dates = list(seen[k])
                if dates and dates[-1] > d:
                    raise ValueError("实际收件包含未来期次")
            else:
                index = bisect_right(grid[k], d)
                dates = grid[k][max(0, index - 12) : index]
            rows = []
            for day in dates[-12:]:
                row = (seen if snap else data)[k][day]
                if k == "DGS2" and row["value"] is None:
                    continue
                if k == "ppi" and (row.get("reference_date", "") > day or not row.get("publication_basis")):
                    raise ValueError("PPI缺发布依据或期次晚于发布日期")
                x = dict(observation_date=row.get("reference_date", day), period_day=day, value=row["value"])
                if snap:
                    x.update(
                        received_at=item["collected_at"],
                        visible_at=item["collected_at"],
                        first_available_at=row.get("first_available_at") or item["collected_at"],
                    )
                else:
                    x.update(first_available_at=_first(k, day, row))
                rows.append(x)
            choice = resolve_features(
                [q],
                {q["key"]: rows},
                signal_session=d,
                decision_at=at,
                mode="live" if snap else "latest_revised",
                frozen_at=frozen_at,
            )["selected"].get(q["key"])
            if not choice:
                if snap:
                    raise ValueError(f"{d} {k} 未及时取得有效期次")
                record[k] = np.nan
                record[k + "_date"] = None
                continue
            day = choice["period_day"]
            revised = data[k][day]
            if revised.get("reference_date", day) != choice["observation_date"] or not np.isfinite(
                float(revised["value"])
            ):
                raise ValueError("同版复算的期次身份或数值无效")
            record[k] = revised["value"]
            record[k + "_date"] = day
        if "cd1y" in record and record["cd1y_date"] != record["cn1y_date"]:
            raise ValueError("利率两端未配对")
        values.append(record)
    frame = pd.DataFrame(values)
    frame.index = pd.DatetimeIndex(frame.date)
    return frame


def prices(s):
    return pd.Series({pd.Timestamp(r["date"]): r["adj_close"] for r in s["prices"]}, dtype=float)


def qqqm_values(px, rate):
    rd = qm.base
    features = np.c_[-rate.diff(63) / 100, -np.log(px / px.rolling(252).max())]
    valid = np.isfinite(features).all(axis=1)
    output = pd.Series(np.nan, index=px.index)
    # One vector per session to match the production kernel exactly.
    pred = np.array([(rd.MEAN + ((row[None, :] - rd.CENTER) / rd.SCALE) @ rd.BETA).item() for row in features[valid]])
    output.loc[valid] = qm.map_scores(5 + 5 * np.tanh((pred - rd.NORMAL) / rd.WIDTH), qm.WARP)
    return output


def compare_scores(asset, s, days, rules, frozen_at, actual):
    idx = pd.DatetimeIndex(days)
    date_grid = days
    if asset == "QQQM":
        px = prices(s)
        date_grid = px.index.strftime("%Y-%m-%d").tolist()
        if date_grid != sessions(date_grid[0], date_grid[-1], "US") or (px <= 0).any():
            raise ValueError("美股价格日历不完整")
    x = aligned(asset, rules, s, date_grid, frozen_at=frozen_at, actual=actual)
    if asset == "QQQM":
        series = div.series(s["series"]["DGS2"])
        before = qm.map_inputs(dict(adj_close=px, DGS2=series), px.index).score
        after = qqqm_values(px, x.DGS2)
    elif asset == "563020":
        px = prices(s)
        if px.index.strftime("%Y-%m-%d").tolist() != sessions(sg.HISTORY_START, str(px.index[-1].date()), "CN"):
            raise ValueError("250日均线价格日历不完整")
        frame = sg.frames(s)
        before = sg.raw_scores(frame)
        frame["dy_absolute::high"] = 5 + 5 * np.tanh((x.dy - 0.05) / 0.02)
        after = sg.raw_scores(frame)
    else:
        tri = div.series(s["series"]["index_total"])
        if tri.index.strftime("%Y-%m-%d").tolist() != sessions(div.INDEX_START, str(tri.index[-1].date()), "CN"):
            raise ValueError("全收益指数峰值日历不完整")
        frame = div.components(dict(s, input_scope="historical", prices=[dict(date=d) for d in days]))
        before = div.raw_scores(frame)
        frame["funding"] = 5 + 5 * np.tanh((x.cd1y - x.cn1y - 0.005) / 0.005)
        frame["ppi"] = 5 - 5 * np.tanh(x.ppi / 0.04)
        after = div.raw_scores(frame)
    return before.reindex(idx), after.reindex(idx), x
