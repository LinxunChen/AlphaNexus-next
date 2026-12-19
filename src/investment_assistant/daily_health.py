"""Report-bound daily product health. Full audit limitations remain independently queryable."""

import json
import math
from datetime import datetime, timedelta
from typing import Any

from .asset_catalog import ASSETS, DATASETS
from .pipeline import digest
from .quality_dimensions import (
    accepted_check,
    checked_dxy_quote_days,
    inactive_check,
    incorporated_revision,
    unavailable_window,
    window_endpoint_roles,
    window_gap_dates,
    window_gap_kind,
)
from .source_release import release_deadline
from .update_history import read_update_calendar

VERSION = 'daily-health-v2'
COLUMNS = ('cn_price', 'cn_indicators', 'us_price', 'us_indicators', 'score')
SYMBOL_MARKET = {a['symbol']: a['market'] for a in ASSETS}
CURRENT_UNKNOWN = {'evaluation', 'read', 'snapshot_recompute', 'lag_carry', 'heartbeat', 'source_reread', 'identity', 'presence',
                   'raw_catchup', 'display_eligibility', 'score_quality_v2', 'ai_factor_input'}


def brk_ai_input_check(check):
    """Identify this monitor by its audit contract, including the field-specific key."""
    field = check.get('field')
    reported = (field in {'brkb_pb.value', 'brkb_pb.display_p5', 'brkb_pb.display_p10'}
                and check.get('source') == 'BRK-B AI评分输入核验')
    unavailable = (field in {'brkb_pb', 'brkb_pb.display_p10'} and check.get('source') is None
                   and check.get('status') == 'unknown')
    return (check.get('dataset') == 'BRK-B:ai' and check.get('rule') == 'ai_factor_input'
            and (reported or unavailable)
            and check.get('key') == digest(['BRK-B:ai', field, 'ai_factor_input'])
            and check.get('impact') == 'BRK-B AI评分')


def _columns(check):
    from .calendar_reviews import a500_research_field, related_kind
    dataset = check['dataset']
    page_asset = tracking_coverage_asset(check)
    if page_asset and check.get('source')=='策略跟踪页面核验' and check.get('assets')==[page_asset]:
        return []
    if a500_research_field(check) or related_kind(check):
        return []
    if brk_ai_input_check(check) and check.get('assets') == ['BRK-B']:
        return []  # The AI incident and cutoff receipt have their own disclosure.
    if dataset == 'model' and check['rule'] == 'raw_catchup':
        return ['us_indicators']
    if dataset in {'model', 'QQQM', 'account', 'BRK-B:ai'} or dataset.startswith('tracking-metrics:'):
        return ['score']
    if dataset == 'runtime' and check['rule'] == 'resume_verification':
        if 'columns' in check:
            return check['columns']
        actual = check.get('actual') or {}
        readiness = actual.get('asset_readiness') or {}
        if (actual.get('originals_preserved') is True and actual.get('completion')
                and actual['completion'] >= (actual.get('gap') or {}).get('until', '')
                and readiness and all(s in SYMBOL_MARKET and isinstance(r.get('model'), bool)
                                      and isinstance(r.get('accounts'), bool) for s, r in readiness.items())):
            return sorted({'score' if s == 'QQQM' else SYMBOL_MARKET[s].lower() + '_indicators'
                           for s, r in readiness.items() if not r['model'] or not r['accounts']})
    if dataset == 'runtime' or dataset == 'product':
        return list(COLUMNS)
    markets = {SYMBOL_MARKET[a] for a in check.get('assets', []) if a in SYMBOL_MARKET}
    price = dataset.startswith('price:')
    return [m.lower() + ('_price' if price else '_indicators') for m in sorted(markets)]


def tracking_coverage_asset(check):
    dataset = check.get('dataset','')
    symbol = dataset.removeprefix('tracking-metrics:')
    if (dataset=='tracking-metrics:'+symbol and symbol in SYMBOL_MARKET and check.get('field')=='coverage'
            and check.get('rule')=='evaluation' and check.get('target')=='tracking-page-read'
            and check.get('key')==digest([dataset,'coverage','evaluation'])):
        return symbol
    return None


