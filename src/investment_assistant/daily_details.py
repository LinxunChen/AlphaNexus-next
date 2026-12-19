"""Bound source and scoring evidence behind the daily calendar labels."""
import json
import sqlite3
from datetime import datetime
from html import escape
from pathlib import Path

from .asset_catalog import ASSETS, DATASETS
from .time_presentation import beijing_time


def tracking_page_checks(conn, daily, report):
    """Attribute an inspected tracking page to its asset and the market session being checked."""
    from .daily_health import SYMBOL_MARKET, tracking_coverage_asset
    keys = {c['key'] for i in daily.get('incidents', ()) if i.get('scope')=='today'
            for c in i.get('checks', ()) if tracking_coverage_asset(c) and c.get('status')=='unknown'}
    if not keys or not report.get('run_id') or not report.get('finished_at') or not report.get('snapshot_sha256'):
        return []
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
        return []
    rows = conn.execute("""SELECT j.value,json_extract(q.payload,'$.tracking_metric_monitor."' || json_extract(j.value,'$.assets[0]') || '".error')
        FROM quality_reports q,json_each(diagnostic_checks(q.payload)) j
        WHERE q.run_id=? AND q.finished_at=? AND q.snapshot_sha256=?
        AND json_extract(j.value,'$.key') IN (SELECT value FROM json_each(?))""",
        (report['run_id'],report['finished_at'],report['snapshot_sha256'],json.dumps(sorted(keys))))
    records = []
    for row in rows:
        check,error = json.loads(row[0]),row[1]
        symbol = tracking_coverage_asset(check)
        if (not symbol or check.get('assets')!=[symbol] or check.get('source')!='策略跟踪页面核验'
                or check.get('status')!='unknown' or check.get('evaluated_in_run') is not True
                or not isinstance(error,str) or not error or check.get('actual')!=error):
            continue
        target = daily.get('targets', {}).get(SYMBOL_MARKET[symbol])
        failed = (error=='RemoteDisconnected: Remote end closed connection without response' or
                  error.startswith('URLError: <urlopen error ') and 'Connection refused' in error)
        if target:
            records.append(dict(symbol=symbol,market=SYMBOL_MARKET[symbol],target=target,unreachable=failed,
                                key=check['key'],report_id=report['run_id'],checked_at=report['finished_at']))
    return records


