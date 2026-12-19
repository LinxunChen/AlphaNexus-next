import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone

import pytest

from investment_assistant import ai_observation_store as archive

NOW = datetime(2026, 11, 20, 18, 0, tzinfo=timezone(timedelta(hours=8)))
DAY = '2026-11-20'
META = {'model': 'gpt-6.2-astra', 'effort': 'ultra', 'skill_version': 'v1'}
RESULT = {'score': 7, 'reason': '股息率在既有样本中偏高。', 'watch': '短历史。', 'evidence_ids': ['index_dy']}
SNAPSHOT = {'index_dy': {'value': 4, 'date': DAY}}


def add(primary, symbol='159209', day=DAY):
    return archive.enqueue(primary, symbol, day, SNAPSHOT, META, NOW)


def save(primary, symbol='159209', day=DAY, result=None):
    assert add(primary, symbol, day)
    job = archive.claim_next(primary, NOW)
    assert archive.finish(primary, job, RESULT if result is None else result, NOW)


def test_read_and_empty_poll_never_initialize_store_or_primary(tmp_path):
    primary = tmp_path / 'runtime.sqlite'
    assert archive.read_observation(primary, '159209', DAY) == dict(
        status='missing', record=None, dates=[], target=DAY, selected_date=None)
    assert not archive.has_session(primary, '159209', DAY)
    assert archive.claim_next(primary, NOW) is None
    assert not archive.pending_comparisons(primary)
    assert not list(tmp_path.iterdir())


def test_original_inputs_and_comparison_are_immutable_and_separately_timed(tmp_path):
    primary = tmp_path / 'runtime.sqlite'
    assert add(primary)
    assert not archive.enqueue(primary, '159209', DAY, {}, {**META, 'skill_version': 'v2'}, NOW)
    assert not archive.attach_comparison(primary, '159209', DAY, {'score': 3.8}, NOW)
    job = archive.claim_next(primary, NOW)
    later = NOW + timedelta(minutes=1)
    assert job['snapshot'] == SNAPSHOT and job['metadata'] == META
    assert archive.finish(primary, job, RESULT, later)
    assert not archive.finish(primary, job, {**RESULT, 'score': 3}, later)
    assert not archive.claim_next(primary, later)
    original = archive.read_observation(primary, '159209', DAY)['record']
    assert original['generated_at'] == later.astimezone(UTC).isoformat()
    assert original['comparison'] is None
    payload = {'symbol': '159209', 'session': DAY, 'score': 3.8, 'record_id': 'online:initial'}
    comparison_time = later + timedelta(days=2)
    with pytest.raises(ValueError):
        archive.attach_comparison(primary, '159209', DAY, {**payload, 'session': '2026-11-19'}, comparison_time)
    assert archive.attach_comparison(primary, '159209', DAY, payload, comparison_time)
    assert not archive.attach_comparison(primary, '159209', DAY, {**payload, 'score': 8.0}, comparison_time)
    assert archive.read_observation(primary, '159209', DAY)['record'] == {
        **original, 'comparison': payload, 'compared_at': comparison_time.astimezone(UTC).isoformat(),
    }
    assert not primary.exists()


def test_concurrency_single_claim_expired_lease_cannot_overwrite_new_owner(tmp_path):
    primary = tmp_path / 'runtime.sqlite'
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(lambda _: add(primary), range(4))).count(True) == 1
        jobs = [j for j in pool.map(lambda _: archive.claim_next(primary, NOW), range(4)) if j]
    assert len(jobs) == 1
    old = jobs[0]
    assert archive.claim_next(primary, NOW + timedelta(seconds=archive.LEASE_SECONDS-1)) is None
    expiry = NOW + timedelta(seconds=archive.LEASE_SECONDS)
    assert not archive.finish(primary, old, RESULT, expiry)
    new = archive.claim_next(primary, expiry)
    assert new['token'] != old['token'] and new['attempt'] == 2
    assert not archive.fail(primary, old, '旧调用迟到', expiry)
    assert archive.finish(primary, new, RESULT, expiry)
    assert not archive.finish(primary, old, RESULT, expiry)


