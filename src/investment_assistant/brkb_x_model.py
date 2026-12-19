"""Fixed v20 BRK-B X: causal quarterly vintages and own daily market cap."""

import math
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from .market_clock import calendar, sessions

SYMBOL = "BRK-B"
MARKET = "US"
CURRENCY = "USD"
VERSION = "BRK-B-X-v1"
HISTORY_START = "2004-01-02"
TRACKING_START = "2007-06-01"
SEED_EXCLUDE_LATEST = True
COEFFICIENTS = {"operating_ex_insurance_investment::high": 1.0}
DEPENDENCIES = {
    "price": "BRK-B自身收盘价",
    "financials": "发行人经营盈利及保险投资收益/期末等价B股",
    "cash": "DFF现金参考（仅账户）",
}
BUNDLE = Path(__file__).resolve().parents[2] / "data/local-artifacts/brkb-x-launch-v1/bundle"


def definition():
    return dict(
        symbol=SYMBOL,
        market=MARKET,
        currency=CURRENCY,
        version=VERSION,
        coefficients=COEFFICIENTS,
        mapping=dict(
            baseline=5,
            clip=[0, 10],
            allocation=".5+.05*score",
            window_quarters=12,
            require_prior_periods=13,
            formula="5+5*tanh(((annualized_T-annualized_I)/(current_B_close*same_report_equivalent_B_shares)-0.02)/0.02)",
            center=0.02,
            scale=0.02,
            financial_expiry_calendar_days=180,
            financial_clock="filed+1calendar day, first native session; actual acquisition/admission required",
        ),
        research_reference="BRK-B earnings-components-v20 X; cumulative163",
        evaluation="score-review-standard-v6",
        score_quality="asset-score-quality-v3",
        cash="DFF percent;lag2 carry5 US sessions;ACT365 account contract",
        meaning="fixed economic yield ordering only; midpoint is 2 percent earnings yield, not expected return or probability",
        formal_promotion=False,
    )


def financial_values(reports):
    known = {}
    values = {}
    for r in sorted(reports, key=lambda r: (r["effective_date"], r["report_date"])):
        p = pd.Period(r["report_date"], freq="Q")
        if p in known:
            raise ValueError("财报重述/重复期间须单独审核，不覆写旧版本")
        known[p] = r
        if all(p - i in known for i in range(13)):
            total = {}
            for field in ["reported_operating_ytd_million", "investment_income_aftertax_ytd_million"]:
                q = []
                for i in range(12):
                    item = known[p - i]
                    value = item[field]
                    if (p - i).quarter != 1:
                        value -= known[p - i - 1][field]
                    q.append(value)
                total[field] = sum(q) * 1e6 / 3
            values[r["accession"]] = {
                **total,
                "core_annualized_usd": total["reported_operating_ytd_million"]
                - total["investment_income_aftertax_ytd_million"],
            }
    return values


def aligned_financials(snapshot):
    prices = pd.DataFrame(snapshot["prices"]).set_index("date")
    dates = prices.index.astype(str)
    reports = snapshot["series"]["financials"]["reports"]
    values = financial_values(reports)
    timeline = sorted(reports, key=lambda r: r["effective_date"])
    j = 0
    active: dict = {}
    rows = []
    for day in dates:
        while j < len(timeline) and timeline[j]["effective_date"] <= day:
            active = timeline[j]
            j += 1
        valid = active and (pd.Timestamp(day) - pd.Timestamp(active["report_date"])).days <= 180
        v = values.get(active["accession"], {}) if valid else {}
        rows.append(
            dict(
                date=day,
                accession=active["accession"] if valid else None,
                yield_value=v.get("core_annualized_usd", np.nan)
                / (float(prices.loc[day, "close"]) * active["equivalent_b_shares"])
                if valid
                else np.nan,
                annualized_x=v.get("core_annualized_usd", np.nan),
                shares=active["equivalent_b_shares"] if valid else np.nan,
            )
        )
    return pd.DataFrame(rows).set_index("date")


def frames(snapshot):
    f = aligned_financials(snapshot)
    result = pd.DataFrame({next(iter(COEFFICIENTS)): 5 + 5 * np.tanh((f.yield_value - 0.02) / 0.02)})
    result.index = pd.DatetimeIndex(result.index)
    return result


def raw_scores(mapped):
    return mapped[next(iter(COEFFICIENTS))]


def raw_usage(item, target):
    if item["object"] == "DFF":
        from .r006_model import _aligned

        raw = pd.Series({r["date"]: r["value"] for r in item["observations"]}, dtype=float)
        raw.index = pd.DatetimeIndex(raw.index)
        grid = pd.DatetimeIndex(sessions(str(raw.index.min().date()), target, "US"))
        value = _aligned(raw, grid).loc[pd.Timestamp(target)]
        if not np.isfinite(value):
            raise ValueError("DFF现金缺失/过期")
        return dict(source_date=str(raw.index[-1].date()), latest_date=target, lag_sessions=2, carry_sessions=0)
    visible = [r for r in item["reports"] if r["effective_date"] <= target]
    if not visible:
        raise ValueError("无可见财报")
    r = max(visible, key=lambda r: r["report_date"])
    age = (pd.Timestamp(target) - pd.Timestamp(r["report_date"])).days
    if age > 180:
        raise ValueError("财报已超过180天有效期")
    return dict(
        source_date=r["report_date"],
        latest_date=target,
        financial_report_date=r["report_date"],
        lag_sessions=0,
        carry_sessions=age,
    )