def attach_details(conn, daily, report, *, pending=False, as_of=None):
    """Hydrate only incident fields from the same report, including summary reads."""
    members = {x['key']: x for issue in daily.get('incidents', []) if issue.get('scope') == 'today'
               for x in issue.get('checks', [])}
    windows = [d for d in daily.get('historical_dispositions', []) if d.get('field', '').startswith('change:')]
    available = daily.get('available_display_windows', [])
    if not members and not windows and not available:
        return
    tracking = daily.get('tracking_page_checks', ())
    tracking_keys = {p['key'] for p in tracking}
    checks = {c['key']: {**members[c['key']], **c} for c in report.get('checks', []) if c['key'] in members}
    supporting = report.get('checks', [])
    if (not supporting and any(c.get('rule') == 'observation_window' for c in members.values())
            and conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone()):
        supporting = [json.loads(row[0]) for row in conn.execute("""
            SELECT j.value FROM quality_reports r, json_each(diagnostic_checks(r.payload)) j
            WHERE r.run_id=? AND json_extract(j.value,'$.rule') IN ('raw_catchup','current_score')
            AND json_extract(j.value,'$.status')='pass'""", (report.get('run_id'),))]
    if set(members) - checks.keys() and conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_reports'").fetchone():
        rows = conn.execute('''SELECT json_extract(j.value,'$.key') key,
                json_extract(j.value,'$.actual.reason') reason,
                json_extract(j.value,'$.actual.missing_dates') missing_dates,
                json_extract(j.value,'$.actual.periods') periods,
                json_extract(j.value,'$.actual.status') actual_status,
                json_extract(j.value,'$.actual.session') session,
                CASE WHEN json_extract(j.value,'$.rule') IN ('raw_catchup','display_eligibility')
                     AND json_type(j.value,'$.actual')='text' THEN json_extract(j.value,'$.actual') END freshness_actual,
                CASE WHEN json_extract(j.value,'$.rule') IN ('raw_catchup','display_eligibility')
                     THEN json_extract(j.value,'$.expected') END expected,
                json_type(j.value,'$.actual.value') value_type,
                json_extract(j.value,'$.actual.current_score_status') current_score_status,
                json_extract(j.value,'$.impact') impact,
                json_extract(j.value,'$.source') source,
                json_extract(j.value,'$.evidence.failure.classification') failure_class,
                json_extract(j.value,'$.evidence.failure.error_type') error_type
            FROM quality_reports r, json_each(diagnostic_checks(r.payload)) j
            WHERE r.run_id=? AND json_extract(j.value,'$.key') IN (SELECT value FROM json_each(?))''',
            (report.get('run_id'), json.dumps(list(members))))
        for row in rows:
            checks[row['key']] = {**members[row['key']], 'actual': {
                'reason': row['reason'], 'missing_dates': json.loads(row['missing_dates'] or '[]'),
                'periods': row['periods'], 'status': row['actual_status'],
                **({'value': None} if row['value_type'] == 'null' else {}),
                'current_score_status': row['current_score_status'],
                **({'session': row['session']} if row['session'] else {})},
                'source': row['source'], 'impact': row['impact'], 'evidence': {'failure': {
                    'classification': row['failure_class'], 'error_type': row['error_type']}}}
            if row['freshness_actual'] is not None:
                checks[row['key']].update(actual=row['freshness_actual'], expected=row['expected'])
    for row in daily.get('calendar', []):
        for item in tracking:
            col = 'cn_price' if item['market']=='CN' else 'us_price'
            if item['target']==row['date'] and col in row['cells']:
                items = row.setdefault('tracking_page_checks', [])
                if item not in items:
                    items.append(item)
        for column, cell in row['cells'].items():
            audited = daily.get('cells', {}).get(column, {})
            if audited.get('date') != row['date']:
                continue
            component_keys = {c['key'] for c in cell.get('components', [])}
            registered = [d for d in windows if d['dataset'] in component_keys]
            if registered:
                cell['registered_display_windows'] = registered
            notes = [w for w in available if w['dataset'] in component_keys]
            if notes:
                cell['available_display_windows'] = notes
            grouped: dict[str, list[dict]] = {}
            has_action = any(members[k].get('status') == 'action' for k in audited.get('checks', ()) if k in members)
            for key in audited.get('checks', []):
                if key not in members or key in tracking_keys:
                    continue
                check = checks.get(key, members[key])
                if (column != 'score' and has_action and audited.get('state') == 'abnormal' and check.get('status') == 'unknown'
                        and check.get('rule') != 'observation_window'):
                    continue  # Other pending reviews did not cause this abnormal label.
                grouped.setdefault(check['dataset'], []).append(check)
            cell['detail_issues'] = [{'dataset': dataset, 'checks': group,
                'checked_at': report.get('finished_at'), 'report_id': report.get('run_id'),
                'pending': pending or any(c.get('evaluated_in_run') is False or c['key'] not in checks for c in group)}
                for dataset, group in grouped.items()]
            if audited.get('state') == 'abnormal' and column in {'us_indicators', 'cn_indicators'}:
                active = [checks.get(k, members[k]) for k in audited.get('checks', ()) if k in members]
                proof = _display_window_proof(cell, active, supporting, row['date'], column[:2].upper(), as_of)
                if proof:
                    cell['display_window_proof'] = proof


def _late_publications(conn, issues, cell, day, checked_at, as_of):
    """Prove each stale observation from the admitted, later acquisition for that date."""
    from .update_history import _acquired_days

    if not as_of or not checked_at or cell['state'] not in {'normal', 'recovered'}:
        return {}
    items = {item['key']: item for item in cell.get('components', ())}
    proofs = {}
    for issue in issues:
        key = issue['dataset']
        item = items.get(key, {})
        if (issue.get('pending') or item.get('state') not in {'updated', 'recovered'}
                or item.get('target') != day or item.get('actual_date') != day or not item.get('raw_current')
                or not item.get('publication_id') or not item.get('completed_at') or not item.get('run_id')
                or not datetime.fromisoformat(checked_at) < datetime.fromisoformat(item['completed_at']) <= as_of):
            return {}
        for check in issue['checks']:
            if (check.get('status') != 'action' or check.get('evaluated_in_run') is not True
                    or check.get('target') != day or check.get('source') != item.get('source')):
                return {}
            actual = check.get('actual')
            if check['rule'] == 'raw_catchup' and check.get('expected') == day:
                if isinstance(actual, str) and len(actual) == 10 and actual < day:
                    continue
            if check['rule'] == 'display_eligibility' and (actual, check.get('expected')) == ('stale', 'current'):
                continue
            return {}
        value = _acquired_days(conn, item['publication_id'], key, item['run_id'], (day,), include_inputs=False).get(day)
        if value is None:
            return {}
        proofs[key] = {'value': value, 'received_at': item['completed_at'], 'publication_id': item['publication_id']}
    return proofs


