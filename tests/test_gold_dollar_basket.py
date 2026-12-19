import json
from datetime import UTC, date, datetime, timedelta

import pytest

from investment_assistant import gold_dollar_basket as fx
from investment_assistant import gold_dollar_basket_capture as collector


def test_holiday_cutoff_and_reset():
    assert fx.due_release(date(2026, 10, 13)) == date(2026, 10, 5)
    assert fx.due_release(date(2026, 10, 14)) == date(2026, 10, 13)
    assert fx.due_release(date(2026, 12, 7)) == date(2026, 11, 30)
    assert fx.due_release(date(2026, 12, 8)) == date(2026, 12, 7)
    assert fx.source_dates("2026-12-07")[1] == date(2026, 9, 4)


def data_sources(day):
    current, old = fx.source_dates(day)
    now, prior = [fx.due_release(x) for x in (current, old)]
    first = (prior - timedelta(days=3)).isoformat()
    last = (now - timedelta(days=3)).isoformat()

    def body(url, params):
        if params is None:
            nominal = date.fromisoformat(url.rstrip("/").split("/")[-1])
            label = nominal.strftime("%B %d, %Y")
            obs = nominal - timedelta(days=3)
            columns = "".join(f"<td>{(obs - timedelta(days=n)).strftime('%b. %d')}</td>" for n in (1, 0))
            rows = "".join(
                f"<tr><td>{country}</td><td>{unit}</td><td>ND</td><td>{1 if nominal == prior else 2}</td></tr>"
                for country, (_, unit) in fx.COUNTRIES.items()
            )
            return f"<p>Release Date: {label}</p><table><tr><th>COUNTRY</th><th>CURRENCY</th>{columns}</tr>{rows}</table>".encode()
        rows = [
            dict(date=first, realtime_start=params["realtime_start"], realtime_end=params["realtime_end"], value="1"),
            dict(date=last, realtime_start=now.isoformat(), realtime_end=params["realtime_end"], value="2"),
        ]
        response = {**params, "offset": 0, "count": 2, "observations": rows}
        return json.dumps(response).encode()

    return body


def test_real_cutoff_failures_and_tamper(tmp_path):
    target = "2026-12-07"
    today = datetime(2026, 12, 6, 15, 45, tzinfo=UTC)
    bodies = data_sources(target)
    receipt = collector.capture(tmp_path, target, clock=lambda: today, fetch=lambda u, p: (bodies(u, p), today))
    assert fx.read_feature(tmp_path, target, today - timedelta(microseconds=1))["status"] == "missing"
    valid = fx.read_feature(tmp_path, target, today)
    assert valid["status"] == "available"
    assert valid["value"] == pytest.approx(sum(fx.WEIGHTS.values()) * __import__("math").log(2))
    assert fx.read_feature(tmp_path, "2026-12-08", today)["status"] == "missing"
    raw = receipt.read_bytes()
    receipt.write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="被改动"):
        fx.read_feature(tmp_path, target, today)
    receipt.write_bytes(raw)
    obj = json.loads(raw)
    with pytest.raises(ValueError, match="缺币种"):
        fx.decode(tmp_path, {**obj, "inputs": obj["inputs"][:-1]}, target, today)
    bad = {**obj["inputs"][0], "received_at": (today + timedelta(seconds=1)).isoformat()}
    with pytest.raises(ValueError, match="晚于"):
        fx.decode(tmp_path, {**obj, "inputs": [bad, *obj["inputs"][1:]]}, target, today)
    orig = tmp_path / "originals" / (obj["inputs"][0]["sha256"] + ".gz")
    import gzip

    orig.write_bytes(gzip.compress(b"altered"))
    with pytest.raises(ValueError, match="指纹"):
        fx.read_feature(tmp_path, target, today)
    collector.persist(
        tmp_path,
        {
            "status": "blocked",
            "version": fx.VERSION,
            "day": target,
            "received_at": (today + timedelta(seconds=1)).isoformat(),
            "reason": "本次源数据被撤回",
        },
    )
    assert fx.read_feature(tmp_path, target, today + timedelta(seconds=1))["status"] == "missing"


def test_revisions_and_incomplete_last_fix():
    vals = {s: 1.0 for s in fx.WEIGHTS}
    day = "2026-11-27"
    old = "2026-11-26"
    fred = {s: {} for s in fx.WEIGHTS}
    latest = (date(2026, 11, 30), {day: vals, old: vals})
    corrected = (date(2026, 12, 2), {day: vals, old: vals})
    assert fx.endpoint(latest, fred, "2026-12-01")["date"] == day
    with pytest.raises(ValueError, match="无合格"):
        fx.endpoint(corrected, fred, "2026-12-01")
    partial = vals.copy()
    del partial["DEXJPUS"]
    with pytest.raises(ValueError, match="不完整"):
        fx.endpoint((latest[0], {day: partial, old: vals}), fred, "2026-12-01")
    fred["DEXJPUS"][day] = [("2026-11-30", "2026-12-01", 2)]
    with pytest.raises(ValueError, match="不同值"):
        fx.endpoint(latest, fred, "2026-12-01")


def test_worker_opt_in_idempotence_and_cutoff(tmp_path, monkeypatch):
    now = datetime(2026, 12, 7, 1, tzinfo=UTC)
    db = tmp_path / "runtime.sqlite"
    store = fx.default_store(db)
    assert collector.start_if_due(db, now) == "not_enabled"
    (store / "receipts").mkdir(parents=True)
    seen = []
    monkeypatch.setattr(collector.subprocess, "Popen", lambda args, **kw: seen.append(args))
    assert collector.start_if_due(db, now) == "started"
    assert seen[0][-1] == "2026-12-07"
    collector.persist(store, dict(day="2026-12-07", received_at=now.isoformat(), status="blocked", reason="timeout"))
    assert collector.start_if_due(db, now + timedelta(minutes=29)) == "already_attempted"
    assert collector.start_if_due(db, now + timedelta(minutes=30)) == "started"
    assert collector.start_if_due(db, now + timedelta(hours=6)) == "outside_window"
