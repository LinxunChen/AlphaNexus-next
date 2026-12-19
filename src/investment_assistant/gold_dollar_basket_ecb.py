"""Receive and read the unused, fixed six-currency ECB reference-rate factor."""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import math
import re
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from dateutil.easter import easter

from . import gold_dollar_basket as shared
from . import gold_dollar_basket_capture as archive

VERSION = "ecb-six-eur-cn60-v1"
SOURCE = "european-central-bank-exr"
FRANKFURT = ZoneInfo("Europe/Berlin")
ECB_HIST = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"
ECB_PDF = "https://www.ecb.europa.eu/stats/exchange/eurofxref/shared/pdf/"
ITALY = "https://tassidicambio.bancaditalia.it/terzevalute-wf-web/rest/v1.0/dailyTimeSeries"
CODES = ("USD", "JPY", "GBP", "CAD", "SEK", "CHF")


def default_store(db):
    return Path(db).parent / "local-artifacts/factor-library/gold-dollar-ecb-v1"


def previous_target(cn_date):
    """Both 15:00 Shanghai cutoffs precede the same date's Frankfurt release."""
    candidate = cn_date - timedelta(days=1)
    while True:
        year = candidate.year
        pascha = easter(year)
        closed = {
            date(year, 1, 1),
            date(year, 5, 1),
            date(year, 12, 25),
            date(year, 12, 26),
            pascha - timedelta(days=2),
            pascha + timedelta(days=1),
        }
        if candidate.weekday() < 5 and candidate not in closed:
            return candidate
        candidate -= timedelta(days=1)


def dates_for(day):
    return [(d, previous_target(d)) for d in shared.source_dates(day)]


def quote(value):
    rate = float(value)
    if not math.isfinite(rate) or rate <= 0:
        raise ValueError("欧洲央行参考汇率须为有限正数")
    return rate


def endpoint_level(rates):
    if set(rates) != set(CODES):
        raise ValueError("欧元报价六币种不完整")
    usd, jpy, gbp, cad, sek, chf = [quote(rates[c]) for c in CODES]
    legs = {"EUR": usd, "JPY": jpy / usd, "GBP": usd / gbp, "CAD": cad / usd, "SEK": sek / usd, "CHF": chf / usd}
    weights = {"EUR": -0.576, "JPY": 0.136, "GBP": -0.119, "CAD": 0.091, "SEK": 0.042, "CHF": 0.036}
    return {"rates_per_eur": rates, "legs": legs, "log_level": sum(w * math.log(legs[c]) for c, w in weights.items())}


def basket_value(day, rates):
    endpoints = []
    for cn_date, expected in dates_for(day):
        key = expected.isoformat()
        if key not in rates:
            raise ValueError("TARGET 应发布当日或60日旧端观察缺失")
        endpoints.append({"date": key, "cn_session": cn_date.isoformat(), **endpoint_level(rates[key])})
    current, old = endpoints
    return {
        "value": current["log_level"] - old["log_level"],
        "latest": current,
        "lookback": old,
        "reference_cn_session": old["cn_session"],
    }


def zip_rows(raw, expected):
    with zipfile.ZipFile(io.BytesIO(raw)) as zipped:
        (member,) = zipped.infolist()
        if member.filename != "eurofxref-hist.csv" or member.file_size > 10_000_000:
            raise ValueError("ECB 参考汇率压缩包身份或长度不符")
        with zipped.open(member) as binary:
            rows = csv.DictReader(io.TextIOWrapper(binary, encoding="ascii"), skipinitialspace=True)
            if not rows.fieldnames or not {"Date", *CODES} <= set(rows.fieldnames):
                raise ValueError("ECB 原始 CSV 缺表头")
            wanted = {}
            for row in rows:
                day = row["Date"]
                if day in expected:
                    if day in wanted:
                        raise ValueError("ECB 有重复日期")
                    wanted[day] = {s: quote(row[s]) for s in CODES}
    if set(wanted) != set(expected):
        raise ValueError("ECB 汇总文件缺少应发布端点")
    return wanted


