"""Market-batch coordinator: deadlines, bounded diagnosis and one durable sender."""

import fcntl
import json
import logging
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from .ai_score_brief import read_ai_scores
from .asset_catalog import ASSETS
from .dividend_brief_schedule import index_close_brief_cutoff
from .market_clock import timing
from .market_notification_presentation import market_notification_content
from .notification_diagnosis import CodexDiagnosis, failure_status, unavailable, validate_result
from .notification_evidence import EvidenceReader, only_index_close_unpublished
from .notification_store import activate, state, state_path
from .pipeline import digest
from .score_brief_gaps import late_scores, record_delivery

BEIJING = ZoneInfo('Asia/Shanghai')
OCCUPIED = ('accepted', 'ambiguous', 'sending')
FINAL = ('sent', 'expired', 'baseline')
US_CATCHUP_FIRST_SESSION = '2026-12-01'
INDEPENDENT_INDEX_WAIT_FIRST_SESSION = '2026-12-11'


def brief_time(market, local_date):
    return datetime.combine(local_date, time(9) if market == 'US' else time(18), BEIJING)


def session_brief_time(market, session):
    day = date.fromisoformat(session)
    return brief_time(market, day + timedelta(days=1) if market == 'US' else day)


CN_READINESS_START = '2026-12-15'
# US sessions are named by exchange day. The December 14 run is due on the 15th in China.
US_READINESS_START = '2026-12-14'


def score_deadline(market, session):
    """The last eligible input time is distinct from the first possible notification."""
    if market == 'CN' and session >= CN_READINESS_START:
        return index_close_brief_cutoff(session)
    due = session_brief_time(market, session)
    return due + timedelta(minutes=30) if market == 'US' and session >= US_READINESS_START else due


def _cn_catchup_wait(batch, now, read_ai):
    session = batch['session']
    if session < CN_READINESS_START:
        return _index_close_wait_until(batch, now)
    limit = score_deadline('CN', session)
    if not session_brief_time('CN', session) <= now < limit:
        return None
    return _pending_scores(batch, session, limit, read_ai)


def _pending_scores(batch, session, limit, read_ai):
    packet = batch['evidence']
    # A permanent failure only settles its own row. Other scores may still arrive.
    for item in packet.get('scores', ()):
        if item.get('target') != session or item['status'] == 'current':
            continue
        proof = item.get('failure_evidence') or {}
        if proof.get('target', session) != session:
            continue
        if (item.get('awaiting_publication') or proof.get('awaiting_index_close')
                or proof.get('retryable') or proof.get('classification') in {
                    'daily_factor_dates', 'target_not_published', 'incomplete_bar',
                    'transport', 'source_cooldown', 'rate_limit', 'database_locked',
                    'missing_required_values', 'adopted_input_unavailable', 'revision_confirmation'}
                or (item['status'] == 'missing' and not proof and not (item.get('reason') or '').startswith('当期暂停出分'))):
            return limit
    if read_ai and any(r.get('status') == 'missing' and r.get('target', session) == session
                       for r in read_ai().values()):
        return limit
    return None


def _index_close_wait_until(batch, now):
    if batch['market'] != 'CN':
        return None
    start = session_brief_time('CN', batch['session'])
    limit = index_close_brief_cutoff(batch['session'])
    if not start <= now < limit:
        return None
    packet = batch['evidence']
    # The same function replays historical evidence in the factor audit.
    independent = batch['session'] >= INDEPENDENT_INDEX_WAIT_FIRST_SESSION
    gaps = [s for s in packet['scores'] if s['status'] != 'current'
            and (not independent or s['symbol'] == '159209')]
    if packet.get('roster_known') is False or len(gaps) != 1:
        return None
    score = gaps[0]
    proof = score.get('failure_evidence') or {}
    if (score['symbol'] != '159209' or score['status'] not in {'missing', 'blocked'}
            or proof.get('target') != batch['session'] or proof.get('awaiting_index_close') is not True):
        return None
    for group in packet.get('issue_groups', ()):
        affected = set(group.get('blocking') or ()) | set((group.get('incident') or {}).get('score_assets') or ())
        if not affected or group.get('status') == 'recovered':
            continue
        if independent and '159209' not in affected:
            continue
        if affected != {'159209'}:
            return None
        failure = (group.get('grouping') or {}).get('failure') or {}
        if only_index_close_unpublished(failure, batch['session']):
            continue
        # Before the next inspection, the only check may be the live score attempt itself.
        checks = group.get('checks') or []
        if not checks or any(c.get('rule') != 'current_score' or c.get('evidence') != proof for c in checks):
            return None
    return limit


