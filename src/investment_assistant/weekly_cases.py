"""Append-only weekly observations in the existing notification metadata store."""
import json
import re
from datetime import datetime

from .notification_receipts import receipt_view
from .notification_store import state
from .pipeline import digest

URGENT = {'P0', 'P1'}
REPORT_ONLY = {'release', 'archive', 'sources', 'models', 'notification-audit'}
CLOSED = {'recovered', 'historical'}
STAGES = {'investigating', 'identified', 'handling', 'fixed', 'deployed', 'waiting', 'needs_user'}
FIELDS = ('key', 'asset', 'target', 'version', 'severity', 'owner', 'summary', 'evidence',
          'action', 'recheck', 'stage')


def update(conn, row, now):
    """One identity per scope. A changed finding or recurrence gets a new notification generation."""
    conn.execute('''CREATE TABLE IF NOT EXISTS weekly_cases(
        seq INTEGER PRIMARY KEY, identity TEXT NOT NULL, payload TEXT NOT NULL)''')
    conn.execute('CREATE INDEX IF NOT EXISTS weekly_case_history ON weekly_cases(identity,seq)')
    identity = digest([row[k] for k in ('origin', 'key', 'asset', 'target', 'version')])
    latest = conn.execute('SELECT payload FROM weekly_cases WHERE identity=? ORDER BY seq DESC LIMIT 1',
                          (identity,)).fetchone()
    old = json.loads(latest[0]) if latest else {}
    token = digest(row)
    if old.get('token') == token:
        return old
    if old and datetime.fromisoformat(old['observed_at']) > now:
        return old
    matter = digest([row['severity'], row['summary'], row.get('impact_hash', row['evidence']), row['action']])
    changed = old.get('matter') != matter or (old.get('stage') in CLOSED) != (row['stage'] in CLOSED)
    generation = old.get('generation', 0) + int(changed)
    entry = dict(row, id=identity, token=token, matter=matter, generation=generation,
                 first_seen=old.get('first_seen', now.isoformat()), observed_at=now.isoformat(),
                 notice_id=digest(['weekly-case', identity, generation]))
    conn.execute('INSERT INTO weekly_cases(identity,payload) VALUES(?,?)',
                 (identity, json.dumps(entry, ensure_ascii=False, allow_nan=False)))
    return entry


