import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial

import pytest

from investment_assistant.notification_store import SCHEMA
from investment_assistant.score_brief_gaps import ensure_gaps, late_scores, record_delivery

FRIDAY = datetime(2026, 11, 20, 10, tzinfo=UTC)
SATURDAY = FRIDAY + timedelta(hours=15)
SESSION = '2026-11-20'


def brief(*, research=(), ai=None, supplements=(), market='CN', cutoff=FRIDAY):
    packet = {'scores': list(research)}
    if ai is not None:
        packet['ai_scores'] = list(ai)
    return {'score_brief_as_of': cutoff.isoformat(), 'batches': [
        {'market': market, 'session': SESSION, 'due_at': cutoff.isoformat(),
         'evidence': packet, 'late_scores': list(supplements)}]}


def ledger(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return closing(conn)


def test_two_missing_scores_are_settled_independently_across_briefs_and_restart(tmp_path):
    path = tmp_path/'notices.sqlite'
    gap = {'symbol': '159209', 'status': 'missing'}
    score = {**gap, 'status': 'current', 'score': 3.82, 'record_id': 'research-id',
             'observed_at': (FRIDAY + timedelta(hours=4)).isoformat()}
    ai_score = {**score, 'record_id': 'ai-id', 'score_kind': 'ai', 'score': 7}
    def recent(*_):
        return {'scores': [score]}
    with ledger(path) as conn, conn:
        record_delivery(conn, 'cn', brief(research=[gap], ai=[gap]), 'accepted')
        first = late_scores(conn, recent, SATURDAY, ai_reader=lambda *_: {'159209': gap})
        assert [s['record_id'] for s in first] == ['research-id']
        record_delivery(conn, 'us', brief(supplements=first, market='US', cutoff=SATURDAY), 'accepted')

    with ledger(path) as conn, conn:
        def lookup(market, target, symbols, now):
            assert (market, target, symbols) == ('CN', SESSION, ['159209'])
            return {'159209': ai_score}

        second = late_scores(conn, recent, SATURDAY, ai_reader=lookup)
        assert [(s['score_kind'], s['record_id'], s['original_message_id']) for s in second] == [
            ('ai', 'ai-id', 'cn')]
        assert second[0]['market'] == 'CN' and second[0]['misreported'] is False
        supplement = brief(supplements=second, market='US', cutoff=SATURDAY)
        record_delivery(conn, 'retry', supplement, 'failed')
        assert late_scores(conn, recent, SATURDAY, ai_reader=lookup) == second
        record_delivery(conn, 'retry', supplement, 'ambiguous')
        assert not late_scores(conn, recent, SATURDAY, ai_reader=lookup)


def test_ai_and_research_can_be_supplemented_in_the_same_brief(tmp_path):
    gap = {'symbol': 'QQQM', 'status': 'unverified'}
    score = {**gap, 'status': 'current', 'score': 7, 'record_id': 'research'}
    ai_score = {**score, 'score_kind': 'ai', 'record_id': 'ai'}
    with ledger(tmp_path/'meta') as conn, conn:
        payload = brief(market='US', research=[gap], ai=[gap])
        record_delivery(conn, 'us', payload, 'ambiguous')
        rows = late_scores(conn, lambda *_: {'scores': [score]}, SATURDAY,
                           ai_reader=lambda *_: {'QQQM': ai_score})
        assert [r['record_id'] for r in rows] == ['research', 'ai']
        record_delivery(conn, 'cn', brief(supplements=rows, cutoff=SATURDAY), 'ambiguous')
        record_delivery(conn, 'us', payload, 'accepted')  # Late duplicate completion after the supplement.
        assert not late_scores(conn, lambda *_: pytest.fail('already sent'), SATURDAY,
                               ai_reader=lambda *_: pytest.fail('already sent'))


def test_upgrade_recovers_only_modern_unsettled_ambiguous_rows(tmp_path):
    path = tmp_path/'meta'
    gap = {'symbol': 'BRK-B', 'status': 'missing'}
    research = {'original_message_id': 'original', 'session': SESSION, 'symbol': 'BRK-B'}
    original = brief(research=[gap, {'symbol': 'QQQM', 'status': 'current'}], ai=[gap])
    legacy = brief(research=[{'symbol': 'legacy', 'status': 'missing'}])
    del legacy['score_brief_as_of']
    with ledger(path) as conn, conn:
        rows = [('old', 'ambiguous', legacy), ('original', 'ambiguous', original),
                ('ai', 'ambiguous', brief(supplements=[{**research, 'score_kind': 'ai'}])),
                ('rejection', 'failed', brief(supplements=[research]))]
        conn.executemany('INSERT INTO messages VALUES (?,?,?,1,?,?,NULL)',
                         [(i, SESSION, status, FRIDAY.isoformat(), json.dumps(p)) for i,status,p in rows])
        ensure_gaps(conn)
        assert [r[0] for r in conn.execute('SELECT symbol FROM score_brief_gaps')] == ['BRK-B']
        assert not conn.execute('SELECT 1 FROM ai_score_brief_gaps').fetchall()
        record_delivery(conn, 'one-shot', {**brief(supplements=[research], research=[gap]),
                                          'kind':'score_supplement'}, 'accepted')

    with ledger(path) as conn, conn:
        ensure_gaps(conn)
        record_delivery(conn, 'original', original, 'ambiguous')
        assert not conn.execute('SELECT 1 FROM score_brief_gaps').fetchall()
        assert not conn.execute('SELECT 1 FROM ai_score_brief_gaps').fetchall()
        assert conn.execute("SELECT status FROM messages WHERE id='original'").fetchone()[0] == 'ambiguous'


def test_reservations_cover_in_flight_and_retryable_frozen_supplements_only(tmp_path):
    gap = {'symbol': 'BRK-B', 'status': 'missing'}
    score = {**gap, 'status': 'current', 'score': 2.07}
    with ledger(tmp_path/'meta') as conn, conn:
        record_delivery(conn, 'us', brief(research=[gap]), 'ambiguous')
        def read():
            return late_scores(conn, lambda *_: {'scores': [score]}, FRIDAY)
        [late] = read()
        retry = brief(supplements=[late])
        conn.execute('INSERT INTO messages VALUES (?,?,?,?,?,?,NULL)',
                     ('carrier', SESSION, 'sending', 1, FRIDAY.isoformat(), json.dumps(retry)))
        assert read() == []
        conn.execute("UPDATE messages SET status='failed' WHERE id='carrier'")
        assert read() == []
        conn.execute("UPDATE messages SET attempts=3 WHERE id='carrier'")
        assert read() == [late]
        conn.execute("UPDATE messages SET attempts=1, day='2026-11-19' WHERE id='carrier'")
        assert read() == [late]


def test_final_ai_outcomes_close_only_their_own_gaps_and_read_one_batch(tmp_path):
    ai = [{'symbol': symbol, 'status': status} for symbol, status in [
        ('159209', 'missing'), ('518850', 'unverified'), ('563020', 'insufficient'), ('159361', 'failed')]]
    with ledger(tmp_path/'meta') as conn, conn:
        record_delivery(conn, 'cn', brief(ai=ai), 'accepted')
        assert {r[0] for r in conn.execute('SELECT symbol FROM ai_score_brief_gaps')} == {'159209','518850'}
        def unavailable(*_):
            raise sqlite3.OperationalError('busy')
        assert not late_scores(conn, None, SATURDAY, ai_reader=unavailable)
        calls = []
        def resolved(market, session, symbols, now):
            calls.append((market, session, symbols, now))
            return {'159209': {'status': 'insufficient'}, '518850': {'status': 'failed'}}
        assert not late_scores(conn, None, SATURDAY, ai_reader=resolved)
        assert calls == [('CN', SESSION, ['159209', '518850'], SATURDAY)]
        assert not late_scores(conn, None, SATURDAY, ai_reader=lambda *_: pytest.fail('terminal result'))


def test_legacy_message_and_existing_research_ledger_never_imply_ai_gaps(tmp_path):
    path = tmp_path/'meta'
    gap = {'symbol': '159209', 'status': 'missing'}
    with ledger(path) as conn, conn:
        old = brief(research=[gap])
        conn.execute('INSERT INTO messages VALUES (?,?,?,?,?,?,?)',
                     ('old', SESSION, 'accepted', 1, FRIDAY.isoformat(), json.dumps(old), '{}'))
        ensure_gaps(conn)
        assert conn.execute('SELECT original_message FROM score_brief_gaps').fetchone()[0] == 'old'
        assert conn.execute('SELECT count(*) FROM ai_score_brief_gaps').fetchone()[0] == 0
        conn.execute('DROP TABLE ai_score_brief_gaps')  # Simulate an installed, pre-AI sidecar.
    with ledger(path) as conn, conn:
        ensure_gaps(conn)
        assert conn.execute('SELECT original_message FROM score_brief_gaps').fetchone()[0] == 'old'
        assert conn.execute('SELECT count(*) FROM ai_score_brief_gaps').fetchone()[0] == 0


def test_expired_capture_window_does_not_forget_a_previously_seen_job(tmp_path):
    ai = [{'symbol':'159209', 'status':'missing', 'expected_model_version':'one'},
          {'symbol':'518850', 'status':'missing'}]
    with ledger(tmp_path/'meta') as conn, conn:
        record_delivery(conn, 'cn', brief(ai=ai), 'accepted')
        def absent(_market, _session, symbols, _now):
            return {s:{'symbol':s, 'status':'not_captured'} for s in symbols}
        assert not late_scores(conn, None, SATURDAY, ai_reader=absent)
        assert [r[0] for r in conn.execute('SELECT symbol FROM ai_score_brief_gaps')] == ['159209']
        score = {'symbol':'159209', 'status':'current', 'score':7, 'record_id':'one'}
        def version(model):
            return lambda *_: {'159209':{**score, 'model_version':model}}
        assert not late_scores(conn, None, SATURDAY, ai_reader=version('replacement'))
        rows = late_scores(conn, None, SATURDAY, ai_reader=version('one'))
        assert [r['record_id'] for r in rows] == ['one']


def test_gap_follows_real_archive_outage_and_final_retry(tmp_path):
    from investment_assistant import ai_observation_store as archive
    from investment_assistant.ai_score_brief import read_ai_scores

    primary = tmp_path / 'market.sqlite'
    read_ai = partial(read_ai_scores, primary)
    meta = {'model': 'model-a', 'effort': 'high', 'skill_version': 'v1'}
    assert archive.enqueue(primary, '159209', SESSION, {}, meta, FRIDAY)
    entries = read_ai('CN', SESSION, ['159209', '518850'], FRIDAY)
    assert entries['159209']['expected_model_version'] and not entries['518850']['expected_model_version']
    with ledger(tmp_path/'meta') as conn, conn:
        record_delivery(conn, 'cn', brief(ai=entries.values()), 'accepted')
        file = archive.state_path(primary)
        offline = file.rename(tmp_path/'offline.sqlite')
        assert not late_scores(conn, None, SATURDAY, ai_reader=read_ai)
        assert conn.execute('SELECT count(*) FROM ai_score_brief_gaps').fetchone()[0] == 2
        offline.rename(file)
        # A readable archive confirms no 518850 capture after exchange midnight.
        assert not late_scores(conn, None, SATURDAY, ai_reader=read_ai)
        assert [r[0] for r in conn.execute('SELECT symbol FROM ai_score_brief_gaps')] == ['159209']
        for minute in (1, 3, 10):
            attempt = SATURDAY + timedelta(minutes=minute)
            job = archive.claim_next(primary, attempt)
            assert archive.fail(primary, job, 'failed', attempt)
        last = read_ai('CN', SESSION, ['159209'], attempt)['159209']
        assert last['status'] == 'failed' and last['model_version'] is None
        assert last['expected_model_version'] == entries['159209']['expected_model_version']
        assert not late_scores(conn, None, attempt, ai_reader=read_ai)
        assert conn.execute('SELECT count(*) FROM ai_score_brief_gaps').fetchone()[0] == 0
