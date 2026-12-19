import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from investment_assistant.observation_models import model_for_version
from investment_assistant.pipeline import digest
from investment_assistant.quality_baselines import observation_baseline_recoveries
from investment_assistant.scoring import SCORE_SCHEMA
from investment_assistant.storage import initialize


@pytest.fixture
def stores(tmp_path):
    """A real model registered outside the primary DB, with a late original."""
    path = tmp_path / 'observer.sqlite'
    symbol = '159209'
    model = model_for_version('159209-PCDD-RESEARCH-OBS-v1')
    definition = digest(model.definition())
    target = '2026-11-27'
    late = datetime.fromisoformat('2026-11-27T14:30:00+00:00')
    check = {'key': 'old-gap', 'dataset': symbol + ':model', 'field': 'comparison_baseline',
             'rule': 'evaluation', 'status': 'unknown', 'target': target,
             'actual': {'symbol': symbol, 'target': target, 'model_version': model.VERSION}}
    admission = dict(symbol=symbol, status='passed', model_version=model.VERSION, model_definition_id=definition)
    snapshot = dict(symbol=symbol, requested_target=target, price=123)
    snapshot_id = digest(snapshot)
    score = dict(date=target, symbol=symbol, model_version=model.VERSION, model_definition_id=definition,
                 input_snapshot_id=snapshot_id, record_kind='original', score=5)
    score['record_id'] = digest(score)
    initialize(path, symbol=symbol)
    with sqlite3.connect(path) as db:
        db.executescript(SCORE_SCHEMA)
        db.execute('CREATE TABLE model_activation(id TEXT,activated_at TEXT,payload TEXT)')
        db.execute('INSERT INTO model_activation VALUES(?,?,?)',
                   (digest(admission), '2026-11-01T00:00:00+00:00', json.dumps(admission)))
        db.execute('INSERT INTO score_snapshots VALUES(?,?,?)', (snapshot_id, late.isoformat(), json.dumps(snapshot)))
        db.execute('INSERT INTO score_records VALUES(?,?,?,?,?,?,?,?)',
                   (score['record_id'], symbol, target, model.VERSION, 'original',
                    late.isoformat(), snapshot_id, json.dumps(score)))
    primary = sqlite3.connect(':memory:')
    primary.execute('CREATE TABLE observation_models(symbol TEXT,path TEXT)')
    primary.execute('INSERT INTO observation_models VALUES(?,?)', (symbol, str(path)))
    try:
        yield primary, path, check, late
    finally:
        primary.close()


def test_observer_baseline_appears_only_after_both_record_and_snapshot(stores):
    primary, _, check, late = stores
    assert not observation_baseline_recoveries(primary, [check], late - timedelta(microseconds=1))
    proof = observation_baseline_recoveries(primary, [check], late)['old-gap']
    assert proof['target'] == check['target']
    assert proof['symbol'] == '159209' and proof['record_kind'] == 'original'
    assert proof['observed_at'] == proof['collected_at'] == late.isoformat()
    assert proof['activation_id'] and proof['snapshot_id'] and proof['record_id']


@pytest.mark.parametrize('statement', [
    """UPDATE model_activation SET payload=json_set(payload,'$.model_definition_id','wrong')""",
    """UPDATE score_snapshots SET payload='{}'""",
    """UPDATE score_snapshots SET collected_at='2027-01-01T00:00:00+00:00'""",
    """UPDATE score_records SET payload=json_set(payload,'$.record_kind','controlled')""",
    """UPDATE dataset_identity SET symbol='518850'""",
])
def test_mismatched_observer_identity_or_snapshot_keeps_gap(stores, statement):
    primary, path, check, late = stores
    with sqlite3.connect(path) as db:
        db.execute(statement)
    assert observation_baseline_recoveries(primary, [check], late) == {}


@pytest.mark.parametrize(('field', 'wrong'), [('symbol', '518850'), ('requested_target', '2026-11-26')])
def test_hash_valid_snapshot_from_another_asset_or_day_keeps_gap(stores, field, wrong):
    primary, path, check, late = stores
    with sqlite3.connect(path) as db:
        snapshot = json.loads(db.execute('SELECT payload FROM score_snapshots').fetchone()[0])
        snapshot[field] = wrong
        snapshot_id = digest(snapshot)
        db.execute('UPDATE score_snapshots SET id=?,payload=?', (snapshot_id, json.dumps(snapshot)))
        score = json.loads(db.execute('SELECT payload FROM score_records').fetchone()[0])
        del score['record_id']
        score['input_snapshot_id'] = snapshot_id
        score['record_id'] = digest(score)
        db.execute('UPDATE score_records SET id=?,snapshot_id=?,payload=?',
                   (score['record_id'], snapshot_id, json.dumps(score)))
    assert not observation_baseline_recoveries(primary, [check], late)