def _us_catchup_wait(batch, now, read_ai):
    """Give the formal session's pending work until 09:30 Beijing, including after wake."""
    session = batch['session']
    start = session_brief_time('US', session)
    cutoff = start + timedelta(minutes=30)
    if session < US_CATCHUP_FIRST_SESSION or not start <= now < cutoff:
        return None
    packet = batch['evidence']
    if session >= US_READINESS_START and packet.get('roster_known') is not False:
        return _pending_scores(batch, session, score_deadline('US', session), read_ai)
    scores = packet['scores']
    if (not scores or packet.get('roster_known') is False or
            any(s['symbol'] not in {'QQQM', 'BRK-B'} or s.get('target') != session for s in scores)):
        return None
    gaps = {s['symbol']: s for s in scores if s['status'] != 'current'}
    if any(not s.get('awaiting_publication') for s in gaps.values()):
        return None
    price_keys = {f'price:{symbol}' for symbol in gaps}
    for attempt in packet.get('attempts', ()):
        if (attempt.get('dataset') in price_keys and attempt.get('target') == session
                and attempt.get('status') in {'failed', 'interrupted', 'deferred'}
                and (attempt.get('source_failure') or {}).get('classification') != 'target_not_published'):
            return None
    pending_evidence = [s['failure_evidence'] for s in gaps.values() if s.get('failure_evidence')]
    for group in packet.get('issue_groups', ()):
        if not group.get('blocking') or group.get('status') == 'recovered':
            continue
        checks = group.get('checks') or []
        if not checks:
            return None
        for check in checks:
            if check.get('target') != session:
                continue
            if check.get('rule') != 'current_score':
                return None
            # A live pending score also appears as a current_score alert.
            # A separate confirmed admission/activation fault still ends the wait.
            evidence = check.get('evidence') or {}
            if evidence.get('kind') != 'expected_score' and evidence not in pending_evidence:
                return None
    if gaps:
        return cutoff
    if read_ai:
        statuses = [s['status'] for s in read_ai().values()]
        if 'missing' in statuses and all(s in {'missing', 'current', 'insufficient'} for s in statuses):
            return cutoff
    return None


def _queue_daily(conn, day, now, group):
    identity = digest(['market-message-v1', sorted(b['id'] for b in group)])
    conn.execute("INSERT OR IGNORE INTO messages VALUES (?,?,'pending',0,?,?,NULL)",
                 (identity, day, now.isoformat(), json.dumps({'batches': group}, ensure_ascii=False)))


def windows(now):
    """Only today's actual evaluation windows; never replay older market days."""
    local = now.astimezone(BEIJING)
    values = []
    for market in ('US', 'CN'):
        clock = timing(now, market)
        due = datetime.fromisoformat(clock['due_at'])
        if not clock['eligible'] or due.astimezone(BEIJING).date() != local.date():
            continue
        session = clock['expected_session']
        cutoff = session_brief_time(market, session)
        values.append({'id': digest(['market-batch-v1', market, session]), 'market': market,
                       'session': session, 'day': local.date().isoformat(), 'due_at': due.isoformat(),
                       'deadline': cutoff.isoformat(), 'earliest': cutoff.isoformat()})
    return values


def _unverified_evidence(primary, market, target, previous=None):
    from .notification_evidence import MARKETS
    from .notification_store import model_routes

    try:
        registered = model_routes(primary)
        symbols = [symbol for symbol in MARKETS if symbol in registered and MARKETS[symbol] == market]
        roster_known = True
    except (OSError, ValueError, sqlite3.Error):
        symbols = [s['symbol'] for s in (previous or {}).get('scores', ())]
        roster_known = False
    scores = [dict(symbol=s, target=target, status='unverified', score=None, labels=[],
                   reason='量化评分记录暂时无法核实') for s in symbols]
    return {'market': market, 'session': target, 'scores': scores, 'roster_known': roster_known,
            'has_models': bool(symbols) or not roster_known, 'report_id': None, 'checked_at': None,
            'ready': False, 'attempted': False, 'fingerprint': digest(['unreadable', market, target, symbols]),
            'repairable': [], 'issue_groups': [], 'incidents': [{'id': 'read-failed:' + market,
                'source': '程序检查', 'category': 'inspection', 'assets': symbols,
                'summary': '量化评分记录暂时无法核实', 'repair_keys': []}]}


def _save(conn, batch):
    conn.execute('INSERT INTO batches VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET phase=excluded.phase,payload=excluded.payload',
                 (batch['id'], batch['market'], batch['session'], batch['day'], batch['phase'], json.dumps(batch, ensure_ascii=False)))


def _settled_phase(batch, now):
    diagnosis = batch.get('diagnosis') or {}
    covered = set(diagnosis.get('evidence_ids', [])) | {d.get('incident_id') for d in diagnosis.get('findings', [])}
    required = {i['id'] for i in batch.get('evidence', {}).get('incidents', [])}
    valid = (required <= covered and diagnosis.get('category') != 'unknown' and bool(diagnosis.get('evidence_ids'))
             and batch.get('last_diagnosed') == batch.get('evidence', {}).get('fingerprint'))
    if batch.get('evidence', {}).get('ready') or now >= datetime.fromisoformat(batch['deadline']) or valid:
        return 'settled'
    return 'waiting_deadline'


