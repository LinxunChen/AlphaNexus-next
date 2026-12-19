"""Offline, synthetic official file formats. Never use an installation's actual credentials."""

import hashlib
import io
import json
import math
import sqlite3
import zipfile
from datetime import datetime

import pytest

from investment_assistant import personal_gold as gold
from investment_assistant.gold_treasury import fx, treasury
from investment_assistant.market_clock import sessions
from investment_assistant.pipeline import digest
from investment_assistant.storage import connection, initialize
from investment_assistant.x0599_runtime import SCHEMA

model = gold.model
rates = gold.rates
STAMP = "2027-04-11T09:00:00+08:00"
DAY = "2027-04-12"


def local(day, hhmm="17:30"):
    return datetime.fromisoformat(f"{day}T{hhmm}:00+08:00")


def ledger(tmp_path, stamp):
    path = tmp_path / "518850.sqlite"
    initialize(path, symbol="518850")
    with connection(path) as conn:
        conn.executescript(SCHEMA)
        conn.executescript("""
        CREATE TABLE score_records(payload,record_kind,model_version,date,snapshot_id);
        CREATE TABLE score_snapshots(id,payload);
        """)
        entry = dict(
            model_version=model.VERSION,
            scope="method_only",
            activated_at=stamp,
            training_policy=gold.POLICY,
            model_definition_id=digest(model.definition()),
        )
        gold.install(conn, entry)
        conn.execute("INSERT INTO model_activation VALUES (?,?,?)", (digest(entry), stamp, json.dumps(entry)))
    return path


def mock_sources(monkeypatch, stamp, *, omit=None):
    now = datetime.fromisoformat(stamp)
    target = now.astimezone(treasury.NY).date().isoformat()
    days = model.v18.origin_days(gold.first_session(stamp))
    first = rates.rate_day(rates.window_start(days[0]))
    last = rates.rate_day(days[-1])
    publication = last + "T21:00:00Z"
    current = dict(Date=datetime.fromisoformat(last).strftime("%m/%d/%Y"), **{"10 YR": "1.98"})
    art = dict(
        complete=True,
        render_mode="rate_type",
        slug="par-real-yield-curve",
        legacy_type=treasury.TYPE,
        rate_type="par_real_yield_curve",
        published_at=publication,
        effective_date=last,
        current=current,
    )
    files = {treasury.CURRENT: json.dumps(art).encode()}
    required = sorted(rates.quote_days(first, last))
    for year in treasury._years(target)[1]:
        rows = ["Date,10 YR"]
        for d in required:
            if int(d[:4]) == year and not (omit == "rate" and d == required[2]):
                rows.append(f"{datetime.fromisoformat(d):%m/%d/%Y},{1.98 if d == last else 1.92}")
        files[treasury.ANNUAL.format(year)] = ("\n".join(rows) + "\n").encode()
    files[treasury.MANIFEST] = json.dumps(
        dict(
            complete=True,
            pipeline="dfu-rates-publisher",
            published_at=publication,
            effective_date=last,
            artifacts=[dict(path=k, bytes=len(v), sha256=hashlib.sha256(v).hexdigest()) for k, v in files.items()],
        )
    ).encode()
    if omit == "hash":
        files[treasury.CURRENT] += b" "
    dates = sorted({obs for day in days for _, obs in fx.dates_for(day)})
    rows = ["Date," + ",".join(fx.CODES)]
    for d in dates[int(omit == "fx") :]:
        rows.append(f"{d},1.{d.day:02d},158,0.8,1.55,10.7,0.92")
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as z:
        z.writestr("eurofxref-hist.csv", "\n".join(rows) + "\n")
    monkeypatch.setattr(gold, "_now", lambda: now)
    monkeypatch.setattr(treasury, "read_official", lambda url: files[url.removeprefix(treasury.HOST)])
    monkeypatch.setattr(fx, "download", lambda spec: (body.getvalue(), now, None))


@pytest.mark.parametrize(
    "stamp,first,count",
    [
        ("2026-12-31T14:59:59+08:00", "2026-12-31", 0),
        ("2026-12-31T07:00:00Z", "2027-01-04", 1),
        ("2027-01-02T20:00:00+08:00", "2027-01-04", 1),
        (STAMP, DAY, 4),
        ("2027-12-30T19:31:00+08:00", "2027-12-31", 12),
    ],
)
def test_boundary_and_freeze(tmp_path, monkeypatch, stamp, first, count):
    path = ledger(tmp_path, stamp)
    before = gold.setup(path)
    assert before == dict(first_session=first, months=count, status="fetch_required" if count else "not_required")
    if count:
        mock_sources(monkeypatch, stamp)
    else:
        monkeypatch.setattr(gold, "_capture", lambda *_: pytest.fail("不需要历史"))
    result = gold.setup(path, fetch=True)
    assert result["status"] == ("ready" if count else "not_required")
    monkeypatch.setattr(gold, "_capture", lambda *_: pytest.fail("不应更新首次历史"))
    monkeypatch.setattr(gold, "_now", lambda: local("2027-12-31"))
    assert gold.setup(path, fetch=True) == result
    with connection(path, readonly=True) as conn:
        rows = gold.origins(conn, first, local(first))
        assert list(rows) == model.v18.origin_days(first)
        assert conn.execute("SELECT count(*) FROM score_records").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM score_snapshots").fetchone()[0] == 0
        for fields in rows.values():
            assert set(fields) == set(rates.FIELDS)
            for field in fields.values():
                assert field["scope"] == "training_only" and field["historical_pit"] == "unverified"
                assert field["training_edition"] == result["edition"] and "decision_at" not in field


