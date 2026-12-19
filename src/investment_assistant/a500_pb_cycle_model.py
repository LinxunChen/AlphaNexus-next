"""CSI 800 book valuation cycle for the 159361 research observation."""
import math
from datetime import datetime

import numpy as np
import pandas as pd

from .market_clock import sessions
from .pipeline import digest

SYMBOL, VERSION = "159361", "A500-PB-CYCLE-OBS-v1"
HISTORY_START = SCORE_HISTORY_START = "2024-11-19"
TRACKING_START, PB_START = "2024-12-02", "2019-09-03"
MARKET, CURRENCY = "CN", "CNY"
SEED_EXCLUDE_LATEST = True
STAGE = "research_observation_unqualified"
RESEARCH_DEFINITION_ID = "28055183e3d8f00d2c569b8acb0abf5483150a193c9609a28ac9ed4d43fa8b39"
COEFFICIENTS = {"pb_cycle": 1.0}
DEPENDENCIES = {"market800_pb": "中证800总市值加权市净率"}
CODE_DEPENDENCIES = ["a500_pb_cycle_model.py", "a500_pb_cycle_sources.py"]
WINDOW, LAG, SCALE = 1260, 2, 1.5
OBSERVATION_INTERPRETATION = dict(midpoint="5分对应中证800市净率处在其过去1260个交易日的中位数。",
    description="市净率越低于历史中位数，评分越高。159361自身满一年样本仍不足。",
    lower_label="相对历史估值较高", upper_label="相对历史估值较低")


def definition():
    return dict(symbol=SYMBOL, version=VERSION, market=MARKET, currency=CURRENCY, stage=STAGE,
                research_definition_id=RESEARCH_DEFINITION_ID, research_reference="cycle-v14/PB_CYCLE",
                coefficients=COEFFICIENTS, source="lixinger cn/index/fundamental; 000906 pb.mcw",
                window_sessions=WINDOW, lag_sessions=LAG, scale=SCALE, carry_sessions=0,
                mapping="5-5*tanh(log(PB/median(PB[-1259:today]))/log(1.5)); source then shift",
                cash="Shibor3M lag2 carry5 ACT/365; simulation only", price="159361 own adjusted open/close for simulation",
                score_qualification="not_granted", formal_promotion=False)


def components(snapshot, *, lag=LAG):
    rows = snapshot["series"]["market800_pb"]["observations"]
    pb = pd.Series([r["value"] for r in rows], index=pd.DatetimeIndex([r["date"] for r in rows]), dtype=float)
    pb = pb.where(pb > 0)
    median = pb.rolling(WINDOW, min_periods=WINDOW).median()
    ratio = pb / median
    history = pd.DataFrame({"pb":pb, "median":median, "pb_cycle":5-5*np.tanh(np.log(ratio)/np.log(SCALE))})
    return history.shift(lag).reindex(pd.DatetimeIndex([r["date"] for r in snapshot["prices"]]))


def frames(snapshot):
    return components(snapshot)[list(COEFFICIENTS)]


def raw_scores(mapped):
    return mapped["pb_cycle"]


def raw_usage(item, target, *, lag=LAG):
    rows = [r for r in item["observations"] if r["date"] <= target and r["value"] is not None]
    dates = [r["date"] for r in item["observations"] if r["date"] <= target]
    day = dates[-1-lag] if len(dates) > lag else None
    latest = max((r["date"] for r in rows), default=None)
    return dict(source_date=day if any(r["date"]==day for r in rows) else None,
                latest_date=latest, lag_sessions=lag, carry_sessions=0)


def validate_snapshot(snapshot, target, now, *, lag=LAG):
    if (snapshot.get("symbol"), snapshot.get("market"), snapshot.get("requested_target")) != (SYMBOL, MARKET, target):
        raise ValueError("PB周期观察标的、市场或交易日不符")
    if snapshot.get("kind") not in {"current_capture","historical_rebuild","controlled"}:
        raise ValueError("PB周期输入类型不符")
    series = snapshot["series"]
    if "market800_pb" not in series or set(series) - {"market800_pb", "cash"}:
        raise ValueError("PB周期必需来源缺失或混入其他来源")
    for stamp in [snapshot["collected_at"], *[item["collected_at"] for item in series.values()]]:
        captured = datetime.fromisoformat(stamp)
        if captured.tzinfo is None or captured > now:
            raise ValueError("采集时间未知或未来")
    prices = snapshot["prices"]
    if [r["date"] for r in prices] != sessions(HISTORY_START, target, MARKET):
        raise ValueError("159361自身行情日期缺失、重复或越界")
    for row in prices:
        if any(type(row.get(k)) not in (float,int) or not math.isfinite(row[k]) or row[k] <= 0
               for k in ("open","close","adj_open","adj_close")):
            raise ValueError("159361开收盘无效")
        if not math.isclose(row["adj_open"]/row["open"], row["adj_close"]/row["close"], rel_tol=1e-10):
            raise ValueError("159361开收盘复权单位不一致")
    pb = series["market800_pb"]
    if (pb["object"],pb["unit"],pb["source"],pb["source_version"]) != (
            "000906","times","lixinger","cn/index/fundamental;pb.mcw;v1"):
        raise ValueError("中证800市净率来源、字段或单位不符")
    rows = pb["observations"]
    if [r["date"] for r in rows] != sessions(PB_START,target,MARKET):
        raise ValueError("中证800市净率日历缺失、重复或越界")
    if any(r["value"] is not None and (type(r["value"]) not in (float,int)
           or not math.isfinite(r["value"]) or r["value"] <= 0) for r in rows):
        raise ValueError("中证800市净率无效")
    if "cash" in series:
        cash = series["cash"]
        days = [r["date"] for r in cash["observations"]]
        if ((cash["object"], cash["unit"]) != ("cn_shibor_3m","percent") or not days
                or days != sorted(set(days)) or days[-1] > target
                or any(type(r["value"]) not in (float,int) or not math.isfinite(r["value"]) for r in cash["observations"])):
            raise ValueError("Shibor3M现金口径或历史记录无效")
    if not math.isfinite(components(snapshot, lag=lag).at[pd.Timestamp(target),"pb_cycle"]):
        raise ValueError("采用日或此前1260个交易日的市净率不完整")
    return digest(definition())


def calculate(snapshot, target, *, lag=LAG):
    row = components(snapshot, lag=lag).loc[pd.Timestamp(target)]
    if not np.isfinite(row.to_numpy()).all():
        raise ValueError("PB周期评分缺少完整采用窗口")
    item = snapshot["series"]["market800_pb"]
    dates = [r["date"] for r in item["observations"] if r["date"] <= target]
    first, last = dates[-WINDOW-lag], dates[-lag-1]
    reference = dict(start=first,end=last,source_date=last,lag_sessions=lag,carry_sessions=0,
                     window_sessions=WINDOW,median=float(row["median"]),ratio=float(row.pb/row["median"]))
    point = dict(series_id="market800_pb",label=DEPENDENCIES["market800_pb"],value=float(row.pb),unit="倍",
                 observation_date=last,adopted_session=target,lag_sessions=lag,carry_sessions=0)
    return [dict(id="pb_cycle",label="中证800市净率相对历史中位数",subscore=float(row.pb_cycle),
                 coefficient=1.,inputs=[point],reference=reference,
                 mapping="5−5×tanh(log(采用市净率/过去1260个交易日市净率中位数)/log(1.5))")]
