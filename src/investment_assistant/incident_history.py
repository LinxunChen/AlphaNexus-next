"""Read normalized, receipt-bound source incidents without changing scoring dependencies."""
import json
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from .incident_facts import authorization_refused
from .pipeline import digest
from .web_read_cache import snapshot_projection


def read_authorization_issues(conn, now):
    """Only receipts for the registered quote-only grant can request this action.

    A locally accepted PB publication also checks the provider's percentile, which
    may be absent even after OAuth works again. Each affected field closes separately.
    """
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='dashboard_publications'").fetchone():
        return []
    fields = [r[1] for r in conn.execute('PRAGMA table_info(dashboard_runs)')]
    if 'attempt_log' not in fields:
        return []
    cutoff = conn.execute("""SELECT max(stamp) FROM (
        SELECT max(r.finished_at) stamp FROM dashboard_runs d JOIN runs r ON r.id=d.run_id
        WHERE d.key='brkb_pb' AND r.finished_at<=?
        UNION ALL SELECT max(published_at) FROM dashboard_publications WHERE key='brkb_pb' AND published_at<=?)""",
                          (now.isoformat(),now.isoformat())).fetchone()[0]
    return _authorization_state(conn,cutoff,include_inputs=False) if cutoff else []


def _published_quote_dates(conn, cutoff, run_id=None):
    restriction = " AND run_id=?" if run_id is not None else ""
    args = (cutoff, run_id) if run_id is not None else (cutoff,)
    proof = conn.execute("""SELECT json_extract(payload,'$.source') source,
        json_extract(payload,'$.observations[#-1].date') pb_date,
        json_extract(payload,'$.observations[#-1].value') pb,
        json_extract(payload,'$.provider_percentiles."10".date') percentile_date,
        json_extract(payload,'$.provider_percentiles."10".value') percentile
        FROM dashboard_publications WHERE key='brkb_pb' AND published_at<=?""" +
        restriction + " ORDER BY id DESC LIMIT 1", args).fetchone()
    if not proof or proof['source'] != 'futu' or not proof['pb_date'] or proof['pb'] is None:
        return {}
    dates = {'brkb_pb:value': proof['pb_date']}
    if proof['percentile_date'] == proof['pb_date'] and proof['percentile'] is not None:
        dates['brkb_pb:percentile_10y'] = proof['pb_date']
    return dates


@snapshot_projection
def _authorization_state(conn, cutoff, *, include_inputs=False):
    # Process receipt time, including late verification for an older target.
    rows = conn.execute("""SELECT r.id,r.target,r.finished_at,r.status,
        CASE WHEN r.status IN ('failed','interrupted') THEN json_extract(d.attempt_log,'$[#-1].source_failure') END failure
        FROM dashboard_runs d JOIN runs r ON r.id=d.run_id
        WHERE d.key='brkb_pb' AND r.finished_at<=? ORDER BY r.finished_at,d.rowid""", (cutoff,))
    outstanding: dict = {}
    first = last = None
    auth_open = False
    own: list[dict] = []
    for row in rows:
        if row['status'] in {'failed','interrupted'}:
            failure = json.loads(row['failure']) if row['failure'] else None
            if not authorization_refused(failure):
                continue
            if not auth_open:
                first = dict(row)
                own = []
            auth_open = True
            last = dict(row)
            for field in ['brkb_pb:value','brkb_pb:percentile_10y']:
                outstanding[field] = max(outstanding.get(field, ''), row['target'])
            own.append({'at': row['finished_at'], 'state':'active', 'run_id':row['id'], 'target':row['target'],
                        'dataset':'brkb_pb', 'field':'collection', 'message':'富途拒绝刷新行情授权',
                        'source_failure':failure})
        elif outstanding and row['status'] == 'complete':
            verified = _published_quote_dates(conn, cutoff, row['id'])
            if not verified:
                continue
            auth_open = False
            outstanding = {k:target for k,target in outstanding.items() if verified.get(k,'') < target}
            if not outstanding:
                own = []
    if not outstanding:
        return []
    assert first is not None and last is not None
    # A failed revision check still blocks the next fetch. It cannot invalidate
    # already published fields for the same target.
    published = _published_quote_dates(conn, cutoff) if auth_open else {}
    retained = {key: published[key] for key, day in outstanding.items() if published.get(key, '') >= day}
    open_fields = sorted(outstanding.keys() - retained.keys())
    return [{'id': digest(['futu_quote_authorization', first['id']]), 'source':'futu', 'type':'authorization',
             'datasets':['brkb_pb'], 'dataset':'brkb_pb', 'assets':['BRK-B'], 'status':'active',
             'title':'富途行情需重新授权' if auth_open else '富途行情仍有数据未更新',
             'first_seen': first['finished_at'], 'last_seen': last['finished_at'], 'events': own,
             'open_dashboard_fields':open_fields, 'retained_dashboard_fields':retained,
             'user_action_id':'futu_authorize' if auth_open else None,
             'action_generation':first['id']}]


def overview_sources(conn, now, recent, *, include_timeline=True):
    """Include dashboard publications even between two completed inspection runs."""
    from bisect import bisect_right
    from datetime import datetime

    from .source_issues import _event_dates, _source_history
    actions = read_authorization_issues(conn, now)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if {'dashboard_runs', 'dashboard_publications'} <= tables:
        stamp = conn.execute("""SELECT max(stamp) FROM (
            SELECT max(r.finished_at) stamp FROM dashboard_runs d JOIN runs r ON r.id=d.run_id WHERE r.finished_at<=?
            UNION ALL SELECT max(published_at) FROM dashboard_publications WHERE published_at<=?)""",
                             (now.isoformat(),now.isoformat())).fetchone()[0]
        dates = _event_dates(conn, include_inputs=False)
        pos = bisect_right(dates, now)
        if stamp and (pos == 0 or datetime.fromisoformat(stamp) > dates[pos-1]):
            recent = _source_history(conn,datetime.fromisoformat(stamp), complete_history=pos == len(dates),
                                     include_inputs=False, summary=not include_timeline)
    return [*recent, *actions]


def current_score_issues(primary, now, models, incidents, recent, report_id, *, calendar_rows=(), clocks=None, ai_reader=None):
    """Check due expectations even when the last inspection never ran."""
    from .market_clock import timing
    from .market_notifications import score_deadline
    from .notification_evidence import MARKETS, _mark_publisher_wait, _score_at, append_score_issue
    from .notification_store import model_routes
    from .storage import connection
    routes = model_routes(primary)
    affected = {s for issue in [*recent,*incidents] if issue.get('status') != 'recovered' for s in issue.get('assets', [])}
    for market in ('CN','US'):
        try:
            clock = clocks.get(market, {}) if clocks is not None else timing(now, market)
        except ValueError:
            continue
        target = clock.get('expected_session')
        if not target:
            continue
        project_ai_input_issues(primary, market, target, now, incidents, calendar_rows=calendar_rows, ai_reader=ai_reader)
        registered = {s:m for s,m in models.items() if MARKETS.get(s) == market and m.get('version')}
        if not registered:
            continue
        due = now >= score_deadline(market, target)
        candidates = {s for s,m in registered.items() if m.get('record_date') != target or
                      (m.get('admission') or {}).get('record_id') != m.get('record_id')}
        scores = [_score_at(routes[s], s, market, target, now,include_change=False)
                  for s in registered if due and candidates or s in candidates or s in affected]
        if report_id and any(item.get('missing_inputs') for item in scores):
            with connection(primary,readonly=True) as conn:
                _mark_publisher_wait(conn,scores,report_id,now)
        for score in scores:
            model = models[score['symbol']]
            model['session_status'] = {'target':target,'status':score['status']}
            if score['status'] == 'current':
                model['verified_score'] = {key:score[key] for key in ('date','score','record_id','model_version')}
            elif due or score.get('failure_evidence'):
                append_score_issue(incidents,score,target,due=due)


