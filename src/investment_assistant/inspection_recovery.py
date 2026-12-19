"""Project later complete-chain receipts without rewriting frozen inspections."""
import copy
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from .asset_catalog import ASSETS
from .pipeline import digest


def _review_inputs(conn, run_id):
    return [json.loads(r[0]) for r in conn.execute("""SELECT j.value
        FROM quality_reports r,json_each(diagnostic_checks(r.payload)) j
        WHERE r.run_id=? AND json_extract(j.value,'$.dataset') IN ('159361','159361:model','runtime')
        AND json_extract(j.value,'$.rule') IN ('current_score','freshness','research_observation_integrity','append_only')""",
        (run_id,))]


def _paused_tick(row, targets):
    if not row or row['mode'] != 'scheduled' or row['status'] != 'degraded' or json.loads(row['target']) != targets:
        return False
    payload = json.loads(row['payload'] or '{}')
    if (payload.get('runtime_status') != 'degraded' or payload.get('daily_status') != 'complete'
            or payload.get('target') != targets['US'] or payload.get('dashboard', {}).get('status') != 'complete'
            or not isinstance(payload.get('quality'), list)
            or any(q.get('execution_status') != 'complete' for q in payload['quality'])):
        return False
    for asset in ASSETS:
        symbol = asset['symbol']
        model = payload if symbol == 'QQQM' else payload.get(symbol, {})
        tracking = model.get('tracking', {})
        if (model.get('target') != targets[asset['market']]
                or tracking.get('status') not in {'complete','already_recorded'} or not tracking.get('tracking_id')
                or model.get('status') not in ({'missing'} if symbol == '159361' else {'complete','already_attempted'})):
            return False
    return True


def _originals_guard_passed(checks):
    guard = [c for c in checks if (c.get('dataset'), c.get('field'), c.get('rule')) ==
             ('runtime', 'originals_accounts', 'append_only')]
    return (len(guard) == 1 and guard[0].get('status') == 'pass' and guard[0].get('evaluated_in_run') is True
            and bool(guard[0]['actual']['changed_or_removed']) and not any(guard[0]['actual']['changed_or_removed'].values()))


def _historical_activity(conn, actual, targets, checks, checked):
    """Reevaluate a raw activity finding using its own receipts, preserving independent business failures."""
    from .runtime_activity import activity_for_gap
    try:
        gap = actual['gap']
        old = gap['resume_targets']
        if (set(old) != {'CN','US'} or set(targets) != set(old) or old == targets
                or any(old[market] > targets[market] for market in old)
                or datetime.fromisoformat(gap['until']) > checked or actual['originals_preserved'] is not True
                or not _originals_guard_passed(checks)):
            return None
        saved = conn.execute('SELECT payload FROM runtime_gaps WHERE id=?', (gap['id'],)).fetchone()
        if not saved or json.loads(saved[0]) != gap:
            return None
        # Same-process proof only. A planned handoff needs a separate verified business recovery.
        activity = activity_for_gap(conn, gap)
        if not activity or activity.get('planned_handoff') or activity.get('basis') != 'completed_inspection_activity':
            return None
        return dict(basis='verified_historical_activity', tick_id=gap['id'], finished_at=gap['until'], activity=activity)
    except (KeyError, TypeError, ValueError, sqlite3.Error):
        return None


def _repeat_late_pause(earlier, current):
    """Both reports have independently verified the late receipts, original brief and nine account closes."""
    old, new = earlier.get('candidate') or {}, current.get('candidate') or {}
    identity = ('day', 'definition_id', 'cutoff', 'first_late_at', 'missed_brief', 'last_original',
                'observation_date', 'covered_points', 'window_sha256', 'reviewed_attempts')
    if (not all(old.get(k) and old[k] == new.get(k) for k in identity)
            or not all(proof.get('symbol') == '159361' and proof.get('target') == item['day']
                       and proof.get('admission_id') == proof.get('latest_admission_id') == item.get('admission_id')
                       and item.get('met_deadline') is False for proof, item in ((earlier,old),(current,new)))):
        return None
    past = {(a['id'], a['at']) for a in old['late_attempts']}
    latest = {(a['id'], a['at']) for a in new['late_attempts']}
    if (not (old['capture_id'] in old['late_capture_ids'] and new['capture_id'] in new['late_capture_ids']
             and set(old['late_capture_ids']) <= set(new['late_capture_ids'])
             and (old['attempt_id'],old['finished_at']) in past and (new['attempt_id'],new['finished_at']) in latest
             and past < latest and new['finished_at'] > old['finished_at'])):
        return None
    return {'before_admission_id':earlier['admission_id'], 'before_capture_id':old['capture_id'],
            'before_attempt_id':old['attempt_id'], 'capture_id':new['capture_id'], 'attempt_id':new['attempt_id'],
            'cutoff':old['cutoff'], 'first_late_at':old['first_late_at'], 'window_sha256':old['window_sha256'],
            'missed_brief':old['missed_brief']}


