"""Automatic open revisions must bind the price, active observations and every affected order."""
import copy
import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from investment_assistant import revision_review as review
from investment_assistant.pipeline import digest
from investment_assistant.tracking import SCHEMA as TRACKING_SCHEMA
from investment_assistant.x0599_runtime import check_revisions


def price(day, value):
    return dict(date=day, open=value, adj_open=value, close=570., adj_close=570., dividend=0., split=0.)


@pytest.fixture
def scenario():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript(TRACKING_SCHEMA)
    old = dict(symbol='BRK-B', source='yfinance', source_version='version', rows=[price('2026-11-20', 573.255)])
    new = dict(symbol='BRK-B', source='yfinance', source_version='version', requested_target='2026-11-23',
               prices=[price('2026-11-20', 573.26), price('2026-11-23', 572.53)])
    yield conn, old, new
    conn.close()


def test_unused_open_is_the_only_permitted_change(scenario):
    conn, old, new = scenario
    with pytest.raises(review.UnreviewedPriceChange):
        check_revisions(old, new)
    assert review._unused_opens(conn, old, new) == [
        dict(date='2026-11-20', field=k, before=573.255, after=573.26) for k in ('open', 'adj_open')]


@pytest.mark.parametrize('field,value', [('close', 571.), ('adj_close', 571.), ('dividend', 1.),
                                         ('split', 2.), ('adj_open', 573.25999)])
def test_mixed_price_action_or_inconsistent_adjusted_open_stays_blocked(scenario, field, value):
    conn, old, new = scenario
    new['prices'][0][field] = value
    with pytest.raises(ValueError):
        review._unused_opens(conn, old, new)
    if field in ('split', 'dividend'):
        # Even an already-approved open or no open correction must not hide an action.
        new['prices'][0]['open'] = old['rows'][0]['open']
        with pytest.raises(ValueError, match='公司行动'):
            check_revisions(old, new, check_actions=True)


def test_trade_checks_cover_seed_accounts_live_executions_and_pending_orders(scenario):
    conn, old, new = scenario
    conn.execute("INSERT INTO tracking_accounts VALUES ('old',0,'model','2026-11-20','historical',?)",
                 (json.dumps({'trades': [{'execution_date': '2026-11-20', 'price': 573.255}]}),))
    with pytest.raises(ValueError, match='成交'):
        review._unused_opens(conn, old, new)
    conn.execute('DELETE FROM tracking_accounts')
    conn.execute("INSERT INTO tracking_decisions VALUES ('current',0,'model','2026-11-20',?)",
                 (json.dumps({'status': 'pending'}),))
    with pytest.raises(ValueError, match='开盘计划'):
        review._unused_opens(conn, old, new)
    conn.execute("INSERT INTO tracking_executions VALUES ('current',0,'model','2026-11-20',?)",
                 (json.dumps({'status': 'executed'}),))
    with pytest.raises(ValueError, match='成交'):
        review._unused_opens(conn, old, new)
    conn.execute('UPDATE tracking_executions SET payload=?', (json.dumps({'status': 'skipped'}),))
    assert review._unused_opens(conn, old, new)