def project_ai_input_issues(primary, market, target, now, incidents, *, calendar_rows=(), ai_reader=None):
    """Project original decisions into their session, and today's source permission into current issues."""
    days = {row['date']:row for row in calendar_rows}
    if market == 'CN' and days:
        for day, receipt in _gold_brief_gaps(primary, days, now).items():
            days[day]['gold_brief_gap'] = receipt
    blocks: list[dict] = []
    reported = {c['target'] for i in incidents for c in i.get('checks', ())
                if c.get('rule') == 'ai_factor_input' and c.get('target')}
    requested = {target, *days, *reported}
    append_ai_input_issues(primary, market, sorted(requested), now, blocks, include_latest=True)
    latest = {}
    for issue in blocks:
        check = issue['checks'][0]
        if 'closed_at' not in check['actual']:
            if check['target'] == target:
                incidents.append(issue)
            continue
        if check['target'] in days:
            day = days[check['target']]
            check['actual']['in_daily_history'] = True
            entry = dict(symbol=issue['assets'][0], cutoff=check['actual']['closed_at'],
                         detail=check['actual']['detail'], receipt=check['actual']['receipt'])
            frozen = check['actual'].get('treasury_original')
            if entry['symbol'] == '518850' and frozen:
                from .treasury_real_yield import real_yield_target
                cutoff = datetime.fromisoformat(entry['cutoff'])
                source = _visible_treasury_rate(primary, cutoff)
                if (source and source['date'] == real_yield_target(cutoff)
                        and all(source[k] == frozen[k] for k in ('date','revision','official','received'))):
                    entry['detail'] = '美国10年期实际利率已收到，当时尚未获准用于AI评分。'
            if entry['symbol'] == 'BRK-B' and (check['actual'].get('pb_failure') or {}).get('reason') == '收盘价除以富途每股净资产与三位小数 PB 不符':
                if proof := recovered_ai_block(primary, check['target'], target, now, ai_reader=ai_reader):
                    from .incident_facts import date_label
                    entry['detail'] = ('当日程序按四舍五入比对市净率，与富途原件的三位小数处理方式不一致，AI评分暂停。'
                                       + date_label(proof['restored']) + '起恢复出分。')
            if entry not in day.setdefault('ai_input_blocks', []):
                day['ai_input_blocks'].append(entry)
            if entry['symbol'] == 'BRK-B':
                _separate_legacy_ai_score(day, check)
        latest[issue['assets'][0]] = issue
        # The same frozen record may also be mentioned by a daily/deep check.
        # Keep it available to the presentation policy for an exact evidence match.
        if check['target'] in requested:
            incidents.append(issue)
    for issue in latest.values():
        check = issue['checks'][0]
        gap = _current_ai_gap(issue['assets'][0], check['actual'], now)
        actual = check['actual']
        other_missing = sorted(set(actual['missing_required']) - set(actual.get('unqualified', ())))
        if check['target'] == target and other_missing and not gap:
            from .score_gap_evidence import ai_ready_after_cutoff
            if ai_ready_after_cutoff(primary,issue['assets'][0],target,datetime.fromisoformat(actual['closed_at']),now):
                continue
        if check['target'] == target and other_missing:
            gap = dict(gap or {'fields':[[field] for field in other_missing]}, review_problem={
                'reason':'required_inputs', 'day':check['target'], 'fields':other_missing, 'detail':actual.get('detail')})
        elif (issue['assets'] == ['518850'] and gap and gap.get('registered_holiday_review')
                and not gap.get('last_grant_end') and check['actual'].get('missing_required') == ['DFII10.value']):
            issue_at = _gold_review_problem(primary, now, blocks, check, gap['registered_holiday_review'])
            if issue_at:
                gap['review_problem'] = issue_at
            else:
                gap = None
        if gap:
            check['actual']['current_gap'] = gap
            if issue not in incidents:
                incidents.append(issue)


def _gold_brief_gaps(primary, days, now):
    """Read the accepted brief even if a later delivery settled the mutable gap ledger."""
    import sqlite3

    from .ai_observation_store import _stamp
    from .notification_store import state
    slots = ','.join('?' for _ in days)
    try:
        with state(primary, readonly=True) as conn:
            rows = conn.execute(f"""SELECT b.session,m.id,json_extract(m.receipt,'$.checked_at') accepted
                FROM batches b JOIN messages m ON b.day=m.day
                WHERE b.market='CN' AND b.phase='sent' AND b.session IN ({slots}) AND m.status='accepted'
                AND json_extract(m.receipt,'$.checked_at')<=? AND coalesce(json_extract(m.payload,'$.kind'),'daily')='daily'
                AND EXISTS (SELECT 1 FROM json_each(m.payload,'$.batches') item,
                            json_each(item.value,'$.evidence.ai_scores') ai
                    WHERE json_extract(item.value,'$.id')=b.id AND json_extract(item.value,'$.market')='CN'
                    AND json_extract(item.value,'$.session')=b.session AND json_extract(ai.value,'$.symbol')='518850'
                    AND json_extract(ai.value,'$.status')='missing')""", (*days, _stamp(now))).fetchall()
        return {r['session']:dict(message_id=r['id'], accepted_at=r['accepted']) for r in rows}
    except (OSError, ValueError, sqlite3.Error):
        return {}


def _separate_legacy_ai_score(day, cutoff_check):
    """Old reports assigned this independent AI refusal to the QQQM original."""
    from .daily_health import brk_ai_input_check
    cell = day.get('cells', {}).get('score', {})
    if cell.get('state') != 'abnormal':
        return
    original = cell.get('components', [])
    if (len(original) != 1 or original[0].get('key') != 'score:QQQM'
            or original[0].get('state') not in {'updated', 'recovered'} or not original[0].get('raw_current')
            or original[0].get('actual_date') != day['date'] or original[0].get('record_kind') != 'original'
            or not original[0].get('record_id') or not original[0].get('run_id')):
        return
    issues = cell.get('detail_issues') or []
    witness = cutoff_check['actual']
    reason = witness.get('pb_failure', {}).get('reason')
    if not reason or len(issues) != 1 or issues[0].get('pending') or not issues[0].get('checks'):
        return
    if any(not brk_ai_input_check(c) or c.get('target') != day['date'] or c.get('status') != 'action'
           or c.get('evaluated_in_run') is not True or c.get('field') not in witness['missing_required']
           or not isinstance(c.get('actual'), dict) or c['actual'].get('session') != day['date']
           or c['actual'].get('status') != 'blocked' or c['actual'].get('reason') != reason
           for c in issues[0]['checks']):
        return
    recovered = original[0]['state'] == 'recovered'
    cell.update(state='recovered' if recovered else 'normal', label='已补齐' if recovered else '正常',
                detail_issues=[], reason='已核对 QQQM 当日量化原分。伯克希尔的 AI 输入另见当日冻结回执。')


