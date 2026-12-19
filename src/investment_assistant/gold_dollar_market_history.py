"""Display history from the ECB reference rates delivered in one verified receipt."""

import csv
import io
import math
import zipfile
from datetime import date, datetime
from functools import lru_cache

from . import gold_dollar_basket_ecb as ecb


def index_points(log_level):
    # DXY's published scaling constant; endpoint_level already applies its six weights.
    level = 50.14348112 * math.exp(log_level)
    if not math.isfinite(level) or level <= 0:
        raise ValueError("美元篮子点位无效")
    return level


@lru_cache(maxsize=4)
def _fixings(raw, end):
    """Use the last 60 expected ECB fixings; gaps stay at their original dates."""
    days = [date.fromisoformat(end)]
    while len(days) < 60:
        days.append(ecb.previous_target(days[-1]))
    values = dict.fromkeys(d.isoformat() for d in reversed(days))
    seen = set()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        (member,) = archive.infolist()
        if member.filename != "eurofxref-hist.csv" or member.file_size > 10_000_000:
            raise ValueError("ECB 参考汇率压缩包身份或长度不符")
        with archive.open(member) as stream:
            rows = csv.DictReader(io.TextIOWrapper(stream, encoding="ascii"), skipinitialspace=True)
            if not rows.fieldnames or any(rows.fieldnames.count(k) != 1 for k in ("Date", *ecb.CODES)):
                raise ValueError("ECB 参考汇率的日期或币种表头异常")
            for row in rows:
                day = row["Date"]
                if day not in values:
                    continue
                if day in seen:
                    values[day] = None
                    continue
                seen.add(day)
                try:
                    rate = ecb.endpoint_level({c: row[c] for c in ecb.CODES})
                    values[day] = index_points(rate["log_level"])
                except (ValueError, TypeError, ArithmeticError):
                    continue
    return tuple(values.items())


def display_history(store, evidence):
    item = next(i for i in evidence["inputs"] if i["source"] == "ECB history" and i["url"] == ecb.ECB_HIST)
    raw = ecb.shared.file_body(store, item, datetime.fromisoformat(evidence["received_at"]))
    rows = _fixings(raw, evidence["latest"]["date"])
    end, level = rows[-1]
    if level != index_points(evidence["latest"]["log_level"]):
        raise ValueError("ECB 走势图末值与已核实点位不一致")
    changes = {}
    for period in (1, 5, 20):
        start, previous = rows[-period - 1]
        changes[str(period)] = {
            "value": level - previous if previous is not None else None,
            "unit": "点",
            "status": "available" if previous is not None else "incomplete_history",
            "start_date": start,
            "end_date": end,
        }
    return {
        "trend": [{"date": d, "value": v} for d, v in rows],
        "changes": changes,
        "day_points": changes["1"]["value"],
    }
