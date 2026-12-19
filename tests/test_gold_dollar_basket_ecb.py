import csv
import io
import json
import math
import zipfile
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from investment_assistant import gold_dollar_basket_capture as archive
from investment_assistant import gold_dollar_basket_ecb as fx

DAY = "2026-12-07"
RECEIVED = datetime(2026, 12, 6, 16, tzinfo=UTC)
DATES = ("2026-12-04", "2026-09-03")
RATES = {
    key: dict(zip(fx.CODES, (usd, 130, 0.85, 1.54, 10, 0.90), strict=True))
    for key, usd in zip(DATES, (1.1, 1.2), strict=True)
}


def daily_pdf(day, rates, corrected=None):
    writer = PdfWriter()
    page = writer.add_blank_page(width=400, height=600)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    d = date.fromisoformat(day)
    lines = [
        "Euro Foreign Exchange Reference Rates",
        d.strftime("%d %B %Y"),
        *[f"{k} Currency {v}" for k, v in rates.items()],
    ]
    commands = "\n".join(f"({line}) Tj 0 -13 Td" for line in lines)
    stream.set_data(("BT /F1 10 Tf 1 0 0 1 10 500 Tm " + commands + " ET").encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    created = datetime.fromisoformat(day + "T14:55:00+00:00")
    modified = corrected or created
    writer.add_metadata(
        {"/CreationDate": created.strftime("D:%Y%m%d%H%M%SZ"), "/ModDate": modified.strftime("D:%Y%m%d%H%M%SZ")}
    )
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), format_datetime(modified, usegmt=True)


def zip_file(rates):
    buffer = io.BytesIO()
    csv_file = io.StringIO()
    writer = csv.DictWriter(csv_file, fieldnames=["Date", *fx.CODES])
    writer.writeheader()
    for d, vals in rates.items():
        writer.writerow({"Date": d, **vals})
    with zipfile.ZipFile(buffer, "w") as zipped:
        zipped.writestr("eurofxref-hist.csv", csv_file.getvalue())
    return buffer.getvalue()


def fixture_fetch(spec):
    modified = None
    if spec["source"] == "ECB history":
        raw = zip_file(RATES)
    elif spec["source"] == "ECB daily PDF":
        day = spec["observation"]
        raw, modified = daily_pdf(day, RATES[day])
    else:
        code = spec["params"]["baseCurrencyIsoCode"]
        rows = [
            {"referenceDate": d, "avgRate": v[code], "exchangeConvention": "Foreign currency amount for 1 Euro."}
            for d, v in RATES.items()
        ]
        raw = json.dumps(
            {"resultsInfo": {"isoCode": code, "exchangeConventionCode": "C", "totalRecords": 2}, "rates": rows}
        ).encode()
    return raw, RECEIVED, modified


def test_target_calendar_including_good_friday_and_cn_lookback():
    assert fx.previous_target(date(2026, 4, 7)) == date(2026, 4, 2)
    assert fx.previous_target(date(2026, 12, 28)) == date(2026, 12, 24)
    assert fx.previous_target(date(2026, 5, 4)) == date(2026, 4, 30)
    assert [r[1].isoformat() for r in fx.dates_for(DAY)] == list(DATES)


def test_receipt_single_original_rejection_and_version_clock(tmp_path):
    path = fx.capture(tmp_path, DAY, fetch=fixture_fetch, clock=lambda: RECEIVED)
    valid = fx.read_feature(tmp_path, DAY, RECEIVED)
    assert valid["status"] == "available"
    assert valid["value"] == pytest.approx(-math.log(1.1 / 1.2))
    assert len(valid["inputs"]) == 9
    assert fx.read_feature(tmp_path, DAY, RECEIVED - timedelta(microseconds=1))["status"] == "missing"
    assert fx.read_feature(tmp_path, "2026-12-04", RECEIVED)["status"] == "missing"
    doc = json.loads(path.read_bytes())
    with pytest.raises(ValueError, match="两端"):
        fx.decode(tmp_path, {**doc, "inputs": doc["inputs"][:-1]}, DAY, RECEIVED)
    first = {**doc["inputs"][0], "received_at": (RECEIVED + timedelta(seconds=1)).isoformat()}
    with pytest.raises(ValueError, match="晚于"):
        fx.decode(tmp_path, {**doc, "inputs": [first, *doc["inputs"][1:]]}, DAY, RECEIVED)
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="指纹"):
        fx.read_feature(tmp_path, DAY, RECEIVED)