def _a500_review_fields(group, now):
    """Only suppress re-fetch for a bound PB failure with an outstanding qualification review."""
    from .factor_catalog import DIRECTORY, _release, eligible_fields
    from .history_dispositions import score_block_review
    from .notification_evidence import quant_input_failure_reason
    from .scoring_input_guard import active
    admission = group.get('admission') or {}
    symbol, version = group.get('score_symbol'), admission.get('model_version')
    target = admission.get('target')
    if (symbol != '159361' or version != 'A500-PB-CYCLE-OBS-v1' or group.get('role') != 'score_context'
            or group.get('assets') != [symbol] or group.get('status') == 'recovered' or not active(now)
            or admission.get('status') != 'blocked' or not admission.get('id') or not target):
        return []
    reasons = admission.get('reasons') or []
    if not reasons or any(r.get('rule') != 'required_inputs' or (r.get('source_failure') or {}).get('retryable')
            or not quant_input_failure_reason(symbol, version, (r.get('source_failure') or {}).get('classification'),
                                              r.get('reason')) for r in reasons):
        return []
    # This legacy adapter used the same message for a missing overlap and an
    # out-of-tolerance revision. Follow-up reviewed this specific frozen decision
    # (data/local-artifacts/a500-pb-revision-followup-20261209/REPORT.md).
    if any((r.get('source_failure') or {}).get('classification') == 'unclassified' for r in reasons):
        if not score_block_review(admission, now, evidence_only=True):
            return []
    if any(set(m.get('repair_keys', [])) - {'model:159361'} for m in group.get('members', ())):
        return []
    for c in group.get('checks', ()):
        actual = c.get('actual') or {}
        if c.get('target') != target or c.get('status') != 'action' or not isinstance(actual, dict):
            return []
        if c.get('rule') == 'current_score' and actual.get('reason') in {r.get('reason') for r in reasons}:
            continue
        if (c.get('rule') == 'research_observation_integrity' and actual.get('model_version') == version
                and actual.get('historical_missing_dates') == [] and actual.get('preconditions') ==
                {'identity':True, 'current_score':False, 'current_history':False, 'valid_history':True}):
            continue
        return []
    if not any(c.get('rule') == 'current_score' for c in group.get('checks', ())):
        return []
    try:
        plan = json.loads((DIRECTORY/'a500-pb-qualification-preregistration-20261209.json').read_bytes())
        if (plan['asset'] != symbol or plan['use'] != '量化评分' or datetime.fromisoformat(plan['registered_at']) > now
                or not _release(now)):
            return []
        rules = [v['rule'] for v in plan['candidates'].values() if v['rule']['model'] == version
                 and v['rule']['asset'] == symbol and v['rule']['use'] == '量化评分']
        if {r['field'] for r in rules} != {'market800_pb','pb_cycle'}:
            return []
        checked = datetime.fromisoformat(admission['checked_at'])
        if checked > now:
            return []
        allowed = eligible_fields(checked, symbol, '量化评分')
        return sorted(r['field'] for r in rules if not any(
            all(q.get(k) == r[k] for k in ('field','source','source_version')) and
            q.get('model') in (None, version) and q.get('definition_id') in (None, r['definition_id']) for q in allowed))
    except (OSError, KeyError, TypeError, ValueError):
        return []


def _reviewed_score_member(primary, group, now):
    """When a new session starts, yesterday's reviewed checks can be grouped separately."""
    import sqlite3

    from .a500_pb_cycle_model import VERSION
    from .history_dispositions import score_block_review
    from .notification_store import model_routes
    from .score_admission import read_admission
    from .storage import connection

    checks = group.get('checks', [])
    if (not primary or group.get('grouping', {}).get('basis') != 'individual_evidence'
            or group.get('assets') != ['159361'] or group.get('status') != 'active' or len(checks) != 1
            or any(group.get(k) for k in ('admission', 'attempts', 'source_notice', 'verified_scores','user_action_id',
                'history_pending','history_open_revision','new_evidence','current_impact','program_review_pending',
                'inspection_pending_assets','open_dashboard_fields'))):
        return None
    check, = checks
    if check.get('rule') not in {'current_score','research_observation_integrity'} or not check.get('target'):
        return None
    try:
        with connection(model_routes(Path(primary))['159361'], readonly=True) as conn:
            admission = read_admission(conn, check['target'], VERSION, now=now)
        review = score_block_review(admission, now)
        if not review and admission and admission.get('snapshot_id'):
            from .a500_late_review import late_score_review
            late=late_score_review(Path(primary),admission,now)
            if late and _late_score_members([check],admission,late):
                return dict(id=admission['id'],symbol='159361',day=admission['target'],
                            summary=late['summary'],next_review=late['next_review'])
    except (KeyError, ValueError, OSError, sqlite3.Error):
        return None
    signature = digest({k:v for k,v in check.items() if k != 'checked_at'})
    if review and review['check_hashes'].get(check.get('key')) == signature:
        return {k:review[k] for k in ('id','symbol','day','summary','next_review')}
    return None


def ai_history_reader(primary, now):
    """One page, one ledger and one as-of instant. Each session is verified once."""
    from .ai_score_brief import read_ai_scores

    @lru_cache(maxsize=32)
    def read(session):
        return read_ai_scores(primary, 'US', session, ['BRK-B'], now, include_previous=False)['BRK-B']

    return read


def recovered_ai_block(primary, day, target, now, *, expected=None, ai_reader=None):
    """A newer original closes an old zero-call block. A wrong issued score stays actionable."""
    from .market_clock import calendar
    if not day or day >= target:
        return None
    read = ai_reader or ai_history_reader(primary, now)
    past = read(day)
    expected = expected or dict(field='brkb_pb.value', status='blocked', reason='收盘价除以富途每股净资产与三位小数 PB 不符')
    if (past['status'] != 'blocked' or past.get('record_id') or past.get('factor_input') != expected):
        return None
    version = past.get("expected_model_version")
    current = read(target)
    if (not version or current["status"] != "current" or not current.get("record_id")
            or (current.get("factor_input") or {}).get("status") not in ("used", "omitted")):
        return None
    try:
        sessions = calendar("US").sessions_in_range(day, target)[1:]
    except ValueError:
        return None
    for session in sessions:
        date = session.date().isoformat()
        item = current if date == target else read(date)
        if (item.get("status") == "current" and item.get("record_id")
                and item.get("model_version") == version
                and (item.get("factor_input") or {}).get("status") in ("used", "omitted")):
            return dict(day=day, target=target, restored=date, record_id=item["record_id"],
                        score=item["score"], model_version=version, reason=expected["reason"])
    return None


