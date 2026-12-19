from copy import deepcopy
from datetime import UTC, datetime

import pytest

from investment_assistant.market_clock import sessions
from investment_assistant.score_effects import forward_outcomes


class CountedRows(list):
    traversals = 0

    def __iter__(self):
        self.traversals += 1
        return super().__iter__()


def snapshot(rows):
    return {'id':'capture', 'payload':{'symbol':'QQQM','rows':rows,
        'dff':{'object':'DFF','unit':'percent','observations':[]}}}


def test_forward_snapshot_anchor_lookup_is_bounded_per_capture():
    days=sessions('2020-01-01','2024-12-31')
    rows=CountedRows({'date':d,'adj_open':100.,'adj_close':100.} for d in days)
    meta={'symbol':'QQQM','market':'US','price_anchor':{'date':days[-1],'adj_close':125.}}
    result=forward_outcomes([], [snapshot(rows)], meta, datetime(2025,2,3,tzinfo=UTC))
    assert result['source_ids']==['capture']
    assert rows.traversals <= 2, 'each bar must not rescan the whole history for the same anchor'


@pytest.mark.parametrize('anchor_close',[None,0,-1,80.])
def test_missing_or_bad_anchor_keeps_due_outcome_missing(anchor_close):
    days=sessions('2024-02-01','2025-01-31')
    bars=[{'date':d,'adj_open':100.,'adj_close':110.} for d in days]
    meta={'symbol':'QQQM','market':'US','price_anchor':{'date':'2024-01-31','adj_close':100.}}
    if anchor_close is not None:
        bars.insert(0,{'date':'2024-01-31','adj_open':anchor_close,'adj_close':anchor_close})
    captured=snapshot(bars)
    captured['payload']['dff']['observations']=[{'date':d,'value':0.} for d in sessions('2024-01-01','2025-01-31')]
    original=deepcopy(captured)
    origins=[{'signal_date':'2024-01-31','entry_date':'2024-02-01','score':5.,'prediction':5.,'horizon':12}]
    result=forward_outcomes(origins,[captured],meta,datetime(2025,2,3,tzinfo=UTC))
    assert captured==original
    assert result['missing']==([] if anchor_close==80. else ['2024-01-31'])