def _finish_diagnosis(batch, status, now):
    history = batch.setdefault('diagnosis_history', [])
    item = next((h for h in reversed(history) if h.get('round') == batch['rounds']), None)
    if item is None:
        item = {'round': batch['rounds'], 'started_at': batch.get('diagnosis_started_at'),
                'evidence_fingerprint': batch.get('last_diagnosed')}
        history.append(item)
    item.update(status, finished_at=now.isoformat())
    batch['llm_runtime'] = dict(status)


class Coordinator:
    def __init__(self, primary, sender, *, reader=None, diagnosis=None, queue=None, commands=None, ai_enabled=False):
        self.primary, self.sender = primary, sender
        self.ai_enabled = ai_enabled
        self.reader = reader or EvidenceReader(primary)
        self.diagnosis = diagnosis or CodexDiagnosis()
        from .notification_repair import enqueue_repair, repair_receipt
        self.queue = queue or enqueue_repair
        self.commands = commands or repair_receipt
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='market-diagnosis')
        self.running = {}
        self.agent = None
        if diagnosis is None:
            from .quality_agent_controller import AgentController
            self.agent = AgentController(primary, self.pool, reader=self.reader)
        self.diagnosis_enabled = True
        self.next_weekly_push_recovery = None
        self.next_weekly_watch = None

    def close(self):
        if self.agent:
            self.agent.close()
        for _, cancel in self.running.values():
            cancel.set()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _wait_until(self, batch, now, observations=None):
        def read_ai():
            if observations is not None:
                return observations
            market = batch['market']
            symbols = [a['symbol'] for a in ASSETS if a['market'] == market]
            return read_ai_scores(self.primary, market, batch['session'], symbols, now)

        wait = _us_catchup_wait if batch['market'] == 'US' else _cn_catchup_wait
        return wait(batch, now, read_ai if self.ai_enabled else None)

    def _weekly_summaries(self, now):
        from .weekly_review_push import dispatch, recover
        if self.next_weekly_watch is None or now >= self.next_weekly_watch:
            self.next_weekly_watch = now + timedelta(minutes=5)
            try:
                from .weekly_watch import launch
                launch(self.primary, now)
            except (OSError, ValueError) as exc:
                logging.getLogger(__name__).warning('周检监督启动受阻 (%s)', type(exc).__name__)
            try:
                from .research_watch import launch as launch_research
                launch_research(self.primary, now)
            except (OSError, ValueError, ImportError) as exc:
                logging.getLogger(__name__).warning('持续研究监督启动受阻 (%s)', type(exc).__name__)
        if self.next_weekly_push_recovery is None or now >= self.next_weekly_push_recovery:
            self.next_weekly_push_recovery = now + timedelta(minutes=10)
            try:
                recover(self.primary, Path(self.primary).parent / 'codex-quality-reviews', now)
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
                logging.getLogger(__name__).warning('周报推送回执恢复受阻 (%s)', type(exc).__name__)
        try:
            return dispatch(self.primary, self.sender, now)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            logging.getLogger(__name__).warning('周报推送队列受阻 (%s)', type(exc).__name__)
            return []

    def _advance(self, batch, now):
        due = datetime.fromisoformat(batch['due_at'])
        try:
            evidence = self.reader(batch['market'], batch['session'], now, due)
            batch['evidence'] = evidence
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
            evidence = _unverified_evidence(self.primary, batch['market'], batch['session'], batch.get('evidence'))
            batch['evidence'] = evidence
        if self.agent:
            return self._advance_agent(batch, evidence, now)
        if (evidence.get('inspection') or {}).get('status') in {'pending', 'running'}:
            batch['phase'] = _settled_phase(batch, now)
            return batch
        from .quality_episodes import observe
        episodes = observe(self.primary, evidence, now)
        if not batch.get('rounds') and episodes and all(not e['material_change'] and e.get('last_result') for e in episodes):
            old = episodes[0]['last_result']
            ids = [i['id'] for i in evidence['incidents']]
            batch.update(diagnosis={**old, 'evidence_ids': ids}, last_diagnosed=evidence['fingerprint'], known_unchanged=True)
            batch['phase'] = _settled_phase(batch, now)
            return batch
        deadline = datetime.fromisoformat(batch['deadline'])
        if evidence.get('has_models') is False:
            batch['phase'] = 'baseline'
            return batch
        started = datetime.fromisoformat(batch['diagnosis_started_at']) if batch.get('diagnosis_started_at') else None
        exhausted = now >= deadline or bool(started and now - started >= timedelta(minutes=30))
        if batch['id'] in self.running:
            future, cancel = self.running[batch['id']]
            if evidence['ready'] or exhausted:
                cancel.set()
                self.running.pop(batch['id'])
                batch['diagnosis'] = unavailable('诊断已被当前核验结果或处理截止时间终止')
                _finish_diagnosis(batch, {'status': 'interrupted', 'stage': 'waiting',
                                         'reason': '数据已恢复' if evidence['ready'] else '处理预算或截止时间已到'}, now)
            elif future.done():
                self.running.pop(batch['id'])
                try:
                    result = validate_result(future.result(), batch['diagnosis_evidence'])
                except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
                    result = unavailable()
                    runtime = failure_status(exc, stage='invocation')
                else:
                    runtime = dict(getattr(self.diagnosis, 'last_status', {}))
                    if not runtime:
                        runtime = {'status': 'completed', 'stage': 'validated'}
                batch['diagnosis'] = result
                from .quality_episodes import record_result
                record_result(self.primary, episodes, result, now)
                _finish_diagnosis(batch, runtime, now)
                batch['phase'] = _settled_phase(batch, now)
                if (runtime.get('retryable') is True and runtime.get('process_finished') is True
                        and batch['rounds'] < 2 and result['action'] == 'none'):
                    batch['diagnosis_retry_at'] = (now + timedelta(minutes=1)).isoformat()
                if result['action'] in {'repair', 'check'}:
                    if evidence['fingerprint'] != batch['diagnosis_evidence']['fingerprint']:
                        batch['diagnosis'] = {**result, 'uncertainty': '当前证据已变化，此前归因尚未重新确认；' + result['uncertainty']}
                        batch['actions'].append({'outcome': 'stale', 'message': '证据已变化，未执行旧建议',
                                                 'incident_id': result['incident_id']})
                        batch['phase'] = 'pending'
                    else:
                        try:
                            command = self.queue(self.primary, batch, result, now)
                            batch['command_id'] = command['id']
                            batch['phase'] = 'repairing'
                        except (OSError, ValueError, RuntimeError, sqlite3.Error):
                            batch['actions'].append({'outcome': 'rejected', 'message': '修复建议未通过当前证据或预算校验',
                                                     'incident_id': result['incident_id']})
            else:
                return batch
        if batch.get('command_id'):
            receipt = self.commands(self.primary, batch['command_id'])
            if receipt and receipt.get('state') not in {'queued', 'running'}:
                batch['actions'].append({k: receipt.get(k) for k in ('id', 'outcome', 'message', 'report_id', 'sources', 'incident_id')})
                batch.pop('command_id', None)
                batch['phase'] = 'pending'
        if evidence['ready'] or exhausted:
            batch['phase'] = _settled_phase(batch, now)
            if exhausted and not evidence['ready']:
                batch.setdefault('diagnosis', unavailable('处理时间已到，仍未完成的项目按现有证据报告'))
            return batch
        if batch['phase'] == 'repairing' and batch.get('command_id'):
            receipt = self.commands(self.primary, batch['command_id'])
            if not receipt or receipt.get('state') in {'queued', 'running'}:
                return batch
            batch['actions'].append({k: receipt.get(k) for k in ('id', 'outcome', 'message', 'report_id', 'sources', 'incident_id')})
            batch.pop('command_id', None)
            batch['phase'] = 'pending' if evidence['fingerprint'] != batch.get('last_diagnosed') else _settled_phase(batch, now)
        if batch['phase'] == 'diagnosing' and batch['id'] not in self.running:
            # A restarted coordinator cannot know if the old remote call finished.
            batch['diagnosis'] = unavailable('上次诊断中断，未重复调用')
            _finish_diagnosis(batch, {'status': 'interrupted', 'stage': 'restart',
                                     'reason': '上次调用结果未知，没有重复请求'}, now)
            batch['phase'] = _settled_phase(batch, now)
        if (batch['phase'] in {'settled', 'waiting_deadline'} and batch.get('last_diagnosed')
                and batch['last_diagnosed'] != evidence['fingerprint'] and batch['rounds'] < 2):
            batch['phase'] = 'pending'
        retry_at = batch.get('diagnosis_retry_at')
        retry_due = bool(retry_at and now >= datetime.fromisoformat(retry_at)
                         and (batch.get('llm_runtime') or {}).get('process_finished') is True
                         and (batch.get('llm_runtime') or {}).get('retryable') is True
                         and batch['rounds'] < 2)
        if retry_due and batch['phase'] in {'settled', 'waiting_deadline'}:
            batch['phase'] = 'pending'
        if batch['phase'] != 'pending' or not evidence['attempted']:
            return batch
        if not self.diagnosis_enabled:
            batch.update(phase='settled', diagnosis=unavailable('本次使用程序证据生成简报，自动LLM诊断已关闭'))
            return batch
        if batch['rounds'] >= 2 or (batch.get('last_diagnosed') == evidence['fingerprint'] and not retry_due):
            batch['phase'] = _settled_phase(batch, now)
            return batch
        # One diagnosis at a time. Waiting for the pool never extends a deadline.
        if self.running:
            return batch
        batch.pop('diagnosis_retry_at', None)
        batch.update(phase='diagnosing', rounds=batch['rounds'] + 1,
                     diagnosis_started_at=batch.get('diagnosis_started_at') or now.isoformat(),
                     diagnosis_evidence=evidence, last_diagnosed=evidence['fingerprint'])
        batch.setdefault('diagnosis_history', []).append({
            'round': batch['rounds'], 'started_at': now.isoformat(), 'status': 'submitted',
            'report_id': evidence.get('report_id'), 'evidence_fingerprint': evidence['fingerprint']})
        # Save the consumed round before making any external request.
        with state(self.primary) as conn:
            _save(conn, batch)
        cancel = threading.Event()
        self.running[batch['id']] = (self.pool.submit(self.diagnosis, evidence, cancel), cancel)
        return batch

    def _advance_agent(self, batch, evidence, now):
        assert self.agent is not None
        def recovery(args, *, weekly=False):
            # Re-read exact current evidence; external requests cannot reset source budgets.
            current = self.reader(batch['market'], batch['session'], datetime.now(UTC), datetime.fromisoformat(batch['due_at']))
            if current['fingerprint'] != args.get('fingerprint', evidence['fingerprint']):
                return {'state': 'stale', 'message': '证据发生变化，未执行旧动作，请读取当前核验结果。'}
            action = args.get('action', 'repair')
            if action not in {'repair', 'check'}:
                raise ValueError('unsupported recovery action')
            if weekly:
                from .weekly_cases import eligible
                if not any(i['id'] == args['incident_id'] and eligible(current, i) and eligible(evidence, i)
                           for i in current['incidents']):
                    raise ValueError('current incident is not eligible for weekly repair')
            from .notification_repair import enqueue_agent_repair
            return enqueue_agent_repair(self.primary, current, args, datetime.now(UTC))
        checking = (evidence.get('inspection') or {}).get('status') in {'pending', 'running'}
        evidence = self.agent.tick(evidence, now, enabled=self.diagnosis_enabled and not checking, recovery=recovery)
        if self.diagnosis_enabled and not checking:
            from .weekly_cases import repair
            try:
                repair(self.primary, evidence, now, lambda args: recovery(args, weekly=True))
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                logging.getLogger(__name__).warning('周检定向复核暂不可用 (%s)', type(exc).__name__)
        batch['evidence'] = evidence
        if evidence.get('has_models') is False:
            batch['phase'] = 'baseline'
        else:
            agent = evidence.get('agent_state', {})
            batch['phase'] = 'settled' if evidence['ready'] or now >= datetime.fromisoformat(batch['deadline']) or (agent.get('complete') and not agent.get('running')) else 'waiting_deadline'
            if agent:
                batch['agent_state'] = agent
        return batch

    def step(self, now):
        from .source_outages import dispatch as dispatch_endpoints
        immediate = dispatch_endpoints(self.primary,self.sender,now)
        from .quality_episodes import reconcile_actions, reconcile_publications
        reconcile_actions(self.primary, now)
        reconcile_publications(self.primary, now)
        local = now.astimezone(BEIJING)
        day = local.date().isoformat()
        with state(self.primary) as conn:
            activated = datetime.fromisoformat(conn.execute('SELECT activated_at FROM policy WHERE id=1').fetchone()[0])
            self.diagnosis_enabled = conn.execute("SELECT value FROM settings WHERE key='diagnosis_enabled'").fetchone()[0] == 'true'
            for row in conn.execute("SELECT payload FROM batches WHERE phase NOT IN ('sent','expired','baseline')").fetchall():
                batch = json.loads(row[0])
                if batch['day'] < day:
                    batch['phase'] = 'expired'
                    _save(conn, batch)
            for window in windows(now):
                if not conn.execute('SELECT 1 FROM batches WHERE id=?', (window['id'],)).fetchone():
                    batch = {**window, 'phase': 'baseline' if datetime.fromisoformat(window['earliest']) < activated else 'pending',
                             'rounds': 0, 'actions': []}
                    _save(conn, batch)
            batches = [json.loads(r[0]) for r in conn.execute("SELECT payload FROM batches WHERE day=? AND phase NOT IN ('sent','expired','baseline')", (day,))]
        live = []
        if self.agent:
            from .exception_notifications import current_window
            # Current faults are inspected even with no current-day market batch.
            for market in ('US', 'CN'):
                if any(b['market'] == market for b in batches):
                    continue
                target, due = current_window(now, market)
                try:
                    fresh = self.reader(market, target, now, due)
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                    fresh = _unverified_evidence(self.primary, market, target)
                if fresh.get('has_models') is False:
                    if fresh.get('source_notices'):
                        live.append(fresh)
                    continue
                context = {'market': market, 'session': target,
                           'due_at': due.isoformat(), 'deadline': now.isoformat()}
                live.append(self._advance_agent(context, fresh, now)['evidence'])
        eligible = []
        for batch in batches:
            fixed = brief_time(batch['market'], local.date()).isoformat()
            batch.update(earliest=fixed, deadline=fixed)
            batch = self._advance(batch, now)
            live.append(batch['evidence'])
            wait_until = self._wait_until(batch, now)
            wait_field = 'us_catchup_wait_until' if batch['market'] == 'US' else 'index_close_wait_until'
            if batch['market'] == 'CN' and batch['session'] >= CN_READINESS_START:
                wait_field = 'cn_catchup_wait_until'
            if wait_until:
                batch[wait_field] = wait_until.isoformat()
            else:
                batch.pop(wait_field, None)
            with state(self.primary) as conn:
                _save(conn, batch)
            if batch['phase'] == 'settled' and not wait_until and now >= datetime.fromisoformat(batch['earliest']):
                eligible.append(batch)
        if not 8 <= local.hour < 22:
            return immediate + self._weekly_summaries(now)
        from .notification_corrections import observe_corrections
        unreadable_verdicts = observe_corrections(self.primary, live, now)
        # A frozen rejected message wins over re-enqueueing its constituent jobs.
        with state(self.primary) as conn:
            queued = conn.execute("SELECT 1 FROM messages WHERE day=? AND coalesce(json_extract(payload,'$.kind'),'daily')='daily' AND status IN ('pending','failed','sending')", (day,)).fetchone()
            if eligible and not queued:
                # Both missed windows on wake are one message. Otherwise each
                # market goes as soon as its own result is settled.
                group = eligible if len(eligible) > 1 and all(now >= datetime.fromisoformat(b['deadline']) for b in eligible) else eligible[:1]
                _queue_daily(conn, day, now, group)
        result = immediate + self._dispatch(now, unreadable_verdicts=unreadable_verdicts, live=live)
        from .exception_notifications import dispatch
        result += dispatch(self.primary, self.sender, now, live, self.reader)
        result += self._weekly_summaries(now)
        return result

    def _current_notice_packet(self, market, now):
        from .exception_notifications import current_window
        try:
            session, due = current_window(now, market)
            return self.reader(market, session, now, due)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
            return {"market": market, "issue_groups": []}

    def _brief_notices(self, conn, batches, live, now, day, message_id):
        from .data_reminder_content import packet_notices
        from .notification_corrections import eligible_notices

        packets = [batch["evidence"] for batch in batches]
        from .weekly_cases import notices
        candidates = packet_notices(packets) + notices(conn, [*packets, *live], briefs=packets)
        regular_slot_used = conn.execute("""SELECT 1 FROM messages WHERE day=?
            AND json_extract(payload,'$.kind')='exception' AND status IN ('accepted','ambiguous','sending')
            LIMIT 1""", (day,)).fetchone()
        if regular_slot_used:
            # A different market's remaining brief may carry an urgent notice. Recheck it
            # for the original market before consuming its delivery identity.
            batch_markets = {batch["market"] for batch in batches}
            other = [p for p in live if p["market"] not in batch_markets]
            for market in {n["market"] for n in packet_notices(other, urgent_only=True)}:
                packet = self._current_notice_packet(market, now)
                candidates.extend(packet_notices([packet], urgent_only=True))
        unique = {n["id"]: n for n in candidates}
        return eligible_notices(conn, unique.values(), day, retry_message=message_id)

    def _refresh_rejected_notices(self, payload, now, row):
        """Keep the original scores. Drop resolved data notices before a known-rejected retry."""
        from .data_reminder_content import packet_notices

        batches = payload['batches']
        previous = batches[0].get('data_notices', ())
        if not previous:
            return False
        markets = {n['market'] for n in previous if n.get('market')}
        packets = [self._current_notice_packet(market, now) for market in markets]
        from .weekly_cases import notices
        with state(self.primary, readonly=True) as ledger:
            current = {n['id'] for n in packet_notices(packets) + notices(ledger, packets)}
        retained = [n for n in previous if n['id'] in current]
        if len(previous) == len(retained):
            return False
        payload.setdefault('previous_notice_attempts', []).append({
            'attempt': row['attempts'], 'status': row['status'], 'receipt': json.loads(row['receipt'] or '{}'),
            'rendered_notices': payload['rendered_notices']})
        batches[0]['data_notices'] = retained
        return True

    def _dispatch(self, now, *, unreadable_verdicts=(), live=()):
        day = now.astimezone(BEIJING).date().isoformat()
        with state(self.primary) as conn:
            conn.execute('BEGIN IMMEDIATE')
            # A prior in-flight send is never replayed after its lease expires.
            for row in conn.execute("SELECT * FROM messages WHERE status='sending' AND id NOT LIKE 'weekly-review:%' AND next_at<=?", ((now-timedelta(minutes=5)).isoformat(),)).fetchall():
                interrupted_receipt = {'acceptance': 'unknown', 'reason': 'send_interrupted',
                                       'claimed_at': row['next_at'], 'checked_at': now.isoformat(),
                                       'attempt': row['attempts'], 'human_receipt': 'unverified'}
                conn.execute("UPDATE messages SET status='ambiguous',receipt=? WHERE id=?",
                             (json.dumps(interrupted_receipt), row['id']))
                interrupted = json.loads(row['payload'])
                record_delivery(conn, row['id'], interrupted, 'ambiguous')
                self._close_batches(conn, interrupted)
            count = conn.execute("SELECT count(*) FROM messages WHERE day=? AND coalesce(json_extract(payload,'$.kind'),'daily')='daily' AND status IN ('accepted','ambiguous','sending')", (day,)).fetchone()[0]
            if count >= 2:
                return []
            row = conn.execute("SELECT * FROM messages WHERE day=? AND coalesce(json_extract(payload,'$.kind'),'daily')='daily' AND status IN ('pending','failed') AND attempts<3 AND next_at<=? ORDER BY rowid LIMIT 1", (day, now.isoformat())).fetchone()
            if not row:
                return []
            payload = json.loads(row['payload'])
            from .alert_policy import VERSION, snapshot_impacts
            payload['alert_policy_version'] = VERSION
            # Recheck result snapshots immediately before the first claim. A
            # retry retains its message identity and original score evidence.
            if any(now < brief_time(b['market'], now.astimezone(BEIJING).date()) for b in payload['batches']):
                return []
            # Old-format messages can still be pending or explicitly rejected on
            # upgrade. Rebuild them before sending, preserving attempt count/id.
            from .gold_fx_brief import freeze_brief_quote, includes_gold
            has_gold_batch = any(includes_gold(batch) for batch in payload['batches'])
            frozen_gold = has_gold_batch and (payload.get('score_brief_as_of') or
                                               ('content' in payload and 'title' in payload))
            fresh_claim = not frozen_gold and (row['attempts'] == 0 or not payload.get('score_brief_as_of'))
            if fresh_claim:
                # Freeze both sources at the same as-of time, and recheck the
                # bounded catch-up window before claiming an unattempted message.
                ai_reader = partial(read_ai_scores, self.primary)
                observations = {}
                for batch in payload['batches']:
                    try:
                        fresh = self.reader(batch['market'], batch['session'], now, datetime.fromisoformat(batch['due_at']))
                    except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
                        fresh = _unverified_evidence(self.primary, batch['market'], batch['session'], batch.get('evidence'))
                    batch['evidence'] = fresh
                    market = batch['market']
                    symbols = [asset['symbol'] for asset in ASSETS if asset['market'] == market]
                    observations[batch['id']] = ai_reader(market, batch['session'], symbols, now)
                # An unclaimed message from an earlier tick (or version) may have
                # been queued with older evidence. Keep an independent US brief due.
                if row['attempts'] == 0:
                    due = [b for b in payload['batches'] if not self._wait_until(b, now, observations[b['id']])]
                    if len(due) != len(payload['batches']):
                        conn.execute("DELETE FROM messages WHERE id=? AND status='pending' AND attempts=0", (row['id'],))
                        if due:
                            _queue_daily(conn, day, now, due)
                        return []
                for batch in payload['batches']:
                    batch['evidence']['ai_scores'] = list(observations[batch['id']].values())
                    if includes_gold(batch) and 'gold_fx_quote' not in batch:
                        batch['gold_fx_quote'] = freeze_brief_quote(self.primary, batch['session'], now)
                    _save(conn, batch)
                payload['score_brief_as_of'] = now.isoformat()
                payload['batches'][0]['late_scores'] = late_scores(conn, self.reader, now, ai_reader=ai_reader)
                from .notification_corrections import correction_verdict_key, ensure, pending
                ensure(conn)
                corrections = [n for n in pending(conn, day, retry_message=row['id'])
                               if correction_verdict_key(n) not in unreadable_verdicts]
                payload['batches'][0]['corrections'] = corrections
                notices = self._brief_notices(conn, payload['batches'], live, now, day, row['id'])
                payload['batches'][0]['data_notices'] = notices
                from .data_reminder_content import brief_context
                from .notification_corrections import available
                from .score_recoveries import recoveries as score_recoveries

                def unreported(identities):
                    # Use the existing durable reservations for actual visible content.
                    return [n['id'] for n in available(conn, [{'id': key} for key in identities], day, retry_message=row['id'])]

                for batch in payload['batches']:
                    batch['data_context'] = brief_context(batch, notices, unreported=unreported)
                    restored = score_recoveries(self.primary, conn, batch, payload['batches'][0]['late_scores'], now)
                    batch['score_recoveries'] = available(conn, restored, day, retry_message=row['id'])

                from .exception_notifications import episode_ids, recoveries
                payload['episode_ids'] = sorted({identity for batch in payload['batches']
                                                for identity in episode_ids(conn, batch['evidence'])})
                for batch in payload['batches']:
                    recovered = recoveries(conn, batch['evidence'])
                    batch['recovered_episode_ids'] = [e['id'] for e in recovered]
                    batch['recovered_sources'] = sorted({str(e['semantic'][0]) for e in recovered})
            retry_changed = not fresh_claim and self._refresh_rejected_notices(payload, now, row)
            if fresh_claim or retry_changed or 'title' not in payload:
                title, content = market_notification_content(payload['batches'], now)
                payload.update(title=title, content=content,
                               alert_impacts=snapshot_impacts(conn, [b['evidence'] for b in payload['batches']]))
                if fresh_claim or retry_changed:
                    from .data_reminder_content import rendered_notices
                    from .notification_corrections import reserve
                    first = payload['batches'][0]
                    rendered = rendered_notices([*first.get('corrections', ()), *first.get('data_notices', ()),
                                                 *(n for b in payload['batches'] for field in ('data_context', 'score_recoveries')
                                                   for n in b.get(field, ()))], content)
                    payload['rendered_notices'] = rendered
                    payload['rendered_notice_ids'] = [n['id'] for n in rendered]
                    reserve(conn, row['id'], rendered)
            attempt = row['attempts'] + 1
            conn.execute("UPDATE messages SET status='sending',attempts=?,next_at=?,payload=? WHERE id=?",
                         (attempt, now.isoformat(), json.dumps(payload, ensure_ascii=False), row['id']))
        try:
            receipt = self.sender.send(payload['title'], payload['content'])
        except Exception as exc:
            receipt = {'acceptance': 'unknown', 'reason': 'sender_failed_after_claim',
                       'error_type': type(exc).__name__}
        status = {'accepted': 'accepted', 'rejected': 'failed'}.get(receipt.get('acceptance'), 'ambiguous')
        receipt.update(checked_at=now.isoformat(), human_receipt='unverified', attempt=attempt)
        with state(self.primary) as conn:
            updated = conn.execute("""UPDATE messages SET status=?,receipt=?,next_at=?
                    WHERE id=? AND status='sending' AND attempts=?""",
                    (status, json.dumps(receipt, ensure_ascii=False),
                     (now+timedelta(seconds=(60, 300, 1800)[attempt-1])).isoformat(), row['id'], attempt))
            if not updated.rowcount:
                # Another coordinator has already settled this claim during recovery.
                stored = conn.execute('SELECT status,receipt,attempts FROM messages WHERE id=?', (row['id'],)).fetchone()
                durable_receipt = json.loads(stored['receipt'] or '{}')
                if stored['status'] == 'ambiguous' and stored['attempts'] == attempt:
                    durable_receipt['late_response'] = receipt
                    conn.execute('UPDATE messages SET receipt=? WHERE id=?',
                                 (json.dumps(durable_receipt, ensure_ascii=False), row['id']))
                return [{'id': row['id'], 'status': stored['status'], 'receipt': durable_receipt}]
            record_delivery(conn, row['id'], payload, status)
            if status in OCCUPIED or attempt == 3:
                self._close_batches(conn, payload)
        return [{'id': row['id'], 'status': status, 'receipt': receipt}]

    @staticmethod
    def _close_batches(conn, payload):
        for batch in payload.get('batches', []):
            row = conn.execute('SELECT payload FROM batches WHERE id=?', (batch['id'],)).fetchone()
            if row:
                latest = json.loads(row[0])
                latest['phase'] = 'sent'
                _save(conn, latest)