def _attach_ai_recovery(primary, group, now, ai_reader):
    checks = group.get('checks') or []
    if (not primary or group.get('assets') != ['BRK-B'] or not checks or group.get('current_impact')
            or group.get('new_evidence') or group.get('attempts') or group.get('user_action_id')):
        return
    day = checks[0].get('target')
    expected = None
    for check in checks:
        actual = check.get('actual') or {}
        if (check.get('rule') != 'ai_factor_input' or check.get('dataset') != 'BRK-B:ai'
                or check.get('target') != day or actual.get('session') != day or actual.get('record_id')
                or actual.get('status') != 'blocked' or not actual.get('reason')):
            return
        member = dict(field=check.get('field'), status='blocked', reason=actual['reason'])
        if expected is not None and member != expected:
            return
        expected = member
    from .market_clock import timing
    try:
        target = timing(now, 'US')['expected_session']
    except ValueError:
        return
    if proof := recovered_ai_block(primary, day, target, now, expected=expected, ai_reader=ai_reader):
        group['ai_recovery'] = proof


def attach_reviewed_score_blocks(groups, now, *, primary=None, ai_reader=None):
    """A reviewed missed score remains in the archive. New errors and dates reopen normally."""
    from .history_dispositions import reviewed_group_gap, score_block_review, score_block_scope
    for group in groups:
        _attach_ai_recovery(primary, group, now, ai_reader)
        if _superseded_score_gap(primary, group, now):
            group['status']='recovered'
            group['blocking']=[]
            continue
        if past := reviewed_group_gap(primary, group, now) or _reviewed_score_member(primary, group, now):
            group['score_block_review'] = dict(past, scope_sha256=score_block_scope(group))
            continue
        checks = group.get('checks', [])
        if primary and group.get('assets') == ['159361'] and len(checks) == 1:
            check = checks[0]
            target = check.get('target')
            if (check.get('key') == digest(['159361','current_score','live_score_attempt'])
                    and check.get('dataset') == '159361:model' and check.get('status') == 'action'
                    and check.get('source') == 'A500-PB-CYCLE-OBS-v1必需输入与计算'
                    and check.get('actual', {}).get('result_status') == 'missing'
                    and check.get('evidence') == {'kind':'expected_score', 'target':target}):
                from .a500_forward_review import planned
                if planned(Path(primary), target):
                    group['missing_scheduled_score'] = target
        if (group.get('role') != 'score_context' or group.get('status') != 'active'
                or group.get('grouping', {}).get('basis') != 'score_consequence'
                or any(group.get(k) for k in ('attempts', 'source_notice', 'verified_scores', 'user_action_id',
                       'history_pending', 'history_open_revision', 'new_evidence', 'current_impact',
                       'program_review_pending', 'inspection_pending_assets', 'open_dashboard_fields'))):
            continue
        admission = group.get('admission') or {}
        symbol = group.get('score_symbol')
        if symbol != '159361' or group.get('blocking') != [symbol]:
            continue
        if (primary and admission.get('snapshot_id') and group.get('assets')==[symbol]
                and len(admission.get('reasons', ()))==1 and admission['reasons'][0].get('rule')=='required_inputs'
                and any(c.get('rule')=='current_score' for c in checks)
                and all(c.get('rule') in {'current_score','research_observation_integrity'} for c in checks)
                and all(set(m.get('repair_keys', ())) <= {'model:159361'} for m in group.get('members', ()))):
            from .a500_late_review import late_score_review
            late=late_score_review(Path(primary),admission,now)
            if late and _late_score_members(checks,admission,late):
                group['score_block_review']=dict(id=admission['id'],symbol=symbol,day=admission['target'],
                    candidate=late,scope_sha256=score_block_scope(group),summary=late['summary'],next_review=late['next_review'])
                continue
        fields = _a500_review_fields(group, now)
        if not fields:
            reasons = [r.get('reason') for r in admission.get('reasons', ()) if r.get('rule') == 'required_inputs']
            if (primary and len(reasons) == 1 and isinstance(reasons[0], str) and '；拒收回执 ' in reasons[0]
                    and all(c.get('target') == admission.get('target') and c.get('rule') in
                            ('current_score','research_observation_integrity') for c in checks)):
                from .a500_forward_review import rejected_score_input
                if rejection := rejected_score_input(Path(primary), admission, now):
                    group['score_source_rejection'] = rejection
                    impact = rejection.get('impact')
                    if (impact and not impact['overdue'] and group.get('assets') == [symbol]
                            and any(c.get('rule') == 'current_score' for c in checks)
                            and all(set(m.get('repair_keys', ())) <= {'model:159361'} for m in group.get('members', ()))
                            and all(_reviewed_rejection_check(c, admission, impact) for c in checks)):
                        group['score_block_review'] = dict(id=impact['impact_sha256'],symbol=symbol,
                            day=admission['target'],summary=rejection['summary'],next_review=impact['deadline'],
                            scope_sha256=score_block_scope(group))
            elif (primary and group.get('assets') == [symbol] and admission.get('snapshot_id')
                    and len(admission.get('reasons', ())) == 1 and reasons ==
                       ['当期暂停出分：评分输入用途资格未通过：market800_pb、pb_cycle']
                    and any(c.get('rule') == 'current_score' for c in checks)
                    and all(c.get('rule') in {'current_score','research_observation_integrity'} for c in checks)
                    and all(set(m.get('repair_keys', ())) <= {'model:159361'} for m in group.get('members', ()))):
                from .a500_forward_review import scheduled_candidate
                candidate=scheduled_candidate(Path(primary),admission,now)
                if candidate and candidate.get('reviewed_attempts') and candidate.get('definition_id') and candidate.get('last_original'):
                    evidence=dict(definition_id=candidate['definition_id'],last_original=candidate['last_original'],
                                  attempts=candidate['reviewed_attempts'])
                    if all(_reviewed_rejection_check(c,admission,evidence) for c in checks):
                        group['score_block_review']=dict(id=admission['id'],symbol=symbol,day=admission['target'],
                            candidate=candidate,scope_sha256=score_block_scope(group),
                            summary='两版市净率都已核对。后续更新按时收到了数据，五年历史也能复算。'
                                    '这项数据仍在验证，A500 当天的研究用量化评分暂停。')
            continue
        review = score_block_review(admission, now)
        if review:
            signatures = {check['key']:digest({k:v for k,v in check.items() if k != 'checked_at'}) for check in checks}
            if len(signatures) == len(checks) and signatures == review['check_hashes'] and fields == review['fields']:
                group['score_block_review'] = {k:review[k] for k in ('id','symbol','day','summary','next_review')}
        elif (primary and admission.get('snapshot_id') and fields == ['market800_pb','pb_cycle']
              and not (admission.get('input_qualification') or {}).get('receipt_error')):
            from .a500_forward_review import cutoff_capture, planned
            if not planned(Path(primary), admission['target']):
                continue
            candidate = cutoff_capture(Path(primary), admission, now)
            if candidate and candidate['arrivals']:
                group['cutoff_receipts'] = candidate
            else:
                group['unverified_scheduled_inputs'] = True
        if review := group.get('score_block_review'):
            review['scope_sha256'] = score_block_scope(group)


