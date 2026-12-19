"""Isolated timing candidate for 518850. No changes to the active model or catalog."""

from datetime import date, datetime, time, timedelta

from .feature_research import FrozenObservations
from .feature_timing import LOCAL, instant, resolve_features
from .gold_v18_model import MACRO_KEYS, feature_row
from .market_clock import calendar, sessions

CANDIDATE = "518850-V18-ECB-J4-PIT-exp1"


def rate_rule(grant):
    """Research-only specification. Never reuse the production grant for the new timing."""
    policy = grant["availability_policy"]
    if (grant["asset"], grant["use"], grant["field"], grant["source"]) != ("518850", "量化评分", "DFII10", "fred"):
        raise ValueError("黄金实际利率来源或用途不符")
    if (policy["lag_sessions"], policy["max_staleness"], policy["market"]) != (2, 5, "CN"):
        raise ValueError("原有利率期限已变化")
    spec = dict(
        policy,
        version=CANDIDATE,
        cutoff_local=None,
        join_method="asof",
        lag_sessions=0,
        max_staleness=policy["lag_sessions"] + policy["max_staleness"],
        available_by="decision_at",
        lag_basis="verified_publication",
        period_rule="冻结前实际可见的最新 FRED 期次，沿用原绝对年龄上限",
        source_version="DFII10-PIT-exp1",
    )
    return dict(
        key=CANDIDATE + "/DFII10",
        asset=grant["asset"],
        field=grant["field"],
        source=grant["source"],
        source_version=spec["source_version"],
        unit=grant["unit"],
        availability_policy=spec,
    )


def _clock(day, at):
    t = instant(at).astimezone(LOCAL)
    if t.date().isoformat() != day or not time(17) <= t.time() <= time(19, 30):
        raise ValueError("超出黄金候选的真实收件时段")
    return t


def window_start(day):
    end = date.fromisoformat(day)
    grid = sessions((end - timedelta(days=180)).isoformat(), day, "CN")
    if len(grid) < 61 or grid[-1] != day:
        raise ValueError("缺少完整的60个境内交易日窗口")
    return grid[-61]


class PublishedRates:
    """One period selector, with explicit evidence for first visibility and edition.

    The edition of the earlier endpoint may be corrected later. Its observation
    period is fixed by what was available on that earlier decision date.
    """

    def __init__(self, rule, rows, *, frozen_at=None):
        self.rule = rule
        self.key = rule["key"]
        self.frozen = frozen_at
        self.rows = tuple(rows)
        if any(not r.get("first_available_at") or not r.get("availability_basis") for r in self.rows):
            raise ValueError("必须说明首次可见时间和依据")
        if frozen_at is not None:
            self.archive = FrozenObservations([rule], {self.key: self.rows}, frozen_at=frozen_at)

    def select(self, day, at):
        when = _clock(day, at)
        if self.frozen is None:
            result = resolve_features([self.rule], {self.key: self.rows}, signal_session=day, decision_at=when)
        else:
            result = self.archive.sample(day, when)
        row = result["selected"].get(self.key)
        if not row or row["observation_date"] >= day:
            raise ValueError(f"{day} 无合格的已发布实际利率")
        # The v18 bound counts every CN session strictly after the US observation,
        # including the first session back if the observation fell on a CN holiday.
        grid = calendar("CN").sessions
        age = grid.searchsorted(day, side="right") - grid.searchsorted(row["observation_date"], side="right")
        if age > self.rule["availability_policy"]["max_staleness"]:
            raise ValueError("实际利率超过原有的境内交易日年龄上限")
        return row


def feature_inputs(day, at, current, prior_day, prior_at, prior, ecb, *, prior_edition=None):
    """Identical raw inputs for monthly training points and daily inference."""
    if prior_day != window_start(day):
        raise ValueError("黄金窗口起点并非60个境内交易日前")
    latest = current.select(day, at)
    start = prior.select(prior_day, prior_at)
    if prior_edition is not None:
        if (
            prior_edition["observation_date"] != start["observation_date"]
            or prior_edition.get("withdrawn")
            or not prior_edition.get("received_at")
            or not prior_edition.get("visible_at")
        ):
            raise ValueError("窗口起点版本不符")
        for field in ("source", "source_version", "asset", "unit", "field"):
            if prior_edition.get(field, current.rule.get(field)) != current.rule.get(field):
                raise ValueError("窗口起点来源不符")
        clocks = [
            instant(prior_edition[k]) for k in ("released_at", "received_at", "visible_at") if prior_edition.get(k)
        ]
        if instant(prior_edition["received_at"]) > instant(prior_edition["visible_at"]) or max(clocks) > instant(at):
            raise ValueError("窗口起点修订晚于本次推理")
        start = prior_edition
    if ecb["target"] != day or ecb["reference_cn_session"] != prior_day:
        raise ValueError("汇率窗口不匹配")
    cutoff = datetime.combine(date.fromisoformat(day), time(15), LOCAL)
    if instant(ecb["available_at"]) > cutoff:
        raise ValueError("汇率晚于独立截止点")
    level, base, basket = latest["value"], start["value"], ecb["value"]
    import math

    if any(type(x) not in (int, float) or not math.isfinite(x) for x in (level, base, basket)):
        raise ValueError("黄金特征值无效")
    return {
        k: dict(value=x, target=day, observation_date=obs, previous_date=old)
        for k, x, obs, old in (
            (MACRO_KEYS[0], level, latest["observation_date"], None),
            (MACRO_KEYS[1], level - base, latest["observation_date"], start["observation_date"]),
            (MACRO_KEYS[2], basket, ecb["latest"], ecb["lookback"]),
        )
    }


def model_row(technical, day, macro):
    if any(macro[k]["target"] != day for k in MACRO_KEYS):
        raise ValueError("不能将另一个样本的宏观特征用于当日")
    return feature_row(technical, day, macro)
