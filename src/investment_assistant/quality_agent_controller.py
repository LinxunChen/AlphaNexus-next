"""Nonblocking investigation lifecycle, independent of notification completion."""
import json
import threading
from datetime import datetime, timedelta

from .notification_store import state
from .pipeline import digest
from .quality_agent import Investigator
from .quality_episodes import annotate, close_recovered_run, observe, save_episode


class AgentController:
    def __init__(self, primary, pool, *, investigator=None, reader=None):
        self.primary, self.pool, self.reader = primary, pool, reader
        self.investigator = investigator or Investigator(primary)
        self.running = {}

    def close(self):
        for _future, cancel in self.running.values():
            cancel.set()

    def tick(self, evidence, now, *, enabled=True, recovery=None):
        episodes = observe(self.primary, evidence, now)
        for identity, (future, cancel) in list(self.running.items()):
            with state(self.primary, readonly=True) as conn:
                row = conn.execute('SELECT payload FROM quality_agent_runs WHERE id=?', (identity,)).fetchone()
            run = json.loads(row[0]) if row else {}
            if ((run.get('status') == 'recovered')
                    or run.get('deadline') and now >= datetime.fromisoformat(run['deadline'])):
                cancel.set()
            if future.done():
                try:
                    future.result()
                except Exception:
                    with state(self.primary) as conn:
                        if close_recovered_run(conn, identity, now):
                            self.running.pop(identity)
                            continue
                        conn.execute('UPDATE quality_agent_runs SET status=? WHERE id=?', ('interrupted', identity))
                        for row in conn.execute("SELECT payload FROM quality_episodes WHERE status='running'").fetchall():
                            item = json.loads(row[0])
                            if item.get('run_id') == identity:
                                item.update(status='needs_user', investigation_summary='自主处理进程中断，已有证据和修改已保留。')
                                save_episode(conn, item)
                self.running.pop(identity)
        # Known irreversible evidence and credential failures have deterministic
        # next steps. Do not spend a model call re-discovering their contract.
        with state(self.primary) as conn:
            for item in episodes:
                rule, field = item.get('semantic', [None]*4)[2:4]
                historical = rule == 'effect_evidence' and field in {'daily_originals', 'month_end_signals'}
                relevant = [a for a in evidence.get('attempts', []) if a.get('dataset') == item.get('dataset')]
                def rejected_grant(value):
                    if isinstance(value, dict):
                        return (value.get('source') == 'futu' and value.get('provider_code') in {'invalid_grant', 'invalid_client', 'unauthorized_client'}) or any(rejected_grant(v) for v in value.values())
                    return isinstance(value, list) and any(rejected_grant(v) for v in value)
                if rejected_grant(relevant) and item['status'] not in {'recovered', 'running'}:
                    item.update(status='needs_user', diagnosed_token=item['token'], material_change=False,
                        finding={'category': 'authentication', 'summary': '富途刷新授权已被拒绝。',
                                 'action': 'none', 'human_action': '需要人工完成行情只读重新授权。'},
                        investigation_summary='已确认授权失效；不重复调用 GPT 或重放同一授权。')
                    save_episode(conn, item)
                if historical and item['status'] not in {'recovered', 'running'}:
                    item.update(status='needs_user', diagnosed_token=item['token'], material_change=False,
                        finding={'category': 'unknown', 'summary': '历史原始观察缺口，保留真实缺失；不补造评分或成交。',
                                 'action': 'none', 'human_action': '无需重复补取；当前评分和账户另行核验。'},
                        investigation_summary='程序已分类为历史证据缺口；不消耗自主调查额度。')
                    save_episode(conn, item)
        # Read source/code changes as a resumed investigation, never a reset budget.
        pending = [e for e in episodes if e['status'] not in {'recovered', 'needs_user', 'exhausted'}
                   and (e['material_change'] or e['status'] == 'new')]
        if enabled and pending and not self.running:
            deadline = min(datetime.fromisoformat(e.get('budget_started_at') or now.isoformat())+timedelta(minutes=60) for e in pending)
            if now < deadline:
                run_id = digest(['quality-agent-v1', sorted((e['id'], e['token']) for e in pending)])
                with state(self.primary) as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    from .quality_agent_budget import reserve
                    budget = reserve(conn, now)
                    evidence['agent_budget'] = budget
                    prior = conn.execute('SELECT status FROM quality_agent_runs WHERE id=?', (run_id,)).fetchone()
                    if prior:
                        # A lost parent cannot establish the old remote outcome. Never blind-replay.
                        if prior['status'] == 'running' and run_id not in self.running:
                            for item in pending:
                                item.update(status='needs_user', investigation_summary='上次调查中断，未盲目重复远程调用。')
                                save_episode(conn, item)
                            conn.execute('UPDATE quality_agent_runs SET status=? WHERE id=?', ('interrupted', run_id))
                    elif not budget['allowed']:
                        for item in pending:
                            item['investigation_summary'] = budget['reason']
                            save_episode(conn, item)
                    else:
                        payload = {'budget': budget, 'id': run_id, 'market': evidence['market'], 'session': evidence['session'],
                                   'started_at': now.isoformat(), 'deadline': deadline.isoformat(),
                                   'episode_ids': [e['id'] for e in pending]}
                        conn.execute('INSERT INTO quality_agent_runs VALUES(?,?,?)', (run_id, 'running', json.dumps(payload)))
                        for item in pending:
                            item.update(status='running', run_id=run_id, budget_started_at=item.get('budget_started_at') or now.isoformat())
                            save_episode(conn, item)
                        cancel = threading.Event()
                        # Save run/consumed budget before making any external request.
                        launch = (run_id, cancel)
                if 'launch' in locals():
                    run_id, cancel = launch
                    future = self.pool.submit(self.investigator, evidence, pending, run_id, cancel, recovery)
                    self.running[run_id] = (future, cancel)
        # Re-read after a synchronous test runner or asynchronous completion.
        with state(self.primary, readonly=True) as conn:
            rows = [json.loads(r[0]) for r in conn.execute('SELECT payload FROM quality_episodes WHERE market=?', (evidence['market'],))]
        evidence['issue_groups'] = annotate(evidence.get('issue_groups') or [], rows)
        current = [e for e in rows if e['id'] in {x['id'] for x in episodes}]
        if current:
            evidence['agent_state'] = {'running': any(e['status'] == 'running' for e in current),
                'complete': all(e.get('finding') and e['finding'].get('category') in {'not_released', 'rate_limit', 'collection', 'calculation', 'authentication', 'code', 'recovered'} and not e['material_change'] for e in current),
                'summary': '正在自主排查和修复' if any(e['status'] == 'running' for e in current) else
                           '；'.join(dict.fromkeys(e.get('investigation_summary', '已知问题持续中') for e in current)),
                'episode_ids': [e['id'] for e in current]}
        return evidence