def _superseded_score_gap(primary, group, now):
    """Close only an earlier missed original. Keep independent source and integrity findings open."""
    import sqlite3

    from .notification_store import model_routes
    from .score_admission import read_admission
    from .storage import connection

    assets = group.get('assets', [])
    if len(assets) != 1 or not primary:
        return False
    symbol = assets[0]
    new = group.get('verified_scores', {}).get(symbol) or {}
    version = new.get('model_version') or (group.get('admission') or {}).get('model_version')
    checks = group.get('checks') or []
    if (not new.get('record_id') or not version or not checks
            or group.get('kind') in {'compatibility', 'protection', 'history'}
            or any(group.get(k) for k in ('new_evidence','current_impact','history_open_revision','history_pending',
                                          'source_notice','user_action_id','attempts','open_dashboard_fields'))):
        return False
    targets = {c.get('target') for c in checks}
    if len(targets) != 1:
        return False
    target = targets.pop()
    if not target or target >= new['date']:
        return False
    for c in checks:
        actual, evidence = c.get('actual') or {}, c.get('evidence') or {}
        if c.get('new_evidence') or c.get('current_impact'):
            return False
        if symbol == 'QQQM' and c.get('rule') == 'current_score' and c.get('dataset') == symbol:
            if (c.get('field') != 'score' or evidence.get('model_version') != version
                    or evidence.get('score_status') not in {'missing','blocked','stale'}):
                return False
            continue
        if not isinstance(actual, dict):
            return False
        if c.get('rule') == 'publication_admission':
            if (symbol != 'QQQM' or c.get('dataset') != 'model' or actual.get('target') != target
                    or actual.get('model_version') != version or actual.get('status') != 'blocked'
                    or actual.get('record_id')):
                return False
        elif c.get('rule') == 'score_quality_v2':
            if (c.get('dataset') != symbol or (actual.get('quality') or {}).get('status') != 'passed'
                    or actual.get('version_binding') is not True or actual.get('current_coverage') is not False
                    or actual.get('history_status') != 'available'):
                return False
        elif c.get('rule') == 'research_observation_integrity':
            if (c.get('dataset') != symbol or actual.get('model_version') != version
                    or actual.get('preconditions') != dict(identity=True, valid_history=True,
                                                            current_score=False, current_history=False)):
                return False
        elif (c.get('rule') != 'current_score' or c.get('dataset') != symbol + ':model'
              or c.get('field') != 'score' or evidence.get('model_version', version) != version
              or evidence.get('kind') not in (None, 'score_attempt', 'expected_score')):
            return False
    try:
        with connection(model_routes(Path(primary))[symbol], readonly=True) as conn:
            prior = read_admission(conn, target, version, now=now) or {}
            later = read_admission(conn, new['date'], version, now=now) or {}
            if conn.execute("SELECT 1 FROM score_records WHERE symbol=? AND date=? AND record_kind='original' "
                            "AND julianday(observed_at)<=julianday(?)",(symbol,target,now.isoformat())).fetchone():
                return False
        return (prior.get('model_version') == version == later.get('model_version')
                and prior.get('status') == 'blocked' and not prior.get('record_id')
                and later.get('status') == 'passed' and later.get('record_id') == new['record_id'])
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error):
        return False


def _late_score_members(checks, admission, late):
    attempts=dict(late['reviewed_attempts'])
    attempts[admission['reasons'][0]['reason']]=late['late_attempts']
    evidence=dict(definition_id=late['definition_id'],last_original=late['last_original'],attempts=attempts)
    return all(_reviewed_rejection_check(c,admission,evidence) for c in checks)


def _reviewed_rejection_check(check, admission, impact):
    if (check.get('target') != admission['target'] or check.get('status') != 'action'
            or check.get('new_evidence') or check.get('current_impact')):
        return False
    actual=check.get('actual') or {}
    if check.get('rule') == 'research_observation_integrity':
        return (_scheduled_check_matches(check,{'day':admission['target'],'definition_id':impact['definition_id']})
                and actual.get('model_version') == admission['model_version']
                and actual.get('end') == impact['last_original'] and actual.get('historical_missing_dates') == []
                and actual.get('preconditions') ==
                    {'identity':True,'current_score':False,'current_history':False,'valid_history':True})
    attempt=impact['attempts'].get(actual.get('reason'))
    if not attempt or check.get('rule') != 'current_score':
        return False
    if not check.get('evidence') and actual.get('date') != impact['last_original']:
        return False
    candidates=attempt if isinstance(attempt,list) else [attempt]
    return any(_scheduled_check_matches(check,{'day':admission['target'],'attempt_id':a['id'],
                                                'finished_at':a['at']}) for a in candidates)


def _scheduled_check_matches(check, candidate):
    if (check.get('target') != candidate['day'] or check.get('status') != 'action'
            or check.get('current_impact') or check.get('new_evidence')):
        return False
    actual = check.get('actual') or {}
    if check.get('rule') == 'research_observation_integrity':
        return (check.get('dataset') == '159361' and check.get('field') == 'research_observation'
                and actual.get('model_definition_id') == candidate['definition_id']
                and actual.get('stage') == 'research_observation_unqualified'
                and actual.get('score_qualification') == 'not_granted' and not check.get('evidence'))
    if (check.get('rule') != 'current_score' or check.get('field') != 'score'
            or check.get('dataset') != '159361:model' or check.get('source') != 'A500-PB-CYCLE-OBS-v1必需输入与计算'):
        return False
    evidence = check.get('evidence')
    if not evidence:
        return check.get('evaluated_in_run') is True and set(actual) == {'date','reason'}
    return (evidence.get('kind') == 'score_attempt' and evidence.get('id') == candidate['attempt_id']
            and evidence.get('attempted_at') == candidate['finished_at'] and evidence.get('target') == candidate['day']
            and evidence.get('model_version') == 'A500-PB-CYCLE-OBS-v1' and not evidence.get('classification')
            and actual.get('result_status') in ('blocked','missing') and not actual.get('classification'))


def _visible_treasury_rate(primary, now):
    import sqlite3
    from contextlib import closing

    from . import factor_catalog
    from .display_source_admission import TREASURY
    from .factor_catalog_values import _bindings, _open, _publication
    try:
        with closing(_open(primary)) as conn:
            raw, info = _publication(conn, '518850', 'DFII10', now, _bindings(factor_catalog._release(now)))
        point = raw['observations'][-1]
        official = raw['source_available_at']
        if (raw['source'] != 'us-treasury' or raw['source_version'] != 'daily-par-real-yield-10y-v1'
                or info['evidence']['binding'] != TREASURY or raw['unit'] != 'percent'
                or point['date'] != raw['treasury_receipt']['effective_date']
                or raw.get('published_at') != info['published_at']
                or not datetime.fromisoformat(official) <= datetime.fromisoformat(raw['collected_at'])
                       <= datetime.fromisoformat(info['published_at']) <= now):
            return None
        return {'date':point['date'], 'percent':point['value'], 'received':raw['collected_at'],
                'publication_id':info['evidence']['publication_id'], 'source':info['source'],
                'revision':info['revision'], 'official':official}
    except (OSError, sqlite3.Error, KeyError, IndexError, TypeError, ValueError):
        return None


