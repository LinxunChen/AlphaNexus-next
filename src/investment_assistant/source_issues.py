"""Recent source incidents, grouped by problem rather than by healthy assets."""

import json
from bisect import bisect_right
from datetime import datetime, timedelta
from typing import Any

from .asset_catalog import DATASETS
from .pipeline import digest
from .quality_dimensions import accepted_check, incorporated_revision
from .web_read_cache import snapshot_projection


def lifecycle_check(fields, changed_type, missing_type):
    key, dataset, status, field, target, changed, missing, source, checked_rows, precision, tolerance, rolled, window = json.loads(fields)
    actual = {}
    if changed_type is not None:
        actual['changed_dates'] = changed
    if missing_type is not None:
        actual['missing_dates'] = missing
    actual.update(checked_rows=checked_rows, precision_drift_count=precision or 0,
                  precision_relative_tolerance=tolerance, rolled_out_dates=rolled, source_window=window)
    return dict(key=key, dataset=dataset, status=status, field=field, target=target,
                actual=actual, source=source, rule='source_reread')


def lifecycle_state(fields, changed_type, missing_type):
    """Exact state transitions; consecutive accepted checks have no new event."""
    check = lifecycle_check(fields, changed_type, missing_type)
    if check['status'] == 'unknown':
        return 2
    if accepted_check(check):
        return 1
    if check['status'] == 'action' and (changed_type is not None or missing_type is not None):
        return 3
    return 0


def read_source_issues(conn, now, *, include_events=True):
    dates = _event_dates(conn, include_inputs=False)
    position = bisect_right(dates, now)
    # The lifecycle only changes at a recorded event; wall-clock visibility and
    # the seven-day display window are still evaluated on every request.
    cutoff = dates[position-1] if position else now
    issues = _source_history(conn, cutoff, complete_history=position == len(dates), include_inputs=False, summary=not include_events)
    return [issue for issue in issues if issue['status'] != 'recovered'
            or datetime.fromisoformat(issue['last_seen']) >= now-timedelta(days=7)]


@snapshot_projection
def _event_dates(conn, *, include_inputs=False):
    stamps: set[datetime] = set()
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    queries = {'quality_reports':'SELECT finished_at FROM quality_reports',
               'publications':'SELECT published_at FROM publications',
               'dashboard_publications':'SELECT published_at FROM dashboard_publications',
               'runs':"SELECT coalesce(finished_at,started_at) FROM runs WHERE mode IN ('scheduled','manual') AND status IN ('failed','interrupted')"}
    # Dashboard failures can arrive after the last publication or report.
    # They must also advance the as-of boundary of the cached lifecycle.
    if 'dashboard_runs' in tables:
        queries['runs'] += (" UNION ALL SELECT coalesce(r.finished_at,r.started_at)"
                            " FROM dashboard_runs d JOIN runs r ON r.id=d.run_id"
                            " WHERE r.status IN ('failed','interrupted')")
    for table, sql in queries.items():
        if table in tables:
            if table == 'dashboard_publications' and 'published_at' not in {r[1] for r in conn.execute('PRAGMA table_info(dashboard_publications)')}:
                continue
            stamps.update(datetime.fromisoformat(r[0]) for r in conn.execute(sql) if r[0])
    return sorted(stamps)


def _dashboard_recoveries(conn, failures):
    """Find the first strictly later successful publication in one ordered pass."""
    waiting: dict[str, list] = {}
    for failure in failures:
        at = failure['finished_at'] or failure['started_at']
        waiting.setdefault(failure['key'], []).append((at, failure['id']))
    if not waiting:
        return {}
    for pending in waiting.values():
        pending.sort(key=lambda pair: pair[0], reverse=True)
    earliest = min(group[-1][0] for group in waiting.values())
    recovered = {}
    # Multiple failures can share the same recovery. Keep failure order for
    # event attribution in the caller and use run order for equal timestamps.
    for publication in conn.execute("""SELECT p.key,p.run_id,p.published_at FROM dashboard_publications p
            JOIN runs r ON r.id=p.run_id WHERE r.status='complete' AND p.published_at>?
            ORDER BY p.published_at,r.rowid""", (earliest,)):
        group = waiting.get(publication['key'])
        while group and group[-1][0] < publication['published_at']:
            recovered[group.pop()[1]] = publication
    return recovered


