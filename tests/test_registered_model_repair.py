from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from investment_assistant import dashboard_store, observation_models, quality, x0599_runtime
from investment_assistant import quality_commands as commands
from investment_assistant.storage import connection, initialize


@pytest.mark.parametrize('symbol',['159209','159361','563020','518850','BRK-B'])
@pytest.mark.parametrize('available',[False,True])
def test_registered_model_repairs_use_model_capture_and_preserve_accounts(tmp_path,monkeypatch,symbol,available):
    db=tmp_path/'runtime.sqlite'
    initialize(db)
    now=datetime(2026,11,15,tzinfo=UTC)
    with connection(db) as c:
        c.execute('CREATE TABLE observation_models(symbol TEXT PRIMARY KEY,path TEXT)')
        c.execute('INSERT INTO observation_models VALUES (?,?)',(symbol,str(tmp_path/'observation.sqlite')))
    directory=commands._directory(db)
    directory.mkdir()
    commands._write(directory/'request.json',{'id':'test','action':'repair','keys':['model:'+symbol],
        'state':'queued','attempts':0,'created_at':now.isoformat(),'next_at':now.isoformat(),'incident_id':'gap'})
    calls=[]
    source=SimpleNamespace(secrets_file=None)
    monkeypatch.setattr(observation_models,'inputs_for',lambda primary,**kw:(calls.append(('source',kw['symbol'])),source)[1])
    def update(primary,provider,at,**kw):
        assert provider is source and kw['advance'] is False and kw['scheduled'] is False
        calls.append(('update',kw['symbol']))
        return {'status':'complete' if available else 'missing','target':'2026-11-13'}
    monkeypatch.setattr(x0599_runtime,'update_observation',update)
    monkeypatch.setattr(dashboard_store,'update_dashboard',lambda *a,**k:pytest.fail('model repair went to display dataset collector'))
    monkeypatch.setattr(quality,'run_quality',lambda *a,**k:{'run_id':'checked','execution_status':'complete',
        'daily_health':{'status':'normal' if available else 'issues','incidents':[] if available else
          [{'id':'gap','datasets':[symbol+':model'],'repair_keys':['model:'+symbol]}],'waiting':[]}})
    commands.process_commands(db,lambda:source,None,None,None,now,pause=lambda _:None)
    result=commands.command_status(db,now)['requests'][0]
    assert calls==[('source',symbol),('update',symbol)]
    assert result['state']=='finished'
    assert result['outcome']==('verified' if available else 'issues_remain')