def _gold_review_days(now):
    from zoneinfo import ZoneInfo

    from .market_clock import sessions
    from .market_notifications import score_deadline
    from .scoring_input_guard import EFFECTIVE_FROM
    from .source_calendars import _federal_holidays

    first = EFFECTIVE_FROM.date().isoformat()
    last = now.astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
    days = sessions(first, last, 'CN') if first <= last else []
    if not days:
        return []
    closed = days if score_deadline('CN', days[-1]) <= now else days[:-1]
    holidays = _federal_holidays(first, last)
    # A Friday closure tests both the holiday itself and Monday's carried observation.
    most_recent = next((i for i in reversed(range(len(closed))) if closed[i] in holidays), None)
    checkpoints = closed[most_recent:most_recent + 2] if most_recent is not None else []
    return list(dict.fromkeys([*checkpoints, *closed[-1:]]))


def _gold_review_problem(primary, now, blocks, latest, required_contract):
    from .ai_observation_store import pending_gold_rate_check
    from .market_notifications import score_deadline
    from .notification_evidence import ATTEMPT_GRACE
    from .treasury_real_yield import real_yield_target

    try:
        closed = _gold_review_days(now)
    except (KeyError, ValueError, TypeError):
        closed = []
    if not closed:
        return {'day':latest['target'], 'reason':'calendar'}
    checks = {i['checks'][0]['target']:i['checks'][0] for i in blocks if i['assets'] == ['518850']}
    closed = list(dict.fromkeys([*closed, latest['target']]))
    missing = [day for day in closed if day not in checks]
    if missing:
        # The last holiday may be older than the seven-day table. Re-read that
        # cutoff's original decision rather than assuming a later normal day fixed it.
        earlier: list = []
        append_ai_input_issues(primary, 'CN', missing, now, earlier)
        checks.update((i['checks'][0]['target'], i['checks'][0]) for i in earlier if i['assets'] == ['518850'])
    # A new US observation may arrive any time before the next mainland
    # deadline. Actual acquisition/accuracy findings have their own incidents.
    for day in closed:
        cutoff = score_deadline('CN', day)
        expected = real_yield_target(cutoff)
        source = _visible_treasury_rate(primary, cutoff)
        if not source or source['date'] != expected:
            return {'day':day, 'expected':expected, 'reason':'source', 'cutoff':cutoff.isoformat()}
        actual = checks.get(day, {}).get('actual', {})
        if not actual:
            pending = pending_gold_rate_check(primary, day, cutoff, now)
            if pending and pending['required_contract'] == required_contract:
                if now < cutoff + ATTEMPT_GRACE:
                    continue
                return {'day':day, 'expected':expected, 'reason':'decision_overdue', 'cutoff':cutoff.isoformat(),
                        'pending_receipt':pending['id']}
        frozen = actual.get('treasury_original')
        if (actual.get('missing_required') != ['DFII10.value'] or not frozen
                or any(frozen[k] != source[k] for k in ('date','revision','official','received'))):
            return {'day':day, 'expected':expected, 'reason':'freeze', 'cutoff':cutoff.isoformat()}
        if frozen['required_contract'] != required_contract:
            return {'day':day, 'reason':'contract'}
    return None


def attach_score_review_details(primary, groups, now, *, expanded, episodes=()):
    for group in groups:
        missing = _a500_review_fields(group, now)
        if missing:
            group['quant_review_fields'] = missing
            actions = [e['last_action'] for e in episodes if e['id'] in group.get('episode_ids', ())
                       and e.get('last_action') and e['last_action'].get('action') == 'repair'
                       and e['last_action'].get('finished_at') and
                       datetime.fromisoformat(e['last_action']['finished_at']) <= now]
            group['dated_repairs'] = [{k:a.get(k) for k in ('started_at','finished_at','state','outcome','requested_report_id')}
                                     for a in {a['id']:a for a in actions}.values()]
        if (not expanded or group.get('assets') != ['518850'] or len(group.get('checks', ())) != 1):
            continue
        check, = group['checks']
        actual = check.get('actual')
        if check.get('rule') != 'ai_input_qualification' or not isinstance(actual, dict):
            continue
        gap = actual.get('current_gap') or {}
        if (not actual.get('receipt') or actual.get('missing_required') != ['DFII10.value']
                or actual.get('unqualified') != ['DFII10.value'] or not gap.get('holiday_required')
                or [v[:3] for v in gap.get('fields', ())] != [['DFII10.value','us-treasury','daily-par-real-yield-10y-v1']]):
            continue
        try:
            cutoff = datetime.fromisoformat(actual['closed_at'])
            if cutoff > now or cutoff.date().isoformat() != check['target']:
                continue
            problem = gap.get('review_problem') or {}
            if problem and problem.get('reason') not in {'source','freeze','decision_overdue'}:
                continue
            if problem:
                cutoff = datetime.fromisoformat(problem['cutoff'])
        except (KeyError, TypeError, ValueError):
            continue
        group['rate_receipts'] = {'cutoff':cutoff.isoformat(), 'latest':_visible_treasury_rate(primary, now),
                                  'at_cutoff':_visible_treasury_rate(primary, cutoff)}


def _current_ai_gap(symbol, actual, now):
    """An old failed decision alone never proves a source still lacks permission."""
    from .factor_ai_shadow import _policy_at
    from .factor_catalog import eligible_fields, fingerprint
    names = actual.get('unqualified') or []
    if not names:
        return None
    try:
        policy = _policy_at(now)
        if not policy or symbol not in policy['assets']:
            raise ValueError('找不到该时刻的 AI 输入合同')
        allowed = {(r['field'], r['source'], r['source_version']): r for r in eligible_fields(now, symbol, 'AI评分')}
        missing = []
        holiday_required = False
        registered_review = False
        for rule in policy['assets'][symbol]:
            key = (rule['field'],rule['source'],rule['source_version'])
            if rule['field'] not in names or rule['role'] != 'required':
                continue
            if key not in allowed or (rule.get('qualification_id') and allowed[key]['key'] != rule['qualification_id']):
                missing.append([*key, rule.get('qualification_id') or ''])
                if (symbol == '518850' and key == ('DFII10.value','us-treasury','daily-par-real-yield-10y-v1')
                        and '含跨市场休市' in rule.get('rule', '')):
                    holiday_required = True
                    registered_review = (rule.get('rule') == _GOLD_HOLIDAY_RULE and rule.get('unit') == '%'
                                         and rule.get('window') == '同一来源修订的原值' and not rule.get('qualification_id'))
        if missing:
            return {'fields': missing, 'holiday_required': holiday_required,
                    'registered_holiday_review':fingerprint([r for r in policy['assets'][symbol] if r['role'] == 'required'])
                                    if registered_review and len(missing) == 1 else None,
                    'last_grant_end': _last_ai_grant_end(symbol, missing, now)}
    except (OSError,KeyError,TypeError,ValueError):
        return {'unverified': True, 'fields': [[field] for field in names]}


_GOLD_HOLIDAY_RULE = '优先补美国财政部新主源在境内评分截止点的正式发布、收件与冻结，含跨市场休市。未达本用途L2时该标的留空。'


