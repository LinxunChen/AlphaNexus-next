import json
import threading
from datetime import UTC, datetime, timedelta

import pytest

from investment_assistant import ai_observation as ai
from investment_assistant import ai_observation_store as store
from investment_assistant.scoring import SCORE_SCHEMA
from investment_assistant.storage import connection, initialize

DAY = '2026-11-20'
CN_CLOSE = datetime(2026, 11, 20, 9, 5, tzinfo=UTC)
US_CLOSE = datetime(2026, 11, 21, 0, 20, tzinfo=UTC)
RESULT = dict(score=7, reason='股息率较高，估值也有支撑。', watch='盈利与分红仍需跟踪。', evidence_ids=['932315_dy'])


class Judge:
    model, effort, skill_version = 'test-model', 'ultra', 'version'

    def __init__(self, skill_text=None):
        self.skill_text = skill_text or '捕获时的评分规则'

    def __call__(self, snapshot, cancel):
        assert self.skill_text == '捕获时的评分规则'
        assert 'score' not in snapshot
        return RESULT


def core_rows(symbol, now):
    from investment_assistant.asset_catalog import DATASETS
    from investment_assistant.core_macro_observation import expected_day
    return [{'key': key, 'subject_id': spec['subject'], 'date': day, 'value': 2, 'status': 'current'}
            for key, spec in DATASETS.items() if symbol in spec['assets'] and (day := expected_day(key, now))]


def panel(primary, now, symbol):
    return {'symbol': symbol, 'data_status': 'current', 'quote': {'date': DAY, 'close': 10},
            'score': {'value': 8}, 'dashboard': [
                {'key': key, 'subject_id': '.NDX', 'date': DAY, 'value': 12, 'status': 'current'}
                for key in ('ndx_pe', 'ndx_pb') if symbol == 'QQQM'] + core_rows(symbol, now), 'technical': []}


def test_qqqm_waits_for_both_target_attempts_then_preserves_the_actual_snapshot(tmp_path):
    primary = tmp_path / 'daily.sqlite'
    early = datetime(2026, 12, 1, 23, 32, tzinfo=UTC)
    target = '2026-12-01'
    panel_rows = [{'key': key, 'subject_id': '.NDX', 'status': 'current', 'date': '2026-11-30',
                   'value': value} for key, value in [('ndx_pe', 30), ('ndx_pb', 9)]]

    def reader(path, now, symbol):
        return {**panel(path, now, symbol), 'quote': {'date': target, 'close': 10},
                'market_timing': {'expected_session': target}, 'dashboard': panel_rows + core_rows(symbol, now)}

    def capture(now):
        ai.capture_sessions(primary, now, reader=reader, model_factory=Judge)

    capture(early)
    assert store.has_session(primary, 'BRK-B', target)
    assert not store.has_session(primary, 'QQQM', target)
    observed = datetime(2026, 12, 2, 0, 17, tzinfo=UTC)
    for row in panel_rows:
        row['collection_status'] = dict(key=row['key'], target='2026-11-30', status='complete',
                                        finished_at=early.isoformat())
    panel_rows[0].update(date=target, value=31)
    capture(observed)
    assert not store.has_session(primary, 'QQQM', target)
    receipt = panel_rows[1]['collection_status']
    receipt.update(target=target, status='failed', finished_at=(observed + timedelta(seconds=1)).isoformat())
    capture(observed)
    assert not store.has_session(primary, 'QQQM', target)
    capture(observed + timedelta(seconds=1))
    assert store.has_session(primary, 'QQQM', target)
    panel_rows[1].update(date=target, value=99)
    capture(observed + timedelta(seconds=2))
    with store._db(primary) as conn:
        snapshot = json.loads(conn.execute("SELECT snapshot FROM judgments WHERE symbol='QQQM'").fetchone()[0])
    pe, pb = [r for r in snapshot['metrics'] if r['key'] in ('ndx_pe', 'ndx_pb')]
    assert (pe['date'], pe['value'], pb['date'], pb['value']) == (target, 31, '2026-11-30', 9)