def _scope(check, targets):
    """Only a dated, confirmed historical discrepancy can be labelled historical."""
    actual = check.get('actual')
    if check['rule'] == 'ai_factor_input' and check.get('target') and check['target'] < targets['US']['expected_session']:
        return 'history'
    if check['rule'] == 'effect_evidence' and check['field'] in {'daily_originals', 'month_end_signals'}:
        return 'history'  # Missing actual observations remain immutable evidence, not a refill job.
    if check['rule'] not in {'source_reread', 'source_revision'} or not isinstance(actual, dict):
        return 'today'
    dates = actual.get('changed_dates', []) + actual.get('missing_dates', [])
    markets = {SYMBOL_MARKET[a] for a in check.get('assets', []) if a in SYMBOL_MARKET}
    threshold = min((targets[m]['expected_session'] for m in markets), default='')
    unaffected = (check.get('evidence') or {}).get('current_calculation_affected') is False
    return 'history' if unaffected and dates and threshold and all(d < threshold for d in dates) else 'today'


def _source(check):
    source = check.get('source')
    # Model and dashboard reads of a shared physical source share an incident.
    if source:
        return source
    if check['dataset'] in {'runtime', 'product'}:
        return '新版运行与检查'
    if check['dataset'] in {'model', 'QQQM', 'account'}:
        return 'QQQM计算与账户'
    return check['dataset']


def _incident(key, source, scope, category):
    return {'id': key, 'source': source, 'scope': scope, 'category': category,
            'severity': 'error' if category != 'inspection' else 'unchecked',
            'verification': 'incomplete' if category == 'inspection' else 'confirmed',
            'assets': [], 'datasets': [], 'checks': [], 'repair_keys': [], 'extent': 0,
            'summary': {'data': '数据未按合同更新或数值核验失败', 'history': '历史记录存在缺口或待核验差异',
                        'protection': '原始评分或账户保护核验失败', 'inspection': '尚未完成检查',
                        'compatibility': '公共实现变化，模型兼容性待核验'}[category],
            'handling': '保留原始记录，等待定向补取后复核' if category == 'data' else '保留证据，不自动改写历史',
            'human_action': '补取后仍未恢复时检查来源' if category == 'data' else '需要人工复核' if category in {'history', 'protection'} else '检查后台运行并重新检查'}


def _dxy_window(check):
    return (check.get('dataset') == 'DX-Y.NYB' and check.get('rule') == 'observation_window'
            and check.get('field') in {'change:5', 'change:20'})


def _verified_endpoints(check):
    """Prove present ability to calculate this period. The source may still omit internal rows."""
    if (not _dxy_window(check) or check.get('source') != 'yahoo-chart'
            or check.get('evaluated_in_run') is not True or check.get('status') not in {'pass', 'limit'}):
        return None
    actual = check.get('actual')
    if (not isinstance(actual, dict) or actual.get('method') != 'calendar_endpoints'
            or actual.get('status') != 'available' or actual.get('missing_endpoint_dates') != []):
        return None
    start, end = actual.get('start_date'), actual.get('end_date')
    missing = actual.get('missing_dates')
    periods = int(check['field'].split(':')[1])
    days = checked_dxy_quote_days(actual, check.get('target'), periods, allow_legacy=True)
    if (not days or not isinstance(missing, list) or not all(day in days[1:-1] for day in missing)
            or missing != sorted(set(missing)) or check['status'] != ('limit' if missing else 'pass')
            or actual.get('expected_observations') != len(days) or actual.get('observations') != len(days) - len(missing)):
        return None
    left, right, value = (actual.get(k) for k in ('start_value', 'end_value', 'value'))
    if left is None or right is None or value is None or not all(v is not None and type(v) in (float, int) and math.isfinite(v) for v in (left, right, value)):
        return None
    if min(left, right) <= 0 or not math.isclose(right - left, value):
        return None
    calendar = {k: actual[k] for k in ('calendar_policy', 'excluded_dates') if k in actual}
    return {k: check[k] for k in ('key', 'dataset', 'field', 'source', 'target')} | calendar | {
        'start_date': start, 'start_value': left, 'end_date': end, 'end_value': right,
        'value': value, 'missing_dates': missing, 'confirmed_dates': [d for d in days if d not in missing]}