def dated_pdf(raw, obs, anchor, received, last_modified):
    doc = PdfReader(io.BytesIO(raw), strict=True)
    if len(doc.pages) != 1:
        raise ValueError("ECB 按日公报页数不符")
    lines = doc.pages[0].extract_text().splitlines()
    labels = {f"{obs.day} {obs:%B %Y}", obs.strftime("%d %B %Y")}
    if "Euro Foreign Exchange Reference Rates" not in lines or labels.isdisjoint(lines):
        raise ValueError("ECB PDF 正文观察日期或来源不符")
    metadata = doc.metadata
    if metadata is None:
        raise ValueError("ECB 日期专属 PDF 缺版本时钟")
    created, modified = metadata.creation_date, metadata.modification_date
    http_modified = parsedate_to_datetime(last_modified) if last_modified else None
    if (created is None or modified is None or http_modified is None
            or not all(t.utcoffset() is not None for t in (created, modified, http_modified))):
        raise ValueError("ECB 日期专属 PDF 缺版本时钟")
    if (
        created.astimezone(FRANKFURT).date() != obs
        or created > modified
        or modified > received
        or http_modified < modified
        or http_modified > received
    ):
        raise ValueError("ECB 日期专属 PDF 更正或收件时钟异常")
    publication = max(datetime.combine(obs, time(16), FRANKFURT), modified, http_modified)
    if publication > min(received, datetime.combine(anchor, time(15), shared.CN)):
        raise ValueError("ECB PDF 的公布或更正在对应评分截止后")
    rates = {}
    for line in lines:
        m = re.fullmatch(r"([A-Z]{3})\s+.+?\s+(\d+(?:\.\d+)?)\s*", line.strip())
        if m and m[1] in CODES:
            if m[1] in rates:
                raise ValueError("ECB PDF 含重复币种")
            rates[m[1]] = quote(m[2])
    if set(rates) != set(CODES):
        raise ValueError("ECB PDF 缺六币种")
    return rates, publication.isoformat()


def italian_rows(raw, code, expected):
    doc = json.loads(raw)
    info, rows = doc["resultsInfo"], doc["rates"]
    if info["isoCode"] != code or info["exchangeConventionCode"] != "C" or info["totalRecords"] != len(rows):
        raise ValueError("意大利央行的币种、单位或总数不符")
    selected = {}
    for row in rows:
        key = row["referenceDate"]
        if key in expected:
            if key in selected or row["exchangeConvention"] != "Foreign currency amount for 1 Euro.":
                raise ValueError("意大利央行的日期或报价方向不符")
            selected[key] = quote(row["avgRate"])
    if set(selected) != set(expected):
        raise ValueError("意大利央行分发缺当期或60日旧端")
    return selected


def queries(day):
    dates = [obs for _, obs in dates_for(day)]
    yield {"source": "ECB history", "url": ECB_HIST}
    for obs in dates:
        yield {
            "source": "ECB daily PDF",
            "url": ECB_PDF + obs.strftime("%Y/%m/%Y%m%d.pdf"),
            "observation": obs.isoformat(),
        }
    for code in CODES:
        yield {
            "source": "Banca d'Italia",
            "url": ITALY,
            "params": {
                "startDate": dates[1].isoformat(),
                "endDate": dates[0].isoformat(),
                "baseCurrencyIsoCode": code,
                "currencyIsoCode": "EUR",
                "lang": "en",
            },
        }


def decode(store, receipt, day, cutoff):
    stamp = datetime.fromisoformat(receipt["received_at"])
    decision = datetime.combine(date.fromisoformat(day), time(15), shared.CN)
    if (
        receipt["version"] != VERSION
        or receipt["day"] != day
        or stamp.utcoffset() is None
        or stamp > min(cutoff, decision)
    ):
        raise ValueError("ECB 实收包时点或版本不符")
    required = list(queries(day))
    if len(receipt["inputs"]) != len(required):
        raise ValueError("ECB 需要两端日期专属原件、六币种意央行分发与完整原表")
    dates = {obs.isoformat(): cn for cn, obs in dates_for(day)}
    rates, published = {}, {}
    for spec, item in zip(required, receipt["inputs"], strict=True):
        if any(item.get(k) != v for k, v in spec.items()):
            raise ValueError("ECB 或意大利央行原件身份不符")
        received = datetime.fromisoformat(item["received_at"])
        if received < datetime.fromisoformat(receipt["started_at"]):
            raise ValueError("ECB 原件时间早于采集启动")
        raw = shared.file_body(store, item, stamp)
        if spec["source"] == "ECB history":
            rates = zip_rows(raw, dates)
        elif spec["source"] == "ECB daily PDF":
            key = spec["observation"]
            pdf, published[key] = dated_pdf(raw, date.fromisoformat(key), dates[key], received, item["last_modified"])
            if pdf != rates[key]:
                raise ValueError("ECB 日期专属公报与当前汇总原件不一致")
        else:
            code = spec["params"]["baseCurrencyIsoCode"]
            against = italian_rows(raw, code, dates)
            if any(rates[k][code] != v for k, v in against.items()):
                raise ValueError("独立分发的意大利央行与 ECB 原值不一致")
    return {**basket_value(day, rates), "official_publication_bounds": published}


