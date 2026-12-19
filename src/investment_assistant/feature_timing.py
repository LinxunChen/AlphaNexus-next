"""One selection algorithm for published periods, frozen research and live inputs.

An observation identifies an economic period. first_available_at concerns the
period, while released_at, received_at and visible_at concern a particular edition.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time
from functools import lru_cache
from zoneinfo import ZoneInfo

from .market_clock import calendar, session_close_at

LOCAL = ZoneInfo("Asia/Shanghai")
VERSION = "feature-timing-v1"
START = "2026-12-15T00:00:00+08:00"


def instant(value):
    t = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if t.utcoffset() is None:
        raise ValueError("时间缺少时区")
    return t.astimezone(UTC)


@lru_cache(maxsize=65536)
def ordinal(market, day):
    """A release on a holiday first belongs to the following trading session."""
    exchange = calendar(market)
    return int(exchange.sessions.searchsorted(day))


def cutoff(policy, session, decision_at):
    from .market_notifications import score_deadline

    end = min(instant(decision_at), score_deadline(policy["market"], session).astimezone(UTC))
    if policy.get("cutoff_local"):
        end = min(
            end,
            datetime.combine(date.fromisoformat(session), time.fromisoformat(policy["cutoff_local"]), LOCAL).astimezone(
                UTC
            ),
        )
    return end


def _age(p, session, observed, period_day):
    if p["join_method"] == "same_session":
        return 0 if observed == session else None
    if p["join_method"] not in {"lagged", "asof"}:
        raise ValueError("未知关联方式")
    if p["age_unit"] == "days":
        age = (date.fromisoformat(session) - date.fromisoformat(observed)).days
    else:
        age = ordinal(p["market"], session) - ordinal(p["market"], period_day)
    lag = p["lag_sessions"]
    if (p["join_method"] == "lagged") != (lag > 0):
        raise ValueError("滞后与关联方式不一致")
    limit = p["max_staleness"]
    return age - lag if age >= lag and (limit is None or age - lag <= limit) else None


def resolve_features(rules, observations, *, signal_session, decision_at, mode="live", frozen_at=None, endpoint=None):
    """Rules and observations are keyed by qualification id, never by display name.

    Callers pass validated observations in original units, including endpoints of
    each dependency. All windows use the same selection clock. A missing required
    input makes this sample unusable; the caller handles waiting/optional groups.
    """
    if mode not in ("live", "latest_revised") or (mode == "latest_revised" and frozen_at is None):
        raise ValueError("研究必须冻结取数版本")
    selected, missing, invalid = {}, {}, []
    date.fromisoformat(signal_session)
    endpoint = endpoint or signal_session
    date.fromisoformat(endpoint)
    if endpoint > signal_session:
        raise ValueError("窗口端点晚于评分日")
    for rule in rules:
        key, p = rule["key"], rule["availability_policy"]
        if key in selected or key in missing:
            raise ValueError("用途重复")
        end = cutoff(p, signal_session, decision_at)
        close = session_close_at(signal_session, p["market"])
        if close is None or instant(decision_at) < close:
            missing[key] = "不在有效的收盘后班次"
            continue
        if p["join_method"] == "same_session" and p.get("lag_sessions"):
            raise ValueError("当日关联不能再次滞后")
        edition_end = instant(frozen_at) if mode == "latest_revised" else end
        candidates = {}
        editions = {}
        for row in observations.get(key, ()):
            day = row["observation_date"]
            date.fromisoformat(day)
            if day > endpoint:
                continue
            if any(
                row.get(k, rule.get(k)) != rule.get(k) for k in ("source", "source_version", "field", "asset", "unit")
            ):
                raise ValueError("特征身份或单位与资格不符")
            first = row.get("first_available_at")
            if not first:
                if mode == "latest_revised" and p["join_method"] != "same_session":
                    raise ValueError("缺少历史发布依据")
                first = session_close_at(day, p["market"]) if p["join_method"] == "same_session" else None
            if p["join_method"] == "same_session":
                close = session_close_at(day, p["market"])
                if not close or close > end:
                    continue
            if first and instant(first) > end:
                continue
            period_day = row.get("period_day", day)
            if period_day > endpoint:
                continue
            age = _age(p, endpoint, day, period_day)
            if age is None:
                continue
            received = row.get("received_at")
            if mode == "live" and (not received or not row.get("visible_at")):
                raise ValueError("缺少实际收件或可用时间")
            clocks = [instant(t) for t in (row.get("released_at"), received, row.get("visible_at")) if t]
            if clocks and max(clocks) > edition_end:
                continue
            if received and row.get("visible_at") and instant(received) > instant(row["visible_at"]):
                raise ValueError("数据可用时间早于收件")
            # Explicit source version time wins over a late retransmission.
            order = instant(row.get("released_at") or received or edition_end)
            existing = candidates.get(day)
            identity = day, order
            contents = row.get("value"), bool(row.get("withdrawn"))
            if editions.setdefault(identity, contents) != contents:
                raise ValueError("同一修订时点存在冲突")
            if not existing or order > existing[0]:
                candidates[day] = (order, row, age)
        if not candidates:
            missing[key] = "未收到符合期次及截止要求的特征"
            continue
        _, row, age = candidates[max(candidates)]
        value = row.get("value")
        if row.get("withdrawn") or type(value) not in (int, float) or not math.isfinite(value):
            invalid.append(key)
            missing[key] = "最新一期撤回、缺失或数值无效"
            continue
        selected[key] = dict(row, age=age, cutoff=end.isoformat(), policy_version=p["version"])
    return dict(
        selected=selected,
        missing=missing,
        invalid=invalid,
        mode=mode,
        signal_session=signal_session,
        decision_at=instant(decision_at).isoformat(),
        version=VERSION,
    )


def check_quant_timing(fields, snapshot, rules, day, now):
    """Reconcile the actual model inputs, including repeated fields at prior endpoints."""
    indexed = {(q["field"], q["source"], q["source_version"]): q for q in rules}
    series = snapshot.get("series", {})
    capture = snapshot.get("collected_at") or snapshot.get("captured_at")
    errors, checks = [], []
    pair = None
    if "cd1y" in series and "cn1y" in series:
        pair = set.intersection(
            *(
                {r["date"] for r in series[name]["observations"] if r.get("value") is not None}
                for name in ("cd1y", "cn1y")
            )
        )
    for f in fields:
        name = f["field"]
        q = indexed.get((name, f["source"], f["source_version"]))
        if not q or "availability_policy" not in q:
            continue
        key = q["key"]
        endpoint = f.get("adopted_session") if name == "DGS2" else day
        observed = f["observation_date"]
        if name == "index_total" and observed != day:
            # The peak is an interior point; the full series and peak are independently recomputed.
            if any(r["date"] == observed and r["value"] == f["value"] for r in series[name]["observations"]):
                continue
            errors.append(name)
            continue
        calculated = f["kind"] == "computed"
        received = (
            now
            if calculated
            else f.get("collected_at") or (snapshot.get("price_capture") or {}).get("latest_response_at") or capture
        )
        items = [] if calculated else series.get(name, {}).get("observations", [])
        try:
            if not received or not endpoint or endpoint > day:
                raise ValueError("缺少收件或端点")
            if name in ("adj_close", "own_close") and instant(received) < session_close_at(
                day, q["availability_policy"]["market"]
            ):
                raise ValueError("早于收盘")
            if items:
                scale = 100 if name in ("ppi", "cd1y", "cn1y") and f["unit"] == "%" else 1
                # Resolve only the trailing sessions needed to select the endpoint.
                relevant = [
                    v for v in items if v["date"] <= endpoint and (name not in ("cd1y", "cn1y") or v["date"] in pair)
                ]
                candidates = [
                    dict(
                        observation_date=v.get("reference_date", v["date"]),
                        period_day=v["date"],
                        value=v["value"] * scale if v["value"] is not None else None,
                    )
                    for v in relevant[-64:]
                ]
            elif q["availability_policy"]["frequency"] == "quarter":
                candidates = [
                    dict(observation_date=v["report_date"], value=v[name])
                    for v in series["financials"]["reports"]
                    if max(v["effective_date"], v.get("revision_effective_date", "")) <= day
                ]
            else:
                candidates = [dict(observation_date=observed, value=f["value"])]
            for candidate in candidates:
                candidate.update(received_at=instant(received).isoformat(), visible_at=instant(received).isoformat())
            # An older DGS2 endpoint uses today's captured series but its own observation horizon.
            result = resolve_features([q], {key: candidates}, signal_session=day, decision_at=now, endpoint=endpoint)
            chosen = result["selected"].get(key)
            if not chosen or chosen["observation_date"] != observed or chosen["value"] != f["value"]:
                errors.append(name)
                continue
            checks.append(
                dict(
                    qualification_id=key,
                    field=name,
                    endpoint=endpoint,
                    revision=f.get("revision") or series.get(name, {}).get("revision"),
                    window=q["availability_policy"]["window"],
                    **chosen,
                )
            )
        except (ValueError, TypeError, KeyError, OverflowError):
            errors.append(name)
    return errors, checks
