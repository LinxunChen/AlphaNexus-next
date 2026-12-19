"""Reproduce the H.10 six-currency basket from dated releases and FRED vintages."""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import re
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from .market_clock import sessions
from .source_calendars import _federal_holidays

VERSION = "h10-six-fx-cn60-asof-v1"


def basket_definition():
    """Both dictionaries are executable parts of the versioned L2 formula."""
    return {
        "weights": {
            "DEXUSEU": -0.576,
            "DEXJPUS": 0.136,
            "DEXUSUK": -0.119,
            "DEXCAUS": 0.091,
            "DEXSDUS": 0.042,
            "DEXSZUS": 0.036,
        },
        "countries": {
            "EMU MEMBERS": ("DEXUSEU", "EURO"),
            "JAPAN": ("DEXJPUS", "YEN"),
            "UNITED KINGDOM": ("DEXUSUK", "POUND"),
            "CANADA": ("DEXCAUS", "DOLLAR"),
            "SWEDEN": ("DEXSDUS", "KRONA"),
            "SWITZERLAND": ("DEXSZUS", "FRANC"),
        },
    }


WEIGHTS = basket_definition()["weights"]
COUNTRIES = basket_definition()["countries"]
BASE = "https://www.federalreserve.gov/releases/h10/"
FRED = "https://api.stlouisfed.org/fred/series/observations"
CN = ZoneInfo("Asia/Shanghai")
NY = ZoneInfo("America/New_York")


def default_store(db):
    return Path(db).parent / "local-artifacts/factor-library/gold-dollar-basket-v1"


def source_dates(day):
    label = date.fromisoformat(day)
    calendar = sessions((label - timedelta(days=180)).isoformat(), day, "CN")
    if len(calendar) < 61 or calendar[-1] != day:
        raise ValueError("评分日期须为有完整60日窗口的境内交易日")
    return label, date.fromisoformat(calendar[-61])


def due_release(day):
    """Previous public reporting week; Monday 16:15 NY, federal holiday defers to next business day."""
    prior = day - timedelta(days=1)
    monday = prior - timedelta(days=prior.weekday())
    holidays = _federal_holidays((monday - timedelta(days=8)).isoformat(), (monday + timedelta(days=9)).isoformat())
    for start in (monday, monday - timedelta(days=7)):
        candidate = start
        while candidate.weekday() >= 5 or candidate.isoformat() in holidays:
            candidate += timedelta(days=1)
        if candidate <= prior:
            return candidate
    raise ValueError("缺 H.10 发布时间")


def board_report(raw, nominal):
    soup = BeautifulSoup(raw, "html.parser")
    match = re.search(
        r"Release Date:\s*(?:[A-Za-z]+,\s*)?([A-Za-z]+\s+\d{1,2},\s+\d{4})", soup.get_text(" ", strip=True), re.I
    )
    if not match:
        raise ValueError("H.10 原件缺正文版本日")
    edition = datetime.strptime(match[1], "%B %d, %Y").date()
    if not 0 <= (edition - nominal).days <= 62:
        raise ValueError("H.10 正文发布或更正版本异常")
    observations: dict[str, dict]
    columns: list[str]
    observations, columns, seen = {}, [], set()
    for row in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
        if len(cells) < 4:
            continue
        if [c.upper() for c in cells[:2]] == ["COUNTRY", "CURRENCY"]:
            if columns:
                raise ValueError("H.10 表头重复")
            for value in cells[2:]:
                month, number = value.split()
                m = datetime.strptime(month[:3], "%b").month
                obs = date(nominal.year - int(m > nominal.month), m, int(number))
                if not 0 < (nominal - obs).days < 15:
                    raise ValueError("H.10 表头观察日错误")
                columns.append(obs.isoformat())
            if columns != sorted(set(columns)):
                raise ValueError("H.10 观察日重复或乱序")
        country = COUNTRIES.get(cells[0].strip("* ").upper())
        if country is None:
            continue
        series, unit = country
        if series in seen or cells[1].upper() != unit or len(cells[2:]) != len(columns):
            raise ValueError("H.10 币种、单位或观察日不符")
        seen.add(series)
        for day, cell in zip(columns, cells[2:], strict=True):
            if cell in {"ND", "NA", "N/A", "."}:
                continue
            rate = float(cell)
            if not math.isfinite(rate) or rate <= 0:
                raise ValueError("H.10 原值无效")
            observations.setdefault(day, {})[series] = rate
    if seen != WEIGHTS.keys() or not observations:
        raise ValueError("H.10 周报不含完整六币种")
    return edition, observations


def fred_rows(raw, params):
    doc = json.loads(raw)
    if (
        doc.get("offset") != 0
        or doc.get("count") != len(doc["observations"])
        or not doc["count"]
        or any(
            doc.get(k) != params[k]
            for k in ("units", "realtime_start", "realtime_end", "observation_start", "observation_end", "output_type")
        )
    ):
        raise ValueError("FRED 返回了不同窗口或未读完整")
    out: dict[str, list[tuple]] = {}
    for row in doc["observations"]:
        day, start, end = (date.fromisoformat(row[k]).isoformat() for k in ("date", "realtime_start", "realtime_end"))
        if (
            not params["observation_start"] <= day <= params["observation_end"]
            or not params["realtime_start"] <= start <= end <= params["realtime_end"]
        ):
            raise ValueError("FRED 观察或版本越界")
        if row["value"] == ".":
            continue
        value = float(row["value"])
        if not math.isfinite(value) or value <= 0:
            raise ValueError("FRED 汇率值不合法")
        out.setdefault(day, []).append((start, end, value))
    return out