def test_retry_budget_and_exhausted_crash_survive_restart(tmp_path):
    primary = tmp_path / 'runtime.sqlite'
    assert add(primary)
    now = NOW
    for attempt, delay in enumerate(archive.RETRY_DELAYS, start=1):
        job = archive.claim_next(primary, now)
        assert job['attempt'] == attempt
        assert archive.fail(primary, job, '超时', now)
        assert archive.read_observation(primary, '159209', DAY)['status'] == 'retry'
        assert archive.claim_next(primary, now + timedelta(seconds=delay-1)) is None
        now += timedelta(seconds=delay)
    job = archive.claim_next(primary, now)
    assert job['attempt'] == archive.MAX_ATTEMPTS
    assert archive.claim_next(primary, now + timedelta(seconds=archive.LEASE_SECONDS)) is None
    assert archive.has_session(primary, '159209', DAY)
    assert not add(primary)
    view = archive.read_observation(primary, '159209', DAY)
    assert view['status'] == 'failed' and view['dates'] == [] and view['record'] is None


def test_history_dates_no_substitution_for_explicit_date(tmp_path):
    primary = tmp_path / 'runtime.sqlite'
    save(primary, day='2026-11-18')
    save(primary, day='2026-11-19')
    assert add(primary)
    view = archive.read_observation(primary, '159209', DAY)
    assert view['status'] == 'pending' and view['record']['session'] == '2026-11-19'
    assert view['dates'] == ['2026-11-19', '2026-11-18']
    assert archive.read_observation(primary, '159209', DAY, DAY)['record'] is None
    assert archive.read_observation(primary, '159209', selected_date='2026-11-17')['record'] is None
    assert archive.read_observation(primary, '159209', DAY, '2026-11-18')['record']['session'] == '2026-11-18'
    assert not archive.read_observation(primary, 'QQQM', DAY)['dates']


def test_late_comparison_rotates_and_insufficient_remains_unscored(tmp_path):
    primary = tmp_path / 'runtime.sqlite'
    for symbol in ('BRK-B', '563020', '159361'):
        save(primary, symbol)
    save(primary, 'QQQM', result={**RESULT, 'score': None, 'reason': '依据不足'})
    assert archive.read_observation(primary, 'QQQM', DAY)['record']['result']['score'] is None
    assert not archive.attach_comparison(primary, 'QQQM', DAY, {'score': 3.1}, NOW)
    batch = [archive.pending_comparisons(primary, 1, NOW + timedelta(seconds=i))[0]['symbol'] for i in range(3)]
    assert set(batch) == {'BRK-B', '563020', '159361'}


def test_only_saved_score_pins_its_first_route_through_rollover(tmp_path):
    primary = tmp_path / 'runtime.sqlite'
    old = {'path': '/first.sqlite', 'model_version': 'v1', 'model_definition_id': 'old'}
    new = {'path': '/second.sqlite', 'model_version': 'v2'}
    assert archive.bind_comparison_route(primary, '159209', DAY, old) is None
    assert not list(tmp_path.iterdir())
    assert add(primary)
    assert archive.bind_comparison_route(primary, '159209', DAY, old) is None
    job = archive.claim_next(primary, NOW)
    assert archive.finish(primary, job, RESULT, NOW)
    with ThreadPoolExecutor(max_workers=2) as pool:
        routes = list(pool.map(lambda r: archive.bind_comparison_route(primary, '159209', DAY, r), [old, new]))
    original = routes[0]
    other = new if original == old else old
    assert original in (old, new) and routes[1] == original
    assert archive.bind_comparison_route(primary, '159209', DAY, other) == original
    assert archive.pending_comparisons(primary)[0]['comparison_route'] == original
    with pytest.raises(ValueError, match='pinned'):
        archive.attach_comparison(primary, '159209', DAY, {'online_model': other['model_version']}, NOW)
    assert archive.attach_comparison(primary, '159209', DAY, {'online_model': original['model_version']}, NOW)
    assert archive.read_observation(primary, '159209', DAY)['record']['comparison_route'] == original
    save(primary, 'QQQM', result={**RESULT, 'score': None})
    assert archive.bind_comparison_route(primary, 'QQQM', DAY, old) is None


