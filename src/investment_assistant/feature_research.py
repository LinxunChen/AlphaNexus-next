"""Offline research only. Period selection is identical to live feature resolution."""

from bisect import bisect_right
from copy import deepcopy
from datetime import date

from .feature_timing import instant, resolve_features


class FrozenObservations:
    """Sorted per-purpose observations. Keep all revisions for the selected observation periods."""

    def __init__(self, rules, observations, *, frozen_at):
        self.frozen_at = instant(frozen_at)
        self.rules = tuple(deepcopy(list(rules)))
        if len({rule["key"] for rule in self.rules}) != len(self.rules):
            raise ValueError("研究用途重复")
        self.rows = {}
        for rule in self.rules:
            key = rule["key"]
            periods = {}
            for item in observations.get(key, ()):
                if not item.get("first_available_at") or not item.get("availability_basis"):
                    raise ValueError("研究须逐期记录首次发布时点或推定依据")
                periods.setdefault(item["observation_date"], []).append(dict(item))
            self.rows[key] = sorted(periods), periods

    def sample(self, day, decision_at):
        if instant(decision_at) > self.frozen_at:
            raise ValueError("不能研究冻结以后的样本")
        selected, missing = {}, {}
        for rule in self.rules:
            key = rule["key"]
            dates, periods = self.rows[key]
            for i in range(bisect_right(dates, day) - 1, -1, -1):
                rows = periods[dates[i]]
                if rule["availability_policy"]["join_method"] == "same_session" and dates[i] != day:
                    break
                result = resolve_features(
                    [rule],
                    {key: rows},
                    signal_session=day,
                    decision_at=decision_at,
                    mode="latest_revised",
                    frozen_at=self.frozen_at,
                )
                if key in result["selected"]:
                    selected[key] = result["selected"][key]
                    break
                if key in result["invalid"]:
                    missing.update(result["missing"])
                    break
            if key not in selected and key not in missing:
                missing[key] = "无符合发布期和有效期的观察值"
        return dict(
            mode="latest_revised",
            decision_at=instant(decision_at).isoformat(),
            signal_session=day,
            selected=selected,
            missing=missing,
        )


def training_window(rows, *, start, as_of, feature_names, market):
    """Return eligible labels and a scaler fitted only on this fold. No future price in X."""
    from datetime import timedelta

    import numpy as np

    from .market_clock import calendar, session_close_at, sessions
    from .market_notifications import score_deadline

    cutoff = instant(as_of)
    eligible = []
    for row in rows:
        day = row["signal_session"]
        if day < start or instant(row["decision_at"]) >= cutoff or not row.get("label_end"):
            continue
        end = session_close_at(row["label_end"], market)
        if not end or end > cutoff:
            continue
        if row.get("label_available_at") and instant(row["label_available_at"]) > cutoff:
            continue
        days = sessions(day, (date.fromisoformat(day) + timedelta(days=31)).isoformat(), market)
        close = session_close_at(day, market)
        if (
            not close
            or instant(row["decision_at"]) < close
            or len(days) < 2
            or row["entry_date"] != days[1]
            or instant(row["decision_at"]) > score_deadline(market, day)
            or instant(row["decision_at"]) >= calendar(market).session_open(days[1]).to_pydatetime()
            or row["label_end"] < row["entry_date"]
            or instant(row["decision_at"]) >= end
        ):
            raise ValueError("样本日、入场日或标签兑现日不合法")
        if row["missing"] or not all(f in row["selected"] for f in feature_names):
            continue
        eligible.append(row)
    if not eligible:
        raise ValueError("训练窗没有已兑现的完整样本")
    x = np.array([[r["selected"][k]["value"] for k in feature_names] for r in eligible], dtype=float)
    y = np.array([r["label"] for r in eligible], dtype=float)
    if not np.isfinite(x).all() or not np.isfinite(y).all():
        raise ValueError("训练样本含缺失或非有限值")
    mean, scale = x.mean(axis=0), x.std(axis=0)
    scale[scale == 0] = 1
    return dict(
        sessions=[r["signal_session"] for r in eligible],
        center=mean,
        scale=scale,
        features=(x - mean) / scale,
        labels=y,
    )