def test_incomplete_stale_revised_and_disagree(tmp_path):
    day = DATES[1]
    obs = date.fromisoformat(day)
    anchor = date(2026, 9, 4)
    corrected = datetime(2026, 9, 7, 1, tzinfo=UTC)
    raw, http_modified = daily_pdf(day, RATES[day], corrected=corrected)
    with pytest.raises(ValueError, match="更正在对应评分截止后"):
        fx.dated_pdf(raw, obs, anchor, RECEIVED, http_modified)
    raw, http_modified = daily_pdf(day, {"USD": 1.1})
    with pytest.raises(ValueError, match="缺六币"):
        fx.dated_pdf(raw, obs, anchor, RECEIVED, http_modified)
    with pytest.raises(ValueError, match="缺少应发布"):
        fx.zip_rows(zip_file({day: RATES[day]}), DATES)
    fx.capture(tmp_path, DAY, fetch=fixture_fetch, clock=lambda: RECEIVED)
    now = RECEIVED + timedelta(seconds=1)

    def mismatched(spec):
        raw, _, modified = fixture_fetch(spec)
        if spec["source"] == "Banca d'Italia" and spec["params"]["baseCurrencyIsoCode"] == "JPY":
            body = json.loads(raw)
            body["rates"][1]["avgRate"] = "180"
            raw = json.dumps(body).encode()
        return raw, now, modified

    with pytest.raises(ValueError, match="意大利央行与 ECB"):
        fx.capture(tmp_path, DAY, fetch=mismatched, clock=lambda: now)
    assert fx.read_feature(tmp_path, DAY, now)["status"] == "missing"
    assert fx.read_feature(tmp_path, DAY, RECEIVED)["status"] == "available"
    with pytest.raises(ValueError, match="评分日已过"):
        fx.capture(tmp_path, DAY, clock=lambda: now + timedelta(days=2))


def test_ecb_standby_worker_launches_only_if_opted_in(tmp_path, monkeypatch):
    db = tmp_path / "runtime.sqlite"
    now = datetime(2026, 12, 7, 1, tzinfo=UTC)
    assert fx.start_if_due(db, now) == "not_enabled"
    (fx.default_store(db) / "receipts").mkdir(parents=True)
    seen = []
    monkeypatch.setattr(archive.subprocess, "Popen", lambda args, **kwargs: seen.append(args))
    assert fx.start_if_due(db, now) == "started"
    assert seen[0][2] == "investment_assistant.gold_dollar_basket_ecb"


def test_ai_qualification_switch_shared_receipt_and_optional_omission(tmp_path, monkeypatch):
    from investment_assistant import factor_ai_shadow as shadow
    from investment_assistant import factor_catalog as catalog
    from investment_assistant import factor_catalog_values as values

    release = datetime.fromisoformat("2026-12-08T13:25:00+08:00")
    previous = release - timedelta(microseconds=1)
    field = "ECB_FIXED6_CHANGE"
    old = catalog.eligible_fields(previous, "518850", "AI评分")
    assert field not in {r["field"] for r in old}
    ai = next(r for r in catalog.eligible_fields(release, "518850", "AI评分") if r["field"] == field)
    quant = next(r for r in catalog.eligible_fields(release, "518850", "量化评分") if r["field"] == field)
    assert ai["key"] != quant["key"]
    assert "DX-Y.NYB.value" in {r["field"] for r in shadow._policy_at(previous)["assets"]["518850"]}
    active = shadow._policy_at(release)["assets"]["518850"]
    assert [(r["field"], r["role"]) for r in active if r["field"] == field] == [(field, "optional")]
    assert not any(r["field"].startswith("DX-Y.NYB") for r in active)

    db = tmp_path / "runtime.sqlite"
    end = datetime.fromisoformat(DAY + "T17:03:28+08:00")
    receipt_path = fx.capture(fx.default_store(db), DAY, fetch=fixture_fetch, clock=lambda: RECEIVED)
    genuine = fx.read_feature(fx.default_store(db), DAY, end)
    # Use retrospective eligibility only in the explicitly marked replay.
    old_snapshot = shadow.freeze_inputs(db, "518850", DAY, end)
    assert field not in old_snapshot["expected"] and "DX-Y.NYB.value" in old_snapshot["expected"]
    replay = shadow.freeze_inputs(db, "518850", DAY, end, qualification_asof=release)
    assert replay["mode"] == "controlled_replay"
    actual = next(r for r in replay["packet"]["fields"] if r["id"] == field)
    assert actual["value"] == genuine["value"] and actual["revision"] == genuine["receipt_id"]
    assert actual["unit"] == quant["unit"] == "对数变化"
    assert actual["window"]["start"] == DATES[1] and actual["window"]["end"] == DATES[0]
    assert len(replay["evidence"][field]["inputs"]) == 9

    def read(instant):
        return values.read_ai_fields(db, "518850", DAY, instant, [ai], qualification_asof=release)[field]

    assert read(RECEIVED - timedelta(microseconds=1))["status"] == "insufficient"
    receipt_path.write_bytes(receipt_path.read_bytes() + b" ")
    rejected = shadow.freeze_inputs(db, "518850", DAY, end, qualification_asof=release)
    assert field in rejected["omitted"] and field not in rejected["missing_required"]
    assert not any(r["id"] == field or r["id"].startswith("DX-Y.NYB") for r in rejected["packet"]["fields"])


    def unreadable(*args):
        raise zipfile.BadZipFile("bad checksum")

    monkeypatch.setattr(fx, "read_feature", unreadable)
    bad_zip = read(end)
    assert bad_zip["status"] == "failed" and bad_zip["dimensions"]["reproducibility"] == "failed"