def _gold_frozen_source(snapshot, proof, cutoff):
    """Bind a masked input to the cutoff's registered policy and original source metadata."""
    from .factor_ai_shadow import _policy_at
    from .factor_catalog import fingerprint
    from .scoring_input_guard import VERSION

    try:
        policy = _policy_at(cutoff)
        required_rules = [r for r in policy['assets']['518850'] if r['role'] == 'required']
        required = {r['field'] for r in required_rules}
        rule, = [r for r in policy['assets']['518850'] if r['field'] == 'DFII10.value']
        card, = [m for m in snapshot['metrics'] if m['key'] == 'DFII10']
        if (proof.get('consumer') != 'AI评分' or proof.get('version') != VERSION
                or proof.get('input_contract') != policy['version'] or proof.get('rules_sha256') != fingerprint(policy)
                or proof['missing_required'] != ['DFII10.value'] or required - set(proof['used']) != {'DFII10.value'}
                or rule.get('rule') != _GOLD_HOLIDAY_RULE or rule['source'] != card['source']
                or rule['source_version'] != card['source_version'] or rule['unit'] != card['unit']
                or (card['source'],card['source_version'],card['unit']) != ('us-treasury','daily-par-real-yield-10y-v1','%')
                or card['subject'] != 'DFII10' or card['status'] != 'missing' or card['value'] is not None
                or card['expected_quote_date'] != card['date'] or card['freshness']['lag'] != 0
                or card['freshness']['publication_state'] != 'current'):
            return None
        return {'date':card['date'], 'revision':card['revision'], 'official':card['source_available_at'],
                'received':card['collected_at'], 'required_contract':fingerprint(required_rules)}
    except (OSError, KeyError, TypeError, ValueError):
        return None


def _last_ai_grant_end(symbol, missing, now):
    """A new loss of a previously granted use can notify again, even for the same field."""
    from .factor_catalog import _part, _timestamp, eligible_fields, releases
    versions = [v for v in releases() if _timestamp(v['effective_from']) <= now]
    last = None
    for i, version in enumerate(versions):
        start = _timestamp(version['effective_from'])
        end = _timestamp(versions[i+1]['effective_from']) if i+1 < len(versions) else now
        rows = [r for r in _part(version, 'qualifications') if r['asset'] == symbol and r['use'] == 'AI评分']
        def relevant(r):
            return any([r['field'],r['source'],r['source_version']] == scope[:3]
                       and (not scope[3] or r['key'] == scope[3]) for scope in missing)
        if not any(relevant(r) for r in rows):
            continue
        # Paired and prerequisite qualifications may expire between catalog releases.
        boundaries = sorted({start, end, *(_timestamp(r[k]) for r in rows
            for k in ('valid_from','valid_until','evidence_expires_at') if r.get(k) and start < _timestamp(r[k]) < end)})
        for left, right in zip(boundaries, boundaries[1:], strict=False):
            if any(relevant(r) for r in eligible_fields(left, symbol, 'AI评分')):
                last = right.isoformat()
    return last


def append_ai_input_issues(primary, market, target, now, incidents, *, include_latest=False):
    """The AI use of an input has its own receipt, independently of a dashboard refresh."""
    import sqlite3

    from .ai_observation_store import _db, _stamp
    from .ai_score_brief import required_input_detail
    from .asset_catalog import ASSETS
    from .market_notifications import score_deadline

    symbols = {asset['symbol'] for asset in ASSETS if asset['market'] == market}
    dates = [target] if isinstance(target,str) else target
    slots = ','.join('?' for _ in dates)
    latest = """ OR j.session=(SELECT max(other.session) FROM judgments other WHERE other.symbol=j.symbol
                AND other.state='failed' AND other.attempts=0 AND other.enqueued_at<=?)""" if include_latest else ''
    try:
        with _db(primary) as conn:
            if conn is None or not conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='input_qualification_checks'").fetchone():
                return
            rows = conn.execute(f"""SELECT j.symbol,j.session,j.snapshot,j.enqueued_at,j.last_error,c.id,c.payload,
                    json_extract(CASE WHEN json_valid(j.metadata) THEN j.metadata END,'$.input_qualification') frozen
                FROM judgments j JOIN input_qualification_checks c ON c.symbol=j.symbol AND c.session=j.session
                    AND c.checked_at=j.enqueued_at WHERE (j.session IN ({slots}) {latest})
                    AND j.state='failed' AND j.attempts=0 AND j.result IS NULL AND j.generated_at IS NULL
                    AND j.enqueued_at<=? AND j.ready_at<=? ORDER BY j.session,j.symbol""",
                    (*dates, *([_stamp(now)] if include_latest else []), _stamp(now), now.timestamp())).fetchall()
    except (sqlite3.Error, ValueError, OSError):
        return
    for row in rows:
        symbol = row['symbol']
        target = row['session']
        if symbol not in symbols or not row['frozen']:
            continue
        try:
            record = json.loads(row['payload'])
            proof = record['proof']
            if (digest(record) != row['id'] or record.get('symbol') != symbol or record.get('session') != target
                    or record.get('checked_at') != row['enqueued_at'] or json.loads(row['frozen']) != proof
                    or proof.get('status') != 'blocked'):
                continue
            detail = required_input_detail(proof)
            if row['last_error'] != '评分输入用途资格未通过：' + '、'.join(proof['missing_required']):
                continue
        except (KeyError, TypeError, AttributeError, ValueError):
            continue
        source = symbol + ' AI评分输入核验'
        check = dict(key=digest([symbol, 'ai_input_qualification', target]), dataset=symbol + ':ai',
                     field='required_inputs', rule='ai_input_qualification', status='action', target=target,
                     source=source, actual=dict(receipt=row['id'], missing_required=proof['missing_required'],
                                               detail=detail), checked_at=row['enqueued_at'])
        fields = set(proof['missing_required'])
        if (symbol == 'BRK-B' and fields <= {'brkb_pb.value', 'brkb_pb.display_p5'}
                and isinstance(proof.get('evidence'), dict)):
            receipts = [proof['evidence'].get(f) or {} for f in fields]
            reasons = [proof['omitted'].get(f) for f in fields]
            if (all(isinstance(r, dict) and r == receipts[0] for r in receipts)
                    and isinstance(reasons[0], str) and all(r == reasons[0] for r in reasons)
                    and receipts[0].get('binding') == 'dashboard/brkb_pb'
                    and type(receipts[0].get('publication_id')) is int and receipts[0].get('payload_sha256')):
                check['actual']['pb_failure'] = {k: receipts[0][k] for k in ('publication_id', 'payload_sha256')}
                check['actual']['pb_failure']['reason'] = reasons[0]
        try:
            deadline = score_deadline(market,target)
            snapshot = json.loads(row['snapshot'])
            closed = (snapshot['symbol'] == symbol and snapshot['session'] == target
                      and datetime.fromisoformat(snapshot['as_of']) == datetime.fromisoformat(proof['checked_at']) == deadline
                      and deadline <= datetime.fromisoformat(row['enqueued_at']) <= now
                      and digest(snapshot) == proof['snapshot_sha256'])
        except (KeyError,TypeError,ValueError):
            closed = False
        if closed:
            actual = check['actual']
            actual['closed_at'] = deadline.isoformat()
            actual['unqualified'] = sorted(f for f in fields if proof['omitted'].get(f) == '该用途与来源版本尚无 L2 资格')
            if symbol == '518850' and actual['unqualified'] == ['DFII10.value']:
                actual['treasury_original'] = _gold_frozen_source(snapshot, proof, deadline)
            if actual.get('pb_failure', {}).get('reason') == '收盘价除以富途每股净资产与三位小数 PB 不符':
                actual['detail'] = '富途收盘市净率未通过当时的精度核验，五年分位也未采用。'
        incidents.append(dict(id=row['id'], source=source, category='data', assets=[symbol],
                              datasets=[check['dataset']], checks=[check], repair_keys=[], summary=detail))


