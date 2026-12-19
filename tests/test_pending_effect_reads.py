import json
import sqlite3
from datetime import UTC, datetime

import pytest

from investment_assistant.score_effects import _capture_ids, _has_mature_origin, _outcome_prices
from investment_assistant.tracking import SCHEMA, public_tracking, read_tracking
from investment_assistant.tracking_read import active_tracking


@pytest.mark.parametrize('indexed',[False,True])
def test_pending_capture_ids_preserve_order_currency_presence_and_cutoff(indexed):
    c=sqlite3.connect(':memory:')
    c.row_factory=sqlite3.Row
    c.executescript(SCHEMA)
    items=[{'symbol':'QQQM','rows':[],'dff':{}},
           {'symbol':'QQQM','currency':'USD','rows':[],'dff':{}},
           {'symbol':'QQQM','currency':None,'rows':[],'dff':{}},
           {'symbol':'QQQM','currency':'CNY','rows':[],'dff':{}},
           {'symbol':'BRK-B','rows':[],'dff':{}},
           {'symbol':'QQQM','dff':{}}, {'symbol':'QQQM','rows':[]}]
    if indexed:
        c.execute("""CREATE INDEX read_cache_capture_metadata ON tracking_inputs(observed_at,json_extract(payload,'$.symbol'),json_extract(payload,'$.currency'),json_type(payload,'$.currency'),json_type(payload,'$.rows'),json_type(payload,'$.dff'),id)""")
    snapshots=[]
    for i,p in enumerate(items):
        c.execute('insert into tracking_inputs values (?,?,?)',(str(i),'2026-01-01',json.dumps(p)))
        snapshots.append({'id':str(i),'payload':p})
    c.execute('insert into tracking_inputs values (?,?,?)',('future','2026-02-01',json.dumps(items[0])))
    assert _capture_ids(c,'2026-01-01','2026-01-31','QQQM','USD') == _outcome_prices(snapshots,{'symbol':'QQQM','market':'US'},'2026-01-31')[2] == ['0','1']


def test_maturity_uses_last_session_and_reopens_full_calculation():
    origins=[{'signal_date':'2025-01-31'}]
    assert not _has_mature_origin(origins,'US','2026-01-29')
    assert _has_mature_origin(origins,'US','2026-01-30')
    assert _has_mature_origin(origins,'US','2026-02-02')


@pytest.mark.parametrize('fee',[None,0.,0.0005,0.001])
def test_active_projection_matches_public_view_of_full_ledger(fee):
    c=sqlite3.connect(':memory:')
    c.row_factory=sqlite3.Row
    c.executescript(SCHEMA)
    for version in ['retired','active']:
        c.execute('insert into tracking_versions values (?,?,?)',(version,'2026-01-01T00:00:00+00:00',json.dumps({'symbol':'QQQM'})))
        for friction in [0.,0.0005,0.001]:
            for strategy in ['model','fixed75','hold100']:
                p={'date':'2026-01-01','observed_at':'2026-01-02T00:00:00+00:00','nav':100}
                c.execute('insert into tracking_accounts values (?,?,?,?,?,?)',(version,friction,strategy,'2026-01-01','live',json.dumps(p)))
    old=read_tracking(c,include_inputs=False,friction=fee)
    old['versions']=[v for v in old['versions'] if v['id']=='active']
    new=active_tracking(c,'active',friction=fee)
    now=datetime(2026,2,1,tzinfo=UTC)
    assert public_tracking(new,now)==public_tracking(old,now)
    assert len(new['accounts'])*2==len(old['accounts'])
