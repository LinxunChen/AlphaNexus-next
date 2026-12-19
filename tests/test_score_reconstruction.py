import json
import math
import sqlite3
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from investment_assistant import score_reconstruction as reconstruction
from investment_assistant.market_clock import sessions
from investment_assistant.pipeline import digest
from investment_assistant.qqqm_models import for_version, map_inputs
from investment_assistant.score_history import SCHEMA, read_history
from investment_assistant.scoring import SCORE_SCHEMA

NOW = datetime(2026, 11, 7, 12, tzinfo=UTC)


@pytest.fixture
def source_db(monkeypatch):
    # Source transport admission is checked separately against the real captures.
    monkeypatch.setattr('investment_assistant.source_admission.admit_model', lambda x: [])
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript(SCORE_SCHEMA + SCHEMA)
    model = for_version('QQQM-RD-CAL-v2', strict=True)
    days = sessions('2024-01-02', '2026-11-06', 'US')
    prices = [{'date': d, 'adj_close': 100+i*.05+2*math.sin(i/15)} for i, d in enumerate(days)]
    rates = [{'date': d, 'value': 4+math.sin(i/50)*.2} for i, d in enumerate(days)]
    snapshot = dict(kind='current_capture', symbol='QQQM', model_version=model.VERSION,
                    price_identity={'symbol': 'QQQM'}, prices=prices, series={'DGS2': {'observations': rates}})
    tracking = dict(symbol='QQQM', market='US', model_version=model.VERSION,
                    model_definition_id=digest(model.algorithm_definition()), seed_identity='seed', tracking_id='track')
    inputs = {'adj_close': pd.Series([p['adj_close'] for p in prices], index=pd.to_datetime(days)),
              'DGS2': pd.Series([r['value'] for r in rates], index=pd.to_datetime(days))}
    mapped = map_inputs(model, inputs, pd.DatetimeIndex(days))
    archive = dict(seed_identity='seed', continuous_mapping=True, points=[
        dict(date=d, score=float(mapped.loc[pd.Timestamp(d), 'score']), record_kind='historical_rebuild')
        for d in days if '2025-01-02' <= d <= '2026-10-30'])
    conn.execute('INSERT INTO score_history_archives VALUES(?,?,?)', (digest(archive), NOW.isoformat(), json.dumps(archive)))
    for day in ['2026-11-03', '2026-11-04', '2026-11-05', '2026-11-06']:
        snap = deepcopy(snapshot)
        snap['prices'] = [p for p in prices if p['date'] <= day]
        snap['series']['DGS2']['observations'] = [r for r in rates if r['date'] <= day]
        score, _ = reconstruction.replay(snap, model, day)
        record = dict(symbol='QQQM', model_version=model.VERSION, model_definition_id=tracking['model_definition_id'],
                      date=day, score=score, record_kind='original')
        conn.execute('INSERT INTO score_snapshots VALUES(?,?,?)', (digest(snap), NOW.isoformat(), json.dumps(snap)))
        conn.execute('INSERT INTO score_records VALUES(?,?,?,?,?,?,?,?)',
                     (day, 'QQQM', day, model.VERSION, 'original', NOW.isoformat(), digest(snap), json.dumps(record)))
    yield conn, tracking, snapshot, model
    conn.close()


def test_append_only_overlay_keeps_live_records_original_count_and_asof(source_db):
    conn, tracking, _, _ = source_db
    original_rows = [tuple(r) for r in conn.execute('SELECT * FROM score_records')]
    original = read_history(conn, 'QQQM', NOW, tracking)
    plan = reconstruction.build(conn, tracking, '2026-11-02', NOW)
    identity = reconstruction.install(conn, tracking, plan, NOW)
    assert reconstruction.install(conn, tracking, plan, NOW) == identity
    projected = reconstruction.apply_to_history(conn, original, tracking, NOW)
    assert projected['original_observations'] == original['original_observations'] == 4
    assert projected['original_missing_dates'] == ['2026-11-02']
    assert projected['diagnostics']['missing_days'] == 0
    point = next(p for p in projected['points'] if p['date'] == '2026-11-02')
    assert point['record_kind'] == 'reconstructed' and point['historical_pit'] == 'unverified'
    assert next(p for p in original['points'] if p['date'] == '2026-11-02')['score'] is None
    assert reconstruction.apply_to_history(conn, original, tracking, NOW-timedelta(seconds=1)) == original
    assert [tuple(r) for r in conn.execute('SELECT * FROM score_records')] == original_rows
    assert conn.execute('SELECT count(*) FROM score_attempts').fetchone()[0] == 0
    actual = deepcopy(original)
    next(p for p in actual['points'] if p['date'] == '2026-11-02').update(score=3, record_kind='original')
    assert reconstruction.apply_to_history(conn, actual, tracking, NOW) == actual


