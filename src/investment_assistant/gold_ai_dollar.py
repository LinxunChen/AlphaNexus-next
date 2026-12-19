"""The gold judgment uses the quant model's 15:00 ECB receipt without opening its score."""

from __future__ import annotations

import math
import re
import sqlite3
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

FIELD = "ECB_FIXED6_CHANGE"
ICE = "DX-Y.NYB"
EFFECTIVE_FROM = datetime.fromisoformat("2026-12-08T13:25:00+08:00")
CN = ZoneInfo("Asia/Shanghai")
LABEL = "ECB 六币种美元近60个中国交易日对数变化（正值表示走强）"
UNIT = "对数变化"


def active(symbol, at):
    return symbol == "518850" and at >= EFFECTIVE_FROM


def load_decision(primary, session, frozen_at):
    from . import gold_dollar_basket_ecb as basket
    from .factor_ai_shadow import _policy_at
    from .factor_catalog import eligible_fields
    from .factor_catalog_values import read_ai_fields

    cutoff = datetime.combine(date.fromisoformat(session), time(15), CN)
    decision = dict(
        field=FIELD,
        outcome="omitted",
        source=basket.SOURCE,
        source_version=basket.VERSION,
        cutoff=cutoff.isoformat(),
        frozen_at=frozen_at.astimezone(UTC).isoformat(),
    )
    try:
        policy = _policy_at(frozen_at)
        rule: dict = next((r for r in policy["assets"]["518850"] if r["field"] == FIELD), {}) if policy else {}
        decision.update(
            input_policy=policy["version"] if policy else None, qualification_id=rule.get("qualification_id")
        )
        if (rule.get("role"), rule.get("source"), rule.get("source_version")) != (
            "optional",
            basket.SOURCE,
            basket.VERSION,
        ):
            return {**decision, "reason": "当时的黄金 AI 输入清单未准用该 ECB 字段"}
        allowed = next(
            (
                q
                for q in eligible_fields(frozen_at, "518850", "AI评分")
                if (q["field"], q["key"], q["source"], q["source_version"])
                == (FIELD, rule.get("qualification_id"), basket.SOURCE, basket.VERSION)
            ),
            None,
        )
        if not allowed:
            return {**decision, "reason": "黄金 AI 用途的 ECB 资格缺失或版本不符"}
        row = read_ai_fields(primary, "518850", session, frozen_at, [allowed])[FIELD]
        if row["status"] != "passed":
            return {**decision, "reason": row["reason"]}
        used = dict(
            decision,
            outcome="used",
            reason=row["reason"],
            value=row["value"],
            revision=row["revision"],
            receipt_id=row["evidence"]["receipt_id"],
            collected_at=row["collected_at"],
            start_date=row["window"]["start_date"],
            observation_date=row["observation_date"],
        )
        validate_metric(metric(used), session, frozen_at)
        if used["revision"] != used["receipt_id"] or row["window"]["end_date"] != used["observation_date"]:
            raise ValueError("ECB receipt identity mismatch")
        return used
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error) as exc:
        return {**decision, "reason": "ECB 资格或当日实收原件核验未通过：" + type(exc).__name__}


def metric(decision):
    card = dict(
        key=FIELD, group="macro", subject=FIELD, label=LABEL, status="missing", unit=UNIT, date=None, value=None
    )
    if not decision or decision["outcome"] != "used":
        return card
    return {
        **card,
        "status": "current",
        "date": decision["observation_date"],
        "value": decision["value"],
        "window_start": decision["start_date"],
        "source": decision["source"],
        "source_version": decision["source_version"],
        "revision": decision["revision"],
        "collected_at": decision["collected_at"],
    }


def validate_metric(card, session, frozen_at):
    """Check the narrow model-facing schema again on dequeue, including the quant cutoff."""
    from . import gold_dollar_basket_ecb as basket

    empty = metric(None)
    if card == empty:
        return
    latest, old = [obs.isoformat() for _, obs in basket.dates_for(session)]
    if (
        set(card) != set(empty) | {"window_start", "source", "source_version", "revision", "collected_at"}
        or any(card[k] != empty[k] for k in ("label", "key", "subject", "group", "unit"))
        or (card["status"], card["source"], card["source_version"]) != ("current", basket.SOURCE, basket.VERSION)
        or (card["date"], card["window_start"]) != (latest, old)
        or type(card["value"]) not in (float, int)
        or not math.isfinite(card["value"])
        or not re.fullmatch("[0-9a-f]{64}", str(card["revision"]))
    ):
        raise ValueError("黄金 AI 的 ECB 输入身份或窗口不符")
    stamp = datetime.fromisoformat(card["collected_at"])
    if stamp.utcoffset() is None or stamp > min(frozen_at, datetime.combine(date.fromisoformat(session), time(15), CN)):
        raise ValueError("黄金 AI 的 ECB 回执晚于量化取数截止时间")


def inspect_input(primary, session, snapshot, metadata, frozen_at):
    decision = load_decision(primary, session, frozen_at)
    recorded = metadata.get("factor_inputs", {}).get(FIELD)
    cards = [m for m in snapshot["metrics"] if m["key"] in (ICE, FIELD)]
    if cards != [metric(decision)] or recorded != decision:
        return dict(field=FIELD, status="invalid", reason="黄金 AI 的美元输入或冻结凭证与同日 ECB 原件复核不符")
    return dict(
        field=FIELD,
        status=decision["outcome"],
        reason=decision["reason"],
        qualification_id=decision.get("qualification_id"),
        receipt_id=decision.get("receipt_id"),
    )


def expected_fields(fields, symbol, at):
    if not active(symbol, at):
        return fields
    return [f for f in fields if not f.startswith(ICE + ".")] + [FIELD]