def build_daily_health(product, report, *, primary=None):
    """Freeze the operational interpretation alongside its exact audited snapshot."""
    targets = report['targets']
    from .history_dispositions import project_report
    historical = project_report(report)
    checks = historical['checks']
    from .calendar_reviews import a500_score_checks, related_findings, research_score_finding
    score_finding = research_score_finding(report, targets['CN']['expected_session'], checks)
    findings = related_findings(primary,report,targets['CN']['expected_session'],checks,datetime.fromisoformat(report['finished_at']))
    score_review = a500_score_checks(primary, report, targets['CN']['expected_session'], checks,
                                     datetime.fromisoformat(report['finished_at'])) if primary else None
    incidents: dict[str, Any] = {}
    cell_states = {key: 'normal' for key in COLUMNS}
    cell_checks: dict[str, list[str]] = {key: [] for key in COLUMNS}
    waiting = []
    available_windows = []
    expiries = [datetime.fromisoformat(report['finished_at'])+timedelta(hours=26)]
    for check in checks:
        if inactive_check(check):
            continue
        state, rule = check['status'], check['rule']
        columns = _columns(check)
        for col in columns:
            cell_checks[col].append(check['key'])
        if state == 'wait':
            evidence = check.get('evidence') or {}
            release = evidence.get('release_evidence', evidence) if isinstance(evidence, dict) else {}
            valid_until = None
            pending = release.get('display_wait') if rule == 'source_reread' else None
            if pending:
                valid_until = datetime.fromisoformat(pending['until'])
            elif release.get('status') == 'verified':
                valid_until = release_deadline(release)
            elif (check['dataset'] == 'DFII10' and release.get('source') == 'us-treasury'
                  and release.get('status') == 'normal_publication_window' and release.get('target') == check.get('target')):
                valid_until = datetime.fromisoformat(release['valid_until'])
            if valid_until is not None:
                expiries.append(valid_until)
            waiting.append({'dataset': check['dataset'], 'field': check['field'], 'date': check.get('actual'),
                            'target': check.get('expected'), 'key': check['key'], 'columns': columns,
                            'valid_until': valid_until.isoformat() if valid_until else None,
                            'note': pending['reason'] if pending else '按来源发布节奏等待；原始数据尚未追上'})
            for col in columns:
                if cell_states[col] == 'normal':
                    cell_states[col] = 'waiting'
            continue
        current_window_failure = unavailable_window(check)
        gap_kind = window_gap_kind(check)
        if gap_kind == 'internal' and state == 'limit' and check.get('evaluated_in_run') is True:
            actual = check['actual']
            available_windows.append({'dataset': check['dataset'], 'field': check['field'], 'source': check.get('source'),
                                      'target': check['target'], 'start_date': actual.get('start_date'), 'end_date': actual.get('end_date'),
                                      'value': actual['value'], 'missing_dates': actual['missing_dates']})
        score_history_rule = rule.startswith(('score_quality_', 'score_promotion_v'))
        relevant_unknown = (current_window_failure and check['actual'].get('status') == 'unknown_calendar') or state == 'unknown' and (rule in CURRENT_UNKNOWN or score_history_rule or
            (rule == 'provenance' and check['field'] != 'source_available_at'))
        # Missing historical rows / first-publication evidence are not current update failures.
        if state != 'action' and not relevant_unknown and not current_window_failure:
            continue
        scope = _scope(check, targets)
        category = ('protection' if rule == 'append_only' else 'inspection' if relevant_unknown else
                    'history' if scope == 'history' else 'data')
        reason = (check.get('actual') or {}).get('reason', '') if isinstance(check.get('actual'), dict) else ''
        if rule == 'current_score' and reason and (
                '来源准入合同变化' in reason or '研究观察模型' in reason and any(
                    word in reason for word in ('实现变化', '定义发生变化', '证据变化', '实现核验'))):
            category = 'compatibility'
        source = _source(check)
        basis = [source, scope, category]
        if rule == 'tracking_availability':
            basis.append(check['field'])
        key = digest(basis)
        issue = incidents.setdefault(key, _incident(key, source, scope, category))
        if category == 'compatibility':
            issue.update(handling='保留原评分及日期，完成原模型与当前实现的兼容性核验',
                         human_action='核验通过后恢复；补取数据不能解除此保护')
        if relevant_unknown and rule == 'source_reread' and isinstance(check.get('actual'), dict) and check['actual'].get('reason'):
            issue.update(summary=check['actual']['reason'], handling='保留原始记录，比较基准就绪后定向复核',
                         human_action='未完成比较不等于来源读取失败')
        if relevant_unknown and rule in {'raw_catchup', 'display_eligibility'}:
            issue.update(summary='来源发布依据待复核', handling='保留原值，程序有限复核发布依据',
                         human_action='复核仍未完成时检查来源，不视为已确认数据错误')
        issue['assets'] = sorted(set(issue['assets']) | set(check.get('assets', [])))
        issue['datasets'] = sorted(set(issue['datasets']) | {check['dataset']})
        issue['checks'].append({'key': check['key'], 'dataset': check['dataset'], 'field': check['field'],
                                'rule': rule, 'status': state, 'target': check.get('target'),
                                **({'source': check['source'], 'impact': check['impact'], 'assets': check['assets']}
                                   if brk_ai_input_check(check) and check.get('assets') == ['BRK-B'] else {}),
                                **({'columns': columns} if rule == 'resume_verification' else {}),
                                **({'window_unavailable': True, 'window_missing_dates': window_gap_dates(check)}
                                   if current_window_failure else {}),
                                **({'window_gap_kind': gap_kind} if gap_kind else {}),
                                **({'window_endpoint_roles': window_endpoint_roles(check)} if gap_kind == 'endpoint' else {}),
                                **({'incorporated_revision': True} if incorporated_revision(check) else {}),
                                'evaluated_in_run': check.get('evaluated_in_run', True)})
        actual = check.get('actual')
        issue['extent'] += max(1, sum(len(actual.get(k, [])) for k in ('missing_dates', 'changed_dates')) if isinstance(actual, dict) else 1)
        if rule == 'tracking_availability':
            issue['extent'] += max(0, len(actual['cells']) - 1)
            issue.update(summary='策略跟踪页面缺少已可计算的数值', handling='核对账户、已核准补估与页面读数',
                         human_action='查看本次检查的受影响期间、费用和策略')
        if rule == 'publication_admission' and isinstance(actual, dict):
            issue['admission_id'] = actual['id']
            issue['summary'] = '当期暂停出分：必要数据质检未通过'
            issue['handling'] = '阻止采用新评分；保留上一有效评分及历史账户，复核恢复后再运行'
        dataset = check['dataset']
        if rule == 'ai_factor_input':
            issue.update(summary='BRK-B AI评分输入待核验' if relevant_unknown else 'BRK-B AI评分输入核验失败',
                         handling=reason, human_action='核对该日AI评分原件和富途原始回执')
        if score_history_rule:
            issue.update(summary='评分历史质量报告待核对' if relevant_unknown else '评分历史质量检查发现异常',
                         handling='保留原始评分与账户，复核评分历史、跳分与版本；不自动补数或调整参数',
                         human_action='核对评分质量依据后决定是否调整模型')
        if category == 'data' and dataset in {*DATASETS, 'price:QQQM'}:
            issue['repair_keys'] = sorted(set(issue['repair_keys']) | {dataset})
        if category == 'data' and dataset in {'563020:model','518850:model','BRK-B:model','159361:model','159209:model'}:
            issue['repair_keys'] = sorted(set(issue['repair_keys']) | {'model:'+dataset.split(':')[0]})
        if category == 'data' and dataset in {'model', 'QQQM'} and not score_history_rule:
            issue['repair_keys'] = sorted(set(issue['repair_keys']) | {'model:QQQM'})
        if scope == 'today':
            for col in columns:
                cell_states[col] = 'unchecked' if relevant_unknown and cell_states[col] != 'abnormal' else 'abnormal'
    if not product or not report['checks']:
        cell_states = {key: 'unchecked' for key in COLUMNS}
    # A malformed/missing projection is already an explicit product/read check.
    current = [i for i in incidents.values() if i['scope'] == 'today']
    status = ('unchecked' if not product or not report['checks'] else 'issues' if any(i['category'] != 'inspection' for i in current)
              else 'unchecked' if current else 'normal')
    runtime = product.get('data_overview', {}).get('runtime', {}) if isinstance(product, dict) else {}
    tick = runtime.get('latest') or {}
    prior_tick: dict[str, Any] = next((r for r in runtime.get('history', []) if r['id'] != tick.get('id') and r['mode'] == 'scheduled' and r.get('finished_at')), {})
    on_schedule = {}
    for col in COLUMNS:
        market = 'CN' if col.startswith('cn_') else 'US'
        due = datetime.fromisoformat(targets[market]['due_at'])
        # Reuse the runtime's existing five-minute continuity contract. This
        # proves a first eligible automatic tick, not a six-hour lateness waiver.
        on_schedule[col] = bool(report.get('scheduled') and tick.get('mode') == 'scheduled' and prior_tick
            and tick.get('target', {}).get(market) == targets[market]['expected_session']
            and prior_tick.get('target', {}).get(market, '') < targets[market]['expected_session']
            and datetime.fromisoformat(prior_tick['finished_at']) <= due <= datetime.fromisoformat(tick['started_at'])
            and datetime.fromisoformat(tick['started_at'])-datetime.fromisoformat(prior_tick['finished_at']) <= timedelta(minutes=5))
    return {'version': VERSION, 'run_id': report['run_id'], 'snapshot_sha256': report['snapshot_sha256'],
            'checked_at': report['finished_at'], 'valid_until': min(expiries).isoformat(), 'status': status,
            'execution_status': report.get('execution_status', 'complete'),
            'targets': {m: targets[m]['expected_session'] for m in ('CN', 'US')},
            'incidents': list(incidents.values()), 'waiting': waiting, 'available_display_windows': available_windows,
            'research_score_checks': [score_review] if score_review else [],
            'research_score_findings': ([score_finding] if score_finding else []) + findings,
            'verified_endpoint_windows': [proof for c in checks if (proof := _verified_endpoints(c))],
            'cells': {key: {'state': cell_states[key], 'date': targets['CN' if key.startswith('cn_') else 'US']['expected_session'],
                            'checks': cell_checks[key]} for key in COLUMNS},
            'execution': 'automatic' if report.get('scheduled') else 'manual',
            'on_schedule': on_schedule,
            'verified_keys': [c['key'] for c in checks if c.get('evaluated_in_run', True) and accepted_check(c)],
            'inactive_keys': [c['key'] for c in checks if inactive_check(c)] + historical['inactive_keys'],
            'historical_dispositions': historical['registered'],
            'note': '日常更新与完整审计分开判断；正常发布等待不代表原始数据已追上。'}


