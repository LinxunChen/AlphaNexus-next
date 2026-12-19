"""Describe saved input usage without recalculating or changing a score."""

from bisect import bisect_right

from .market_clock import sessions
from .r006_model import MAPPING
from .time_presentation import update_label


def check_previous(conn, score, now):
    """Only publish a change against the exact earlier original still eligible at read time."""
    change = score.get("change") or {}
    current = score.get("explanation") or {}
    if change.get("status") != "available" or current.get("record_kind") != "original":
        return
    import json
    import sqlite3
    from datetime import datetime

    from .score_admission import read_admission, score_eligible

    try:
        day = change["from_date"]
        old = conn.execute("""SELECT observed_at,payload FROM score_records
            WHERE symbol=? AND date=? AND model_version=? AND record_kind='original'
            ORDER BY rowid DESC LIMIT 1""", (current["symbol"], day, current["model_version"])).fetchone()
        if old and datetime.fromisoformat(old[0]) <= now:
            prior = json.loads(old[1])
            keys = ("symbol", "model_version", "model_definition_id", "evaluation_version", "final_score_mapping")
            if (score.get("status") == "current" and prior["date"] == day and prior["score"] == change["previous_score"]
                    and all(prior.get(k) == current.get(k) for k in keys)
                    and read_admission(conn, day, current["model_version"], now=now)
                    and score_eligible(conn, prior, now=now)):
                return
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        # Missing comparison evidence must never hide today's valid original.
        pass
    reason = "前次原始评分未通过有效性核验，暂停比较"
    score.update(change={"status": "unavailable", "reason": reason}, change_summary=reason)


def _monthly_current(row, score, snapshot, limit):
    fresh = ((snapshot or {}).get("collection_freshness") or {}).get("ppi") or {}
    adoption = fresh.get("adoption") or {}
    day = row.get("observation_date") or ""
    return bool(limit and len(day) == 10 and fresh.get("collection_status") == "current"
                and fresh.get("expected_period") == fresh.get("observed_period") == day[:7]
                and row.get("adopted_session") == score.get("date")
                and day <= (row.get("release_date") or "") <= score["date"]
                and row["release_date"] == adoption.get("source_date")
                and row["carry_sessions"] == adoption.get("carry_sessions") <= limit)


def input_usage(score: dict, snapshot: dict | None = None) -> dict:
    if snapshot is None and "input_usage" in score:
        return score["input_usage"]
    explanation = score.get("explanation") or {}
    factors = explanation.get("factors") or []
    carried = []
    unknown = not factors
    for factor in factors:
        inputs = factor.get("inputs") or []
        if factor.get("id") == "us_inflation_expectation_change_20d::high" and snapshot is not None:
            mapped = inflation_usage(snapshot, score["date"])
            if mapped is None:
                unknown = True
            else:
                inputs = mapped
        latest: dict[str, str] = {}
        for row in inputs:
            key = row.get("series_id", "")
            latest[key] = max(latest.get(key, ""), row.get("adopted_session", ""))
        if not inputs:
            unknown = True
        for row in inputs:
            if score.get("model_version") in {"BRK-B-X-v1", "BRK-B-X-CAL-v2", "BRK-B-X-CAL-v3"} and row.get("series_id") == "financials":
                # A current, admitted quarterly vintage is not a delayed daily observation.
                from datetime import date
                try:
                    age = (date.fromisoformat(score["date"]) - date.fromisoformat(row["observation_date"])).days
                    if not 0 <= age <= 180:
                        unknown = True
                except (KeyError, ValueError, TypeError):
                    unknown = True
                continue
            if row.get("series_id") == "adj_close":
                continue  # Price and a historical peak are not forward-filled inputs.
            count = row.get("carry_sessions")
            if not isinstance(count, int) or count < 0:
                unknown = True
                continue
            if count:
                limit = MAPPING["lag"]["carry_sessions"] if score.get("model_version") == "QQQM-R006-v1" else 5 if score.get("model_version") in {"563020-X0599-v1", "563020-SG041-v1", "563020-SG041-CENTER45-OBS-v1", "563020-SG041-CENTER45-OBS-v2", "QQQM-EWPRICE-MACRO4-v1","QQQM-RD-SIMPLE-NEUTRAL-v1","QQQM-RD-CAL-v2", "QQQM-RD-CAL-v3"} else None
                on_schedule = False
                if score.get("model_version") == "159209-PCDD-RESEARCH-OBS-v3":
                    limit = {"ppi": 45, "cd1y": 7, "cn1y": 7}.get(row.get("series_id"))
                    if row.get("series_id") == "ppi":
                        on_schedule = _monthly_current(row, score, snapshot, limit)
                carried.append({**row, **({"on_schedule": True} if on_schedule else {}), "factor": factor["label"], "mapping": factor.get("mapping"), "limit": limit,
                                "remaining": max(0, limit - count) if limit is not None else None,
                                "historical": row.get("adopted_session", "") < latest[row.get("series_id", "")]})
    return {"carried": carried, "unknown": unknown}


def inflation_usage(snapshot: dict, target: str) -> list[dict] | None:
    """Trace only observation/session ages through the frozen two-stage mapping.

    No values, subscore or score are calculated. Both ends must exist for a
    20-session difference; its subsequent lag/carry has its own age clock.
    """
    observations = (snapshot.get("series", {}).get("T10YIE") or {}).get("observations") or []
    observed = sorted({row["date"] for row in observations if row.get("value") is not None and row["date"] <= target})
    if not observed:
        return None
    days = sessions(observed[0], target)
    limit = MAPPING["lag"]["carry_sessions"]
    lag = MAPPING["lag"]["inflation_level"]
    outer_lag = MAPPING["lag"]["valuation_and_rates"]
    period = MAPPING["change_sessions"]
    effective = [bisect_right(days, day) + lag - 1 for day in observed]
    level = {}
    for index in range(len(days)):
        position = bisect_right(effective, index) - 1
        if position >= 0 and index - effective[position] <= limit:
            level[index] = {"series_id": "T10YIE", "label": "十年期通胀预期",
                            "observation_date": observed[position], "adopted_session": days[index],
                            "lag_sessions": lag, "carry_sessions": index - effective[position]}
    changes = [index for index in level if index - period in level and index + outer_lag < len(days)]
    if not changes:
        return None
    endpoint = changes[-1]
    outer_carry = len(days) - 1 - endpoint - outer_lag
    if outer_carry > limit:
        return None
    result = [level[endpoint], level[endpoint - period]]
    if outer_carry:
        result.append({"series_id": "T10YIE_change20", "label": "通胀预期20期变化特征（复合阶段）",
                       "observation_date": days[endpoint], "adopted_session": target,
                       "lag_sessions": outer_lag, "carry_sessions": outer_carry})
    return result


def score_period(asset: dict) -> str:
    score = asset.get("score") or {}
    if score.get("reviewed_gap"):
        return "上次评分"
    state = update_label(score.get("date"), asset)
    if state == "更新时点待核验":
        period = "评分 · 更新时点待核验"
    elif state:
        period = f"上期评分 · {state}"
    elif score.get("status") == "stale":
        period = "上次评分 · 待更新"
    else:
        period = "本期评分"
    return period
