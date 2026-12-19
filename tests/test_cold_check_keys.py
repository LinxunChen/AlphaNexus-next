import json
import sqlite3

from investment_assistant.read_index import _distinct_check_keys


def test_seek_per_distinct_key_across_backfilled_history():
    with sqlite3.connect(':memory:') as c:
        c.execute("CREATE TABLE read_cache_quality(value TEXT)")
        c.execute("CREATE INDEX lookup ON read_cache_quality(json_extract(value,'$.dataset'),json_extract(value,'$.key'))")
        rows = [(json.dumps({'dataset': d, 'key': k}),) for d in ('A','B') for k in (None, '', 'score', 'source')]
        c.executemany("INSERT INTO read_cache_quality VALUES (?)", rows * 2000)
        count = [0]
        def progress():
            count[0] += 100
            return 0
        c.set_progress_handler(progress, 100)
        query = _distinct_check_keys("json_extract(value,'$.dataset')=?1")
        assert c.execute(query, ('A',)).fetchall() == [('',), ('score',), ('source',)]
        assert count[0] < 1000


def test_admission_skips_other_assets_but_preserves_scope_and_time_changes():
    from investment_assistant import read_index, score_admission
    from investment_assistant.diagnostic_store import admission_candidate

    class Captured(Exception):
        pass

    class CaptureQuery:
        def execute(self, query, args=()):
            if 'row_number()' in query:
                raise Captured(query, args)
            return self

        def fetchone(self):
            return (1,)

    try:
        score_admission._confirmed_local(CaptureQuery(), symbol='TEST')
    except Captured as captured:
        query, args = captured.args
    with sqlite3.connect(':memory:') as c:
        c.executescript("""CREATE TABLE quality_reports(run_id,finished_at,payload);
            CREATE TABLE read_cache_quality(report_rowid INTEGER,key INTEGER,value TEXT);
            CREATE TABLE read_cache_dirty_quality(report_rowid INTEGER);
            CREATE INDEX report_time ON quality_reports(julianday(finished_at));""")
        c.execute(f"""CREATE INDEX read_cache_admission_scope ON read_cache_quality(
            {read_index._SCOPE},json_extract(value,'$.key'),report_rowid DESC,key) WHERE {read_index._STATUS}""")
        for expr in ("json_extract(value,'$.dataset')",
                     "substr(json_extract(value,'$.rule'),1,instr(json_extract(value,'$.rule')||':',':')-1)"):
            c.execute(f"CREATE INDEX key_{len(expr)} ON read_cache_quality({expr},json_extract(value,'$.key'))")
        c.create_function('audit_candidate', 2, admission_candidate)
        c.create_function('audit_visible', 2, lambda stamp, cutoff: not cutoff or stamp <= cutoff)
        c.create_function('diagnostic_checks', 1, lambda payload: payload)

        def report(i, checks):
            stamp = '2026-01-01' if i<2 else '2026-01-02'
            c.execute('INSERT INTO quality_reports(rowid,run_id,finished_at,payload) VALUES (?,?,?,?)',
                      (i,str(i),stamp,json.dumps(checks)))
            c.executemany('INSERT INTO read_cache_quality VALUES (?,?,?)',
                          [(i,n,json.dumps(check)) for n,check in enumerate(checks)])
        shared = dict(key='protection', dataset='runtime', rule='append_only', status='pass')
        normal = dict(key='inputs', dataset='TEST:model', rule='source_reread', status='pass')
        report(1,[shared,normal])
        report(2,[dict(shared,assets=['OTHER','TEST'],status='action'),dict(normal,status='action')])
        for i in range(3,1503):
            report(i,[dict(shared,assets=['OTHER']),dict(normal,status='unknown')])
        selected = read_index.rewrite(c,query)
        for cutoff in (None,'2026-01-01','2026-01-02'):
            bindings = [*args[:-2],cutoff,args[-1]]
            expected = c.execute(query,bindings).fetchall()
            progress = [0]
            def steps(*, progress=progress):
                progress[0] += 100
                return 0
            c.set_progress_handler(steps,100)
            actual = c.execute(selected,bindings).fetchall()
            c.set_progress_handler(None,0)
            assert [(i,d,json.loads(v)) for i,d,v in actual] == [(i,d,json.loads(v)) for i,d,v in expected]
            if cutoff=='2026-01-02':
                assert progress[0] < 5000
