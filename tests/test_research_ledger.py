import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant import research_ledger as l

NOW = datetime(2026, 12, 16, 3, tzinfo=UTC)


def plan(asset, key, change=None):
    return dict(
        asset=asset,
        family="window",
        batch=key,
        evidence_key="data",
        cases=[dict(id=key, change=change or dict(window=int(key)), hypothesis="longer")],
    )


def test_idempotent(tmp_path):
    with pytest.raises(sqlite3.OperationalError), l.ledger(tmp_path):
        pass
    with l.claim(tmp_path), l.ledger(tmp_path, write=True) as c:
        with pytest.raises(BlockingIOError), l.claim(tmp_path):
            pass
        for value in [1, 1, 2]:
            l.event(c, "task", "a", {"a": value}, NOW)
        assert c.execute("select count(*) from events").fetchone()[0] == 2
        c.execute("update events set payload='{}'")
        with pytest.raises(ValueError):
            l.latest(c, "task", "a")


def test_budget(tmp_path):
    with l.ledger(tmp_path, write=True) as c:
        l.reserve(c, NOW, plan("q", "1"))
        with pytest.raises(sqlite3.IntegrityError):
            l.reserve(c, NOW, plan("q", "2", {"window": 1}))
        l.reserve(c, NOW, plan("b", "2"))
        with pytest.raises(ValueError):
            l.reserve(c, NOW, plan("a", "3"))
        with pytest.raises(ValueError):
            l.reserve(c, NOW + timedelta(days=7), plan("b", "3"), limit=1)
        assert l.status(c, NOW)["budget"] == {"q": 1, "b": 1}
        assert l.week(NOW - timedelta(days=1)) == "2026-12-09"


def test_imported_round_counts_once_per_direction(tmp_path):
    with l.ledger(tmp_path, write=True) as c:
        for i in range(3):
            l.event(
                c,
                "history",
                str(i),
                dict(asset="BRK-B", batch="old", change=dict(window=i), original=dict(round="1")),
                NOW,
            )
        c.commit()
        with pytest.raises(ValueError, match="累计轮次"):
            l.reserve(c, NOW, plan("BRK-B", "8"), limit=1)
        l.reserve(c, NOW, plan("BRK-B", "8"), limit=2)