def test_qqqm_deadline_freezes_with_missing_valuations_without_a_later_refresh(tmp_path, monkeypatch):
    from time import monotonic
    primary = tmp_path / 'daily.sqlite'
    original = ai.capture_sessions
    captured = threading.Event()
    busy = threading.Event()
    cutoff = datetime(2026, 11, 21, 1, tzinfo=UTC)

    def capture(db, now, **kw):
        def reader(path, now, symbol):
            item = panel(path, now, symbol)
            item['dashboard'] = []
            return item
        original(db, now, reader=reader, model_factory=Judge, **kw)
        if store.has_session(db, 'QQQM', DAY):
            captured.set()

    def occupied(db, cancel):
        busy.set()
        cancel.wait(5)
        return False

    monkeypatch.setattr(ai, 'capture_sessions', capture)
    monkeypatch.setattr(ai, 'reconcile', lambda *_, **kwargs: None)
    monkeypatch.setattr(ai, 'run_next', occupied)
    start = monotonic()
    def clock():
        return cutoff + timedelta(seconds=monotonic() - start - .3)
    service = ai.AIObservationService(primary, clock=clock)
    try:
        assert busy.wait(timeout=2)
        assert captured.wait(timeout=3)
        with store._db(primary) as conn:
            # The same deadline also enqueues BRK-B. It may finish before this thread reads.
            frozen = conn.execute("SELECT symbol,enqueued_at FROM judgments WHERE symbol='QQQM'").fetchall()
        assert len(frozen) == 1 and frozen[0]['symbol'] == 'QQQM'
        assert datetime.fromisoformat(frozen[0]['enqueued_at']) >= cutoff
    finally:
        service.close()


def test_exchange_dates_freeze_then_archive_and_compare_late(tmp_path):
    primary = tmp_path / 'state.sqlite'
    def capture(now, reader=panel):
        ai.capture_sessions(primary, now, reader=reader, model_factory=Judge)

    capture(CN_CLOSE - timedelta(minutes=10))
    assert not store.state_path(primary).exists()
    capture(CN_CLOSE)
    assert all(store.has_session(primary, s, DAY) for s in ('563020', '159209', '159361', '518850'))
    assert not store.has_session(primary, 'QQQM', DAY)
    capture(US_CLOSE)
    assert all(store.has_session(primary, s, DAY) for s in ('QQQM', 'BRK-B'))
    # No new input can replace what was captured, even after a collector revises a price.
    capture(US_CLOSE, lambda *_: pytest.fail('tried to refreeze'))
    capture(US_CLOSE + timedelta(days=1), lambda *_: pytest.fail('tried to backfill a weekend'))
    ai.reconcile(primary, US_CLOSE, online_reader=lambda *_: pytest.fail('read online before a saved judgment'))
    while ai.run_next(primary, threading.Event(), clock=lambda: US_CLOSE, model_factory=Judge):
        pass
    def route(*_):
        return {'path': str(primary), 'model_version': 'PC_DD'}
    ai.reconcile(primary, US_CLOSE, online_reader=lambda *a, **kw: None, route_reader=route)
    first = store.read_observation(primary, '159209', DAY)['record']
    assert first['result'] == RESULT and first['comparison'] is None
    assert first['snapshot']['quote']['close'] == 10

    later = US_CLOSE + timedelta(hours=1)

    def original(path, symbol, session, now, *, route):
        assert store.read_observation(path, symbol, session)['record']['generated_at'] < now.isoformat()
        return dict(score=3.8, model_version='PC_DD', record_id='original', input_snapshot_id='snap',
                    factors=[{'id': 'ppi', 'label': 'PPI状态', 'contribution': -1}], observed_at=now.isoformat())

    ai.reconcile(primary, later, online_reader=original, route_reader=lambda *_: pytest.fail('changed frozen route'))
    saved = store.read_observation(primary, '159209', DAY)['record']
    assert saved['result'] == first['result'] and saved['generated_at'] == first['generated_at']
    assert saved['comparison']['status'] == 'different_band'
    assert 'PPI状态扣分' in saved['comparison']['summary']
    assert not primary.exists()


def test_quote_readiness_and_model_failure_never_overwrite_current_day(tmp_path):
    primary = tmp_path / 'state.sqlite'

    def incomplete(p, n, s):
        row = panel(p, n, s)
        if s == '159209':
            row['quote']['date'] = '2026-11-19'
        else:
            row['data_status'] = 'revision_blocked'
        return row

    ai.capture_sessions(primary, CN_CLOSE, reader=incomplete, model_factory=Judge)
    assert not store.state_path(primary).exists()
    ai.capture_sessions(primary, CN_CLOSE, reader=panel, model_factory=Judge)

    class Broken(Judge):
        def __call__(self, snapshot, cancel):
            raise TimeoutError('private upstream response')

    assert ai.run_next(primary, threading.Event(), model_factory=Broken, clock=lambda: CN_CLOSE)
    retry = store.read_observation(primary, '159209', DAY)
    assert retry['status'] == 'retry' and retry['record'] is None


@pytest.mark.parametrize(('online', 'expected'), [(3.99, '低'), (4, '中'), (6, '中'), (6.01, '高')])
def test_existing_display_bands_and_gold_objective(online, expected):
    judgment = {'symbol': '518850', 'session': DAY, 'result': RESULT}
    r = dict(score=online, record_id='r', input_snapshot_id='i', observed_at=US_CLOSE.isoformat(),
             model_version=ai.GOLD_RISK_VERSION)
    result = ai.comparison_for(judgment, r)
    assert result['online_band'] == expected and result['status'] == 'different_purpose'
    assert '下行风险' in result['summary']


