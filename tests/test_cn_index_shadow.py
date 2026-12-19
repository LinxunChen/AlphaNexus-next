from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from investment_assistant import cn_index_shadow as shadow


def test_observations_are_not_admitted_and_read_as_of_cutoff(tmp_path, monkeypatch):
    code = "000510"
    target = "2026-11-27"
    directory = tmp_path / (shadow.MODELS[code] + "-inputs") / "total-return-shadow" / target
    directory.mkdir(parents=True)
    start = datetime(2026, 11, 27, 9, 55, tzinfo=UTC)
    end = start + timedelta(seconds=4)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return end

    monkeypatch.setattr(shadow, "datetime", Clock)
    (directory / "1755.claim").write_text(start.isoformat())
    lx = SimpleNamespace(_lixinger=lambda api, params: [dict(date=target + "T00:00:00+08:00", close=100)])
    shadow._sample(directory / "1755.json", lx, code, target, 99, start)
    early = shadow.read_day(tmp_path, target, start)[code]
    assert early["incomplete_slots"] == ["1755"] and not early["samples"]
    result = shadow.read_day(tmp_path, target, end)[code]
    assert result["first_valid_at"] == end.isoformat() and result["comparison"] == "conflict"
    assert result["windows"]["1700"] == "no_sample"
    assert result["windows"]["1755"] == "available"


@pytest.mark.parametrize(
    "rows",
    [
        [{"date": "2026-11-26", "close": 3}],
        [{"date": "2026-11-27", "close": True}],
        [{"date": "2026-11-27", "close": 2, "stockCode": "000001"}],
    ],
)
def test_wrong_shadow_bar_rejected(rows):
    with pytest.raises(ValueError):
        shadow._rows(rows, "000510", "2026-11-27")


def test_worker_clock_samples_after_success_and_restart_cannot_duplicate(tmp_path, monkeypatch):
    target = "2026-11-27"
    now = datetime(2026, 11, 27, 9, 55, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    class InlineThread:
        def __init__(self, *, target, **kwargs):
            self.target = target

        def start(self):
            self.target()

    calls = []

    class Reader:
        def __init__(self, *args, **kwargs):
            pass

        def _lixinger(self, api, params):
            calls.append((api, params))
            return [dict(date=target, close=88)]

    monkeypatch.setattr(shadow, "datetime", Clock)
    monkeypatch.setattr(shadow.threading, "Thread", InlineThread)
    monkeypatch.setattr(shadow, "DashboardSources", Reader)
    monkeypatch.setattr(shadow, "_short_official", lambda code, day: 88)
    for name in shadow.MODELS.values():
        (tmp_path / (name + "-inputs")).mkdir()
    for _ in range(3):
        shadow.sample_due(tmp_path / "runtime.sqlite", None, now)
    assert len(calls) == 2
    results = shadow.read_day(tmp_path, target, now)
    assert all(r["comparison"] == "matched" for r in results.values())
    closed = shadow.read_day(tmp_path, target, now + timedelta(hours=2))
    stats = shadow.summarize([{"total_return_kline_shadow": closed}])
    assert all(s["18:00"]["available"] == 1 for s in stats.values())
    missing = shadow.read_day(tmp_path, "2026-11-26", now)
    assert all(r["cutoffs"]["18:00"] == "no_sample" for r in missing.values())
