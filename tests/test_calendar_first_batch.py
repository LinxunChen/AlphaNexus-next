import json
from datetime import datetime, timedelta

import pytest

from investment_assistant import update_history
from investment_assistant.daily_details import render_details
from investment_assistant.runtime import SCHEMA as TICKS
from investment_assistant.storage import connection, initialize

DAY = '2026-12-10'
OPEN = datetime.fromisoformat('2026-12-10T09:00:00+00:00')


@pytest.mark.parametrize('case,elapsed,label', [
    ('before',-1,'—'), ('opening',0,'—'), ('old_tick_finished',40,'—'), ('new_tick',105,'—'),
    ('future_finish',140,'—'), ('in_progress',650,'—'), ('stalled',650,'异常'), ('missed_batch',180,'异常'),
    ('no_worker',40,'异常'), ('deadline',3600,'异常'), ('source_failure',120,'异常'),
    ('old_value',120,'异常'), ('partial_data',120,'—'), ('received',180,'正常'),
])
def test_cn_opening_is_not_the_receipt_deadline(tmp_path, monkeypatch, case, elapsed, label):
    path = tmp_path/'runtime.sqlite'
    initialize(path)
    now = OPEN + timedelta(seconds=elapsed)
    def stamp(seconds):
        return (OPEN + timedelta(seconds=seconds)).isoformat()
    prices, keys = update_history.market_members('CN')
    first = {key:'2026-12-01' for key in keys}
    records = []
    actual = sorted(prices) if case == 'received' else sorted(prices)[:1] if case in ('source_failure','old_value','partial_data') else []
    for key in actual:
        records.append(dict(key=key,target=DAY,started_at=stamp(60),completed_at=stamp(90),run_id=key,
                            mode='dashboard_scheduled',status='failed' if case=='source_failure' else 'complete',
                            actual_date='2026-12-09' if case=='old_value' else DAY,
                            value=None if case=='source_failure' else 1.0,source='tushare'))
    monkeypatch.setattr(update_history,'_records',lambda *_:(records.copy(), first))
    with connection(path) as db:
        db.executescript(TICKS)
        def tick(run, start, finish, target):
            db.execute('INSERT INTO runtime_ticks VALUES (?,?,?,?,?,?,?,?)',(run,1,stamp(start),
                stamp(finish) if finish is not None else None,'scheduled','complete' if finish is not None else 'running',
                json.dumps({'CN':target,'US':'2026-12-09'}),None))
        if case != 'no_worker':
            tick('previous',-300,35,'2026-12-09')
        if case in ('future_finish','missed_batch','new_tick','in_progress','stalled','deadline'):
            tick('first',30,160 if case in ('future_finish','missed_batch') else None,DAY)
        if case in ('in_progress','deadline'):
            db.execute('CREATE TABLE runtime_liveness(pid,checked_at)')
            db.execute('INSERT INTO runtime_liveness VALUES (?,?)',(1,now.isoformat()))
        row = next(r for r in update_history.read_update_calendar(db,now) if r['date']==DAY)
        cell = row['cells']['cn_price']
        assert cell['label'] == label
        if label=='—' and elapsed>=0:
            assert cell['state']=='waiting'
            assert '等待首批采集' in render_details(cell)
            assert all(p['first_batch_until']==stamp(3600) for p in cell['components'] if p['state']=='no_record')
        if case == 'source_failure':
            assert '采集失败' in render_details(cell)
            assert sum(bool(p.get('first_batch_until')) for p in cell['components']) == 3
        if case == 'old_value':
            assert any(p['state']=='source_pending' for p in cell['components'])
