"""Explicit display refresh commands; HTTP never writes the runtime database."""

import fcntl
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .asset_catalog import DATASETS
from .time_presentation import beijing_time
from .yahoo_cooldown import YahooCooldown

MAX_KEYS = 3
COOLDOWN = timedelta(seconds=60)
REQUEST_LIFETIME = timedelta(minutes=15)


def _cooldown_message(retry_at, provider="Yahoo "):
    return (f'{provider}请求暂缓，现有数据保留；最早可重试 ' + beijing_time(retry_at, markup=False)
            if retry_at else f'{provider}请求暂缓，现有数据保留，请稍后检查。')


def queue_directory(db: Path) -> Path:
    return db.parent / (db.name + '.display-refresh')


def _path(db: Path, key: str) -> Path:
    return queue_directory(db) / (key.replace(':', '_') + '.json')


def validate_keys(keys) -> list[str]:
    if not isinstance(keys, list) or not keys or len(keys) > MAX_KEYS or any(
        not isinstance(key, str) or key not in {*DATASETS, 'price:QQQM'} for key in keys
    ):
        raise ValueError('choose one to three registered display datasets')
    if 'CFETS_USDCNY_1630' in keys:
        from .cfets_usdcny import enabled
        if not enabled():
            raise ValueError('交易中心在岸16:30收盘数据未获准自动采集')
    if 'DEXCHUS' in keys and not DATASETS['DEXCHUS']['assets']:
        raise ValueError('黄金资产已切换到 Tiingo 日度参考价，原 FRED 汇率仅保留历史记录')
    return list(dict.fromkeys(keys))


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _age(value: dict, field: str, now: datetime) -> timedelta:
    try:
        return now - datetime.fromisoformat(value[field])
    except (KeyError, ValueError, TypeError):
        return REQUEST_LIFETIME


def _write(path: Path, value: dict) -> None:
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _queue_lock(db: Path):
    directory = queue_directory(db)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def refresh_status(db: Path, keys: list[str], now: datetime) -> dict:
    requests = []
    for key in validate_keys(keys):
        value = _read(_path(db, key)) or {'key': key, 'state': 'idle'}
        if value.get('state') in {'queued', 'running'} and _age(value, 'created_at', now) >= REQUEST_LIFETIME:
            value = {**value, 'state': 'interrupted', 'message': '后台更新中断，请重试'}
        requests.append(value)
    heartbeat = _read(queue_directory(db) / 'worker.json')
    from .worker_liveness import worker_online
    online = worker_online(db, now, legacy_checked_at=heartbeat.get('checked_at'))
    return {'requests': requests, 'worker_online': online}


def enqueue_refresh(db: Path, keys: list[str], now: datetime) -> dict:
    keys = validate_keys(keys)
    reused_recent = False
    with _queue_lock(db):
        for key in keys:
            previous = _read(_path(db, key))
            provider = YahooCooldown(db.parent / 'provider-state').status(now)
            if key == 'DX-Y.NYB' and provider['status'] in {'cooling', 'unavailable'}:
                if previous.get('outcome') == 'cooldown' and previous.get('retry_at') == provider['retry_at']:
                    reused_recent = True
                    continue
                _write(_path(db, key), {'id': uuid.uuid4().hex, 'key': key, 'state': 'finished',
                                       'created_at': now.isoformat(), 'finished_at': now.isoformat(),
                                       'outcome': 'cooldown', 'retry_at': provider['retry_at'],
                                       'message': _cooldown_message(provider['retry_at'])})
                continue
            if previous:
                age = _age(previous, 'created_at', now)
                if (previous.get('state') in {'queued', 'running'} and age < REQUEST_LIFETIME) or (
                    previous.get('state') == 'finished' and previous.get('outcome') != 'cooldown' and previous.get('finished_at')
                    and _age(previous, 'finished_at', now) < COOLDOWN
                ):
                    reused_recent |= previous.get("state") == "finished"
                    continue
            _write(_path(db, key), {'id': uuid.uuid4().hex, 'key': key, 'state': 'queued',
                                    'created_at': now.isoformat(), 'message': '等待后台更新'})
    return {**refresh_status(db, keys, now), "reused_recent": reused_recent}