def test_old_archives_stay_read_only_on_get_and_upgrade_on_worker_write(tmp_path):
    primary = tmp_path / 'runtime.sqlite'
    save(primary)
    with sqlite3.connect(archive.state_path(primary)) as conn:
        conn.execute('ALTER TABLE judgments DROP COLUMN comparison_route')
        conn.execute('PRAGMA user_version=0')
    assert archive.read_observation(primary, '159209', DAY)['record']['comparison_route'] is None
    with sqlite3.connect(archive.state_path(primary)) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 0
    route = {'path': '/frozen.sqlite', 'model_version': 'v1'}
    assert archive.bind_comparison_route(primary, '159209', DAY, route) == route
    assert archive.read_observation(primary, '159209', DAY)['record']['comparison_route'] == route


def test_foreign_archive_is_not_modified_and_bad_result_is_not_published(tmp_path):
    primary = tmp_path / 'runtime.sqlite'
    path = archive.state_path(primary)
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE foreign_data(x)')
    with pytest.raises(ValueError, match='identity'):
        add(primary)
    assert archive.read_observation(primary, '159209', DAY)['status'] == 'unavailable'
    with sqlite3.connect(path) as conn:
        assert [r[0] for r in conn.execute('SELECT name FROM sqlite_master')] == ['foreign_data']
    other = tmp_path / 'isolated.sqlite'
    assert add(other)
    job = archive.claim_next(other, NOW)
    with pytest.raises(ValueError, match='score'):
        archive.finish(other, job, {**RESULT, 'score': 4}, NOW)
    assert archive.read_observation(other, '159209', DAY)['status'] == 'running'


def test_past_blocked_comparison_waits_for_new_approved_original(tmp_path):
    import json

    from investment_assistant.ai_observation import reconcile
    from investment_assistant.score_admission import save_admission
    from investment_assistant.scoring import SCORE_SCHEMA
    from investment_assistant.storage import connection, initialize

    primary = tmp_path / "runtime.sqlite"
    initialize(primary)
    save(primary, "QQQM")
    route = dict(path=str(primary), model_version="v1")
    archive.bind_comparison_route(primary, "QQQM", DAY, route)
    with connection(primary) as conn:
        conn.executescript(SCORE_SCHEMA)
    save_admission(primary, DAY, "v1", NOW, reasons=[{"rule": "required_inputs"}])
    reconcile(primary, NOW)
    assert not archive.paused_routes(primary)
    # Saturday is already after Friday's window even though the expected
    # market session is still Friday. New York must have crossed midnight.
    reconcile(primary, NOW + timedelta(hours=18))
    assert not archive.paused_routes(primary)
    later = NOW + timedelta(days=1)
    reconcile(primary, later)
    assert archive.paused_routes(primary) == [("QQQM", DAY, route)]
    assert archive.pending_comparisons(primary, now=later) == []
    with archive._db(primary) as conn:
        before = conn.execute("SELECT comparison_checked_at FROM judgments").fetchone()[0]
    reconcile(primary, later + timedelta(hours=1), online_reader=lambda *a, **kw: pytest.fail("unchanged"))
    with archive._db(primary) as conn:
        assert before == conn.execute("SELECT comparison_checked_at FROM judgments").fetchone()[0]
    assert archive.read_observation(primary, "QQQM", DAY)["record"]["comparison"]["status"] == "unavailable"
    assert archive.read_observation(primary, "QQQM", DAY, as_of=NOW)["record"]["comparison"] is None
    from investment_assistant.pipeline import digest
    snapshot = {"kind": "current_capture", "series": {}}
    sid = digest(snapshot)
    saved = dict(symbol="QQQM", model_version="v1", date=DAY, record_kind="original", score=4.0,
                 input_snapshot_id=sid, factors=[])
    saved["record_id"] = digest(saved)
    with connection(primary) as conn:
        conn.execute("INSERT INTO score_snapshots VALUES (?,?,?)", (sid, later.isoformat(), json.dumps(snapshot)))
        conn.execute("INSERT INTO score_records VALUES (?,?,?,?,?,?,?,?)",
                     (saved["record_id"], "QQQM", DAY, "v1", "original", later.isoformat(), sid, json.dumps(saved)))
    reconcile(primary, later)
    assert archive.paused_routes(primary)
    save_admission(primary, DAY, "v1", later, snapshot=snapshot, record_id=saved["record_id"])
    reconcile(primary, later)
    assert not archive.paused_routes(primary)
    record = archive.read_observation(primary, "QQQM", DAY)["record"]
    assert record["result"] == RESULT and record["comparison"]["record_id"] == saved["record_id"]