def reviewed_pause_recovery(conn, report, checks, actual, targets, now, *, primary=None):
    """Verify the same research pause and completed business work on both sides of a gap."""
    from .calendar_reviews import a500_score_checks

    try:
        gap = actual['gap']
        readiness = actual['asset_readiness']
        if (gap['previous_targets'] != targets or gap['resume_targets'] != targets or set(targets) != {'CN','US'}
                or gap['unobserved_targets'] != {'CN':[], 'US':[]} or actual['originals_preserved'] is not True
                or actual['accounts_ready'] is not True or actual['model_ready'] is not False
                or readiness != {a['symbol']:{'model':a['symbol'] != '159361','accounts':True} for a in ASSETS}
                or not actual.get('completion') or not checks):
            return None
        since, until, completion, checked = map(datetime.fromisoformat,
            (gap['since'], gap['until'], actual['completion'], report['finished_at']))
        if not since < until <= completion <= checked <= now:
            return None
        if not _originals_guard_passed(checks):
            return None
        saved = conn.execute("SELECT payload FROM runtime_gaps WHERE id=?",(gap['id'],)).fetchone()
        if not saved or json.loads(saved[0]) != gap:
            return None
        before = conn.execute("""SELECT * FROM runtime_ticks WHERE mode='scheduled' AND started_at<?
                ORDER BY rowid DESC LIMIT 1""",(gap['until'],)).fetchone()
        resumed = conn.execute("SELECT * FROM runtime_ticks WHERE id=?", (gap['id'],)).fetchone()
        interrupted = before if before and before['status'] == 'interrupted' else None
        if interrupted:
            if (interrupted['started_at'] != gap['since'] or interrupted['finished_at'] or interrupted['payload']
                    or json.loads(interrupted['target']) != targets):
                return None
            before = conn.execute("""SELECT * FROM runtime_ticks WHERE mode='scheduled' AND started_at<?
                ORDER BY rowid DESC LIMIT 1""", (gap['since'],)).fetchone()
            if not before or not before['finished_at'] or datetime.fromisoformat(before['finished_at']) > since:
                return None
        if (not _paused_tick(before, targets) or not _paused_tick(resumed, targets)
                or (not interrupted and before['finished_at'] != gap['since']) or resumed['started_at'] != gap['until']
                or not resumed['finished_at'] or not until <= datetime.fromisoformat(resumed['finished_at']) <= completion):
            return None
        if actual['completion'] != resumed['finished_at']:
            last = conn.execute("SELECT * FROM runtime_ticks WHERE mode='scheduled' AND finished_at=?",
                                (actual['completion'],)).fetchall()
            if len(last) != 1 or not _paused_tick(last[0], targets):
                return None
        prior = conn.execute("""SELECT run_id,finished_at,json_extract(payload,'$.daily_health.targets') targets,
            json_extract(payload,'$.execution_status') status FROM quality_reports
            WHERE finished_at<=? ORDER BY finished_at DESC,rowid DESC LIMIT 1""",(gap['since'],)).fetchone()
        if not prior or prior['status'] != 'complete' or json.loads(prior['targets'] or 'null') != targets:
            return None
        primary = primary or Path(next(r[2] for r in conn.execute('PRAGMA database_list') if r[1] == 'main'))
        # A later signed-off disposition can attest an unchanged pre-interruption refusal.
        earlier = a500_score_checks(primary, dict(prior), targets['CN'], _review_inputs(conn, prior['run_id']),
                                    checked if interrupted else since)
        current = a500_score_checks(primary, report, targets['CN'], checks, now)
        if not earlier or not current or 'original_score' in earlier or 'original_score' in current:
            return None
        repeat = {}
        if interrupted:
            from .interrupted_tick import business_receipts
            if earlier['admission_id'] != current['admission_id']:
                return None
            ledger = business_receipts(primary, before, resumed, targets, {'159361': current['admission_id']})
            if not ledger:
                return None
            return dict(basis='verified_business_after_interruption', before_tick_id=before['id'],
                        interrupted_tick_id=interrupted['id'], tick_id=resumed['id'], finished_at=resumed['finished_at'],
                        before_report_id=prior['run_id'], admission_id=current['admission_id'], assets=ledger)
        if earlier['admission_id'] != current['admission_id']:
            receipt = _repeat_late_pause(earlier, current)
            if not receipt:
                return None
            repeat = {'repeated_late_receipt':receipt}
        return dict(basis='unchanged_reviewed_score_pause', symbol='159361', target=targets['CN'], **repeat,
                    admission_id=current['admission_id'], before_report_id=prior['run_id'],
                    before_tick_id=before['id'], tick_id=resumed['id'], finished_at=resumed['finished_at'])
    except (OSError, KeyError, TypeError, ValueError, StopIteration, sqlite3.Error):
        return None


