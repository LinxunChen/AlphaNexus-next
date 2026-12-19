"""Persisted score alert rules, through publication and notification interfaces."""
import json
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant.score_notifications import activate, dispatch_score_notifications, read_notifications
from investment_assistant.scoring import save_score
from investment_assistant.source_admission import CONTRACT_PATH
from investment_assistant.storage import connection, initialize

NOW = datetime(2026, 10, 13, 2, tzinfo=UTC)


def publish(db, day, score, now=NOW, version='v1', kind='original'):
    price = json.loads(CONTRACT_PATH.read_text())['bindings']['price/QQQM']['expected']
    snapshot = dict(kind='current_capture' if kind == 'original' else 'controlled', day=day, score=score,
                    symbol='QQQM', price_identity={k:v for k,v in price.items() if k not in {'source','source_version'}},
                    price_source=price['source'], price_source_version=price['source_version'], prices=[], series={})
    return save_score(db, {'symbol': 'QQQM', 'date': day, 'model_version': version,
                          'model_definition_id': version, 'record_kind': kind},
                      [{'id': 'one', 'subscore': score, 'coefficient': 1.0}],
                      snapshot,
                      now, quality_checked=True)


class Sender:
    def __init__(self, acceptance='accepted'):
        self.calls, self.acceptance = [], acceptance

    def send(self, title, content):
        self.calls.append((title, content))
        return {'acceptance': self.acceptance, 'serial': 'controlled', 'human_receipt': 'unverified'}


@pytest.mark.parametrize('previous,current,reasons', [(5, 6, ['high_score']), (4, 5, []),
                         (4, 5.00001, ['score_change']), (7.5, 6, ['score_change', 'high_score'])])
def test_exact_thresholds_merge_and_restart_dedup(tmp_path, previous, current, reasons):
    db = tmp_path / 'db.sqlite'
    initialize(db)
    publish(db, '2026-10-09', previous, NOW - timedelta(days=2))
    activate(db, NOW - timedelta(minutes=1))
    publish(db, '2026-10-12', current)
    sender = Sender()
    result = dispatch_score_notifications(db, NOW, sender)
    assert len(result) == bool(reasons)
    with connection(db, readonly=True) as conn:
        records = read_notifications(conn)
    if reasons:
        assert records[0]['event']['reasons'] == reasons
        assert records[0]['receipt']['human_receipt'] == 'unverified'
        assert 'border-radius:12px' in sender.calls[0][1]
        assert '评分变化' in sender.calls[0][1]
    activate(db, NOW + timedelta(seconds=1))
    assert dispatch_score_notifications(db, NOW + timedelta(minutes=1), sender) == []
    assert len(sender.calls) == bool(reasons)


def test_baseline_silent_and_recomputed_or_controlled_does_not_alert(tmp_path):
    db = tmp_path / 'db.sqlite'
    initialize(db)
    publish(db, '2026-10-12', 8)
    activate(db, NOW)
    publish(db, '2026-10-12', 9, NOW + timedelta(seconds=1))
    publish(db, '2026-10-12', 7, NOW + timedelta(seconds=2), kind='controlled')
    assert dispatch_score_notifications(db, NOW + timedelta(minutes=1), Sender()) == []


@pytest.mark.parametrize('acceptance,expected', [('rejected', 'failed'), ('unknown', 'ambiguous')])
def test_rejections_bounded_and_ambiguous_never_resent(tmp_path, acceptance, expected):
    db = tmp_path / 'db.sqlite'
    initialize(db)
    activate(db, NOW - timedelta(minutes=1))
    publish(db, '2026-10-12', 6)
    sender = Sender(acceptance)
    assert dispatch_score_notifications(db, NOW, sender)[0]['status'] == expected
    assert dispatch_score_notifications(db, NOW + timedelta(seconds=30), sender) == []
    dispatch_score_notifications(db, NOW + timedelta(minutes=1), sender)
    dispatch_score_notifications(db, NOW + timedelta(minutes=6), sender)
    dispatch_score_notifications(db, NOW + timedelta(minutes=50), sender)
    assert len(sender.calls) == (3 if acceptance == 'rejected' else 1)


def test_daily_high_scores_and_gap_comparison_do_not_cross_model_versions(tmp_path):
    db = tmp_path / 'db.sqlite'
    initialize(db)
    publish(db, '2026-10-08', 3, NOW - timedelta(days=4))
    activate(db, NOW - timedelta(minutes=1))
    publish(db, '2026-10-12', 6)
    first = Sender()
    dispatch_score_notifications(db, NOW, first)
    assert '跨2个交易日' in first.calls[0][1]
    later = NOW + timedelta(days=1)
    publish(db, '2026-10-13', 6.5, later)
    second = Sender()
    dispatch_score_notifications(db, later, second)
    assert len(second.calls) == 1
    publish(db, '2026-10-13', 3, later, version='v2')
    assert dispatch_score_notifications(db, later, Sender()) == []


def test_blocked_or_superseded_pending_score_is_suppressed(tmp_path):
    from investment_assistant.score_admission import save_admission

    db = tmp_path / 'db.sqlite'
    initialize(db)
    activate(db, NOW - timedelta(minutes=1))
    publish(db, '2026-10-12', 6)
    save_admission(db, '2026-10-12', 'v1', NOW, reasons=[{'reason': 'controlled quality failure'}])
    sender = Sender()
    assert dispatch_score_notifications(db, NOW, sender) == []
    assert not sender.calls
    with connection(db, readonly=True) as conn:
        assert read_notifications(conn)[0]['status'] == 'suppressed'


def test_new_model_publication_supersedes_old_model_pending_alert(tmp_path):
    db = tmp_path / 'db.sqlite'
    initialize(db)
    activate(db, NOW - timedelta(minutes=1))
    publish(db, '2026-10-12', 7)
    publish(db, '2026-10-12', 3, NOW + timedelta(seconds=1), version='v2')
    sender = Sender()
    assert dispatch_score_notifications(db, NOW + timedelta(seconds=2), sender) == []
    assert not sender.calls
