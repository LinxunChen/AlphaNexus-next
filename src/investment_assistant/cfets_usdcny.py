"""CFETS onshore USD/CNY at 16:30 Beijing. The public file contains only its latest close."""

import hashlib
import json
import math
import re
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .market_clock import calendar, sessions
from .source_errors import SourceReadError

KEY = "CFETS_USDCNY_1630"
VERSION = "cfets-usdcny-1630-v1"
URL = "https://www.chinamoney.com.cn/r/cms/www/chinamoney/data/fx/rfx-Dollar-close-rate.json"
DEFINITION = "https://www.chinamoney.com.cn/chinese/rdgz/20221230/2526857.html"
ZONE = ZoneInfo("Asia/Shanghai")
CLOSE = time(16, 30)
METHOD = "中国外汇交易中心公布的北京时间16:30在岸即期收盘价，每1美元折合的人民币元数。"
SLOTS = (0, 5, 20, 60, 360)
CONTRACT_PATH = Path(__file__).resolve().parents[2] / "config/source-admission.json"


def enabled():
    # Gate acquisition before the GET, including explicit/manual refresh.
    # Publication still verifies the full source policy and all original receipts.
    try:
        policy = json.loads(CONTRACT_PATH.read_bytes())
        rule = policy["bindings"]["dashboard/" + KEY]
        return rule["status"] == "existing_primary" and rule["expected"]["source"] == "cfets"
    except (KeyError, TypeError, ValueError, OSError):
        return False


def closing_at(day):
    return datetime.combine(date.fromisoformat(day), CLOSE, ZONE)


def target_session(now):
    if now.tzinfo is None:
        raise ValueError("CFETS requires an aware clock")
    local = now.astimezone(ZONE)
    day = local.date() if local.time() >= CLOSE else local.date() - timedelta(days=1)
    return calendar("CN").date_to_session(day.isoformat(), direction="previous").date().isoformat()


def refresh_ready(day, now, runs, saved):
    current = bool(saved and saved.get("observations") and saved["observations"][-1].get("date") == day)
    if current:
        # A single late same-day revision check also survives a restart.
        last = datetime.fromisoformat(saved["collected_at"])
        final = closing_at(day) + timedelta(minutes=SLOTS[-1])
        return final <= now and last < final and not any(datetime.fromisoformat(r["started_at"]) >= final for r in runs)
    slots = [closing_at(day) + timedelta(minutes=m) for m in SLOTS]
    due = [slot for slot in slots if slot <= now]
    return bool(due) and len(runs) < len(slots) and all(datetime.fromisoformat(r["started_at"]) < due[-1] for r in runs)