def _verified_indicator_receipts(conn, raw, day, as_of, *, allow_publication_wait=False):
    from .update_history import _acquired_days, market_members

    parts = raw.get('components', [])
    required = market_members('CN')[1]
    if len(parts) != len(required) or {p['key'] for p in parts} != required:
        return False
    for part in parts:
        received = part.get('actual_date')
        is_wait = allow_publication_wait and part.get('state') == 'publication_wait' and isinstance(received,str) and received < day
        if (part.get('target') != day or not is_wait and (part.get('state') not in {'updated','recovered'}
                or received != day or part.get('raw_current') is not True)
                or not part.get('source') or not part.get('publication_id') or not part.get('run_id')
                or not part.get('completed_at') or datetime.fromisoformat(part['completed_at']) > as_of):
            return False
        if received not in _acquired_days(conn, part['publication_id'], part['key'], part['run_id'], (received,), include_inputs=False):
            return False
    return True


def _separate_research_score(conn, daily, report, as_of):
    from .calendar_reviews import (
        _A500_CHECKS,
        _RELATED_KEYS,
        a500_score_checks,
        related_findings,
        research_score_finding,
    )

    cell = daily.get('cells', {}).get('cn_indicators', {})
    day = cell.get('date')
    row = next((r for r in daily['calendar'] if r['date'] == day and 'cn_indicators' in r['cells']), None)
    members = [c for i in daily.get('incidents', ()) if i.get('scope') == 'today' for c in i['checks']]
    current = {c['key'] for c in members}
    raw_keys = _RELATED_KEYS | {c['key'] for c in members if c.get('rule')=='resume_verification'}
    keys = raw_keys & current
    if row is None or not as_of or not (keys or daily.get('research_score_findings')):
        return daily
    frozen = any(f.get('symbol') == '159361' and f.get('target') == day and f.get('report_id') == report.get('run_id')
                 for f in daily.get('research_score_checks', ()))
    evidence = None
    findings = []
    raw = row['cells']['cn_indicators']
    source_ok = True
    try:
        primary = conn.execute('PRAGMA database_list').fetchone()[2]
        checks = report.get('checks') or [json.loads(r[0]) for r in conn.execute("""
            SELECT j.value FROM quality_reports q,json_each(diagnostic_checks(q.payload)) j
            WHERE q.run_id=? AND q.snapshot_sha256=? AND q.finished_at=?
            AND json_extract(j.value,'$.key') IN (SELECT value FROM json_each(?))""",
            (report['run_id'],report['snapshot_sha256'],report['finished_at'],json.dumps(sorted(raw_keys))))]
        if primary:
            evidence = a500_score_checks(Path(primary), report, day, checks, as_of)
        if not daily.get('preserve_legacy_columns') or 'research_score_findings' in daily:
            finding = research_score_finding(report, day, checks)
            if finding:
                findings.append(finding)
            findings.extend(related_findings(Path(primary) if primary else None,report,day,checks,as_of))
        if (evidence or findings) and raw['state'] in {'normal','recovered'} and not _verified_indicator_receipts(
                conn, raw, day, as_of, allow_publication_wait=True):
            evidence = None
            source_ok = False
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error):
        evidence = None
        source_ok = False
    stored = row.setdefault('research_score_findings', [])
    stored.extend(f for f in findings if f not in stored)
    if not evidence and not findings:
        if frozen:
            unresolved = list(dict.fromkeys([*cell.get('checks', []), *sorted(keys)]))
            return {**daily, 'cells': {**daily['cells'], 'cn_indicators': {**cell, 'state':'abnormal', 'checks':unresolved}}}
        return daily
    if evidence:
        stored = row.setdefault('research_score_checks', [])
        if evidence not in stored:
            stored.append(evidence)
    if findings and not source_ok:
        raw.update(state='abnormal', label='异常', reason='当日指标原件未能全部核实。')
    owned = {c['key'] for finding in findings for c in finding['checks']}
    if evidence:
        owned.update(c['key'] for c in evidence.get('checks', ()) if c['key'] in _A500_CHECKS)
        if 'checks' not in evidence:  # A minimal verified score projection can carry its keys in the audited cell.
            owned.update(_A500_CHECKS.keys() & keys)
    remaining = [k for k in cell['checks'] if k not in owned]
    state = 'normal' if cell['state'] == 'abnormal' and current.isdisjoint(remaining) else cell['state']
    # Keep any independent moving-source / value / history failure in the
    # indicator column. Its underlying acquisition result also stays unchanged.
    return {**daily,'cells':{**daily['cells'],'cn_indicators':{**cell,'state':state,'checks':remaining}}}


