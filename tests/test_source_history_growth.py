import json
from datetime import UTC, datetime

from investment_assistant.read_index import install, rewrite
from investment_assistant.source_issues import read_source_issues
from investment_assistant.storage import connection, initialize


class Reader:
    def __init__(self, conn, indexed):
        self.conn = conn
        self.indexed = indexed

    def execute(self, sql, args=()):
        return self.conn.execute(rewrite(self.conn, sql) if self.indexed else sql, args)


def test_compact_candidates_preserve_exact_failures_recoveries_and_reopens(tmp_path):
    db = tmp_path / "runtime.sqlite"
    initialize(db)
    with connection(db) as c:
        c.execute("CREATE TABLE quality_reports(run_id TEXT,finished_at TEXT,payload TEXT)")
        c.execute(
            "INSERT INTO runs(id,target,started_at,finished_at,status,mode,reason) VALUES ('failure','2026-10-01','2026-10-01T00:00:00+00:00','2026-10-01T00:01:00+00:00','failed','scheduled','failed')"
        )
        c.execute(
            "INSERT INTO publications(run_id,revision,published_at,payload) VALUES ('failure','v1','2026-09-30T00:00:00+00:00',?)",
            (json.dumps({"source": "test-source"}),),
        )
        states = ["unknown"] * 4 + ["action"] * 2 + ["pass"] * 8 + ["unknown"] * 5 + ["pass"] * 6 + ["action"]
        for i, status in enumerate(states):
            check = dict(
                key="price-reread",
                rule="source_reread",
                dataset="price:QQQM",
                field="history",
                status=status,
                source="test-source",
                target="2026-10-01",
                actual=dict(
                    checked_rows=10, changed_dates=["2026-09-29"] if status == "action" else [], missing_dates=[]
                ),
            )
            c.execute(
                "INSERT INTO quality_reports VALUES (?,?,?)",
                (str(i), f"2026-10-{i + 2:02d}T00:00:00+00:00", json.dumps({"checks": [check]})),
            )
        install(c)
    now = datetime(2026, 11, 1, tzinfo=UTC)
    with connection(db, readonly=True) as c:
        compact = read_source_issues(Reader(c, True), now, include_events=False)
        complete = read_source_issues(Reader(c, False), now, include_events=False)

        def strip(rows):
            return [{k: v for k, v in row.items() if k != "events"} for row in rows]

        assert strip(compact) == strip(complete)

        def bounds(rows):
            result = {}
            for i in rows:
                for e in i["events"]:
                    k = (i["id"], e["dataset"], e["field"])
                    v = result.setdefault(k, [e["at"], e["at"], e["state"]])
                    v[1:] = [e["at"], e["state"]]
            return result

        assert bounds(compact) == bounds(complete)
        from investment_assistant.issue_explanations import build_groups

        assert build_groups([], recent=compact, now=now, include_timeline=False) == build_groups(
            [], recent=complete, now=now, include_timeline=False
        )
        assert read_source_issues(Reader(c, True), now, include_events=True) == read_source_issues(
            Reader(c, False), now, include_events=True
        )


def test_historical_admission_skips_future_growth_without_changing_cutoff(tmp_path):
    from datetime import timedelta

    from investment_assistant.score_admission import _confirmed_local

    db = tmp_path / "runtime.sqlite"
    initialize(db)
    with connection(db) as c:
        c.execute("CREATE TABLE quality_reports(run_id TEXT,finished_at TEXT,payload TEXT)")
        start = datetime(2026, 10, 1, tzinfo=UTC)
        for i in range(120):
            stamp = start + timedelta(days=i, microseconds=600)
            check = dict(
                key="fault",
                rule="source_reread",
                dataset="price:QQQM",
                field="history",
                status="action" if i == 0 else "pass",
                target="2026-09-30",
                actual={"changed_dates": ["2026-09-29"]},
                assets=["QQQM"],
                evidence={},
            )
            c.execute(
                "INSERT INTO quality_reports VALUES (?,?,?)",
                (str(i), stamp.isoformat(), json.dumps({"checks": [check]})),
            )
        install(c)
    with connection(db, readonly=True) as c:
        decisions = []
        for cutoff in [
            start + timedelta(microseconds=500),
            start + timedelta(microseconds=700),
            start + timedelta(days=1, microseconds=500),
            start + timedelta(days=1, microseconds=700),
            start + timedelta(days=125),
        ]:
            actual = _confirmed_local(Reader(c, True), now=cutoff)
            assert actual == _confirmed_local(Reader(c, False), now=cutoff)
            decisions.append(bool(actual))
        assert decisions == [False, True, True, False, False]
