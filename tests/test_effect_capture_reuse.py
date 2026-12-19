import json
from datetime import UTC, datetime

from investment_assistant import score_effects
from investment_assistant.storage import initialize
from investment_assistant.web_read_cache import WebReadCache, connection


def test_merged_effect_prices_reuse_and_invalidate_with_new_capture(tmp_path,monkeypatch):
    path=tmp_path/'runtime.sqlite'
    initialize(path)
    with connection(path) as c:
        c.execute('CREATE TABLE tracking_inputs(id TEXT,observed_at TEXT,payload TEXT)')
        for identity,day in [('old','2026-11-12'),('future','2026-11-15')]:
            c.execute('INSERT INTO tracking_inputs VALUES (?,?,?)',(identity,day,json.dumps({'symbol':'518850','rows':[], 'dff':{'object':'cn_shibor_3m','unit':'percent','observations':[]},'irrelevant':'x'*500000})))
    cache=WebReadCache()
    calls=[]
    original=score_effects.json.loads
    def loads(raw,*a,**kw):
        if 'irrelevant' in str(raw):
            calls.append(1)
        return original(raw,*a,**kw)
    monkeypatch.setattr(score_effects.json,'loads',loads)
    meta={'symbol':'518850','market':'CN','initialized_at':'2026-11-01'}
    def read(end):
        with cache.scope(),connection(path,readonly=True) as c:
            return score_effects.effect_prices(c,meta,datetime.fromisoformat(end).replace(tzinfo=UTC))
    first=read('2026-11-13T16:00:00')
    assert first[2]==['old']
    first[0]['caller']='mutation'
    second=read('2026-11-14T16:00:00')
    assert second[0]=={}
    assert len(calls)==1,'a new wall clock must not re-decode unchanged historical captures'
    assert read('2026-11-16T16:00:00')[2]==['old','future']
    with connection(path) as c:
        c.execute("UPDATE tracking_inputs SET payload=? WHERE id='old'",(json.dumps({'symbol':'518850','rows':[{'date':'2026-11-12','adj_close':2,'adj_open':1}],'dff':{'object':'cn_shibor_3m','unit':'percent','observations':[]}}),))
    assert read('2026-11-14T16:00:00')[0]=={'2026-11-12':{'adj_open':1,'adj_close':2}}
    cache.close()