def apply_report_cells(conn, daily, report, *, historical=False, pending=False, gap_recoveries=None, as_of=None):
    daily = _separate_research_score(conn, daily, report, as_of)
    attach_details(conn, daily, report, pending=pending, as_of=as_of)
    for row in daily['calendar']:
        for column, cell in row['cells'].items():
            audited = daily.get('cells', {}).get(column, {})
            if audited.get('date') != row['date'] or audited.get('state') != 'abnormal':
                continue
            issues = cell.get('detail_issues') or []
            if historical:
                cell['historical_finding'] = True
            if historical and issues:
                late = _late_publications(conn, issues, cell, row['date'], report.get('finished_at'), as_of)
                if late:
                    cell.update(state='recovered', label='已补齐', late_publications=late, report_id=report['run_id'])
                    continue
                from .calendar_reviews import restored_quote_windows, reviewed_recheck
                restored = restored_quote_windows(conn, row['date'], column, cell, report, as_of)
                if restored:
                    cell.update(state='recovered', label='已补齐', restored_quote_windows=restored, report_id=report['run_id'],
                                reason='原检查未能计算的展示点差后来已用当期正式原件复原。')
                    continue
                review = reviewed_recheck(conn, row['date'], column, cell, report, as_of)
                if review:
                    verified = review['original_data_verified']
                    cell.update(state='normal' if verified else 'abnormal', label='正常' if verified else '异常',
                                reviewed_recheck=review, report_id=report['run_id'])
                    continue
            if historical and gap_recoveries:
                checks = [check for issue in issues for check in issue['checks']]
                resolved = {}
                for check in checks:
                    hit = gap_recoveries.get(check['field']) if check['rule'] == 'resume_verification' else None
                    if hit and hit['finished_at'] > report['finished_at']:
                        resolved[check['key']] = {'gap_id': check['field'], 'run_id': hit['run_id'],
                                                  'checked_at': hit['finished_at']}
                if resolved:
                    cell['verified_inspection_recoveries'] = list(resolved.values())
                    if all(c['key'] in resolved for c in checks):
                        if cell['state'] == 'normal':
                            cell.update(state='normal', label='正常')
                        cell['report_id'] = report['run_id']
                        continue
            # A subsequent real acquisition recovery keeps its own dated receipt.
            # The previous inspection's findings remain available in the disclosure.
            if historical and cell['state'] == 'recovered' and not issues:
                if cell.get('detail_issues'):
                    cell['report_id'] = report['run_id']
                continue
            cell.update(state='abnormal', label='异常')
            cell['report_id'] = report.get('run_id')