def validate_snapshot(snapshot, target, now):
    if (
        snapshot.get("kind") not in {"current_capture", "controlled"}
        or snapshot.get("symbol") != SYMBOL
        or snapshot.get("market") != "US"
        or snapshot.get("currency") != "USD"
    ):
        raise ValueError("BRK-B输入身份/币种/原始类型不符")

    def stamp(s):
        t = datetime.fromisoformat(s)
        if t.tzinfo is None or t > now:
            raise ValueError("输入获取时间未知或在未来")
        return t

    stamp(snapshot["collected_at"])
    prices = snapshot["prices"]
    dates = [r["date"] for r in prices]
    if not dates or dates != sessions(HISTORY_START, target, "US") or dates[-1] != target:
        raise ValueError("BRK-B原生日历不完整或当前价格未到")
    if calendar("US").session_close(target).to_pydatetime() >= now:
        raise ValueError("当日未收盘")
    for r in prices:
        for k in ["open", "close", "adj_open", "adj_close"]:
            v = r.get(k)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
                raise ValueError("BRK-B价格/单位无效")
    if not {"financials", "cash"} == set(snapshot["series"]):
        raise ValueError("BRK-B依赖集合不符")
    item = snapshot["series"]["financials"]
    stamp(item["collected_at"])
    if item.get("object") != "BRK-B_original_issuer_operating" or item.get("unit") != "USD_million_current_B_shares":
        raise ValueError("季度财报口径/单位不符")
    reports = item["reports"]
    periods = []
    for r in reports:
        periods.append(r["report_date"])
        d = pd.Timestamp(r["report_date"])
        if d.date().isoformat() != str(d.to_period("Q").end_time.date()) or r["effective_date"] <= r["report_date"]:
            raise ValueError("财报期间/可用日期无效")
        for k in ["reported_operating_ytd_million", "investment_income_aftertax_ytd_million", "equivalent_b_shares"]:
            v = r[k]
            if (
                isinstance(v, bool)
                or not isinstance(v, (int, float))
                or not math.isfinite(v)
                or (k == "equivalent_b_shares" and v <= 0)
            ):
                raise ValueError("缺季度字段或股数无效")
    if len(set(periods)) != len(periods):
        raise ValueError("季度冲突须审核")
    receipt = item.get("verification", {})
    if (
        receipt.get("status") != "passed"
        or receipt.get("latest_report_date") != max(periods)
        or receipt.get("latest_accession") != reports[-1]["accession"]
    ):
        raise ValueError("最新财报尚未核对准入")
    stamp(receipt["checked_at"])
    raw_usage(item, target)
    value = frames(snapshot).loc[pd.Timestamp(target)].iloc[0]
    if not np.isfinite(value):
        raise ValueError("12季度预热或季度序列不足")
    # Cash belongs to the independent account contract and must retain its actual receipt.
    cash = snapshot["series"]["cash"]
    stamp(cash["collected_at"])
    if cash.get("object") != "DFF" or cash.get("unit") != "percent":
        raise ValueError("现金身份不符")
    raw_usage(cash, target)
    return {
        "status": "passed",
        "financial_report": max(periods),
        "score_input": "quarterly issuer profits and own close",
    }


def calculate(snapshot, target):
    row = aligned_financials(snapshot).loc[target]
    reports = snapshot["series"]["financials"]["reports"]
    r = next(r for r in reports if r["accession"] == row.accession)
    v = float(5 + 5 * np.tanh((row.yield_value - 0.02) / 0.02))
    if not math.isfinite(v):
        raise ValueError("X当前不可计算")
    return [
        dict(
            id=next(iter(COEFFICIENTS)),
            label="扣保险投资收益后的经营盈利收益率",
            subscore=v,
            coefficient=1.0,
            mapping="12季度公司经营利润减保险税后投资收益年化/同报告等价B股市值；5+5*tanh((盈利收益率-2%)/2%)",
            inputs=[
                dict(
                    series_id="own_close",
                    label="BRK-B自身收盘价",
                    value=next(r["close"] for r in snapshot["prices"] if r["date"] == target),
                    unit="USD/股",
                    observation_date=target,
                    adopted_session=target,
                    lag_sessions=0,
                    carry_sessions=0,
                ),
                dict(
                    series_id="financials",
                    label="12季度年化扣保险投资收益盈利",
                    value=float(row.annualized_x),
                    unit="USD",
                    observation_date=r["report_date"],
                    adopted_session=target,
                    lag_sessions=0,
                    carry_sessions=(pd.Timestamp(target) - pd.Timestamp(r["report_date"])).days,
                ),
            ],
            reference=dict(
                derived_value=float(row.yield_value),
                center=0.02,
                scale=0.02,
                source_date=r["report_date"],
                accession=r["accession"],
                equivalent_b_shares=float(row.shares),
                annualized_profit_usd=float(row.annualized_x),
                interpretation="5分对应2%盈利收益率，非正常未来收益或胜率；年份依赖与三年弱势保留",
            ),
        )
    ]
