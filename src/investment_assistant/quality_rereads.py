"""Bounded deep-audit rereads, scoped by source, baseline and verification window."""
import fcntl
import gzip
import hashlib
import json
import os
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .pipeline import digest
from .source_errors import SourceReadError, failure_detail

VERSION = 'quality-source-rereads-v1'
WINDOW_SECONDS = 6 * 3600
MAX_ATTEMPTS = 3


def receipt_payloads(capture):
    payloads = dict(capture['external'])
    for symbol, evidence in [('563020', capture.get('x0599')), *capture.get('cn_observations', {}).items()]:
        if evidence and evidence.get('fresh_snapshot') is not None:
            payloads['model:'+symbol] = evidence['fresh_snapshot']
    return payloads


def validate_receipts(external, receipts, context, run_id, started_at, finished_at):
    """Validate available evidence; missing sources still make the report partial."""
    start, finish = datetime.fromisoformat(started_at), datetime.fromisoformat(finished_at)
    for key, payload in external.items():
        receipt = receipts['model:QQQM' if key == 'model' else key]
        received = datetime.fromisoformat(receipt['received_at'])
        replay = receipt.get('mode') == 'checkpoint_replay'
        if replay:
            original_state = receipt.get('original_state')
            received_attempts = [a for a in receipt.get('attempts', []) if a.get('run_id') == run_id
                                 and a.get('status') == 'received' and a.get('counted') is True]
            if (receipt['source_run_id'] != run_id or not start <= received <= finish
                    or original_state not in ('received',receipt.get('state')) or receipt['attempts_this_run'] != 0
                    or len(received_attempts) != 1 or received_attempts[0].get('finished_at') != receipt['received_at']):
                raise ValueError('restored source receipt belongs to a different claim')
        if (receipt['version'] != VERSION or receipt['context'] != context
                or receipt['window'] != int(start.timestamp())//WINDOW_SECONDS
                or receipt['payload_sha256'] != digest(payload)
                or not received.tzinfo or not replay and not 0 <= (finish-received).total_seconds() <= WINDOW_SECONDS
                or receipt['mode'] not in {'fetched', 'reused', 'checkpoint_replay'}
                or receipt['state'] not in {'verified', 'rejected'}
                or (receipt['mode'] == 'fetched' and receipt['source_run_id'] != run_id)
                or (receipt['mode'] == 'reused' and receipt['state'] != 'verified')):
            raise ValueError('source reread evidence binding changed')


def _write(path, value):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def inspection_round(directory, implementation, run_id, now, *, resume, previous):
    """Persist the round before any source request, including before the first report.

    A completed round starts a genuinely new inspection. Partial/interrupted rounds
    retain their source budgets, even when the process died before saving a report.
    """
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    window = int(now.timestamp())//WINDOW_SECONDS
    path = root/('round-'+digest([implementation, window])+'.json')
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if resume and path.exists():
            try:
                saved = json.loads(path.read_text())
                if (saved['implementation'] != implementation or saved['window'] != window
                        or not isinstance(saved['round_id'], str) or not saved['round_id']):
                    raise ValueError('round identity changed')
            except (OSError, ValueError, KeyError, TypeError):
                raise SourceReadError({'stage': 'checkpoint', 'classification': 'round_state_unreadable', 'retryable': False}) from None
            complete = previous.get('execution_status') == 'complete' and previous.get('source_round_id') == saved['round_id']
            if not complete:
                return saved['round_id']
        _write(path, {'implementation': implementation, 'window': window, 'round_id': run_id,
                      'started_at': now.isoformat()})
        return run_id