class NotificationService:
    """Owned by the existing worker; no extra service, cron or writer lease."""
    def __init__(self, primary, sender, *, ai_enabled=False):
        activate(primary, datetime.now(UTC))
        self.primary = primary
        self.coordinator = Coordinator(primary, sender, ai_enabled=ai_enabled)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name='market-notifications', daemon=True)
        self.thread.start()

    def _run(self):
        from .a500_forward_review import observe_due_sessions
        observed: set = set()
        next_observation = None
        with state_path(self.primary).with_suffix('.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            try:
                while not self.stop.is_set():
                    error = None
                    try:
                        self.coordinator.step(datetime.now(UTC))
                    except (OSError, ValueError, RuntimeError, TypeError, KeyError, sqlite3.Error) as exc:
                        # Metadata errors cannot reopen legacy transports. Keep
                        # the last valid state; the next tick retries local work.
                        error = type(exc).__name__
                    now = datetime.now(UTC)
                    if next_observation is None or now >= next_observation:
                        next_observation = now + timedelta(minutes=1)
                        try:
                            observe_due_sessions(self.primary, now, observed)
                        except (OSError, ValueError, RuntimeError, TypeError, KeyError, sqlite3.Error) as exc:
                            error = type(exc).__name__
                    try:
                        with state(self.primary) as conn:
                            conn.execute('INSERT INTO service_state VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET checked_at=excluded.checked_at,error=excluded.error',
                                         (datetime.now(UTC).isoformat(), error))
                    except (OSError, ValueError, sqlite3.Error):
                        pass
                    self.stop.wait(5)
            finally:
                self.coordinator.close()

    def close(self):
        self.stop.set()
        self.coordinator.close()