@snapshot_projection
def _source_history(conn, now, *, complete_history=False, include_inputs=False, summary=False):
    def exists(table):
        return conn.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone() is not None
    collection_failures: dict[str, list[tuple]] = {}
    sources = {}
    issues: dict[str, Any] = {}
    if exists('dashboard_publications'):
        sources = {r[0]: r[1] for r in conn.execute("SELECT key,json_extract(payload,'$.source') FROM dashboard_publications WHERE id IN (SELECT max(id) FROM dashboard_publications GROUP BY key)")}

    primary = conn.execute("SELECT json_extract(payload,'$.source') FROM publications ORDER BY id DESC LIMIT 1").fetchone()
    if primary:
        sources['price:QQQM'] = primary[0]

    def add(key, kind, at, state, run_id, target, message, *, field=None, actual=None):
        if datetime.fromisoformat(at) > now:
            return
        source = sources.get(key, key)
        identity = digest([source, kind])
        contract = DATASETS.get(key, {})
        label = (contract.get('subject_name', '') + ' ' + contract.get('label', '')).strip() if contract.get('group') == 'valuation' else contract.get('label') or (key[6:] + '行情' if key.startswith('price:') else key)
        issue = issues.setdefault(identity, {'id': identity, 'dataset': key, 'datasets': [], 'source': source,
            'type': kind, 'title': label + (' · 来源读取失败' if kind == 'source_read' else ' · 数值核对'),
            'assets': [], 'events': []})
        if key not in issue['datasets']:
            issue['datasets'].append(key)
        issue['assets'] = list(dict.fromkeys(issue['assets'] + contract.get('assets', ['QQQM'])))
        if len(issue['datasets']) > 1:
            issue['title'] = str(source) + (' · 来源读取失败' if kind == 'source_read' else ' · 数值核对')
        if state == 'active' and field == 'collection':
            collection_failures.setdefault(key, []).append((at, target))
        issue['events'].append({'at': at, 'state': state, 'run_id': run_id, 'target': target,
                                'message': message, 'dataset': key, 'field': field, 'actual': actual})

    for row in conn.execute("SELECT id,target,started_at,finished_at,reason FROM runs WHERE mode IN ('scheduled','manual') AND status IN ('failed','interrupted') ORDER BY rowid"):
        at = row['finished_at'] or row['started_at']
        add('price:QQQM', 'source_read', at, 'active', row['id'], row['target'], 'QQQM行情采集未完成；保留上次有效数据：' + (row['reason'] or '未记录具体原因')[:200], field='collection')
        restored = conn.execute("SELECT run_id,published_at FROM publications WHERE published_at>? ORDER BY published_at LIMIT 1", (at,)).fetchone()
        if restored:
            add('price:QQQM', 'source_read', restored['published_at'], 'recovered', restored['run_id'], row['target'], '后续行情读取成功', field='collection')
    if exists('dashboard_runs'):
        failures = list(conn.execute("""SELECT d.key,r.id,r.target,r.started_at,r.finished_at,r.reason FROM dashboard_runs d
                JOIN runs r ON r.id=d.run_id WHERE r.status IN ('failed','interrupted')
                ORDER BY r.rowid"""))
        recoveries = _dashboard_recoveries(conn, failures)
        for row in failures:
            at = row['finished_at'] or row['started_at']
            add(row['key'], 'source_read', at, 'active', row['id'], row['target'], '来源采集未完成；保留上次有效数据：' + (row['reason'] or '未记录具体原因')[:200], field='collection')
            restored = recoveries.get(row['id'])
            if restored:
                add(row['key'], 'source_read', restored['published_at'], 'recovered', restored['run_id'], row['target'],
                    '后续读取成功；原始数据是否追上另见更新记录', field='collection')
    if exists('quality_reports') and sources:
        histories: dict[str, list] = {}
        verified_receipts: dict = {}
        # Lifecycles need statuses and changed dates, never full reference_values
        # or unrelated checks. Keep old unresolved problems without decoding all
        # historical field evidence into Python on each overview read.
        placeholders = ','.join('?' for _ in sources)
        recovery_parameters: list[str]
        recovery_conditions, recovery_parameters = [], []
        for dataset, failures in collection_failures.items():
            # Keep only the nondominated failure boundaries. A later failure
            # with the same/later target cannot enable an earlier recovery.
            lowest_target = None
            for at, target in sorted(failures):
                if lowest_target is not None and target >= lowest_target:
                    continue
                lowest_target = target
                recovery_conditions.append("(json_extract(j.value,'$.dataset')=? AND r.finished_at>? AND json_extract(j.value,'$.target')>=?)")
                recovery_parameters.extend((dataset, at, target))
        from .diagnostic_store import CHECKS_EXPR
        recovery = ' OR '.join(recovery_conditions) or '0'
        complete = '/* complete_source_history */' if complete_history else ''
        if summary:
            complete += '/* compact_source_history */'
        for row in conn.execute(f'''SELECT {complete} r.run_id,r.finished_at,json_extract(j.value,
                '$.key','$.dataset','$.status','$.field','$.target',
                '$.actual.changed_dates','$.actual.missing_dates','$.source',
                '$.actual.checked_rows','$.actual.precision_drift_count','$.actual.precision_relative_tolerance',
                '$.actual.rolled_out_dates','$.actual.source_window') fields,
                json_type(j.value,'$.actual.changed_dates') changed_type,
                json_type(j.value,'$.actual.missing_dates') missing_type,
                CASE WHEN json_extract(j.value,'$.status')='action' AND json_extract(j.value,'$.rule')='source_reread'
                    THEN json_extract(j.value,'$.evidence.current_publication_id','$.evidence.current_calculation_affected',
                                     '$.evidence.revision_already_in_current_publication') END impact,
                CASE WHEN json_extract(j.value,'$.status')='action' AND json_extract(j.value,'$.rule')='source_reread'
                    AND json_type(j.value,'$.comparison_basis')='text'
                    AND json_array_length(j.value,'$.actual.changed_dates')>0
                    AND json_type(j.value,'$.actual.missing_dates')='array' AND json_array_length(j.value,'$.actual.missing_dates')=0
                    AND json_type(j.value,'$.actual.reference_values')='object'
                    THEN json_extract(j.value,'$.comparison_basis','$.actual.reference_values') END comparison,
                ({recovery}) collection_recovery
                FROM quality_reports r,json_each({CHECKS_EXPR}) j
                WHERE json_extract(j.value,'$.rule') IN ('source_reread','source_revision')
                AND json_extract(j.value,'$.dataset') IN ({placeholders})
                AND coalesce(json_extract(j.value,'$.evaluated_in_run'),1)=1
                AND audit_visible(r.finished_at,?)
                ORDER BY r.rowid,CAST(j.key AS INTEGER)''', (*recovery_parameters, *sources, now.isoformat())):
            if datetime.fromisoformat(row['finished_at']) > now:
                continue
            check = lifecycle_check(row['fields'], row['changed_type'], row['missing_type'])
            if row['impact']:
                publication, affected, adopted = json.loads(row['impact'])
                check['evidence'] = dict(current_publication_id=publication, current_calculation_affected=affected,
                                         revision_already_in_current_publication=adopted)
            histories.setdefault(check['key'], []).append(({'run_id': row['run_id'], 'finished_at': row['finished_at']}, check))
            if row['comparison'] and exists('dashboard_runs') and exists('runs'):
                from .source_revision_receipts import adoption, expectation
                basis, refs = json.loads(row['comparison'])
                check['comparison_basis'] = basis
                check['actual']['reference_values'] = refs
                if not expectation(check):
                    check.pop('comparison_basis',None)
                    check['actual'].pop('reference_values',None)
                accepted_publication = None if incorporated_revision(check) else adoption(conn,check,row['finished_at'],now.isoformat(),verified_receipts)
                if accepted_publication:
                    histories[check['key']].append(({'run_id':accepted_publication['run_id'],
                        'finished_at':accepted_publication['published_at']}, {**check,
                        'accepted_publication':accepted_publication,'checks_run_id':row['run_id']}))
        for history in histories.values():
            # The same source and field can have independent changes and missing rows.
            outstanding: set = set()
            revision_kind = 'revision'
            reading_open = False
            for row, check in sorted(history, key=lambda event: datetime.fromisoformat(event[0]['finished_at'])):
                key, state = check['dataset'], check['status']
                actual = check.get('actual')
                proof = check.get('accepted_publication')
                if proof:
                    matches = {((check['source'],check['target']), 'changed_dates', day,
                                check['comparison_basis'], value['value']) for day,value in actual['reference_values'].items()}
                    outstanding.difference_update(matches)
                    add(key,revision_kind,row['finished_at'],'active' if outstanding else 'recovered',row['run_id'],
                        check['target'],'后续正式发布已逐日采用复查值，原收件和当时评分快照均保留',
                        field=check['field'],actual={'adopted_check':check['key'],'adopted_report':check['checks_run_id'],
                            'publication_id':proof['publication_id'],'reviewed_values_sha256':proof['reviewed_values_sha256'],
                            'comparison_basis':check['comparison_basis'],
                            'open_changed_dates':sorted({item[2] for item in outstanding if item[1]=='changed_dates'})})
                    continue
                accepted = accepted_check(check)
                if accepted and actual.get('checked_rows') and check.get('source') == sources.get(key):
                    # A later verified same-source response closes connectivity,
                    # without inventing a successful publication for the old run.
                    has_failures = any(at < row['finished_at'] and target <= check['target']
                                   for at, target in collection_failures.get(key, []))
                    if has_failures:
                        add(key, 'source_read', row['finished_at'], 'recovered', row['run_id'], check['target'],
                            '后续同源复核已完成；旧采集失败保留', field='collection',
                            actual={'recovery_basis': 'source_reread', 'check_key': check['key']})
                if state == 'unknown':
                    reading_open = True
                    add(key, 'source_read', row['finished_at'], 'active', row['run_id'], check['target'], '外部来源复取未完成；已有数据保留', field=check['field'])
                elif reading_open and (accepted or state == 'action' and isinstance(actual, dict) and ('changed_dates' in actual or 'missing_dates' in actual)):
                    add(key, 'source_read', row['finished_at'], 'recovered', row['run_id'], check['target'], '外部来源复取已完成', field=check['field'])
                    reading_open = False
                if state == 'action' and isinstance(actual, dict) and (actual.get('changed_dates') or actual.get('missing_dates')):
                    scope = (check.get('source'), check['target'])
                    observations = {(scope, kind, date, check.get('comparison_basis'),
                                    (actual.get('reference_values') or {}).get(date, {}).get('value')) for kind in ('changed_dates', 'missing_dates')
                                    for date in (actual.get(kind) or []) if isinstance(date, str)}
                    if incorporated_revision(check) and check.get('source') == sources.get(key):
                        covered = {item for item in outstanding if any(item[:3] == new[:3] for new in observations)
                                   and (item[4] is None or item in observations)}
                        outstanding.difference_update(covered)
                        if covered:
                            open_dates = sorted({item[2] for item in outstanding if item[1] == 'changed_dates'})
                            add(key, revision_kind, row['finished_at'], 'active' if outstanding else 'recovered',
                                row['run_id'], check['target'], '其他日期仍需核对' if outstanding else
                                '最新发布已包含本次修订，当前计算结果不受影响', field=check['field'],
                                actual={'open_changed_dates': open_dates})
                        continue
                    outstanding.update(observations or {(scope, 'unverified', '', None, None)})
                    add(key, revision_kind, row['finished_at'], 'active', row['run_id'], check['target'], '同源复取发现数值修订或缺行',
                        field=check['field'], actual={'changed_dates': actual.get('changed_dates', []),
                        'missing_dates': actual.get('missing_dates', []),
                        'open_changed_dates': sorted({item[2] for item in outstanding if item[1] == 'changed_dates'})})
                elif accepted and outstanding:
                    unresolved = {item for item in outstanding if item[3] and item[4] is not None}
                    if unresolved == outstanding:
                        continue
                    if unresolved:
                        add(key,revision_kind,row['finished_at'],'active',row['run_id'],check['target'],
                            '其他日期仍需核对', field=check['field'],
                            actual={'open_changed_dates':sorted({item[2] for item in unresolved})})
                    else:
                        add(key, revision_kind, row['finished_at'], 'recovered', row['run_id'], check['target'],
                            '同源复核未再发现实质差异；原始评分账户保留' if state == 'pass' else
                            '复核仅余精度/滚动窗口限制，既有差异及证据保留', field=check['field'])
                    outstanding = unresolved
    result = []
    for issue in issues.values():
        events = sorted({(e['at'], e['state'], e['run_id'], e['dataset'], e['field']): e for e in issue['events']}.values(), key=lambda e: e['at'])
        substates = {}
        for event in events:
            substates[event['dataset'], event['field']] = event['state']
        recovered = all(state == 'recovered' for state in substates.values())
        issue.update(events=events, first_seen=events[0]['at'], last_seen=events[-1]['at'],
                     status='recovered' if recovered else 'active', resolved_at=events[-1]['at'] if recovered else None)
        # Resolve lifecycle before applying a display/history window. An open
        # problem must not disappear merely because no new attempt was made.
        result.append(issue)
    return sorted(result, key=lambda i: i['last_seen'], reverse=True)
