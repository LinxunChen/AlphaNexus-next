import json
import sqlite3

from investment_assistant.read_index import install
from investment_assistant.storage import initialize
from investment_assistant.update_history import _record_history


def test_calendar_reads_indexed_publication_tails_and_tracks_updates(tmp_path):
    path=tmp_path/'runtime.sqlite'
    initialize(path)
    c=sqlite3.connect(path)
    c.row_factory=sqlite3.Row
    native=sqlite3.connect(':memory:')
    calls=[]
    def extract(*args):
        calls.append(1)
        return native.execute('SELECT json_extract('+','.join('?' for _ in args)+')',args).fetchone()[0]
    c.create_function('json_extract',-1,extract,deterministic=True)
    c.execute('CREATE TABLE dashboard_runs(key TEXT,target TEXT,run_id TEXT)')
    c.execute('CREATE TABLE dashboard_publications(id INTEGER PRIMARY KEY,key TEXT,run_id TEXT,payload TEXT)')
    stamp='2026-11-13T22:00:00+00:00'
    for run,mode in [('p','manual'),('d','dashboard_manual')]:
        c.execute('INSERT INTO runs(id,target,started_at,finished_at,status,mode) VALUES (?,?,?,?,?,?)',(run,'2026-11-13',stamp,stamp,'complete',mode))
    c.execute('INSERT INTO dashboard_runs VALUES (?,?,?)',('series:DGS2','2026-11-13','d'))
    c.execute('INSERT INTO publications(run_id,revision,published_at,payload) VALUES (?,?,?,?)',('p','r',stamp,json.dumps({'source':'same','rows':[{'date':'2026-11-13','adj_close':123}]})))
    payload=json.dumps({'source':'same','observations':[{'date':'2026-11-13','value':4.2}]})
    c.execute('INSERT INTO dashboard_publications VALUES (1,?,?,?)',('series:DGS2','d',payload))
    install(c)
    c.commit()
    calls.clear()
    before,_=_record_history(c,'2026-11-01','2026-11-15')
    assert not calls, 'daily calendar must not reparse historical capture payloads'
    assert [r['value'] for r in before]==[123,4.2]
    c.execute('UPDATE dashboard_publications SET payload=?',(payload.replace('4.2','4.3'),))
    c.commit()
    calls.clear()
    after,_=_record_history(c,'2026-11-01','2026-11-15')
    assert not calls
    assert [r['value'] for r in after]==[123,4.3]
    c.close()
    native.close()