def test_future_inputs_cannot_change_target_and_target_price_is_required(source_db):
    _, _, snapshot, model = source_db
    expected = reconstruction.replay(snapshot, model, '2026-11-02')
    changed = deepcopy(snapshot)
    for p in changed['prices']:
        if p['date'] > '2026-11-02':
            p['adj_close'] = 999999
    for r in changed['series']['DGS2']['observations']:
        if r['date'] > '2026-11-02':
            r['value'] = 999999
    assert reconstruction.replay(changed, model, '2026-11-02') == expected
    changed['prices'] = [p for p in changed['prices'] if p['date'] != '2026-11-02']
    with pytest.raises(ValueError, match='target close missing'):
        reconstruction.replay(changed, model, '2026-11-02')


def test_existing_dates_changed_definition_plan_and_evidence_are_rejected(source_db):
    conn, tracking, _, _ = source_db
    with pytest.raises(ValueError, match='actual history gap'):
        reconstruction.build(conn, tracking, '2026-11-03', NOW)
    with pytest.raises(ValueError, match='definition differs'):
        reconstruction.build(conn, dict(tracking, model_definition_id='changed'), '2026-11-02', NOW)
    plan = reconstruction.build(conn, tracking, '2026-11-02', NOW)
    with pytest.raises(ValueError, match='verified replay'):
        reconstruction.install(conn, tracking, dict(plan, score=3), NOW)
    reconstruction.install(conn, tracking, plan, NOW)
    conn.execute("UPDATE score_history_reconstructions SET payload='{}'")
    original = read_history(conn, 'QQQM', NOW, tracking)
    rejected = reconstruction.apply_to_history(conn, original, tracking, NOW)
    assert rejected['points'] == original['points']
    assert rejected['display_review_error']


def test_saved_score_must_replay_exactly(source_db):
    conn, tracking, _, _ = source_db
    row = conn.execute("SELECT payload FROM score_records WHERE id='2026-11-03'").fetchone()
    record = json.loads(row[0])
    record['score'] += .01
    conn.execute("UPDATE score_records SET payload=? WHERE id='2026-11-03'", (json.dumps(record),))
    with pytest.raises(ValueError, match='cannot be reproduced'):
        reconstruction.build(conn, tracking, '2026-11-02', NOW)


def test_brkb_replay_uses_own_session_close_and_effective_filings(monkeypatch):
    from types import SimpleNamespace

    from investment_assistant import observation_models

    model = SimpleNamespace(SYMBOL='BRK-B', HISTORY_START='2026-11-02')
    target = '2026-11-02'
    future = '2026-11-03'
    snap = dict(kind='current_capture', symbol='BRK-B',
                prices=[{'date': target}, {'date': future}],
                series={'financials': {'reports': [
                    {'filed': '2026-08-10', 'effective_date': '2026-08-11'},
                    {'filed': target, 'effective_date': future}]},
                    'cash': {'observations': [{'date': target}, {'date': future}]}})

    def explain(active, inputs, day):
        assert active is model and day == target
        assert inputs['prices'] == snap['prices'][:1]
        assert inputs['series']['financials']['reports'] == snap['series']['financials']['reports'][:1]
        assert inputs['series']['cash']['observations'] == snap['series']['cash']['observations'][:1]
        return {'score': 4.0, 'factors': []}

    monkeypatch.setattr(observation_models, 'explain_model', explain)
    assert reconstruction._replay_brkb(snap, model, target) == (4, [])
    with pytest.raises(ValueError, match='price history'):
        reconstruction._replay_brkb(dict(snap, prices=snap['prices'][1:]), model, target)
    with pytest.raises(ValueError, match='own-asset'):
        reconstruction._replay_brkb(dict(snap, symbol='QQQM'), model, target)