def attach_calendar_reports(conn, daily, report, now, *, pending=False, archived=False):
    """Use the active report for its markets and the last eligible inspection for other market days."""
    by_report: dict[str, list[dict]] = {}
    live_calendar = []
    daily['tracking_page_checks'] = tracking_page_checks(conn,daily,report)
    for row in daily['calendar']:
        live_cells = {}
        saved_cells: dict[str, dict] = {}
        research = {'tracking_page_checks':row.setdefault('tracking_page_checks', []),
                    'research_score_checks':row.setdefault('research_score_checks', []),
                    'research_score_findings':row.setdefault('research_score_findings', [])}
        for col, cell in row['cells'].items():
            market = 'CN' if col.startswith('cn_') else 'US'
            saved = row.get('inspection', {}).get('market_reports', {}).get(market)
            clock = report.get('targets', {}).get(market, {})
            current_day = daily.get('cells', {}).get(col, {}).get('date')
            if (saved and saved != report.get('run_id') and cell.get('state') != 'closed'
                    and (current_day != row['date'] or daily.get('execution_status') == 'failed'
                         or clock.get('eligible') is False)):
                saved_cells.setdefault(saved, {})[col] = cell
            else:
                live_cells[col] = cell
        if live_cells:
            live_calendar.append({'date': row['date'], 'cells': live_cells, **research})
        for run_id, cells in saved_cells.items():
            by_report.setdefault(run_id, []).append({'date': row['date'], 'cells': cells, **research})
    if daily.get('execution_status') != 'failed':
        apply_report_cells(conn, {**daily, 'calendar': live_calendar, 'preserve_legacy_columns':archived}, report, pending=pending, as_of=now)
    daily['live_research_score_checks'] = []
    current_day = daily.get('cells', {}).get('cn_indicators', {}).get('date')
    current_row = next((r for r in daily['calendar'] if r['date'] == current_day), None)
    if current_row and daily.get('execution_status') == 'complete':
        raw = current_row['cells'].get('cn_indicators', {})
        reviews = [r for r in current_row['research_score_checks'] if r['report_id'] == report.get('run_id')]
        if not reviews and raw.get('state') in {'normal','recovered'}:
            # An intraday check can inspect yesterday's session before the next
            # close. Its summary must use its own fields and today's read time.
            probe = {'date':current_day,'cells':{'cn_indicators':raw},'research_score_checks':[]}
            _separate_research_score(conn,{**daily,'calendar':[probe]},report,now)
            reviews = probe['research_score_checks']
        if raw.get('state') in {'normal','recovered'}:
            daily['live_research_score_checks'] = reviews
    if not by_report:
        return
    # Fetch only the frozen daily projection for the selected IDs (at most two
    # per visible day). No complete report, historical snapshot or model is read.
    marks = ','.join('?' for _ in by_report)
    rows = conn.execute(f'''SELECT r.run_id,r.finished_at,r.snapshot_sha256,
                json_extract(r.payload,'$.daily_health') AS frozen
            FROM quality_reports r JOIN runs w ON w.id=r.run_id
            WHERE r.run_id IN ({marks}) AND w.mode='quality_'||r.mode AND w.status='complete'
              AND w.revision=r.snapshot_sha256 AND w.finished_at=r.finished_at AND w.target=r.target
              AND json_extract(r.payload,'$.run_id')=r.run_id
              AND json_extract(r.payload,'$.snapshot_sha256')=r.snapshot_sha256
              AND json_extract(r.payload,'$.started_at')=w.started_at''',
            tuple(by_report))
    gap_recoveries = None
    for r in rows:
        frozen = json.loads(r['frozen'] or '{}')
        if (not frozen.get('cells') or frozen.get('run_id') != r['run_id']
                or frozen.get('checked_at') != r['finished_at'] or not r['snapshot_sha256']
                or frozen.get('snapshot_sha256') != r['snapshot_sha256']):
            continue
        frozen['calendar'] = by_report.pop(r['run_id'])
        frozen['preserve_legacy_columns'] = archived
        report = {'run_id': r['run_id'], 'finished_at': r['finished_at'], 'snapshot_sha256': r['snapshot_sha256']}
        frozen['tracking_page_checks'] = tracking_page_checks(conn,frozen,report)
        if gap_recoveries is None and any(c['rule'] == 'resume_verification'
                for issue in frozen.get('incidents', []) for c in issue.get('checks', [])):
            from .inspection_recovery import verified_gap_recoveries
            gap_recoveries = verified_gap_recoveries(conn, now)
        apply_report_cells(conn, frozen, report, historical=True, gap_recoveries=gap_recoveries, as_of=now)
    for unverified in by_report.values():
        for row in unverified:
            for cell in row['cells'].values():
                if cell['state'] == 'normal':
                    cell.update(state='abnormal', label='异常', reason='对应交易日的巡检与运行凭据未能核对。')


def _waiting_for_source_window(item, day, as_of):
    from .refresh_policy import due_at
    contract = DATASETS.get(item['key'])
    if (not contract or item.get('state') != 'waiting_window' or item.get('target') != day
            or as_of is None or not item.get('planned_at') or item.get('run_id')):
        return False
    calendar = contract.get('calendar')
    expected = due_at(day, contract['market'], native_source=calendar == 'US_FED', source_calendar=calendar)
    try:
        planned = datetime.fromisoformat(item['planned_at'])
    except (TypeError, ValueError):
        return False
    if item['key'] == 'DFII10':
        from .treasury_real_yield import real_yield_due
        return planned in (expected, real_yield_due(day)) and as_of < planned
    if item['key'] == 'TIINGO_USDCNY_DAILY':
        from .tiingo_fx import first_check
        return planned == first_check(day) and as_of < planned
    return expected is not None and planned == expected and as_of < planned


