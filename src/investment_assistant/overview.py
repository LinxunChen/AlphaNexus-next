"""Small read-only daily view; full evidence is fetched by explicit disclosure."""
from datetime import datetime
from pathlib import Path

from .asset_catalog import ASSETS
from .daily_health import read_daily_health
from .market_clock import timing
from .quality_store import input_fingerprint, read_quality
from .runtime import read_runtime
from .source_issues import read_source_issues
from .storage import assert_symbol, connection


def reconcile_reviewed_status(daily):
    """Update the live badge only when every current finding has a dated disposition."""
    from .alert_policy import policy_for
    groups = daily.get('issue_groups', [])
    report_id = daily.get('run_id')
    state, inspection = daily.get('status'), daily.get('inspection', {}).get('daily')
    if (not report_id or daily.get('data_status') != 'issues' or daily.get('verification_pending')
            or (state, inspection) not in {('issues', 'complete'), ('unchecked', 'running'), ('unchecked', 'pending')}):
        return

    rows = {r['date']: r for r in daily.get('calendar', ())}
    fields = ('key', 'dataset', 'field', 'rule', 'target', 'status')

    def identity(check):
        return tuple(check.get(k) for k in fields)

    from .history_dispositions import score_block_scope
    reviewed_receipts = set()
    for group in groups:
        review = group.get('score_block_review') or {}
        admission = group.get('admission') or {}
        if (group.get('evidence_report_id') == report_id and review.get('id') and review.get('day')
                and admission.get('id') and review.get('scope_sha256') == score_block_scope(group)):
            reviewed_receipts.add((review['id'], admission['id'], review['day']))

    def receipt_matches(review):
        return ('score_block_review_id' not in review or
                (review['score_block_review_id'], review.get('latest_admission_id'), review['target']) in reviewed_receipts)

    accounted = {identity(c) for row in rows.values() for review in row.get('research_score_checks', ())
                 if review['report_id'] == report_id and review['target'] == row['date'] and receipt_matches(review)
                 for c in review['checks']}
    for review in daily.get('live_research_score_checks', ()):
        if (review['report_id'] == report_id and review['target'] == daily.get('targets', {}).get('CN')
                and receipt_matches(review)):
            accounted.update(identity(c) for c in review['checks'])
    for group in groups:
        if policy_for(group)['delivery'] != 'silent':
            return
        if group.get('evidence_report_id') == report_id:
            accounted.update(identity(c) for c in group.get('incident', {}).get('dated_input_checks', ()))
            wait = group.get('index_close_wait')
            if wait and wait.get('scope_sha256') == score_block_scope(group):
                row = rows.get(wait.get('target'), {})
                for finding in row.get('research_score_findings', ()):
                    if (finding.get('kind') == 'dividend' and finding.get('report_id') == report_id
                            and finding.get('publication_wait') == wait):
                        accounted.update(identity(c) for c in finding['checks'])
    current = [i for i in daily.get('incidents', ()) if i.get('scope') == 'today']
    if (not current or not accounted or any(i.get('category') != 'data' or not i.get('checks')
            or any(c.get('evaluated_in_run') is not True or not all(identity(c))
                   or identity(c) not in accounted for c in i['checks'])
            for i in current)):
        return

    # Also require a complete calendar for both target sessions. A separate
    # missing quote or unverified update must survive review of a score.
    from .daily_health import COLUMNS
    cells = daily.get('cells', {})
    if set(cells) != set(COLUMNS):
        return
    for col, cell in cells.items():
        market = 'CN' if col.startswith('cn_') else 'US'
        target = daily.get('targets', {}).get(market)
        calendar_state = rows.get(target, {}).get('cells', {}).get(col, {}).get('state')
        if (not target or cell.get('date') != target or cell.get('state') not in {'normal','waiting','recovered','abnormal'}
                or calendar_state not in {'normal', 'waiting', 'recovered'}):
            return
    daily['inspected_data_status'] = daily['data_status']
    daily['data_status'] = 'normal'
    if state == 'unchecked':
        # The previous report has been accounted for. The new inspection
        # keeps its own pending state and cannot inherit a passing badge.
        return
    daily['status'] = 'normal'
    for col, cell in cells.items():
        if cell['state'] == 'abnormal':
            cell['inspected_state'], cell['state'] = cell['state'], rows[cell['date']]['cells'][col]['state']
    for market in daily.get('markets', ()):
        if market.get('checked_session') == market['target']:
            market['completed_session'] = market['target']