def _unique(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate CFETS response field")
    return result


def original_row(raw_text, collected_at):
    if not isinstance(raw_text, str) or len(raw_text) > 8192:
        raise ValueError("invalid CFETS raw response")
    data = json.loads(raw_text, object_pairs_hook=_unique)
    head, body = data["head"], data["data"]
    if head.get("rep_code") != "200" or head.get("provider") != "CWAP" or head.get("version") != "2.0":
        raise ValueError("CFETS response provider, version or business status invalid")
    day = body["lastDate"]
    if date.fromisoformat(day).isoformat() != day or date.fromisoformat(day).strftime("%d/%m/%Y") != body.get(
        "lastDateEn"
    ):
        raise ValueError("CFETS response dates disagree")
    if not calendar("CN").is_session(day):
        raise ValueError("CFETS observation outside onshore business days")
    stamp = head["ts"]
    if type(stamp) is not int:
        raise ValueError("CFETS missing response timestamp")
    released = datetime.fromtimestamp(stamp / 1000, UTC)
    collected = datetime.fromisoformat(collected_at)
    if (
        collected.tzinfo is None
        or released > collected
        or released.astimezone(ZONE).date().isoformat() != day
        or released < closing_at(day)
    ):
        raise ValueError("CFETS response timestamp does not establish a visible 16:30 close")
    price = body["closeSpotPrice"]
    if not isinstance(price, str) or not re.fullmatch(r"\d{1,3}\.\d{1,8}", price) or float(price) <= 0:
        raise ValueError("CFETS closeSpotPrice must be a positive decimal")
    return {
        "date": day,
        "value": float(price),
        "source_available_at": released.isoformat(),
        "collected_at": collected_at,
        "raw_sha256": hashlib.sha256(raw_text.encode()).hexdigest(),
        "raw_response_text": raw_text,
    }


def capture(target, read, *, clock=lambda: datetime.now(UTC)):
    raw = read(URL, max_bytes=8192)
    collected_at = clock().astimezone(UTC).isoformat()
    row = original_row(raw.decode("utf-8"), collected_at)
    if row["date"] != target:
        raise SourceReadError(
            {
                "source": "cfets",
                "stage": "records",
                "classification": "source_target_mismatch",
                "target": target,
                "date": row["date"],
                "raw_sha256": row["raw_sha256"],
                "immediate_retry": False,
            },
            message=f"在岸16:30收盘价要求 {target}，交易中心当前返回 {row['date']}。",
        )
    return {
        "kind": "series",
        "market": "CN",
        "calendar": "CN",
        "subject": "USD/CNY",
        "unit": "CNY/USD",
        "source": "cfets",
        "source_version": VERSION,
        "source_url": URL,
        "definition_url": DEFINITION,
        "terms": "中国外汇交易中心市场数据，正式自动取得与使用须符合授权范围。",
        "method": METHOD,
        "history_start": target,
        "observations": [row],
        "source_window": {"kind": "latest_close", "day": target},
        "collected_at": collected_at,
        "source_available_at": row["source_available_at"],
        "raw_sha256": row["raw_sha256"],
    }


def verify(payload):
    expected = {
        "kind": "series",
        "market": "CN",
        "calendar": "CN",
        "subject": "USD/CNY",
        "unit": "CNY/USD",
        "source": "cfets",
        "source_version": VERSION,
        "source_url": URL,
        "definition_url": DEFINITION,
    }
    if any(payload.get(k) != v for k, v in expected.items()):
        raise ValueError("CFETS source identity mismatch")
    rows = payload["observations"]
    if not rows:
        raise ValueError("CFETS has no original close")
    dates = []
    for r in rows:
        if (
            not isinstance(r, dict)
            or type(r.get("value")) not in (int, float)
            or not math.isfinite(r["value"])
            or r["value"] <= 0
        ):
            raise ValueError("CFETS adopted close must be positive and finite")
        if r != original_row(r["raw_response_text"], r["collected_at"]):
            raise ValueError("CFETS adopted close disagrees with original")
        dates.append(r["date"])
    latest = rows[-1]
    if (
        dates != sorted(set(dates))
        or payload.get("history_start") != dates[0]
        or payload.get("source_window") != {"kind": "latest_close", "day": dates[-1]}
        or payload.get("target", dates[-1]) != dates[-1]
        or any(payload.get(k) != latest[k] for k in ("source_available_at", "collected_at", "raw_sha256"))
    ):
        raise ValueError("CFETS retained period or timestamp mismatch")
    return latest["raw_sha256"]


def retain(raw, previous):
    from .source_admission import _hash

    verify(raw)
    if not previous:
        return raw
    proof = previous.get("source_admission") or {}
    if proof.get("binding") != "dashboard/" + KEY or proof.get("payload_sha256") != _hash(
        {k: v for k, v in previous.items() if k != "source_admission"}
    ):
        raise ValueError("CFETS preceding publication has no intact admission")
    verify(previous)
    fresh = raw["observations"][-1]
    if previous["observations"][-1]["date"] > fresh["date"]:
        raise ValueError("CFETS source day regressed")
    # Earlier versions of the same business date remain in immutable publications and attempt logs.
    rows = [r for r in previous["observations"] if r["date"] < fresh["date"]] + [fresh]
    return {**raw, "observations": rows, "history_start": rows[0]["date"]}


def change(rows, target, periods):
    cal = calendar("CN")
    end = cal.date_to_session(target, direction="previous")
    start = cal.session_offset(end, -periods).date().isoformat()
    days = sessions(start, target, "CN")
    closes = {r["date"]: r["value"] for r in rows if type(r.get("value")) in (float, int) and math.isfinite(r["value"])}
    missing = [day for day in days if day not in closes]
    if not rows or start < rows[0]["date"]:
        status, reason = "insufficient_history", f"同口径收盘价尚在积累，需{periods + 1}个报价日。"
    elif missing:
        status, reason = "incomplete_history", "缺少在岸16:30收盘价：" + "、".join(missing) + "。"
    else:
        status, reason = "available", None
    return {
        "method": "cfets_close_dates",
        "unit": "CNY/USD",
        "periods": periods,
        "target_date": target,
        "start_date": start,
        "end_date": target,
        "expected_observations": len(days),
        "observations": len(days) - len(missing),
        "missing_dates": missing,
        "value": closes[target] - closes[start] if status == "available" else None,
        "status": status,
        "reason": reason,
    }