def _display_window_proof(cell, active, supporting, day, market, as_of):
    """Leave the acquisition history intact. Qualify only a report-bound display limitation."""
    if cell.get('state') not in {'normal', 'partial', 'waiting', 'recovered'}:
        return {}
    if not active or any(c.get('rule') != 'observation_window' or c.get('status') != 'limit'
                         or c.get('impact') != '展示/统计' or c.get('evaluated_in_run') is not True
                         or not isinstance(c.get('actual'), dict) or c['actual'].get('status') != 'incomplete_history'
                         or 'value' not in c['actual'] or c['actual']['value'] is not None
                         or not c['actual'].get('missing_dates') for c in active):
        return {}
    passed = [c for c in supporting if c.get('status') == 'pass' and c.get('evaluated_in_run') is True]
    scores = {a for c in passed if c.get('rule') == 'current_score' and c.get('target') == day
              and isinstance(c.get('actual'), dict) and c['actual'].get('date') == day for a in c.get('assets', ())}
    raw = {c['dataset']: c['target'] for c in passed if c.get('rule') == 'raw_catchup'
           and isinstance(c.get('actual'), str) and c['actual'] == c.get('target') == c.get('expected')}
    proof = {}
    for c in active:
        key = c['dataset']
        assets = DATASETS.get(key, {}).get('assets') or []
        if not assets or not scores.issuperset(assets) or raw.get(key) != c.get('target'):
            return {}
        proof[key] = {'observation_date': raw[key], 'score_date': day, 'assets': assets}
    components = cell.get('components', [])
    if not proof.keys() <= {c['key'] for c in components}:
        return {}
    for item in components:
        if item['state'] in {'updated', 'publication_wait', 'recovered'}:
            continue
        key = item['key']
        if item['state'] == 'waiting_window':
            if not _waiting_for_source_window(item, day, as_of):
                return {}
            if key not in proof:
                continue
        # Cross-market dates can differ. Keep the missing same-day acquisition record visible.
        if (item['state'] not in {'no_record', 'waiting_window'} or key not in proof or DATASETS[key]['market'] == market
                or raw[key] >= day):
            return {}
    return proof


def _name(key):
    names = {'brkb_pb': 'BRK-B PB', 'ndx_pb': '纳斯达克 PB', 'ndx_pe': '纳斯达克 PE · TTM',
             'score:QQQM': 'QQQM 量化评分', 'QQQM': 'QQQM 量化评分'}
    return names.get(key) or (key[6:] + ' 行情' if key.startswith('price:') else
                             DATASETS.get(key, {}).get('label') or key)


def _date(day):
    return day[5:].replace('-', '/') if isinstance(day, str) and len(day) == 10 else '未取得'


def _reason(checks):
    windows = [c for c in checks if c.get('rule') == 'observation_window']
    reasons = []
    if windows:
        from .quality_dimensions import window_endpoint_roles, window_gap_kind
        unknown = [c for c in windows if window_gap_kind(c) == 'unverified']
        if unknown:
            reasons.append('美元指数收盘口径待核实。')
            windows = [c for c in windows if c not in unknown]
            checks = [c for c in checks if c not in unknown]
        endpoints = [c for c in windows if window_endpoint_roles(c)]
        for c in endpoints:
            periods = c['field'].split(':')[-1]
            missing = '、'.join(('期初' if role == 'start' else '期末') + ' ' + _date(day)
                               for day, role in window_endpoint_roles(c).items())
            reasons.append(f'{periods} 期变化缺少{missing}的观察值，无法计算。')
        windows = [c for c in windows if c not in endpoints]
        checks = [c for c in checks if c not in endpoints]
        dates = sorted({d for c in windows for d in
                        c.get('window_missing_dates', (c.get('actual') or {}).get('missing_dates', []))})
        periods = sorted({int(c['field'].split(':')[1]) for c in windows
                          if c.get('field', '').startswith('change:') and c['field'].split(':')[1].isdigit()})
        if dates and periods:
            missing = '、'.join(_date(d) for d in dates[:3]) + ('等' if len(dates) > 3 else '')
            reasons.append(f'缺少 {missing} 观察，' + '、'.join(f'{n} 期' for n in periods) + '变化无法计算。')
            checks = [c for c in checks if c.get('rule') != 'observation_window']
    for c in checks:
        actual = c.get('actual') or {}
        text = actual.get('reason') if isinstance(actual, dict) else None
        if c.get('rule') == 'source_reread' and c.get('status') == 'unknown' and not text:
            failure = (c.get('evidence') or {}).get('failure') or {}
            if failure.get('classification') == 'source_cooldown':
                source = 'Yahoo' if (c.get('source') in {'yfinance', 'yahoo-chart'}
                                     or failure.get('error_type') == 'YahooDeferred') else '数据源'
                text = f'{source} 访问受限，本轮暂停重试，历史数据还没核对。'
            elif c.get('evaluated_in_run') is False:
                text = '本轮没有重新核对这项历史数据，仍沿用上次检查结果。'
            else:
                text = '本轮未能完成历史数据比对，尚不能确认与来源是否一致。'
        text = text or {'source_reread': '已保存的历史数据与来源不一致，需查看差异', 'score_quality_v2': '量化评分历史质量证据待核验',
                        'current_score': '当期量化评分未通过检查', 'append_only': '原始记录保护检查未通过'}.get(c.get('rule'))
        text = text or f"{c.get('field', '数据')}未通过检查"
        if text not in reasons:
            reasons.append(str(text)[:180])
    return '；'.join(reasons[:2])