def read_report_overview(path: Path, now: datetime, run_id: str) -> dict | None:
    """Build the selected report's calendar through its own completion time."""
    from .daily_details import attach_calendar_reports
    from .issue_explanations import read_groups
    from .update_history import read_update_calendar

    with connection(path, readonly=True) as conn:
        quality = read_quality(conn, now, run_id=run_id, at_report_time=True)
        report = quality.get('latest')
        if not report:
            return None
        finished = datetime.fromisoformat(report['finished_at'])
        frozen = report.get('daily_health')
        if frozen:
            daily = {**frozen, 'calendar': read_update_calendar(conn, finished)}
            attach_calendar_reports(conn, daily, report, finished, archived=True)
            daily['markets'] = [
                {'market': market, 'target': target,
                 'checked_session': target if report.get('execution_status') == 'complete' else None,
                 'note': '历史检查结论'}
                for market, target in frozen['targets'].items()
            ]
        else:
            daily = {'status': 'unchecked', 'reason': '该历史报告尚无日常汇总。'}
        recent = read_source_issues(conn, finished)
    if frozen:
        daily['issue_groups'] = read_groups(path, finished, daily, recent, archived=True)
    runtime: dict = next((c['actual'] for c in report.get('checks', [])
                    if c['dataset'] == 'runtime' and c['rule'] == 'heartbeat' and isinstance(c.get('actual'), dict)), {})
    return {'read_at': now.isoformat(), 'assets': list(ASSETS), 'data_overview': {
        'selected_report': True, 'quality': quality, 'runtime': runtime, 'daily_health': daily,
        'recent_source_issues': recent}}


def read_overview(path: Path, now: datetime, *, include_timeline=True, report_id=None) -> dict:
    if now.tzinfo is None:
        raise ValueError('as_of must be timezone aware')
    clocks = {}
    for market in ('US', 'CN'):
        try:
            clocks[market] = timing(now, market)
        except ValueError as exc:
            clocks[market] = {'market': market, 'status': 'unavailable', 'reason': str(exc)}
        clocks[market]['read_at'] = now.isoformat()
    with connection(path, readonly=True) as conn:
        assert_symbol(conn, 'QQQM')
        quality = read_quality(conn, now, run_id=report_id, summary=True)
        runtime = read_runtime(conn, now, include_payloads=False)
        daily = read_daily_health(conn, now, clocks, input_fingerprint(conn), quality, runtime)
        recent = read_source_issues(conn, now, include_events=include_timeline)
    from .observation_models import registered_symbols
    from .x0599_runtime import read_observation
    symbols=sorted(set(registered_symbols(path))|{"563020"})
    markets = {asset["symbol"]: asset["market"] for asset in ASSETS}
    observations = []
    for symbol in symbols:
        clock = clocks[markets[symbol]]
        if clock.get("status") == "unavailable":
            observations.append(dict(symbol=symbol, status="issues", checks=[], reason=clock["reason"]))
        else:
            observations.append(read_observation(path, now, include_tracking=False, symbol=symbol))
    from .issue_explanations import read_groups
    daily['issue_groups'] = read_groups(path, now, daily, recent, include_timeline=include_timeline, clocks=clocks)
    from .history_dispositions import attach_dated_score_gaps
    attach_dated_score_gaps(path, daily.get('calendar', []), now)
    reconcile_reviewed_status(daily)
    if not include_timeline:
        from urllib.parse import urlencode
        for group in daily['issue_groups']:
            group['details_url'] = '/issue-details?' + urlencode({
                'group': group['id'], 'run_id': group.get('evidence_report_id') or daily.get('run_id') or '',
                'at': now.isoformat()})
        # The summary keeps the factual lifecycle; raw events remain available
        # through the existing full projection and report-bound disclosure.
        recent = [{**issue, 'events': [], 'events_deferred': True} for issue in recent]
    return {'read_at': now.isoformat(), 'assets': list(ASSETS), 'data_overview': {
        'model_monitors': [o for o in observations if o['status'] != 'not_started'],
        'summary': True, 'quality': quality, 'runtime': runtime, 'daily_health': daily,
        'recent_source_issues': recent, 'issue_groups': daily['issue_groups'],
        'update_calendar': daily['calendar'], 'timing': clocks}}