def test_expired_calendar_is_not_extrapolated(tmp_path, monkeypatch):
    from investment_assistant import market_publications

    monkeypatch.setattr(market_publications, "STORE", tmp_path / "empty")
    with pytest.raises(ValueError, match="日历"):
        gold.first_session("2028-01-03T12:00:00+08:00")


@pytest.mark.parametrize("omit,reason", [("hash", "清单"), ("rate", "窗口"), ("fx", "端点")])
def test_broken_delivery_allows_retry_but_no_partial_training(tmp_path, monkeypatch, omit, reason):
    path = ledger(tmp_path, STAMP)
    mock_sources(monkeypatch, STAMP, omit=omit)
    with pytest.raises(ValueError, match=reason):
        gold.setup(path, fetch=True)
    assert gold.setup(path)["status"] == "fetch_required"
    with connection(path, readonly=True) as conn, pytest.raises(ValueError, match="缺少"):
        gold.origins(conn, DAY, local(DAY))
    mock_sources(monkeypatch, STAMP)
    assert gold.setup(path, fetch=True)["status"] == "ready"


def test_edition_identity_clock_and_corruption(tmp_path, monkeypatch):
    path = ledger(tmp_path, STAMP)
    mock_sources(monkeypatch, "2027-04-12T18:30:00+08:00")
    gold.setup(path, fetch=True)
    with connection(path, readonly=True) as conn:
        plan, row = gold._plan(conn), tuple(gold._read(conn))
        with pytest.raises(ValueError, match="时间"):
            gold.origins(conn, DAY, local(DAY))
        with pytest.raises(ValueError, match="早于"):
            gold.origins(conn, "2027-04-09", local(DAY, "19:00"))
        with pytest.raises(ValueError, match="版本"):
            gold._verified(dict(plan, activation="different"), row, local(DAY, "19:00"))
        with pytest.raises(ValueError, match="指纹"):
            gold._verified(plan, (*row[:-1], row[-1] + b"!"), local(DAY, "19:00"))
    for sql in [
        "UPDATE gold_training SET edition='changed'",
        "DELETE FROM gold_training",
        "INSERT OR REPLACE INTO gold_training SELECT * FROM gold_training",
    ]:
        with connection(path) as conn, pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql)


def prices(day):
    grid = sessions(model.HISTORY_START, day, "CN")
    rows = []
    for i, d in enumerate(grid):
        v = 4 + math.sin(i / 47) + i / 2000
        rows.append(dict(date=d, open=v, close=v, adj_open=v, adj_close=v))
    cash = dict(
        object="cn_shibor_3m",
        unit="percent",
        collected_at=local(day).isoformat(),
        observations=[dict(date=d, value=1.6) for d in grid],
    )
    return dict(
        requested_target=day,
        prices=rows,
        series=dict(cash=cash),
        kind="current_capture",
        symbol=model.SYMBOL,
        market="CN",
    )


def live(primary, day, at):
    return {
        k: dict(
            primary=str(primary),
            object=k,
            target=day,
            value=v,
            unit="percent",
            observation_date=rates.expected_period(k, day),
            decision_at=gold.instant(at).isoformat(),
        )
        for k, v in zip(rates.FIELDS, [1.9, 0.15, 0.01], strict=True)
    }


@pytest.mark.skipif("personal_gold.py" not in model.CODE_DEPENDENCIES, reason="仅独立安装使用此训练入口")
def test_live_month_end_cannot_be_backfilled(tmp_path, monkeypatch):
    path = ledger(tmp_path, STAMP)
    mock_sources(monkeypatch, STAMP)
    gold.setup(path, fetch=True)
    monkeypatch.setattr("investment_assistant.x0599_runtime.model_path", lambda *_: path)
    monkeypatch.setattr(rates, "source_fields", live)
    snap = model.attach(prices(DAY), path, local(DAY))
    assert model.validate_snapshot(snap, DAY, local(DAY)) == digest(model.definition())
    assert math.isfinite(model.estimate(snap, DAY)[0])
    snap["treasury_origins"]["2026-12-31"]["DFII10"]["value"] += 0.1
    with pytest.raises(ValueError, match="训练起点"):
        model.validate_snapshot(snap, DAY, local(DAY))
    day, later = "2027-04-30", "2027-05-10"
    with pytest.raises(ValueError, match=day):
        model.attach(prices(later), path, local(later))
    original = model.attach(prices(day), path, local(day))
    record = dict(input_snapshot_id=digest(original), model_definition_id=digest(model.definition()))
    with connection(path) as conn:
        conn.execute("INSERT INTO score_snapshots VALUES (?,?)", (digest(original), json.dumps(original)))
        conn.execute(
            "INSERT INTO score_records VALUES (?,?,?,?,?)",
            (json.dumps(record), "original", model.VERSION, day, digest(original)),
        )
    updated = model.attach(prices(later), path, local(later))
    assert model.validate_snapshot(updated, later, local(later))
    assert "training_edition" not in updated["treasury_origins"][day]["DFII10"]

    def revised(primary, d, at):
        fields = live(primary, d, at)
        if d == day:
            fields["DFII10"]["value"] += 0.1
        return fields

    monkeypatch.setattr(rates, "source_fields", revised)
    with pytest.raises(ValueError, match="月末原件"):
        model.validate_snapshot(updated, later, local(later))