def render_details(cell):
    """Only expanded content changes; labels and calendar decisions are untouched."""
    def e(value):
        return escape(str(value), quote=True)
    components = cell.get('components', [])
    by_key = {c['key']: c for c in components}
    problems = []
    excluded = set()
    for issue in cell.get('detail_issues', []):
        key = issue['dataset']
        checks = issue['checks']
        is_score = any(c.get('rule', '').startswith('score_quality_') for c in checks)
        component_key = 'score:' + key if is_score else key
        item = by_key.get(component_key, {})
        excluded.add(component_key)
        pending_only = all(c.get('status') == 'unknown' for c in checks)
        meta = (('量化评分已更新至 ' if is_score else '原值已取得至 ') + _date(item['actual_date'])) if item.get('actual_date') else ''
        if issue.get('checked_at'):
            stamp = beijing_time(issue['checked_at'], markup=False).replace('（北京时间）', '').strip()
            if stamp[:4].isdigit():
                stamp = stamp[5:]
            meta += (' · ' if meta else '') + '依据 ' + stamp + ' 检查'
        if issue.get('pending'):
            meta += '，待复核'
        reason = _reason(checks)
        receipt = cell.get('late_publications', {}).get(key)
        if receipt:
            reason = (f'当时检查仅取得较早一期。{beijing_time(receipt["received_at"], markup=False)} '
                      f'已补齐 {_date(item["target"])} 的原值 {receipt["value"]:.8g}。')
            meta = f'原检查 {beijing_time(issue["checked_at"], markup=False)} · 正式发布 {receipt["publication_id"]}'
        elif cell.get('historical_finding'):
            meta = '当时检查记录' + (' · ' + meta if meta else '')
        if all(c.get('rule') == 'source_reread' for c in checks) and pending_only:
            available = item.get('raw_current') is True and item.get('state') == 'updated'
            usage = '当前数据可用' if available else '当前数据是否可用尚未确认'
            reason = usage + '；影响：尚不能确认已保存的历史数据与来源一致。' + reason
        elif any(c.get('rule', '').startswith('score_quality_') for c in checks):
            current = any(isinstance(c.get('actual'), dict) and c['actual'].get('current_score_status') == 'current'
                          for c in checks)
            reason = ('当前量化评分可用' if current else '当前量化评分是否可用尚未确认') + '；' + reason
        elif any(c.get('rule') == 'observation_window' for c in checks):
            reason = ('当前原值可用；' if item.get('actual_date') else '') + reason
            proof = cell.get('display_window_proof', {}).get(key)
            if proof:
                names = '、'.join(a.get('display_name', a['symbol']) for a in ASSETS if a['symbol'] in proof['assets'])
                reason += f'已核验 {_date(proof["observation_date"])} 来源原值。{names}的 {_date(proof["score_date"])} 量化评分可用。'
                if item.get('state') == 'no_record':
                    reason += f'日历未记录 {_date(proof["score_date"])} 对这项指标的单独采集。'
                elif item.get('state') == 'waiting_window' and item.get('planned_at'):
                    reason += f'该日原值预计 {beijing_time(item["planned_at"], markup=False)} 起采集。'
            if restored := cell.get('restored_quote_windows'):
                values = '、'.join(f'{period} 期 {v["value"]:+.4f} 点' for period, v in restored['windows'].items())
                received = beijing_time(restored['received_at'], markup=False)
                verified = beijing_time(restored['reviewed_at'], markup=False)
                reason = (f'原检查未能计算这两项点差。{received} 收到原件 #{restored["publication_id"]}，'
                          f'{verified} 按实际报价日历复原，{values}。')
        problems.append((key, reason, meta, pending_only))
    for item in components:
        if item['key'] in excluded or item['state'] not in {'failed', 'no_record', 'source_pending'}:
            continue
        if item['state'] == 'no_record' and item.get('first_batch_until'):
            continue
        excluded.add(item['key'])
        reason = (item.get('reason') or '采集失败，未取得有效数据') if item['state'] == 'failed' else (
            '没有该日独立采集记录' if item['state'] == 'no_record' else '来源观察尚未追上目标日期')
        problems.append((item['key'], reason, '', item['state'] != 'failed'))
    highlighted = ''
    if review := cell.get('reviewed_recheck'):
        original = beijing_time(review['original_checked_at'], markup=False)
        later = beijing_time(review['rechecked_at'], markup=False)
        highlighted = (f'<p>{e(review["explanation"])}</p>'
                       f'<small>原检查通过于 {e(original)}，后续复查于 {e(later)}。</small>')
    for key, reason, meta, pending in problems:
        css = 'daily-detail-problem' + (' daily-detail-pending' if pending or review else '')
        if key in cell.get('late_publications', {}) or key == cell.get('restored_quote_windows', {}).get('dataset'):
            css = 'daily-detail-recovery'
        highlighted += f'<div class="{css}"><strong>{e(_name(key))}</strong><p>{e(reason)}</p>'
        highlighted += (f'<small>{e(meta)}</small>' if meta else '') + '</div>'
    for window in cell.get('registered_display_windows', []):
        dates = '、'.join(_date(day) for day in window['registered_dates'])
        periods = window['field'].split(':')[1]
        highlighted += f'<p>{e(_name(window["dataset"]))} {e(dates)} 的来源缺行已登记，{e(periods)} 期变化留空。</p>'
    for window in cell.get('available_display_windows', []):
        dates = '、'.join(_date(day) for day in window['missing_dates'])
        periods = window['field'].split(':')[-1]
        highlighted += (f'<p>{e(_name(window["dataset"]))} {e(periods)} 期变化按 '
                        f'{e(_date(window["start_date"]))} 与 {e(_date(window["end_date"]))} 两端原值计算。'
                        f'区间内 {e(dates)} 缺少来源观察。</p>')
    for stamp in sorted({r['checked_at'] for r in cell.get('verified_inspection_recoveries', [])}):
        highlighted += f'<p>当时的后台中断已于 {e(beijing_time(stamp, markup=False))} 核实恢复。</p>'
    for item in components:
        recovery = item.get('recovery')
        if not recovery:
            continue
        excluded.add(item['key'])
        from .issue_explanations import source_name
        name = source_name(item['source'])
        failed_at = beijing_time(recovery['failed_at'], markup=False)
        acquired_at = beijing_time(item['completed_at'], markup=False)
        reason = recovery.get('reason') or '该项采集失败'
        highlighted += (f'<div class="daily-detail-recovery"><strong>{e(_name(item["key"]))} · 已补齐</strong>'
                        f'<p>{e(item["target"])} 的原值 {e(format(recovery["value"], ".8g"))}，来自{e(name)}。</p>'
                        f'<small>{e(failed_at)} 采集失败（{e(reason)}）。'
                        f'{e(acquired_at)} 已补齐，正式发布 {e(recovery["publication_id"])}。</small></div>')
    rest = [c for c in components if c['key'] not in excluded]
    rows = ''
    for item in rest:
        status = {'updated': '已取得', 'publication_wait': '按发布节奏', 'not_started': '当时尚未接入',
                  'waiting_window': '未到更新窗口'}.get(item['state'], '待核验')
        if item['state'] == 'no_record' and item.get('first_batch_until'):
            status = '等待首批采集'
        text = (_date(item['actual_date']) + ' · ' if item.get('actual_date') else '') + status
        rows += f'<li><strong>{e(_name(item["key"]))}</strong><span>{e(text)}</span></li>'
    if rows:
        label = ('其他 ' if problems else '') + str(len(rest)) + ' 项采集记录'
        highlighted += f'<details class="daily-detail-others"><summary>{label}</summary><ul>{rows}</ul></details>'
    return highlighted or '<p>该市场休市或日历未公布。</p>'