def process_refresh_requests(db: Path, source_factory, price_source, now: datetime | None = None, *, pause=None) -> dict:
    """Worker-only execution, sharing the collectors' existing writer lease."""
    import time

    if now is None:
        def read_clock():
            return datetime.now(UTC)
        now = read_clock()
    else:
        # Replays advance only their injected clock, including command preparation.
        started = time.monotonic()
        def read_clock():
            return now + timedelta(seconds=time.monotonic() - started)

    from .dashboard_store import update_dashboard
    from .pipeline import collect
    from .product import read_refresh_basis

    directory = queue_directory(db)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.worker.lock').open('a') as worker_lock:
        try:
            fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'status': 'busy', 'processed': []}
        heartbeat = _read(directory / 'worker.json')
        if _age(heartbeat, 'checked_at', now) >= timedelta(seconds=15):
            _write(directory / 'worker.json', {'checked_at': now.isoformat()})
        command = None
        with _queue_lock(db):
            for file in sorted(directory.glob('*.json')):
                value = _read(file)
                if value.get('state') not in {'queued', 'running'}:
                    continue
                if _age(value, 'created_at', now) >= REQUEST_LIFETIME:
                    _write(file, {**value, 'state': 'interrupted', 'finished_at': now.isoformat(),
                                  'message': '后台更新中断，请重试'})
                    continue
                try:
                    key = validate_keys([value.get('key')])[0]
                except ValueError:
                    _write(file, {**value, 'state': 'interrupted', 'message': '请求无效，请重试'})
                    continue
                command = {**value, 'state': 'running', 'started_at': now.isoformat(), 'message': '正在请求数据源'}
                _write(_path(db, key), command)
                break
        if command is None:
            return {'status': 'idle', 'processed': []}
        key = command['key']
        try:
            before = read_refresh_basis(db, now, key)
            if key == 'price:QQQM':
                result = collect(db, price_source, now, scheduled=False, pause=pause or time.sleep)
            else:
                result = update_dashboard(db, source_factory(), now, scheduled=False,
                                          keys=[key], pause=pause or time.sleep)['results'][key]
            if result['status'] == 'busy':
                final = {**command, 'state': 'queued', 'message': '等待当前采集完成'}
            elif result.get('retry_at') or result['status'] == 'deferred':
                final = {**command, 'state': 'finished', 'outcome': 'cooldown', 'retry_at': result.get('retry_at'),
                         'finished_at': read_clock().isoformat(),
                         'run_id': result.get('run_id'), 'target': result.get('target'),
                         'message': _cooldown_message(result.get('retry_at'), 'Yahoo ' if key == 'DX-Y.NYB' else '来源')}
            else:
                complete = result['status'] == 'complete'
                change = None
                if complete:
                    after = read_refresh_basis(db, read_clock(), key, run_id=result.get('run_id'))
                    qualification, observed = after['status'], after['date']
                    if observed:
                        change = ('new_date' if observed != before['date'] else
                                  'same_date_revision' if before['value'] != after['value'] else
                                  'window_change' if before['readings'] != after['readings'] else 'unchanged')
                    if qualification == 'stale' or after['pending']:
                        outcome = 'waiting_source'
                    elif qualification != 'current' or not observed:
                        outcome = 'unverified'
                    elif change == 'new_date':
                        outcome = 'updated'
                    elif change in {'same_date_revision', 'window_change'}:
                        outcome = 'revised'
                    else:
                        outcome = 'unchanged'
                else:
                    observed, qualification = before['date'], None
                    outcome = 'waiting_source' if result.get('source_observed_date') else 'failed'
                target = result.get('target')
                waiting = f'尚未取得 {target} 的数据' if target else '尚未取得目标期数据'
                if source_day := result.get('source_observed_date'):
                    waiting += f'，来源最新观察日 {source_day}'
                elif observed:
                    waiting += f'，最近观察日 {observed}'
                if change == 'same_date_revision':
                    waiting += '，该日数值已修订'
                elif change == 'window_change':
                    waiting += '，该日读数未变，相关窗口或历史数据有变化'
                revision = (f'{observed} 的数据已修订' if change == 'same_date_revision'
                            else f'{observed} 的读数未变，相关窗口或历史数据有变化')
                final = {**command, 'state': 'finished', 'outcome': outcome, 'observed_date': observed,
                         'finished_at': read_clock().isoformat(),
                         'run_id': result.get('run_id'), 'target': target, 'qualification': qualification, 'change': change,
                         'previous_observed_date': before['date'],
                         'message': {'updated': f'已取得 {observed} 的数据', 'waiting_source': waiting,
                                     'revised': revision, 'unchanged': f'已核对 {observed}，数值未变',
                                     'failed': '刷新失败，保留原值', 'unverified': '已检查，数据时效仍待核验'}[outcome]}
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, sqlite3.Error):
            final = {**command, 'state': 'finished', 'outcome': 'failed',
                     'finished_at': read_clock().isoformat(),
                     'message': '刷新失败，保留原值'}
        with _queue_lock(db):
            if _read(_path(db, key)).get('id') == command['id']:
                _write(_path(db, key), final)
        return {'status': final['state'], 'processed': [final]}


def wait_for_refresh_requests(db: Path, source_factory, price_source, *, seconds=60, on_wake=None) -> None:
    """Wake explicit requests promptly; keep normal scheduling on its old tick."""
    import time

    stop = time.monotonic() + seconds
    while time.monotonic() < stop:
        try:
            process_refresh_requests(db, source_factory, price_source)
            if on_wake is not None:
                on_wake()
        except (OSError, ValueError, sqlite3.Error):
            # An unavailable command spool must not stop normal daily work.
            pass
        time.sleep(min(1, max(0, stop - time.monotonic())))