def test_reader_checks_original_target_route_and_eligibility(tmp_path, monkeypatch):
    db = tmp_path / 'online.sqlite'
    initialize(db)
    with connection(db) as conn:
        conn.executescript(SCORE_SCHEMA)
        conn.execute('CREATE TABLE qqqm_model_activation(payload TEXT)')
        conn.execute('INSERT INTO qqqm_model_activation VALUES (?)', (json.dumps(
            dict(model_version='online', activated_at=CN_CLOSE.isoformat())),))
        for key, version, kind, day, time in [
            ('original', 'online', 'original', DAY, US_CLOSE), ('revision', 'online', 'recomputed', DAY, US_CLOSE),
            ('unrelated', 'candidate', 'original', DAY, US_CLOSE), ('future', 'online', 'original', DAY, US_CLOSE + timedelta(days=1)),
            ('old', 'online', 'original', '2026-11-19', US_CLOSE)]:
            payload = dict(symbol='QQQM', score=5, model_version=version, date=day, record_kind=kind,
                           record_id=key, input_snapshot_id=key)
            conn.execute('INSERT INTO score_records VALUES(?,?,?,?,?,?,?,?)',
                         (key, 'QQQM', day, version, kind, time.isoformat(), key, json.dumps(payload)))
        conn.commit()
    monkeypatch.setattr(ai, 'score_eligible', lambda conn, record, now: record['record_id'] == 'original')
    assert ai.read_online_original(db, 'QQQM', DAY, US_CLOSE)['record_id'] == 'original'
    assert ai.read_online_original(db, 'QQQM', '2026-11-18', US_CLOSE) is None
    assert ai.read_online_original(db, '159209', DAY, US_CLOSE) is None
    with connection(db) as conn:
        conn.execute('INSERT INTO qqqm_model_activation VALUES (?)', (json.dumps(
            dict(model_version='next-release', activated_at=(US_CLOSE + timedelta(minutes=1)).isoformat())),))
        conn.commit()
    after_switch = US_CLOSE + timedelta(hours=1)
    assert ai.online_route(db, 'QQQM', after_switch)['model_version'] == 'next-release'
    previous = ai.online_route(db, 'QQQM', US_CLOSE)
    assert ai.read_online_original(db, 'QQQM', DAY, after_switch, route=previous)['record_id'] == 'original'
    monkeypatch.setattr(ai, 'score_eligible', lambda *a, **kw: False)
    assert ai.read_online_original(db, 'QQQM', DAY, US_CLOSE) is None


def test_model_wait_runs_in_background_and_stops_with_worker(tmp_path, monkeypatch):
    started = threading.Event()
    stopped = threading.Event()
    captured = threading.Event()

    def model_wait(path, cancel):
        if captured.is_set():
            started.set()
            cancel.wait(5)
            stopped.set()
        return False

    monkeypatch.setattr(ai, 'capture_sessions', lambda *_: captured.set())
    monkeypatch.setattr(ai, 'reconcile', lambda *_, **kwargs: None)
    monkeypatch.setattr(ai, 'run_next', model_wait)
    service = ai.AIObservationService(tmp_path / 'market.sqlite')
    try:
        service.dashboard_refreshed()
        assert started.wait(timeout=3)
        # A second completed market tick can still signal while inference is waiting.
        service.dashboard_refreshed()
        assert service.thread.is_alive() and not stopped.is_set()
    finally:
        service.close()
    assert stopped.is_set() and not service.thread.is_alive()


def test_first_comparison_after_a_companion_release_recovers_historical_registration(tmp_path):
    db = tmp_path / 'main.sqlite'
    old, new = [tmp_path / (name + '.sqlite') for name in ('old', 'new')]
    switch = US_CLOSE + timedelta(days=1)
    initialize(db)
    for path, day in [(old, CN_CLOSE), (new, switch)]:
        initialize(path)
        with connection(path) as conn:
            conn.execute('CREATE TABLE model_activation(activated_at TEXT, payload TEXT)')
            conn.execute('INSERT INTO model_activation VALUES(?,?)', (day.isoformat(), json.dumps(
                {'symbol': '159209', 'model_version': path.stem, 'model_definition_id': path.stem})))
            conn.commit()
    with connection(db) as conn:
        conn.execute('CREATE TABLE observation_models(symbol TEXT, path TEXT)')
        conn.execute('INSERT INTO observation_models VALUES(?,?)', ('159209', str(new)))
        conn.execute('CREATE TABLE observation_model_history(symbol TEXT, path TEXT, registered_at TEXT)')
        conn.executemany('INSERT INTO observation_model_history VALUES(?,?,?)',
                         [('159209', str(old), CN_CLOSE.isoformat()), ('159209', str(new), switch.isoformat())])
        conn.commit()
    assert ai.online_route(db, '159209', US_CLOSE)['path'] == str(old)
    assert ai.online_route(db, '159209', switch)['path'] == str(new)