def endpoint(board, alfred, publication_asof, *, obs=None):
    edition, observed = board
    dates = [obs] if obs else sorted(observed, reverse=True)
    for day in dates:
        rates, versions = {}, {}
        published_board = edition.isoformat() <= publication_asof
        for series in WEIGHTS:
            versions_here = [v for v in alfred[series].get(day, []) if v[0] <= publication_asof <= v[1]]
            official = observed.get(day, {}).get(series) if published_board else None
            if len(versions_here) > 1:
                raise ValueError("FRED 当期版本冲突")
            if versions_here:
                a, b, value = versions_here[0]
                if official is not None and official != value:
                    raise ValueError("FRED 与可见的官方周报不同值")
                versions[series] = {"source": "ALFRED", "from": a, "through": b}
                rates[series] = value
            elif official is not None:
                versions[series] = {"source": "Board H.10", "edition": edition.isoformat()}
                rates[series] = official
        if len(rates) == 6:
            return {
                "date": day,
                "rates": rates,
                "versions": versions,
                "log_level": math.log(50.14348112) + sum(WEIGHTS[s] * math.log(rates[s]) for s in WEIGHTS),
            }
        if rates or (published_board and observed.get(day)):
            raise ValueError("周报最新观察窗口不完整，停止使用")
    raise ValueError("无合格周报观察日")


def basket_value(day, fred, boards):
    current, old = source_dates(day)
    releases = [due_release(d).isoformat() for d in (current, old)]
    asof = (current - timedelta(days=1)).isoformat()
    old_asof = (old - timedelta(days=1)).isoformat()
    now = endpoint(boards[releases[0]], fred, asof)
    previous_board = boards[releases[1]]
    anchor = endpoint(previous_board, fred, old_asof)
    previous = endpoint(previous_board, fred, asof, obs=anchor["date"])
    return {
        "value": now["log_level"] - previous["log_level"],
        "latest": now,
        "lookback": previous,
        "reference_cn_session": old.isoformat(),
        "anchor_versions": anchor["versions"],
        "expected_weekly_editions": releases,
        "vintage_asof": asof,
    }


def file_body(store, item, cutoff):
    received = datetime.fromisoformat(item["received_at"])
    if received.utcoffset() is None or received > cutoff:
        raise ValueError("原件实际收件晚于截止")
    checksum = item["sha256"]
    if not re.fullmatch("[0-9a-f]{64}", checksum):
        raise ValueError("回执指纹异常")
    raw = gzip.decompress((store / "originals" / (checksum + ".gz")).read_bytes())
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError("原件指纹不符")
    return raw


def decode(store, receipt, day, cutoff):
    stamp = datetime.fromisoformat(receipt["received_at"])
    if receipt["version"] != VERSION or receipt["day"] != day or stamp.utcoffset() is None or stamp > cutoff:
        raise ValueError("输入包版本、日期或收件时点不符")
    dates = source_dates(day)
    expected = {due_release(d).isoformat() for d in dates}
    fred, boards = {}, {}
    for item in receipt["inputs"]:
        raw = file_body(store, item, stamp)
        if item["source"] == "ALFRED":
            p = item["params"]
            series = p["series_id"]
            if item["url"] != FRED or series not in WEIGHTS or series in fred:
                raise ValueError("FRED 原件身份不符")
            if (
                p["realtime_end"] < (dates[0] - timedelta(days=1)).isoformat()
                or p["realtime_start"] > (dates[1] - timedelta(days=1)).isoformat()
            ):
                raise ValueError("版本未覆盖两个端点")
            fred[series] = fred_rows(raw, p)
        elif item["source"] == "Board H.10":
            r = item["release"]
            if r not in expected or r in boards or item["url"] != BASE + r.replace("-", "") + "/":
                raise ValueError("周报身份不符")
            board = board_report(raw, date.fromisoformat(r))
            if datetime.combine(board[0], time(16, 15), NY) > datetime.fromisoformat(item["received_at"]):
                raise ValueError("正文发布时间晚于收件")
            boards[r] = board
        else:
            raise ValueError("未知来源")
    if fred.keys() != WEIGHTS.keys() or boards.keys() != expected:
        raise ValueError("缺币种、缺到期周报或60日旧端点")
    return basket_value(day, fred, boards)


def read_feature(store, day, cutoff):
    if cutoff.utcoffset() is None:
        raise ValueError("截止时间需要时区")
    decision = datetime.combine(date.fromisoformat(day), time(15), CN)
    limit = min(decision, cutoff)
    status = {"status": "missing", "version": VERSION, "day": day, "cutoff": limit.isoformat()}
    folder = Path(store) / "receipts" / day
    for p in sorted(folder.glob("*.json"), reverse=True):
        name_time, _, digest = p.stem.rpartition("-")
        if datetime.strptime(name_time, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=UTC) > limit:
            continue
        raw = p.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("美元篮子回执文件被改动")
        receipt = json.loads(raw)
        if datetime.fromisoformat(receipt["received_at"]).astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ") != name_time:
            raise ValueError("美元篮子回执时间不符")
        if receipt["version"] != VERSION or receipt["day"] != day:
            raise ValueError("回执的期限或版本不符")
        if receipt.get("status") == "blocked":
            return {**status, "reason": receipt["reason"], "receipt_id": digest}
        result = decode(Path(store), receipt, day, limit)
        return {
            **status,
            **result,
            "status": "available",
            "received_at": receipt["received_at"],
            "source": "federal-reserve-h10-alfred",
            "inputs": receipt["inputs"],
            "receipt_id": digest,
        }
    return {**status, "reason": "截止前无此评分日的有效输入包"}