def current(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='weekly_cases'").fetchone():
        return []
    return [json.loads(r[0]) for r in conn.execute(
        'SELECT payload FROM weekly_cases WHERE seq IN (SELECT max(seq) FROM weekly_cases GROUP BY identity)')]


def _gap_row(case, packet):
    symbol, day = case['asset'], case['target']
    model = case.get('versions', {}).get(symbol)
    if packet.get('session') != day:
        return None
    return next((s for s in packet.get('scores', ()) if s['symbol'] == symbol and s.get('target') == day
                 and s['status'] in {'blocked', 'missing'}
                 and (not model or s.get('expected_model_version') == model)), None)


def _disclosed(conn, case, market):
    """A scheduled attempt only covers a gap when its visible body actually names the missing score."""
    from .market_notifications import session_brief_time
    from .notification_presentation import visible_text
    from .score_brief import _research_gap

    if not market or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone():
        return False
    try:
        day = session_brief_time(market, case['target']).date().isoformat()
    except (TypeError, ValueError):
        return False
    for (raw,) in conn.execute("SELECT payload FROM messages WHERE day=? AND status IN ('accepted','ambiguous')", (day,)):
        payload = json.loads(raw)
        if payload.get('kind', 'daily') != 'daily':
            continue
        for batch in payload.get('batches', ()):
            if batch.get('market') != market or batch.get('session') != case['target']:
                continue
            packet = batch.get('evidence', {})
            if row := _gap_row(case, packet):
                status, _ = _research_gap(row, ())
                text = visible_text(payload.get('content') or '')
                if f"（{case['asset']}） 量化评分 {status.split()[0]}" in text:
                    return True
    return False


def notices(conn, packets=(), *, briefs=()):
    """A weekly finding is an audit fact. Only a remaining user impact needs a notification."""
    from .asset_catalog import ASSETS
    from .score_brief import SHORT_NAMES

    markets = {a['symbol']: a['market'] for a in ASSETS}
    result = []
    for c in current(conn):
        if c['severity'] not in URGENT or c['stage'] in CLOSED:
            continue
        origin, asset = c['origin'], c['asset']
        symbol = c['key'].partition('/')[2] if origin == 'project' else asset
        market = c.get('market') or markets.get(symbol)
        if c['severity'] != 'P0' and c['stage'] != 'needs_user':
            # Also apply to entries created before the project checks were reclassified.
            evidence = c['evidence'] if isinstance(c['evidence'], dict) else {}
            if origin == 'project' and (c['key'] in REPORT_ONLY or evidence.get('state') == 'unchecked'):
                continue
            if origin == 'review' and c['stage'] in {'fixed', 'deployed', 'waiting'}:
                continue
            if origin == 'deep' and evidence.get('rule') in {'current_score', 'publication_admission'}:
                # Live observations can prove current availability, never delivery of an outage.
                if any(s['symbol'] == asset and s.get('target') == s.get('date') == p['session']
                       and s['status'] == 'current' and s.get('record_id') and s.get('score') is not None
                       for p in packets if (p.get('session') or '') >= c['target'] for s in p.get('scores', ())):
                    continue
                if any(_gap_row(c, packet) for packet in briefs) or _disclosed(conn, c, market):
                    continue
        title = ('持续研究 · ' if origin == 'research' else '每周数据巡检 · ') + SHORT_NAMES.get(symbol, asset)
        result.append(dict(id=c['notice_id'], action_id=c['id'], kind='action', market=market,
                           title=title, summary=c['summary'], action=c['action'],
                           body_excerpt=c['summary'], body_fragments=[c['summary'], c['action']],
                           first_seen=c['observed_at'], action_generation=str(c['generation'])))
    return result


def overview(db, now):
    with state(db, readonly=True) as conn:
        rows = current(conn)
        indexed = conn.execute("SELECT 1 FROM sqlite_master WHERE name='message_notices'").fetchone()
        for item in rows:
            if not indexed:
                item['notification'] = {'state': 'evidence_gap'}
                continue
            sent = conn.execute('''SELECT m.id,status,attempts,receipt FROM message_notices n
                       JOIN messages m ON n.message_id=m.id WHERE notice_id=? ORDER BY m.rowid DESC LIMIT 1''',
                                (item['notice_id'],)).fetchone()
            item['notification'] = dict(message=sent[0], **receipt_view(sent[1], json.loads(sent[3] or '{}'),
                                         sent[2], as_of=now)) if sent else None
        return rows


def submit(db, now, run_id, project, data):
    """The review may supply observations. It cannot supply commands, release grants or closure."""
    if (data.get('run_id') != run_id or not run_id or data.get('project_sha256') != project['sha256']
            or not isinstance(data.get('findings'), list)):
        raise ValueError('独立发现未绑定当前巡检')
    result = []
    with state(db) as conn:
        conn.execute('BEGIN IMMEDIATE')
        for row in data['findings']:
            if (set(row) != set(FIELDS) or row['severity'] not in URGENT | {'P2', 'P3'}
                    or row['stage'] not in STAGES or row['severity'] == 'P3' and row['stage'] != 'identified'
                    or any(not isinstance(v, str) or not v.strip() or len(v) > 500
                           or re.search(r'[<>\r\n]|(?:bearer |token=|password=|api[_-]?key=)', v, re.I)
                           for v in row.values())):
                raise ValueError('独立发现字段、状态或脱敏不合格')
            result.append(update(conn, {**row, 'origin': 'review', 'run_id': run_id,
                                         'project_sha256': project['sha256']}, now)['id'])
    return result


def incident(row, issue, report, day):
    return dict(origin='deep', key=row['key'], asset=','.join(row['assets']) or row['dataset'],
                target=row['target'], version=report['model_definition_id'], severity='P2',
                summary=issue.get('summary') or f"{row['dataset']} 的 {row['rule']} 需要复核",
                owner=issue.get('source') or '待定位', action=issue.get('handling') or '核对原始证据',
                recheck='同一输入、目标日和模型复验，并核对受影响的评分、账户、页面及通知',
                evidence=dict(snapshot=report['snapshot_sha256'], run_id=report['run_id'], rule=row['rule'],
                              dataset=row['dataset'], basis=row.get('comparison_basis'), day=day),
                stage='investigating', repair_keys=issue.get('repair_keys', []) if issue.get('scope') == 'today' else [])


def observe_report(conn, report, now, audit):
    """Link the operator's real investigations. A completed request alone is never recovery."""
    groups = {c.get('key'): i for i in report.get('daily_health', {}).get('incidents', [])
              for c in i.get('checks', [])}
    episodes = {}
    archived = {(p['symbol'], p['day'], p['model_version']):p for r in audit.get('current_web_scores', [])
                if (p := r.get('historical_disposition')) and r['record_status'] == 'missing'
                and (r['symbol'], r['target']) == (p['symbol'], p['day']) and p.get('admission_id')}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_episodes'").fetchone():
        for (payload,) in conn.execute('SELECT payload FROM quality_episodes ORDER BY rowid'):
            ep = json.loads(payload)
            episodes[ep.get('check_key'), ep.get('target')] = ep
    for row in report.get('checks', []):
        if (not row.get('evaluated_in_run') or row['status'] != 'action'
                or row['key'] in report.get('daily_health', {}).get('inactive_keys', [])):
            continue
        issue = groups.get(row['key'], {})
        case = incident(row, issue, report, now.date().isoformat())
        case['impact_hash'] = digest([row.get('actual'), row.get('expected'), row.get('source')])
        case['incident_id'] = issue.get('id')
        case['versions'] = report.get('weekly_models', {})
        if row['rule'] == 'current_score' and len(row['assets']) == 1:
            proof = archived.get((case['asset'], row['target'], case['versions'].get(case['asset'])))
            if proof:
                case.update(severity='P3', stage='historical', disposition=proof, repair_keys=[])
                update(conn, case, now)
                continue
        if issue.get('scope') == 'history' and row['rule'] == 'effect_evidence':
            case.update(severity='P3', stage='historical')
            update(conn, case, now)
            continue
        if row['rule'] in ('snapshot_recompute', 'append_only'):
            case.update(severity='P0', summary=('原始评分或模拟账户保全检查未通过。' if row['rule']=='append_only'
                        else '量化评分与冻结输入复算不一致，请暂缓使用该评分。'))
        elif issue.get('scope') == 'today' and row['rule'] in ('publication_admission', 'current_score', 'tracking_availability'):
            case['severity'] = 'P1'
        ep = episodes.get((row['key'], row['target']))
        if ep:
            case['daily'] = {k: ep.get(k) for k in ('id', 'status', 'run_id', 'report_id', 'recovery_report_id',
                                                     'investigation_summary', 'finding', 'root_cause')}
            case['stage'] = {'running': 'handling', 'needs_user': 'needs_user',
                             'recovered': 'waiting'}.get(ep['status'], 'investigating')
        if case['severity'] != 'P0' and issue.get('scope') == 'today' and issue.get('human_action') and case['stage'] == 'needs_user':
            case.update(severity='P1', action=issue['human_action'])
        existing = next((r for r in current(conn) if r['origin'] == 'deep' and r['key'] == case['key']
                         and r['target'] == case['target'] and r['version'] == case['version']
                         and r['asset'] == case['asset']), None)
        if existing and existing['evidence']['run_id'] == report['run_id']:
            # A new service release may reread a deep run with today's routing.
            # Preserve an independently reviewed closure only for the identical finding.
            same = (case['impact_hash'] == existing.get('impact_hash')
                    and all(case['evidence'][k] == existing['evidence'].get(k)
                            for k in ('snapshot', 'rule', 'dataset', 'basis')))
            if same and (existing['stage'] != 'historical' or existing.get('recheck_proof')):
                continue
        update(conn, case, now)
    for row in audit.get('market_briefs', []):
        if row['state'] in ('checked', 'waiting'):
            continue
        update(conn, dict(origin='brief', key=row['batch_id'], target=row['session'], market=row['market'],
                          asset=row['market'], version='market-batch-v1', severity='P1', stage='investigating',
                          summary=f"{row['session']} {'美股' if row['market']=='US' else 'A 股'}简报交付异常（{row['state']}）。",
                          evidence=row, owner='通知服务', action='请查看周报中的交付核对结果，受理不明时不重发。',
                          recheck='同一批次、最终正文与服务回执'), now)


def workspace(db, project):
    """Reuse the investigator's code-only copy, without a runtime store, credentials or a sender."""
    from .quality_agent_tools import AgentTools
    from .weekly_runtime import ROOT

    folder = db.resolve().parent / 'local-artifacts/quality-agent' / ('weekly-' + project['sha256'])
    if folder.is_symlink() or (folder / 'workspace').is_symlink():
        raise ValueError('隔离目录不能为符号链接')
    tools = AgentTools(ROOT, db, {}, folder)
    return dict(project=project['sha256'], workspace=str(tools.workspace()))


def _event(row):
    return {k: v for k, v in row.items() if k not in {
        'id', 'token', 'matter', 'generation', 'first_seen', 'observed_at', 'notice_id', 'notification'}}


def eligible(packet, issue):
    return any(item['incident_id'] == issue['id'] and item['keys']
               and set(item['keys']) == set(issue.get('repair_keys', [])) for item in packet['repairable'])


def repair(primary, packet, now, recovery):
    """Only hand off an exact active daily incident. Never accept operator-supplied source keys."""
    if not packet.get('agent_state', {}).get('running') or not packet.get('repairable'):
        return
    with state(primary, readonly=True) as conn:
        candidates = [c for c in current(conn) if c['origin'] == 'deep' and c['stage'] not in CLOSED
                      and c.get('repair_keys') and not c.get('command_id')]
    if not candidates:
        return
    for issue in packet['incidents']:
        if not eligible(packet, issue):
            continue
        live = {(c.get('key'), c.get('target')) for c in issue.get('checks', []) if c.get('evaluated_in_run')}
        matched = [c for c in candidates if c['incident_id'] == issue['id'] and (c['key'], c['target']) in live
                   and c['evidence']['run_id'] == packet['report_id']
                   and set(c['repair_keys']) == set(issue.get('repair_keys', []))]
        if not matched:
            continue
        command = recovery({'action': 'repair', 'incident_id': issue['id'], 'fingerprint': packet['fingerprint']})
        if not command.get('id'):
            continue
        with state(primary) as conn:
            conn.execute('BEGIN IMMEDIATE')
            for item in matched:
                update(conn, {**_event(item), 'stage':'handling', 'command_id':command['id']}, now)


def recheck(item, report):
    """Require a later positive observation of the identical dependency, with no stale carry."""
    if (item['origin'] != 'deep' or report.get('execution_status') != 'complete'
            or item['version'] != report.get('model_definition_id')
            or report['run_id'] == item['evidence']['run_id']
            or datetime.fromisoformat(report['finished_at']) <= datetime.fromisoformat(item['first_seen'])):
        return None
    checks = [c for c in report['checks'] if c.get('evaluated_in_run')]
    exact = [c for c in checks if (c['key'], c['target'], c['dataset'], c.get('comparison_basis')) ==
             (item['key'], item['target'], item['evidence']['dataset'], item['evidence']['basis'])]
    if len(exact) != 1 or exact[0]['status'] != 'pass':
        return None
    if any(c['status'] in ('unknown', 'action') and set(c.get('assets', [])) & set(item['asset'].split(','))
           for c in checks):
        return None
    return dict(run_id=report['run_id'], snapshot_sha256=report['snapshot_sha256'], target=item['target'],
                model_definition_id=report['model_definition_id'])


def refresh(db, now):
    """Do the expensive readback outside the coordinator and its transaction."""
    from .storage import connection
    from .weekly_review import _capture, _writer_matches

    with state(db, readonly=True) as conn:
        opened = [c for c in current(conn) if c['origin'] == 'deep' and c['stage'] not in CLOSED]
    if not opened:
        return
    with connection(db, readonly=True) as conn:
        row = conn.execute('SELECT payload FROM quality_reports ORDER BY rowid DESC LIMIT 1').fetchone()
        if not row:
            return
        report = json.loads(row[0])
        if datetime.fromisoformat(report['finished_at']) > now:
            return
        matches = [(item, proof) for item in opened if (proof := recheck(item, report))
                   and (item.get('recheck_proof') or {}).get('run_id') != report['run_id']]
        if not matches:
            return
        writer = conn.execute('SELECT * FROM runs WHERE id=?', (report['run_id'],)).fetchone()
        if not _writer_matches(writer, report):
            return
    _capture(db, report)
    product = {}
    if any(c.get('versions') and c['severity'] in URGENT for c, _ in matches):
        from .weekly_project import web
        surfaces = web(now, db)
        if all(surfaces.get(k, {}).get('status') == 'passed' for k in ('/api/product', '/?tab=data', '/api/data?view=summary')):
            product = surfaces['/api/product']['assets']
    with state(db) as conn:
        conn.execute('BEGIN IMMEDIATE')
        tokens = {c['id']: c['token'] for c in current(conn)}
        for item, proof in matches:
            if tokens.get(item['id']) != item['token']:
                continue
            # Positive source checks can end a source-only investigation. Cases involving a
            # published score, account or notification must retain a separate business verdict.
            source_only = item['severity'] == 'P2' and item['evidence']['rule'] == 'source_reread'
            business = business_proof(item, product, item.get('versions', {}))
            if business:
                proof['business'] = business
            update(conn, {**_event(item), 'stage': 'recovered' if source_only or business else 'waiting',
                          'recheck_proof': proof}, now)


def observe_project(conn, value, now):
    from .score_brief import SHORT_NAMES

    version = value['frozen']['scope']['runtime']['release']
    pending = [c for c in current(conn) if c['origin'] == 'project' and c['target'] == value['week']
               and c['stage'] not in CLOSED and c['stage'] != 'needs_user' and c['severity'] != 'P0']
    for row in value['rows']:
        if row['id'] not in REPORT_ONLY | {'worker', 'notifications'} and not row['id'].startswith(('account/', 'page/')):
            continue
        if row['status'] == 'passed':
            for case in pending:
                if case['key'] != row['id']:
                    continue
                # Passing on a newer deployment supersedes the alert, never proves the old one passed.
                same = case['version'] == version
                proof = dict(run_id=value['run_id'], version=version, state='passed')
                update(conn, {**_event(case), 'stage': 'recovered' if same else 'historical',
                              'recheck_proof': proof}, now)
        if row['status'] not in {'failed', 'unchecked'}:
            continue
        if row['id'] == 'notification-audit' and row['status'] == 'failed':
            continue  # Individual obligations have their own ledger.
        key = row['id']
        part, _, symbol = key.partition('/')
        name = SHORT_NAMES.get(symbol, symbol)
        title = {'worker': '后台心跳', 'notifications':'通知协调器', 'archive':'周报归档', 'release':'正式版本',
                 'models':'评分模型', 'sources':'来源清单', 'notification-audit':'通知审计',
                 'page': name + '页面评分', 'account': name + '模拟账户'}[part]
        detail = {'worker': '后台心跳异常，行情和评分可能无法按时更新。',
                  'notifications': '推送服务运行异常，简报可能延迟。',
                  'page': f'{name}的页面评分与原始记录或生效版本不一致，请暂缓参考页面分数。',
                  'account': f'{name}的模拟账户收盘记录不完整，部分模拟收益待核实。'}
        unchecked = row['status'] == 'unchecked'
        if unchecked:
            failed = next((case for case in pending if case['key'] == key and case['version'] == version
                           and case['evidence'].get('state') == 'failed'), None)
            if failed:
                # An inconclusive recheck cannot clear an earlier failure or restart its notification.
                proof = dict(run_id=value['run_id'], version=version, state='unchecked')
                update(conn, {**_event(failed), 'recheck_proof': proof}, now)
                continue
        summary = title + '尚未核实。' if unchecked else detail.get(part, title + '核验失败。')
        internal = unchecked or key in REPORT_ONLY
        # Page/account identities predate the human-readable labels. Keep the existing ledger keys.
        update(conn, dict(origin='project', key=key, asset=key if symbol else title, target=value['week'],
                          version=version, severity='P2' if internal else 'P1', stage='investigating',
                          evidence=dict(state=row['status'], run_id=value['run_id']), summary=summary,
                          impact_hash=digest([row['status'], row['reason']]),
                          owner='待核实', action='', recheck=row['reason']), now)


def business_proof(item, product, versions):
    """Do not turn later dates, a running worker, or a successfully executed command into recovery."""
    if item['evidence']['rule'] not in {'current_score', 'publication_admission', 'tracking_availability'}:
        return None
    result = {}
    for symbol in item['asset'].split(','):
        view = product.get(symbol)
        if (not view or view['status'] != 'current' or not view['accounts'] or not view['record_id']
                or view['date'] != item['target'] or view['target'] != item['target']
                or not versions.get(symbol) or view['version'] != versions[symbol]):
            return None
        result[symbol] = view
    return result or None