def daily_events(previous, current):
    """Stable incident identity, persistent silence, and evidence-backed recovery only."""
    old = {i['id']: i for i in previous.get('incidents', [])}
    verified = set(current.get('verified_keys', []))
    inactive = set(current.get('inactive_keys', []))
    confirmed = {c['key'] for i in current['incidents'] if i['category'] != 'inspection' for c in i['checks']}
    endpoint_proofs = {p['key']: p for p in current.get('verified_endpoint_windows', ())}
    superseded: dict[str, set] = {}
    # Never turn a failed reread or omitted field into a recovery. Retain the
    # known fault until its own fields are positively rechecked.
    for key, issue in old.items():
        existing = next((i for i in current['incidents'] if i['id'] == key), None)
        present = {c['key'] for c in existing['checks']} if existing else set()
        windows = [c for c in issue['checks'] if 'verified_endpoint_windows' in current and _dxy_window(c)]
        scoped = {c['key'] for c in windows}
        superseded[key], supplied = set(), set()
        for c in windows:
            p = endpoint_proofs.get(c['key'])
            if (not p or p['source'] != issue.get('source') or p['dataset'] != c['dataset']
                    or p['field'] != c['field'] or not c.get('target') or c['target'] > p['target']):
                continue
            missing = c.get('window_missing_dates') or []
            if missing and all(day in p['confirmed_dates'] for day in missing):
                supplied.add(c['key'])
            else:
                superseded[key].add(c['key'])
        # Generic pass/limit history cannot resolve a newer or differently sourced window.
        resolved = ((verified | confirmed) - scoped) | present | inactive | superseded[key] | supplied
        unresolved = {c['key'] for c in issue['checks']} - resolved
        if unresolved:
            retained = existing if existing else json.loads(json.dumps(issue))
            if not existing:
                retained['checks'] = [c for c in retained['checks'] if c['key'] in unresolved]
            if existing:
                retained['checks'].extend(json.loads(json.dumps(c)) for c in issue['checks'] if c['key'] in unresolved)
                retained['extent'] = max(retained['extent'], len(retained['checks']))
            retained['datasets'] = sorted({c['dataset'] for c in retained['checks']})
            affected = {a for dataset in retained['datasets'] for a in
                        DATASETS.get(dataset, {}).get('assets',
                            [dataset.split(':')[1]] if dataset.startswith('price:') else issue['assets'])}
            retained['assets'] = sorted(affected)
            retained['repair_keys'] = [k for k in retained.get('repair_keys', []) if k in retained['datasets']
                                      or k.startswith('model:') and k[6:] in affected]
            retained['extent'] = len(retained['checks'])
            retained.update(handling='本轮复核未完成，保留上次已确认问题', lifecycle='persistent', verification='incomplete')
            if issue['scope'] == 'today':
                current['status'] = 'unchecked'
                for check in retained['checks']:
                    for col in _columns(check):
                        if col in current.get('cells', {}):
                            current['cells'][col]['state'] = 'unchecked'
            if not existing:
                current['incidents'].append(retained)
            for other in current['incidents'][:]:
                if other['id'] != key and other['category'] == 'inspection':
                    other['checks'] = [c for c in other['checks'] if c['key'] not in unresolved]
                    if not other['checks']:
                        current['incidents'].remove(other)
    new = {i['id']: i for i in current['incidents']}
    events = []
    for key, issue in new.items():
        before = old.get(key)
        prior_windows = {c['key']: set(c['window_missing_dates']) for c in (before or {}).get('checks', [])
                         if c.get('window_missing_dates')}
        new_window_gap = any(set(c['window_missing_dates']) - prior_windows.get(c['key'], set())
                             for c in issue['checks'] if c.get('window_missing_dates'))
        transition = 'new' if before is None else 'worsened' if issue['extent'] > before['extent'] or (
            issue['severity'] == 'error' and before['severity'] != 'error') or (
            issue.get('verification') == 'incomplete' and before.get('verification') != 'incomplete') or (
            {c['key'] for c in issue['checks']} - {c['key'] for c in before['checks']}) or new_window_gap else 'persistent'
        issue['lifecycle'] = transition
        if transition != 'persistent':
            events.append({'transition': transition, 'incident': issue})
    for key, issue in old.items():
        if key not in new and not {c['key'] for c in issue['checks']} <= inactive | confirmed | superseded[key]:
            if superseded[key]:
                members = [c for c in issue['checks'] if c['key'] not in superseded[key]]
                issue = {**issue, 'checks': members, 'extent': len(members),
                         'datasets': sorted({c['dataset'] for c in members})}
            events.append({'transition': 'recovered', 'incident': issue})
    return events



