"""The six navigation cards read only the original visible for their own market day."""

import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from investment_assistant import ai_observation_store as store
from investment_assistant import asset_navigation, product
from investment_assistant.storage import initialize
from investment_assistant.web_read_cache import WebReadCache

# China has finished Friday at this instant; the US is still trading Friday.
NOW = datetime(2026, 11, 20, 16, tzinfo=UTC)
THURSDAY, FRIDAY = '2026-11-19', '2026-11-20'


def save(path, symbol, day, value, generated, *, delay=timedelta(seconds=1)):
    queued = generated - delay
    assert store.enqueue(path, symbol, day, {'private_snapshot': True}, {'skill_text': 'private'}, queued)
    job = store.claim_next(path, queued)
    assert (job['symbol'], job['session']) == (symbol, day)
    assert store.finish(path, job, dict(score=value, reason=f'{symbol} 原始依据', watch='待观察条件'), generated)


def test_exact_sessions_are_read_once_without_input_history_or_side_effects(tmp_path, monkeypatch):
    path = tmp_path / 'primary.sqlite'
    targets = {'QQQM': THURSDAY, '159209': FRIDAY, '518850': FRIDAY, 'BRK-B': THURSDAY}
    empty = store.read_navigation_observations(path, targets, NOW)
    assert all(v['status'] == 'missing' and v['record'] is None for v in empty.values())
    assert not store.state_path(path).exists() and not path.exists()

    save(path, 'QQQM', THURSDAY, 3, NOW - timedelta(hours=15))
    save(path, 'QQQM', FRIDAY, 7, NOW - timedelta(seconds=1))
    save(path, '159209', THURSDAY, 3, NOW - timedelta(days=1))
    save(path, '159209', FRIDAY, 7, NOW + timedelta(minutes=1), delay=timedelta(minutes=2))
    save(path, '518850', FRIDAY, None, NOW)
    save(path, 'BRK-B', THURSDAY, 5, NOW + timedelta(minutes=5))

    calls, queries = [], []
    original = store._db

    @contextmanager
    def traced(*args, **kwargs):
        calls.append(kwargs)
        with original(*args, **kwargs) as conn:
            conn.set_trace_callback(queries.append)
            yield conn

    monkeypatch.setattr(store, '_db', traced)
    read = store.read_navigation_observations(path, targets, NOW)
    assert calls == [{}] and len([q for q in queries if 'judgments' in q]) == 1
    assert read['QQQM']['record'] == {'score': 3, 'session': THURSDAY, 'reason': 'QQQM 原始依据'}
    assert read['159209'] == {'status': 'pending', 'target': FRIDAY, 'record': None}
    assert read['518850']['status'] == 'saved' and read['518850']['record']['score'] is None
    assert read['BRK-B'] == {'status': 'missing', 'target': THURSDAY, 'record': None}


def test_warm_page_rechecks_ai_only_for_navigation_and_current_data(tmp_path, monkeypatch):
    path = tmp_path / 'runtime.sqlite'
    initialize(path)
    cache = WebReadCache()

    def read():
        with cache.scope():
            page = product.read_asset_page(path, NOW, '159209', navigation_cache=cache)
            return page['assets'][0], {r['symbol']: r['ai_observation'] for r in page['navigation_assets']}

    _, before = read()
    assert before['QQQM']['target'] == THURSDAY and before['159209']['target'] == FRIDAY
    assert not store.state_path(path).exists()

    save(path, '159209', FRIDAY, 7, NOW)
    saved, after = read()
    assert after['159209']['record']['score'] == saved['ai_observation']['record']['score'] == 7
    assert all(row['status'] == 'missing' for symbol, row in after.items() if symbol != '159209')

    def no_archive(*args, **kwargs):
        raise AssertionError('business reader accessed AI')
    monkeypatch.setattr(store, '_db', no_archive)
    monkeypatch.setattr(asset_navigation, 'read_navigation_observations', no_archive)
    assert product.read_product(path, NOW, include_evidence=False, include_overview=False)['assets']
    assert 'score' not in product.read_blind_dashboard_asset(path, NOW, '159209')


def test_future_original_and_comparison_stay_out_of_full_product(tmp_path):
    path = tmp_path / 'runtime.sqlite'
    initialize(path)
    save(path, '159209', FRIDAY, 7, NOW + timedelta(minutes=1), delay=timedelta(minutes=2))
    store.attach_comparison(path, '159209', FRIDAY, {'online_score': 3.8, 'summary': '晚到对照'},
                            NOW + timedelta(minutes=5))

    def full(as_of):
        assets = product.read_product(path, as_of, include_ai=True, include_overview=False,
                                      include_evidence=False)['assets']
        return next(a['ai_observation'] for a in assets if a['symbol'] == '159209')

    before = full(NOW)
    assert before['status'] == 'pending' and before['record'] is None and not before['dates']
    later = full(NOW + timedelta(minutes=2))
    assert later['record']['score'] == 7 and later['record']['comparison'] is None
    final = full(NOW + timedelta(minutes=5))
    assert final['record']['comparison']['online_score'] == 3.8


def test_single_bad_saved_result_does_not_take_other_scores_offline(tmp_path):
    path = tmp_path / 'runtime.sqlite'
    save(path, '159209', FRIDAY, 7, NOW)
    save(path, '518850', FRIDAY, 3, NOW)
    with sqlite3.connect(store.state_path(path)) as conn:
        conn.execute("UPDATE judgments SET result='false' WHERE symbol='159209'")
    read = store.read_navigation_observations(path, {'159209': FRIDAY, '518850': FRIDAY}, NOW)
    assert read['159209']['status'] == 'unavailable' and read['159209']['record'] is None
    assert read['518850']['record']['score'] == 3