def read_feature(store, day, cutoff):
    if cutoff.utcoffset() is None:
        raise ValueError("截止时刻需要时区")
    limit = min(cutoff, datetime.combine(date.fromisoformat(day), time(15), shared.CN))
    result = {"version": VERSION, "source": SOURCE, "day": day, "cutoff": limit.isoformat(), "status": "missing"}
    for path in sorted((Path(store) / "receipts" / day).glob("*.json"), reverse=True):
        name, _, digest = path.stem.rpartition("-")
        when = datetime.strptime(name, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=UTC)
        if when > limit:
            continue
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("ECB 实收包指纹不符")
        receipt = json.loads(raw)
        if (
            receipt["day"] != day
            or receipt["version"] != VERSION
            or datetime.fromisoformat(receipt["received_at"]) != when
        ):
            raise ValueError("ECB 实收包时间、版本或日期不符")
        if receipt.get("status") == "blocked":
            return {**result, "reason": receipt["reason"], "receipt_id": digest}
        return {
            **result,
            **decode(Path(store), receipt, day, limit),
            "status": "available",
            "inputs": receipt["inputs"],
            "receipt_id": digest,
            "received_at": receipt["received_at"],
        }
    return {**result, "reason": "截止前无当日完整实收包"}


def download(spec):
    with requests.Session() as client:
        client.trust_env = False
        headers = {"Accept": "application/json"} if spec["source"] == "Banca d'Italia" else {}
        with client.get(
            spec["url"], params=spec.get("params"), headers=headers, timeout=(8, 20), allow_redirects=False, stream=True
        ) as response:
            if response.status_code != 200:
                raise ValueError(f"{spec['source']} HTTP {response.status_code}")
            raw = response.raw.read(2_000_001, decode_content=True)
            if not raw or len(raw) > 2_000_000:
                raise ValueError(f"{spec['source']} 原件超出预期长度或为空")
            return raw, datetime.now(UTC), response.headers.get("Last-Modified")


def capture(store, day, *, fetch=download, clock=lambda: datetime.now(UTC)):
    store, started = Path(store), clock()
    (target, latest), _ = dates_for(day)
    lower = datetime.combine(latest, time(16), FRANKFURT)
    decision = datetime.combine(target, time(15), shared.CN)
    if not lower <= started <= decision or target - started.astimezone(shared.CN).date() > timedelta(days=1):
        raise ValueError("ECB 尚未到本次收件窗口或评分日已过")

    def collect(spec):
        raw, received, modified = fetch(spec)
        if received.utcoffset() is None or not started <= received <= clock():
            raise ValueError("ECB 原始响应实收时点异常")
        digest = hashlib.sha256(raw).hexdigest()
        archive.put_once(store / "originals" / (digest + ".gz"), gzip.compress(raw, mtime=0))
        return dict(
            **spec,
            sha256=digest,
            bytes=len(raw),
            received_at=received.astimezone(UTC).isoformat(),
            last_modified=modified,
        )

    receipt = {"version": VERSION, "day": day, "started_at": started.isoformat()}
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            receipt["inputs"] = list(pool.map(collect, queries(day)))
        receipt["received_at"] = clock().isoformat()
        decode(store, receipt, day, min(clock(), decision))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError, PyPdfError, zipfile.BadZipFile) as exc:
        archive.persist(
            store,
            dict(
                **receipt,
                status="blocked",
                reason=f"{type(exc).__name__}: {str(exc)[:190]}",
                **({} if "received_at" in receipt else {"received_at": clock().isoformat()}),
            ),
        )
        raise
    return archive.persist(store, receipt)


def start_if_due(db, now):
    return archive.start_standby_if_due(default_store(db), now, __spec__.name)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--store", type=Path, required=True)
    cli.add_argument("--day", required=True)
    args = cli.parse_args()
    print(capture(args.store, args.day))