class Rereads:
    def __init__(self, directory, context, run_id, now, *, clock=None, pause=None, comparison_bases=None):
        self.directory = Path(directory)
        self.context, self.run_id = context, run_id
        self.comparison_bases = comparison_bases
        self.clock = clock or (lambda: datetime.now(UTC))
        self.pause = pause or time.sleep
        self.window = int(now.timestamp()) // WINDOW_SECONDS
        self.receipts: dict[str, dict] = {}
        self.locations: dict[str, Path] = {}

    @contextmanager
    def _locked(self, location):
        location.mkdir(parents=True, exist_ok=True)
        with (location / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _read(self, location, key, basis):
        path = location / 'state.json'
        if not path.exists():
            return {'version': VERSION, 'context': self.context, 'key': key, 'basis': basis,
                    'window': self.window, 'attempts': [], 'state': 'new'}
        try:
            state = json.loads(path.read_text())
            expected = (VERSION, self.context, key, basis, self.window)
            if tuple(state[k] for k in ('version', 'context', 'key', 'basis', 'window')) != expected:
                raise ValueError('scope changed')
            if (not isinstance(state['attempts'], list)
                    or any(type(a['counted']) is not bool for a in state['attempts'])
                    or any(type(a['number']) is not int or not 1 <= a['number'] <= MAX_ATTEMPTS for a in state['attempts'])
                    or sum(a['counted'] for a in state['attempts']) > MAX_ATTEMPTS):
                raise ValueError('invalid retry budget')
            if state['state'] not in {'new', 'requesting', 'failed', 'terminal', 'received', 'verified', 'rejected'}:
                raise ValueError('invalid request state')
            return state
        except (OSError, ValueError, KeyError, TypeError):
            raise SourceReadError({'stage': 'checkpoint', 'classification': 'checkpoint_unreadable', 'retryable': False}) from None

    def _receipt(self, key, state, mode):
        # Copy: later acknowledgement must not mutate an already built report.
        value = json.loads(json.dumps(state))
        value['mode'] = mode
        value['attempts_this_run'] = sum(a['counted'] and a['run_id'] == self.run_id for a in value['attempts'])
        self.receipts[key] = value

    def fetch(self, key, basis, fetch):
        if self.comparison_bases is not None and self.comparison_bases.get(key) != basis:
            raise SourceReadError({'stage': 'comparison', 'classification': 'baseline_changed',
                                   'retryable': False, 'network_attempted': False})
        location = self.directory / digest([VERSION, self.context, key, basis, self.window])
        self.locations[key] = location
        with self._locked(location):
            state = self._read(location, key, basis)
            if state['state'] == 'verified':
                try:
                    received = datetime.fromisoformat(state['received_at'])
                    if not 0 <= (self.clock()-received).total_seconds() <= WINDOW_SECONDS:
                        raise ValueError('response outside verification window')
                    name = state['payload_file']
                    if Path(name).name != name or not name.endswith('.json.gz'):
                        raise ValueError('response path changed')
                    raw = (location / name).read_bytes()
                    if hashlib.sha256(raw).hexdigest() != state['payload_file_sha256']:
                        raise ValueError('response hash changed')
                    payload = json.loads(gzip.decompress(raw))
                    if digest(payload) != state['payload_sha256']:
                        raise ValueError('payload changed')
                except (OSError, ValueError, KeyError, TypeError, EOFError):
                    raise SourceReadError({'stage': 'checkpoint', 'classification': 'response_evidence_invalid', 'retryable': False}) from None
                self._receipt(key, state, 'reused')
                return payload
            if state['state'] == 'terminal':
                self._receipt(key, state, 'stopped')
                raise SourceReadError(state['failure'])
            while True:
                now = self.clock()
                attempts = sum(a['counted'] for a in state['attempts'])
                if attempts >= MAX_ATTEMPTS:
                    self._receipt(key, state, 'exhausted')
                    raise SourceReadError({**state.get('failure', {}), 'classification': 'retry_exhausted', 'retryable': False})
                if state.get('next_at') and now < datetime.fromisoformat(state['next_at']):
                    self._receipt(key, state, 'deferred')
                    raise SourceReadError({**state['failure'], 'retry_at': state['next_at']})
                attempt = {'number': attempts+1, 'run_id': self.run_id, 'started_at': now.isoformat(),
                           'status': 'requesting', 'counted': True}
                state['attempts'].append(attempt)
                state['state'] = 'requesting'
                _write(location/'state.json', state)  # Reserve before HTTP; restart never resets the budget.
                try:
                    payload = fetch()
                    encoded = json.dumps(payload, sort_keys=True, allow_nan=False).encode()
                except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
                    detail = failure_detail(exc)
                    if detail.get('network_attempted') is False:
                        attempt['counted'] = False
                    attempt.update(status='failed', finished_at=self.clock().isoformat(), failure=detail)
                    state.update(state='failed' if detail.get('retryable') else 'terminal', failure=detail)
                    delay = detail.get('retry_after_seconds', 2 if attempts == 0 else 5)
                    retry_at = detail.get('retry_at') or (self.clock()+timedelta(seconds=delay)).isoformat()
                    state['next_at'] = retry_at
                    _write(location/'state.json', state)
                    self._receipt(key, state, 'failed')
                    remaining = MAX_ATTEMPTS-sum(a['counted'] for a in state['attempts'])
                    if detail.get('retryable') and remaining and not detail.get('retry_at') and delay <= 5:
                        self.pause(delay)
                        continue
                    raise SourceReadError({**detail, 'retry_at': retry_at if detail.get('retryable') and remaining else None}) from None
                raw = gzip.compress(encoded)
                payload_file = uuid.uuid4().hex+'.json.gz'
                with (location/payload_file).open('xb') as stream:
                    stream.write(raw)
                attempt.update(status='received', finished_at=self.clock().isoformat())
                state.update(state='received', received_at=attempt['finished_at'], source_run_id=self.run_id,
                             payload_file=payload_file, payload_file_sha256=hashlib.sha256(raw).hexdigest(),
                             payload_sha256=hashlib.sha256(encoded).hexdigest(), next_at=None)
                state.pop('failure', None)
                _write(location/'state.json', state)
                self._receipt(key, state, 'fetched')
                return payload

    def acknowledge(self, key, *, accepted):
        if key not in self.receipts or self.receipts[key]['mode'] not in {'fetched', 'reused'}:
            return
        location = self.locations[key]
        with self._locked(location):
            receipt = self.receipts[key]
            state = self._read(location, key, receipt['basis'])
            if state['payload_sha256'] != receipt['payload_sha256']:
                raise ValueError('reread acknowledgement changed')
            state['state'] = 'verified' if accepted else 'rejected'
            if not accepted:
                state['failure'] = {'stage': 'comparison', 'classification': 'comparison_not_accepted', 'retryable': True}
            state['verified_at'] = self.clock().isoformat()
            _write(location/'state.json', state)
            self._receipt(key, state, receipt['mode'])