def current_daily(conn, report, now):
    daily = report.get('daily_health') or {}
    pending = {c['key'] for i in daily.get('incidents', []) for c in i.get('checks', [])
               if c.get('rule') == 'resume_verification'}
    if (not pending or report.get('execution_status') != 'complete'
            or not report.get('finished_at') or datetime.fromisoformat(report['finished_at']) > now
            or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_ticks'").fetchone()):
        return daily
    latest = conn.execute('SELECT run_id FROM quality_reports WHERE julianday(finished_at)<=julianday(?) ORDER BY rowid DESC LIMIT 1',
                          (now.isoformat(),)).fetchone()
    if not latest or latest[0] != report.get('run_id'):
        return daily
    checks = conn.execute("""SELECT j.value FROM quality_reports r,json_each(diagnostic_checks(r.payload)) j
        WHERE r.run_id=? AND json_extract(j.value,'$.rule')='resume_verification'""", (report['run_id'],))
    receipts = []
    review_inputs = None
    prior = verified_gap_recoveries(conn, now)
    for row in checks:
        check = json.loads(row[0])
        actual = check.get('actual') or {}
        if check['key'] not in pending or not check.get('evaluated_in_run', True):
            continue
        retained = prior.get(check['field'])
        if retained and retained['gap'] == actual.get('gap') and actual.get('originals_preserved') is True:
            receipts.append({'check_key':check['key'], 'tick_id':check['field'],
                             'finished_at':retained['completion'], 'recovery_report_id':retained['run_id'],
                             'basis':'previously_verified_recovery'})
            continue
        if ((actual.get('gap') or {}).get('id') == check['field']
                and check['dataset'] == 'runtime' and check.get('target') == check['field']
                and check['key'] == digest(['runtime',check['field'],'resume_verification'])):
            if review_inputs is None:
                review_inputs = _review_inputs(conn, report['run_id'])
            historical = _historical_activity(conn, actual, daily.get('targets'), review_inputs,
                                              datetime.fromisoformat(report['finished_at']))
            if historical:
                receipts.append(dict(historical, check_key=check['key']))
                continue
            reviewed = reviewed_pause_recovery(conn, report, review_inputs, actual, daily.get('targets'), now)
            if reviewed:
                receipts.append(dict(reviewed, check_key=check['key']))
                continue
        # A tick containing this inspection can only finish later. Ordinary
        # recovery must already have an independently verified pass above.
    if not receipts:
        return daily
    result = copy.deepcopy(daily)
    resolved = {r['check_key'] for r in receipts}
    carried_columns = {col for issue in daily['incidents'] if issue['scope']=='today'
                       for c in issue['checks'] if c['key'] in resolved for col in c.get('columns', ())}
    for issue in result['incidents']:
        issue['checks'] = [c for c in issue['checks'] if c['key'] not in resolved]
    result['incidents'] = [i for i in result['incidents'] if i['checks']]
    current = [i for i in result['incidents'] if i['scope'] == 'today']
    from .daily_health import _columns
    for column, cell in result.get('cells', {}).items():
        if column not in carried_columns and not resolved.intersection(cell.get('checks', [])):
            continue
        # A grouped incident may cover several assets. The original column's
        # own check keys preserve its exact membership across those assets.
        blocking = [i for i in current if any(c['key'] in cell.get('checks', ()) or column in c.get('columns', ())
            or ('checks' not in cell or i.get('verification')=='incomplete' and 'columns' not in c)
            and column in _columns({**c, 'assets': i.get('assets', [])}) for c in i['checks'])]
        cell['state'] = ('unchecked' if any(i.get('verification')=='incomplete' for i in blocking)
                         else 'abnormal' if any(i['category'] != 'inspection' for i in blocking) else 'unchecked' if blocking
                         else 'waiting' if any(column in w.get('columns', []) for w in result.get('waiting', [])) else 'normal')
    incomplete = any(i.get('verification')=='incomplete' for i in current)
    if daily.get('status')=='unchecked':
        # A proved runtime interval explains only its carried finding. A failed
        # product projection or a separately unresolved check can still be pending.
        incomplete |= bool(daily.get('reason')) or not any(
            i['scope']=='today' and i.get('verification')=='incomplete'
            and any(c['key'] in resolved for c in i['checks']) for i in daily['incidents'])
        cells = daily.get('cells') or {}
        incomplete |= bool(cells and all(c.get('state')=='unchecked' for c in cells.values()) and not any(
            c.get('state')!='unchecked' for k,c in result.get('cells',{}).items() if k not in carried_columns))
    result['status'] = ('unchecked' if incomplete else 'issues' if any(i['category'] != 'inspection' for i in current)
                        else 'unchecked' if current else 'normal')
    result['recovery_followups'] = receipts
    return result


def complete_after_gap(tick, gap, targets, checked):
    """A scheduled completion must have started after resumption, for the evaluated sessions."""
    if not tick or not targets or tick['target'] != targets:
        return False
    return (datetime.fromisoformat(gap['until']) <= datetime.fromisoformat(tick['started_at'])
            <= datetime.fromisoformat(tick['finished_at']) <= checked)


def _completed_ticks(conn, records):
    """One indexed lookup for new IDs, one bounded projection for older timestamp-only proofs."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_ticks'").fetchone():
        return {}
    by_id, by_time = set(), set()
    for _, check in records:
        actual = check.get("actual") or {}
        if actual.get("model_ready") is True and actual.get("completion"):
            if actual.get("tick_id"):
                by_id.add(actual["tick_id"])
            else:
                by_time.add(actual["completion"])
    ticks = {}
    for column, values in (("id", by_id), ("finished_at", by_time)):
        if not values:
            continue
        sql = f"""SELECT id,started_at,finished_at,target FROM runtime_ticks
                  WHERE mode='scheduled' AND status='complete' AND {column} IN (SELECT value FROM json_each(?))"""
        for row in conn.execute(sql, (json.dumps(sorted(values)),)):
            key = (column, row[column])
            ticks[key] = None if key in ticks else dict(row, target=json.loads(row["target"]))
    return ticks


def verified_gap_recoveries(conn, now, *, primary=None):
    from .web_read_cache import request_proof
    return request_proof((_verified_recoveries, conn, now, primary),
                         lambda: _verified_recoveries(conn, now, primary=primary))


def _verified_recoveries(conn, now, *, primary=None):
    """A completed historical recovery is not undone by a later unrelated gap.

    Require the original evaluated pass, matching completed report, and full
    model/account/original preservation evidence. Current protection still runs.
    """
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='quality_events'").fetchone():
        return {}
    result = {}
    rows = conn.execute("""SELECT e.run_id,r.finished_at,json_extract(e.payload,'$.check') payload,
            json_extract(r.payload,'$.daily_health.targets') targets
            FROM quality_events e JOIN quality_reports r ON r.run_id=e.run_id
            WHERE e.transition='recovered' AND json_extract(e.payload,'$.check.rule')='resume_verification'
            AND json_extract(r.payload,'$.execution_status')='complete' ORDER BY e.rowid""")
    records = [(row, json.loads(row['payload'])) for row in rows]
    ticks = _completed_ticks(conn, records)
    for row, check in records:
        actual = check.get('actual') or {}
        gap = actual.get('gap') or {}
        if (check.get('status') != 'pass' or not check.get('evaluated_in_run', True)
                or check.get('field') != gap.get('id')
                or not all(actual.get(k) is True for k in ('accounts_ready','originals_preserved'))
                or not actual.get('completion') or not gap.get('until')):
            continue
        if actual.get('model_ready') is True:
            key = ('id', actual['tick_id']) if actual.get('tick_id') else ('finished_at', actual['completion'])
            tick = ticks.get(key)
            if (not tick or tick['finished_at'] != actual['completion']
                    or not complete_after_gap(tick, gap, json.loads(row['targets'] or 'null'),
                                              datetime.fromisoformat(row['finished_at']))):
                continue
        else:
            saved = actual.get('reviewed_pause_recovery')
            checked = datetime.fromisoformat(row['finished_at'])
            if not saved or checked > now:
                continue
            verified = reviewed_pause_recovery(conn, dict(row), _review_inputs(conn, row['run_id']),
                                               actual, gap.get('resume_targets'), checked, primary=primary)
            if not verified or verified != saved:
                continue
        if (datetime.fromisoformat(gap['until']) <= datetime.fromisoformat(actual['completion'])
                <= datetime.fromisoformat(row['finished_at']) <= now):
            result[gap['id']] = dict(run_id=row['run_id'], finished_at=row['finished_at'], gap=gap,
                                    completion=actual['completion'])
    _later_passes(conn, now, records, result)
    return result


def _later_passes(conn, now, records, result):
    """A subsequent verified pass can be silent when no issue state changed."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_gaps'").fetchone():
        return
    unresolved = {c.get('field') for row, c in records
                  if c.get('field') not in result and datetime.fromisoformat(row['finished_at']) <= now}
    if not unresolved:
        return
    gaps = {r['id']: json.loads(r['payload']) for r in conn.execute(
        "SELECT id,payload FROM runtime_gaps WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(unresolved)),))}
    if not gaps:
        return
    # No report can close a gap that started after the last complete scheduled run.
    last = conn.execute("""SELECT started_at,finished_at FROM runtime_ticks WHERE mode='scheduled'
        AND status='complete' AND julianday(finished_at)<=julianday(?) ORDER BY rowid DESC LIMIT 1""",
        (now.isoformat(),)).fetchone()
    if not last:
        return
    gaps = {key: g for key, g in gaps.items() if g.get('id') == key and g.get('until')
            and datetime.fromisoformat(g['until']) <= datetime.fromisoformat(last['started_at'])}
    if not gaps:
        return
    # Prefer the last report within the complete run window. Newer reports can
    # be numerous during a continuing pause. Do not expand unrelated payloads.
    reports = conn.execute("""SELECT run_id,finished_at FROM quality_reports
        WHERE julianday(finished_at) BETWEEN julianday(?) AND julianday(?)
        ORDER BY abs(julianday(finished_at)-julianday(?)),rowid DESC""",
        (min(g['until'] for g in gaps.values()),now.isoformat(),last['finished_at']))
    for row in reports:
        checked = datetime.fromisoformat(row['finished_at'])
        if checked > now:
            continue
        meta = conn.execute("""SELECT json_extract(payload,'$.daily_health.targets') targets,
            json_extract(payload,'$.started_at') started FROM quality_reports WHERE run_id=?
            AND json_extract(payload,'$.run_id')=run_id AND json_extract(payload,'$.finished_at')=finished_at
            AND json_extract(payload,'$.scheduled')=1 AND json_extract(payload,'$.execution_status')='complete'""",
            (row['run_id'],)).fetchone()
        if not meta or not meta['targets'] or not meta['started']:
            continue
        targets = json.loads(meta['targets'])
        started = datetime.fromisoformat(meta['started'])
        if set(targets) != {'CN','US'} or started > checked:
            continue
        checks = [json.loads(v[0]) for v in conn.execute("""SELECT j.value FROM quality_reports r,
            json_each(diagnostic_checks(r.payload)) j WHERE r.run_id=? AND json_extract(j.value,'$.dataset')='runtime'
            AND json_extract(j.value,'$.rule') IN ('append_only','resume_verification')""",(row['run_id'],))]
        if not _originals_guard_passed(checks):
            continue
        candidates = [(row, c) for c in checks if c.get('rule') == 'resume_verification'
                      and c.get('field') in gaps and c.get('evaluated_in_run') is True]
        ticks = _completed_ticks(conn, candidates)
        for _, c in candidates:
            key = c['field']
            a = c.get('actual') or {}
            tick_key = ('id', a['tick_id']) if a.get('tick_id') else ('finished_at', a.get('completion'))
            tick = ticks.get(tick_key)
            if (key not in gaps or c.get('status') != 'pass' or c.get('target') != key
                    or c.get('key') != digest(['runtime',key,'resume_verification'])
                    or a.get('gap') != gaps[key] or not tick or tick['finished_at'] != a.get('completion')
                    or not complete_after_gap(tick, gaps[key], targets, started)
                    or not all(a.get(k) is True for k in ('accounts_ready','model_ready','originals_preserved'))
                    or not all((a.get('asset_readiness') or {}).get(asset['symbol'], {}).get(k) is True
                               for asset in ASSETS for k in ('model','accounts'))
                    or sum(other['field'] == key for _, other in candidates) != 1):
                continue
            result[key] = dict(run_id=row['run_id'], finished_at=row['finished_at'],
                               gap=gaps.pop(key), completion=tick['finished_at'])
        if not gaps:
            break