def _open_check_items(report):
    """Name outstanding checks only when this completed report has usable results of its own."""
    frozen = report.get('daily_health') or {}
    if (report.get('execution_status') != 'complete' or not report.get('run_id')
            or frozen.get('run_id') != report['run_id'] or not frozen.get('checked_at') or frozen.get('reason')
            or not any(c.get('state') in {'normal', 'waiting', 'abnormal'} for c in frozen.get('cells', {}).values())):
        return []
    items = {}
    for issue in frozen.get('incidents', []):
        if issue.get('scope') != 'today':
            continue
        checks = issue.get('checks') or []
        if any(c.get('dataset') == 'product' and c.get('rule') in {'read', 'evaluation'} for c in checks):
            return []
        if issue.get('verification') != 'incomplete':
            continue
        if not checks or any(not c.get('key') or not c.get('dataset') or not c.get('rule') for c in checks):
            return []
        for c in checks:
            items[c['key']] = {k: c[k] for k in ('key', 'dataset', 'rule')}
    return list(items.values())


def report_validity(report, now, clocks, fingerprint=None):
    """Shared Web/Push validity; report identity alone is not current evidence."""
    frozen = report.get('daily_health') or {}
    reasons, expired = [], []
    checked = frozen.get('checked_at') or report.get('finished_at')
    if not frozen or not checked:
        reasons.append('尚无新版日常检查记录')
    elif now - datetime.fromisoformat(checked) > timedelta(hours=26):
        reasons.append('检查证据已过期')
    if frozen.get('valid_until') and now >= datetime.fromisoformat(frozen['valid_until']):
        expired = [w for w in frozen.get('waiting', [])
                   if now >= datetime.fromisoformat(w.get('valid_until') or frozen['valid_until'])]
        reasons.append('部分来源发布依据到期，等待复核' if expired else '检查证据已过期')
    if fingerprint is not None and report.get('input_fingerprint') != fingerprint:
        reasons.append('数据版本改变，等待检查')
    if any(c.get('expected_session') and frozen.get('targets', {}).get(m) != c['expected_session']
           for m, c in clocks.items()):
        reasons.append('已进入新的目标交易日，等待检查')
    if frozen.get('status') == 'unchecked' and not _open_check_items(report):
        reasons.append(frozen.get('reason') or '本期检查状态尚未确认')
    return reasons, expired


