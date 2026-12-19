from datetime import datetime, timedelta

from investment_assistant import research_cycle as cycle
from investment_assistant import research_ledger as l
from investment_assistant import research_watch as watch

NOW = datetime(2026, 12, 16, 22, tzinfo=l.LOCAL)


def home_for(tmp_path, monkeypatch):
    db = tmp_path / "business.sqlite"
    home = tmp_path / "local-artifacts/research-cycle"
    cycle.write_new(home / "enabled.json", dict(first=l.week(NOW)))
    monkeypatch.setattr(cycle, "HOME", home)
    monkeypatch.setattr(cycle, "DB", db)
    monkeypatch.setattr(watch.weekly_runtime, "managed", lambda db: True)
    return db, home


def test_no_idle_observer_or_daily_scoring(tmp_path, monkeypatch):
    db, home = home_for(tmp_path, monkeypatch)
    launched = []
    monkeypatch.setattr(watch.subprocess, "Popen", lambda *a, **kw: launched.append(a))
    with l.ledger(home, write=True) as c:
        l.event(c, "run", l.week(NOW), dict(state="complete"), NOW)
    for t in [NOW - timedelta(days=2), NOW - timedelta(minutes=1)]:
        watch.launch(db, t)
        assert not launched
    watch.launch(db, NOW)
    assert len(launched) == 1
    watch.run(NOW)
    for day in range(7):
        watch.launch(db, NOW + timedelta(days=day))
    assert len(launched) == 1
    assert watch.due(home, NOW + timedelta(days=7))
    with l.ledger(home) as c:
        assert l.latest(c, "supervision", "latest")["finished"]
        assert not l.items(c, "observation")
    assert not db.exists()


def test_missing_week_rechecks_alerts_once_then_stops(tmp_path, monkeypatch):
    db, home = home_for(tmp_path, monkeypatch)
    notices = []
    monkeypatch.setattr(cycle.delivery, "publish_case", lambda *a, closed: notices.append(closed))
    watch.run(NOW)
    assert not watch.due(home, NOW + timedelta(minutes=59))
    assert watch.due(home, NOW + timedelta(hours=1))
    for t in [24, 25]:
        watch.run(NOW + timedelta(hours=t))
    assert notices == [False]
    with l.ledger(home, write=True) as c:
        l.event(c, "run", l.week(NOW), dict(state="complete"), NOW + timedelta(hours=25))
    watch.run(NOW + timedelta(hours=26))
    assert notices == [False, True]
    assert not watch.due(home, NOW + timedelta(days=2))


def test_resume_only_for_stalled_work(tmp_path, monkeypatch):
    _, home = home_for(tmp_path, monkeypatch)
    resumed = []
    monkeypatch.setattr(cycle.experiments, "pending", lambda c: [dict(batch="b")])
    monkeypatch.setattr(cycle, "resume", lambda *a: resumed.append(True) or dict(remaining=[]))
    with l.ledger(home, write=True) as c:
        l.event(c, "run", l.week(NOW), dict(state="running", heartbeat=NOW.isoformat()), NOW)
    watch.run(NOW)
    assert not resumed
    watch.run(NOW + timedelta(minutes=65))
    assert resumed == [True]


def test_reopen_after_waiting(tmp_path, monkeypatch):
    _, home = home_for(tmp_path, monkeypatch)
    notices = []
    monkeypatch.setattr(cycle.delivery, "publish_case", lambda *args, closed: notices.append(closed))

    def record(t, state):
        with l.ledger(home, write=True) as c:
            l.event(c, "run", l.week(t), dict(state=state, heartbeat=t.isoformat()), t)

    record(NOW, "waiting")
    watch.run(NOW)
    assert not watch.due(home, NOW + timedelta(hours=1))
    record(NOW + timedelta(minutes=40), "interrupted")
    check = NOW + timedelta(hours=2)
    assert watch.due(home, check)
    watch.run(check)
    watch.run(check + timedelta(days=1))
    assert notices == [False]
    record(check + timedelta(hours=25), "complete")
    watch.run(check + timedelta(hours=26))
    assert notices == [False, True]