def test_score_parity_rejects_orphan_tamper_third_value_and_changed_meaning(scenario, monkeypatch):
    from investment_assistant import observation_models
    from investment_assistant.scoring import SCORE_SCHEMA

    conn, old, new = scenario
    conn.executescript(SCORE_SCHEMA)
    changes = review._unused_opens(conn, old, new)
    model = SimpleNamespace(VERSION='v1', SYMBOL='BRK-B', definition=lambda: {'v': 1})
    monkeypatch.setattr(observation_models, 'explain_model', lambda m, s, d: {'score': 5., 'record_id': 'expl'})
    ss = dict(prices=old['rows'], requested_target='2026-11-20')
    def record(snapshot):
        conn.execute('DELETE FROM score_records')
        b = digest(snapshot)
        r = dict(score=5., model_version='v1', symbol='BRK-B', date='2026-11-20',
                 model_definition_id=digest(model.definition()), input_snapshot_id=b)
        rid = digest(r)
        conn.execute("INSERT INTO score_records VALUES (?,?,?,'v1','original','now',?,?)",
                     (rid, 'BRK-B', '2026-11-20', b, json.dumps({**r, 'record_id': rid})))
        return b
    binding = record(ss)
    with pytest.raises(ValueError, match='缺少绑定'):
        review._score_parity(conn, model, changes, verify_bindings=True)
    conn.execute("INSERT INTO score_snapshots VALUES (?,'now',?)", (binding, json.dumps(ss)))
    assert len(review._score_parity(conn, model, changes, verify_bindings=True)) == 1
    conn.execute("UPDATE score_records SET payload=json_set(payload,'$.score',4)")
    with pytest.raises(ValueError, match='无法复现'):
        review._score_parity(conn, model, changes, verify_bindings=True)
    other = copy.deepcopy(ss)
    other['prices'][0]['open'] = 573.250
    conn.execute("INSERT INTO score_snapshots VALUES (?,'now',?)", (record(other), json.dumps(other)))
    with pytest.raises(ValueError, match='第三种值'):
        review._score_parity(conn, model, changes, verify_bindings=True)
    record(ss)
    monkeypatch.setattr(observation_models, 'explain_model', lambda m, s, d: {
        'score': 5. if s['prices'][0]['open'] == 573.255 else 4., 'record_id': 'expl'})
    with pytest.raises(ValueError, match='拆解受'):
        review._score_parity(conn, model, changes, verify_bindings=True)


def test_approval_scopes_retry_to_a_verified_failure_and_active_model(scenario, tmp_path):
    conn, _, _ = scenario
    conn.execute('CREATE TABLE model_activation(payload TEXT)')
    conn.execute("INSERT INTO model_activation VALUES ('{}')")
    conn.execute(review.SCHEMA)
    failures = [dict(id=k, reason=reason, finished_at='yesterday', started_at='yesterday')
                for k, reason in [('allowed', review.REVISION_BLOCK), ('different', review.REVISION_BLOCK),
                                  ('unauthorized', 'permission')]]
    conn.execute('CREATE TABLE publications(id INTEGER PRIMARY KEY,revision TEXT,payload TEXT)')
    sha = hashlib.sha256(b'{}').hexdigest()
    evidence = tmp_path / (sha + '.json')
    evidence.write_bytes(b'{}')
    proof = dict(price_sha256='prices', evidence_files={str(evidence): sha}, version=review.AUTO_VERSION, status='passed', activation_id=digest({}), target='2026-11-23',
                 baseline_sha256='baseline', changes=[], cleared_tracking_runs=['allowed', 'unauthorized'])
    key = digest([review.AUTO_VERSION, proof['activation_id'], proof['baseline_sha256'], proof['target'], []])
    conn.execute('INSERT INTO price_revision_reviews VALUES (?,?,?)',
                 (key, 'now', json.dumps({**proof, 'evidence_sha256': digest(proof)})))
    assert review.unresolved_tracking_failures(conn, '2026-11-23', failures) == failures
    conn.execute("INSERT INTO publications(revision,payload) VALUES ('prices',?)",
                 (json.dumps({'price_revision_review': {'id': key, 'cleared_tracking_runs': ['allowed']}}),))
    assert review.unresolved_tracking_failures(conn, '2026-11-23', failures) == failures[1:]
    evidence.write_bytes(b'changed')
    assert review.unresolved_tracking_failures(conn, '2026-11-23', failures) == failures
    evidence.write_bytes(b'{}')
    assert review.unresolved_tracking_failures(conn, '2026-11-20', failures) == failures
    conn.execute("UPDATE model_activation SET payload='{\"version\":2}'")
    assert review.unresolved_tracking_failures(conn, '2026-11-23', failures) == failures


def test_explicit_opt_in_is_exact_and_can_be_revoked(tmp_path):
    db = tmp_path/'source.sqlite'
    flag = tmp_path/'source.sqlite.auto-unused-open.enabled'
    assert not review.automatic_review_enabled(db)
    flag.write_text('true')
    assert not review.automatic_review_enabled(db)
    flag.write_text(review.AUTO_VERSION + '\n')
    assert review.automatic_review_enabled(db)
    flag.unlink()
    assert not review.automatic_review_enabled(db)
