"""Persisted, process-shared Yahoo cooldown; contains no market data or credentials."""

import fcntl
import json
import math
import os
import random
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

from yfinance.exceptions import YFRateLimitError


def utc_now():
    return datetime.now(UTC)


def jitter_seconds():
    return random.uniform(0, 60)


def state_directory(cache: Path) -> Path:
    """Nested research/tracking caches still share their enclosing runtime."""
    cache = Path(cache).resolve()
    for parent in (cache, *cache.parents):
        if (parent / 'runtime.sqlite').is_file():
            return parent / 'provider-state'
    return cache.parent / 'provider-state'


class YahooDeferred(RuntimeError):
    def __init__(self, message, *, retry_at=None, network_attempted=False, evidence=None):
        super().__init__(message)
        self.retry_at = retry_at
        self.network_attempted = network_attempted
        self.limit_evidence = evidence

    def result(self, **fields):
        return {'status': 'failed' if self.network_attempted else 'deferred',
                'reason': str(self), 'retry_at': self.retry_at, **fields}


def limit_response(exc):
    """Return only a 429 response, including urllib and wrapped yfinance errors."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        response = getattr(exc, 'response', None)
        if getattr(response, 'status_code', None) == 429:
            return response
        if getattr(exc, 'code', None) == 429:
            return exc
        exc = exc.__cause__ or exc.__context__
    return None


def retry_after_deadline(response, now):
    value = (getattr(response, 'headers', None) or {}).get('Retry-After')
    if not isinstance(value, str):
        return None
    value = value.strip()
    try:
        if value.isascii() and value.isdecimal():
            return now + timedelta(seconds=int(value))
        deadline = parsedate_to_datetime(value)
        if deadline.tzinfo is not None and deadline > now:
            return deadline.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def limit_evidence(exc):
    if limit_response(exc) is not None:
        return 'http_429'
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, YFRateLimitError):
            return 'yfinance_exception'
        exc = exc.__cause__ or exc.__context__
    return None


def is_rate_limit(exc):
    return limit_evidence(exc) is not None


class YahooAttempt:
    """Only a caller that checked actual history may confirm recovery."""
    def __init__(self):
        self.confirmed = False

    def confirm_recovery(self):
        self.confirmed = True


def confirm_history(attempt, rows, start, end):
    """Affects backoff only; never repairs, filters or substitutes price rows."""
    from .market_clock import sessions
    try:
        if not rows or [r['date'] for r in rows] != sessions(start, end):
            return
        for row in rows:
            if not {'close', 'adj_close'} <= row.keys():
                return
            for field in ['close', 'adj_close', 'open', 'adj_open', 'high', 'low', 'volume', 'dividend', 'split']:
                if field not in row:
                    continue
                value = row[field]
                if isinstance(value, bool) or not math.isfinite(value):
                    return
                if value < 0 or value == 0 and field not in {'volume', 'dividend', 'split'}:
                    return
    except (TypeError, KeyError, ValueError):
        return
    attempt.confirm_recovery()


def confirm_frame(attempt, frame, metadata, symbol, start, end):
    """Display keeps its original frame while sharing the recovery predicate."""
    if metadata.get('symbol') != symbol or metadata.get('currency') != 'USD':
        return
    mapping = {'Close':'close', 'Adj Close':'adj_close', 'Open':'open', 'High':'high', 'Low':'low',
               'Volume':'volume', 'Dividends':'dividend', 'Stock Splits':'split'}
    try:
        rows = [{'date':stamp.date().isoformat(), **{value:float(row[key]) for key,value in mapping.items() if key in frame}}
                for stamp,row in frame.iterrows()]
        confirm_history(attempt, rows, start, end)
    except (TypeError, ValueError, AttributeError):
        return


class YahooCooldown:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.path = self.directory / 'yahoo.json'

    def _read(self):
        try:
            state = json.loads(self.path.read_text())
            if not isinstance(state, dict) or type(state['failures']) is not int or state['failures'] < 0:
                raise ValueError('invalid failure count')
            waiters = state.get('waiting_scores', [])
            if not isinstance(waiters, list) or any(scope not in ('history:QQQM', 'history:BRK-B') for scope in waiters):
                raise ValueError('invalid waiting score scopes')
            if 'limited_scope' in state and (not isinstance(state['limited_scope'], str) or not state['limited_scope']):
                raise ValueError('invalid failure scope')
            if state['failures']:
                if datetime.fromisoformat(state['retry_at']).tzinfo is None:
                    raise ValueError('cooldown timestamp has no timezone')
            return state
        except FileNotFoundError:
            return {'failures': 0}
        except (OSError, ValueError, KeyError, TypeError):
            raise YahooDeferred('Yahoo 冷却状态暂不可读取，暂停请求，等待检查。') from None

    def _write(self, state):
        temporary = self.path.with_name('yahoo.' + uuid.uuid4().hex + '.tmp')
        try:
            temporary.write_text(json.dumps(state, allow_nan=False))
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def status(self, now=None):
        now = now or utc_now()
        try:
            state = self._read()
        except YahooDeferred as exc:
            return {'status': 'unavailable', 'reason': str(exc), 'retry_at': None}
        active = state['failures'] > 0
        return {**state, 'status': ('cooling' if now < datetime.fromisoformat(state['retry_at'])
                                   else 'ready_to_retry') if active else 'available',
                'retry_at': state.get('retry_at') if active else None}

    def check_ready(self, now=None):
        state = self.status(now)
        if state['status'] == 'unavailable':
            raise YahooDeferred(state['reason'])
        if state['status'] == 'cooling':
            raise YahooDeferred('Yahoo 来源冷却中，现有数据保留。', retry_at=state['retry_at'])

    @contextmanager
    def _lock(self, core_scope):
        if core_scope is not None and core_scope not in {'history:QQQM', 'history:BRK-B'}:
            raise ValueError('invalid priority scope')
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / 'yahoo.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if core_scope:
                    (self.directory / ('waiting-' + core_scope.partition(':')[2])).touch()
                raise YahooDeferred('Yahoo 已有请求进行中，稍后再试。',
                                    retry_at=(utc_now() + timedelta(seconds=30)).isoformat()) from None
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _check_turn(self, core_scope, *, consume):
        """Read and update pending score requests under the shared transport lock."""
        state = self._read()
        now = utc_now()
        if state['failures']:
            eligible = datetime.fromisoformat(state['retry_at'])
            waiting = state.get('waiting_scores', [])
            if now < eligible:
                if core_scope and core_scope not in waiting:
                    self._write({**state, 'waiting_scores': [*waiting, core_scope]})
                raise YahooDeferred('Yahoo 来源冷却中，现有数据保留。', retry_at=state['retry_at'])

            # A score blocked during cooldown gets up to one writer lease to return.
            # Give the other waiting score a turn after repeated limits on one symbol.
            deadline = eligible + timedelta(minutes=10)
            other_waiting = any(scope != core_scope for scope in waiting)
            if now < deadline and waiting and (
                    core_scope is None or (core_scope == state.get('limited_scope') and other_waiting)):
                raise YahooDeferred('Yahoo 已有请求进行中，稍后再试。', retry_at=deadline.isoformat())
            if core_scope is None and state.get('core_retry') and now < eligible + timedelta(seconds=90):
                raise YahooDeferred('Yahoo 已有请求进行中，稍后再试。',
                                    retry_at=(eligible + timedelta(seconds=90)).isoformat())
            if consume and core_scope in waiting:
                self._write({**state, 'waiting_scores': [scope for scope in waiting if scope != core_scope]})

        if core_scope:
            if consume:
                (self.directory / ('waiting-' + core_scope.partition(':')[2])).unlink(missing_ok=True)
            return
        for symbol in ('QQQM', 'BRK-B'):
            try:
                claimed = (self.directory / ('waiting-' + symbol)).stat().st_mtime
            except FileNotFoundError:
                continue
            if 0 <= now.timestamp() - claimed < 90:
                raise YahooDeferred('Yahoo 已有请求进行中，稍后再试。',
                                    retry_at=(now + timedelta(seconds=30)).isoformat())

    def check_core_ready(self, scope):
        """Preflight can register a wait but only the real request can consume it."""
        with self._lock(scope):
            self._check_turn(scope, consume=False)

    @contextmanager
    def request(self, *, scope='unscoped', core=False):
        if not isinstance(scope, str) or not scope:
            raise ValueError('Yahoo request scope required')
        core_scope = scope if core else None
        if not core:
            self.check_ready()
        attempt = YahooAttempt()
        with self._lock(core_scope):
            self._check_turn(core_scope, consume=True)
            try:
                yield attempt
            except Exception as exc:
                evidence = limit_evidence(exc)
                if evidence is None:
                    raise
                previous = self._read()
                failures = min(previous['failures'] + 1, 3)
                now = utc_now()
                delay = min(3600, 900 * 2 ** (failures - 1) + jitter_seconds())
                local_deadline = now + timedelta(seconds=delay)
                server_deadline = retry_after_deadline(limit_response(exc), now)
                retry_at = max(local_deadline, server_deadline or local_deadline).isoformat()
                pending = list(previous.get('pending_scopes', [previous.get('limited_scope', 'unscoped')])
                               if previous['failures'] else [])
                pending = [item for item in pending if item not in {'unscoped', scope}] + [scope]
                self._write({'pending_scopes': pending, 'core_retry': core, 'failures': failures, 'retry_at': retry_at, 'limited_at': now.isoformat(), 'limited_scope': scope,
                             'limit_evidence': evidence, 'server_retry_at': server_deadline.isoformat() if server_deadline else None})
                reason = 'Yahoo 返回 HTTP 429' if evidence == 'http_429' else 'yfinance 报告 YFRateLimitError'
                raise YahooDeferred(reason + '，已暂停本轮重试。', retry_at=retry_at, network_attempted=True,
                                    evidence=evidence) from None
            else:
                previous = self._read()
                if previous['failures'] and attempt.confirmed:
                    pending = previous.get('pending_scopes', [previous.get('limited_scope', 'unscoped')])
                    remaining = [item for item in pending if item not in {'unscoped', scope}]
                    if not remaining:
                        self._write({'failures': 0, 'last_success_at': utc_now().isoformat()})
                    elif remaining != pending:
                        self._write({**previous, 'pending_scopes': remaining, 'limited_scope': remaining[-1]})