@lru_cache(maxsize=8)
def _report_pb(path, sha, file_identity):
    """Keep only the binding from the immutable report, never the decoded price histories."""
    from .quality_snapshot_archive import read_snapshot
    run = read_snapshot(path, sha, include_history=False)
    pb = run['datasets']['brkb_pb']
    receipt = pb['source_admission']
    if pb['source'] != 'futu' or receipt['binding'] != 'dashboard/brkb_pb':
        return None
    failures = {(c['key'], c['target'], c['field'], c['actual'].get('reason')) for c in run['checks']
                if c['dataset'] == 'brkb_pb' and c['rule'] == 'numeric_verification' and c['status'] == 'action'
                and isinstance(c.get('actual'), dict) and c.get('evaluated_in_run', True)}
    return pb['target'], pb['run_id'], pb['revision'], receipt['payload_sha256'], failures


def merge_brk_input_issue(conn, report_id, groups):
    """Combine only the cutoff's failed AI job and a display check of its exact PB publication."""
    ai = next((g for g in groups if g['datasets'] == ['BRK-B:ai'] and any(
        c.get('rule') == 'ai_input_qualification' and c.get('actual', {}).get('pb_failure') for c in g['checks'])), None)
    display = next((g for g in groups if g['datasets'] == ['brkb_pb'] and g['source'] == 'futu' and g['checks']
                    and g['status'] != 'recovered' and all(c.get('rule') == 'numeric_verification'
                    and c.get('field') in {'value','provider_percentile:10'} and c.get('status') == 'action'
                    for c in g['checks'])), None)
    if not ai or not display or not report_id:
        return
    refusal = next(c for c in ai['checks'] if c.get('rule') == 'ai_input_qualification')
    if refusal['actual'].get('closed_at'):
        return
    witness = refusal['actual']['pb_failure']
    reason, target = witness['reason'], refusal['target']
    if any(c is not refusal and not (
            c.get('rule') == 'ai_factor_input' and c.get('target') == target
            and c.get('field') in {'brkb_pb.value', 'brkb_pb.display_p5'}
            and isinstance(c.get('actual'), dict) and c['actual'].get('status') == 'blocked'
            and c['actual'].get('reason') == reason) for c in ai['checks']):
        return
    if (not reason or not any(c['field'] == 'value' for c in display['checks'])
            or any(c.get('target') != target or not isinstance(c.get('actual'), dict)
                   or c['actual'].get('reason') != reason for c in display['checks'])):
        return
    row = conn.execute("""SELECT snapshot_sha256,json_extract(payload,'$.snapshot_path') FROM quality_reports
                          WHERE run_id=?""", (report_id,)).fetchone()
    if not row:
        return
    try:
        path = Path(row[1])
        if path.is_symlink() or path.name != report_id + '.json.gz':
            return
        stat = path.stat()
        archived = _report_pb(path, row[0], (stat.st_dev,stat.st_ino,stat.st_mtime_ns,stat.st_ctime_ns,stat.st_size))
        if not archived:
            return
        day, run_id, revision, sha, failed = archived
        bound = {(c['key'], target, c['field'], reason) for c in display['checks']}
        if day != target or witness['payload_sha256'] != sha or not bound <= failed:
            return
    except (OSError, EOFError, KeyError, ValueError, TypeError):
        return
    publication = conn.execute("SELECT run_id,revision FROM dashboard_publications WHERE key='brkb_pb' AND id=?",
                               (witness['publication_id'],)).fetchone()
    if not publication or tuple(publication) != (run_id, revision):
        return
    for field in ('checks', 'members', 'thresholds'):
        display[field].extend(ai[field])
    display['datasets'] = sorted(set(display['datasets'] + ai['datasets']))
    display['grouping'] = dict(basis='shared_pb_publication', publication_id=witness['publication_id'],
                               payload_sha256=sha, inspection_snapshot_sha256=row[0], version=1)
    groups.remove(ai)


def attach_published_quotes(conn,now,groups):
    """A failed QQQM re-fetch does not damage a verified close and matching score."""
    for group in groups:
        if (not group.get('history_pending') or group.get('datasets') != ['price:QQQM']
                or group['kind'] != 'collection'):
            continue
        score = group.get('verified_scores',{}).get('QQQM')
        targets = group.get('pending_targets',[])
        if not score or targets != [score['date']]:
            continue
        row = conn.execute("""SELECT json_extract(payload,'$.rows[#-1].date'),
            json_extract(payload,'$.rows[#-1].adj_close'),json_extract(payload,'$.revision_assessment.blocked')
            FROM publications WHERE published_at<=? ORDER BY published_at DESC,id DESC LIMIT 1""",
                           (now.isoformat(),)).fetchone()
        if row and row[0] == score['date'] and isinstance(row[1],(int,float)) and row[1] > 0 and not row[2]:
            group['history_pending'] = False


def apply_source_notices(groups, notices):
    """Retire only superseded display-freshness facts; keep the original checks in diagnostics."""
    from .alert_policy import decorate
    current = {k:n for n in notices if n['stage']!='observed' for k in n['datasets']}
    covered=set(current)
    superseded_rules = {'raw_catchup','display_eligibility','freshness','source_reread'}
    result = []
    for group in groups:
        datasets = set(group.get('datasets', []))
        stale = all(c.get('rule') in superseded_rules and
                    not (isinstance(c.get('actual'),dict) and c['actual'].get('changed_dates'))
                    for c in group.get('checks',[]))
        same_source = datasets and datasets <= covered and all(group.get('source')==current[k]['source'] for k in datasets)
        current_scope = same_source and all(
            not c.get('target') or c['target']<=current[c['dataset']]['required_targets'][c['dataset']]
            for c in group.get('checks',[]) if c.get('dataset') in datasets)
        if (current_scope and stale
                and group.get('kind') in {'freshness','collection','quality','inspection'}
                and not group.get('blocking') and not group.get('user_action_id')):
            continue
        result.append(group)
    for n in notices:
        if n['stage']=='recovered':
            continue
        identity=digest(['source-notice',n['source'],n['scope'],n['generation']])
        result.extend(decorate([{
            'id':identity,'stable_id':identity,'kind':'collection','source':n['source'],'source_notice':n,
            'status':'active','title':n['title'],'cause':n['title'],'priority':1,'next_step':n['action'],
            'assets':n['assets'],'datasets':n['datasets'],'grouping':{'basis':'source_notice','interface':n['scope']},
            'blocking':[],'checks':[],'members':[],'attempts':[],'dependencies':[],'thresholds':[],
            'timeline':[dict(e,message={'observed':'请求被拒，供应商未说明是否到期','action':'来源拒绝访问，已核实需处理权限','brief':'超过允许延迟，复查仍缺数据',
                'persistent':'连续两个到期日复查仍缺数据','partial':'部分指标已核对原值和分位',
                'recovered':'全部指标已核对原值和分位'}[e['stage']]) for e in n['transitions']],
            'first_seen':n['first_seen'],'last_seen':n['last_seen'],
        }]))
    return result