def read_daily_health(conn, now, clocks, fingerprint, quality, runtime):
    """Read-only expiry/target overlay; never recast an old snapshot as a new check."""
    report = quality.get('latest') or {}
    from .inspection_recovery import current_daily
    frozen = current_daily(conn, report, now)
    result = json.loads(json.dumps(frozen)) if frozen else {
        'version': VERSION, 'run_id': report.get('run_id'), 'checked_at': report.get('finished_at'),
        'status': 'unchecked', 'targets': {}, 'incidents': [], 'waiting': [], 'cells': {}}
    result['data_status'] = result['status']
    current_report = {**report, 'daily_health': frozen}
    reasons, expired_waits = report_validity(current_report, now, clocks, fingerprint)
    open_items = _open_check_items(current_report)
    unchecked_items = bool(open_items) and frozen.get('status') == 'unchecked'
    detail_pending = bool(reasons) or unchecked_items
    last = conn.execute("""SELECT id,CASE WHEN julianday(finished_at)>julianday(?) THEN 'running' ELSE status END status,started_at
        FROM runs WHERE mode LIKE 'quality_%' AND julianday(started_at)<=julianday(?) ORDER BY rowid DESC LIMIT 1""",
        (now.isoformat(), now.isoformat())).fetchone()
    if last and last['id'] != report.get('run_id'):
        from .inspection_progress import describe
        reasons.append((describe(conn, last, now) or '检查正在进行') if last['status'] == 'running' else '最近检查未完成')
    if frozen and runtime.get('status') in {'overdue', 'interrupted', 'unverified'}:
        reasons.append('后台运行记录超期或未完成，需核对自动更新')
    if reasons:
        result.update(status='unchecked', reason='；'.join(reasons))
    for wait in expired_waits:
        columns = wait.get('columns') or _columns({'dataset': wait['dataset'], 'rule': 'raw_catchup',
                                                  'assets': DATASETS.get(wait['dataset'], {}).get('assets', ['QQQM'])})
        for col in columns:
            if result.get('cells', {}).get(col, {}).get('state') in {'normal', 'waiting'}:
                result['cells'][col]['state'] = 'unchecked'
    if expired_waits:
        result.update(status='unchecked' if reasons or result['status'] != 'issues' else 'issues', verification_pending=True,
                      reason='；'.join([*reasons, '检查已完成；部分来源发布依据到期，等待复核']))
    result['execution_status'] = report.get('execution_status', result.get('execution_status', 'complete'))
    followup = quality.get('deep_followup') or {}
    receipts = followup.get('resolved_checks', [])
    result['inspection'] = {
        'daily': 'running' if last and last['id'] != report.get('run_id') and last['status'] == 'running'
                 else result['execution_status'] if result['execution_status'] in {'partial','failed'}
                 else 'pending' if reasons else result['execution_status'],
        'deep': quality.get('deep_status', 'not_run'),
        'deep_at': max((r['finished_at'] for r in receipts), default=quality.get('last_deep_at')),
        'followup_count': len(receipts), 'notes': list(dict.fromkeys(reasons)), 'open_items': open_items,
        'pending_checks': quality.get('deep_pending_checks', []),
        'unaccounted_external': quality.get('deep_unaccounted_external', 0),
    }
    if result['inspection']['daily'] == 'running':
        result['inspection']['running_id'] = last['id']
    result['calendar'] = read_update_calendar(conn, now)
    from .daily_details import attach_calendar_reports
    attach_calendar_reports(conn, result, report, now, pending=detail_pending)
    result['markets'] = []
    for market in ('CN', 'US'):
        clock = clocks[market]
        cols = ('cn_price', 'cn_indicators') if market == 'CN' else ('us_price', 'us_indicators', 'score')
        # An expired US release receipt invalidates its own cells, not a
        # separately verified CN session. Global expiry/version/runtime faults
        # still block both markets.
        blocking_reasons = [reason for reason in reasons if reason != '部分来源发布依据到期，等待复核']
        current = not blocking_reasons and not unchecked_items
        complete = current and all(result.get('cells', {}).get(c, {}).get('state') in {'normal', 'waiting'} for c in cols)
        note = '正常发布等待' if any(result.get('cells', {}).get(c, {}).get('state') == 'waiting' for c in cols) else ''
        if not clock.get('eligible', False):
            note = '发布窗口未到'
        else:
            note = market_note(now, market) or note
        result['markets'].append({'market': market, 'completed_session': clock.get('expected_session') if complete else None,
                                  'target': clock.get('expected_session'), 'note': note,
                                  'checked_session': clock.get('expected_session') if current and result['execution_status'] == 'complete' else None})
    return result


def market_note(now, market):
    """A previous completed session does not imply today's exchange is closed."""
    from .market_clock import calendar
    cal = calendar(market, now.year - 1)
    today = now.astimezone(cal.tz).date().isoformat()
    if not cal.is_session(today):
        return '休市'
    if now < cal.session_open(today):
        return '等待开盘'
    if now < cal.session_close(today):
        return '交易中'
    return ''
