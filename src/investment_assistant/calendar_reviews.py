"""Dated adjudications for an earlier pass followed by a different, failed recheck."""
import hashlib
import json
import math
import sqlite3
from datetime import date, datetime
from pathlib import Path

from .pipeline import digest

REGISTRY = Path(__file__).resolve().parents[2] / 'config/calendar-history-reviews.json'


_A500_CHECKS = {
    digest([dataset, field, rule]): (dataset, field, rule) for dataset, field, rule in [
        ('159361:model', 'score', 'current_score'), ('159361:model', 'market800_pb', 'freshness'),
        ('159361:model', 'factor:pb_cycle', 'freshness'), ('159361', 'research_observation', 'research_observation_integrity')]}


def a500_research_field(check):
    return (check.get('assets') == ['159361'] and
            _A500_CHECKS.get(check.get('key')) == tuple(check.get(k) for k in ('dataset','field','rule')))


_ACCOUNT = ('159361:model','accounts','current_accounts')
_DIVIDEND = {('159209:model','score','current_score'), ('159209:model','index_total','freshness'),
             ('159209','research_observation','research_observation_integrity')}
_RELATED_KEYS = set(_A500_CHECKS) | {digest(list(fields)) for fields in {_ACCOUNT, *_DIVIDEND}}


def related_kind(check):
    fields = tuple(check.get(k) for k in ('dataset','field','rule'))
    if fields==_ACCOUNT and check.get('assets')==['159361'] and check.get('key')==digest(list(fields)):
        return 'accounts'
    if fields in _DIVIDEND and check.get('assets')==['159209'] and check.get('key')==digest(list(fields)):
        return 'dividend'
    if fields[0]!='runtime' or fields[2]!='resume_verification' or check.get('key')!=digest(list(fields)):
        return None
    from .asset_catalog import ASSETS
    actual = check.get('actual') or {}
    if not isinstance(actual,dict):
        return None
    gap = actual.get('gap') or {}
    readiness = actual.get('asset_readiness') or {}
    if (gap.get('id')!=fields[1] or check.get('target')!=fields[1] or actual.get('originals_preserved') is not True
            or not actual.get('completion') or not gap.get('until') or actual['completion']<gap['until']
            or set(readiness)!={a['symbol'] for a in ASSETS} or gap.get('unobserved_targets')!={'CN':[],'US':[]}
            or any(not isinstance(r,dict) or any(type(r.get(k)) is not bool for k in ('model','accounts')) for r in readiness.values())):
        return None
    affected = {s for s,r in readiness.items() if not r['model'] or not r['accounts']}
    if (affected and affected<={'159361','159209'} and actual.get('accounts_ready')==all(r['accounts'] for r in readiness.values())
            and actual.get('model_ready')==all(r['model'] for r in readiness.values())):
        return 'recovery'
    return None


def account_gap(primary, checks, at):
    """Count the exact day's missing simulated closes in the registered account ledger."""
    from .a500_pb_cycle_model import VERSION
    from .notification_store import model_routes
    from .storage import connection
    from .tracking import FRICTIONS, STRATEGIES

    selected = [c for c in checks if tuple(c.get(k) for k in ('dataset','field','rule'))==_ACCOUNT]
    if not primary or len(selected)!=1:
        return None
    check, = selected
    actual = check.get('actual') or {}
    day = check.get('target')
    if (not isinstance(actual,dict) or check.get('assets') not in (None,['159361'])
            or check.get('key')!=digest(list(_ACCOUNT)) or check.get('status')!='action' or check.get('evaluated_in_run') is not True
            or check.get('source')!=VERSION+'必需输入与计算' or actual.get('target')!=day or actual.get('status')!='action'):
        return None
    try:
        date.fromisoformat(day)
        path = model_routes(primary)['159361']
        expected = {(f,s) for f in FRICTIONS for s in STRATEGIES}
        with connection(path, readonly=True) as db:
            track = db.execute('SELECT id,payload FROM tracking_versions WHERE julianday(created_at)<=julianday(?) ORDER BY rowid DESC LIMIT 1',
                               (at.isoformat(),)).fetchone()
            meta = json.loads(track['payload']) if track else {}
            if (meta.get('symbol')!='159361' or meta.get('model_version')!=VERSION
                    or meta.get('tracking_version')!=VERSION or meta.get('stage')!='research_observation_unqualified'):
                return None
            prior = db.execute("""SELECT DISTINCT friction,strategy FROM tracking_accounts WHERE version=? AND date<?
                AND json_extract(payload,'$.tracking_id')=? AND julianday(json_extract(payload,'$.observed_at'))<=julianday(?)""",
                (track['id'],day,track['id'],at.isoformat()))
            if {tuple(r) for r in prior} != expected:
                return None
            rows = db.execute("""SELECT friction,strategy,payload FROM tracking_accounts WHERE version=? AND date=?
                                 AND julianday(json_extract(payload,'$.observed_at'))<=julianday(?)""",(track['id'],day,at.isoformat()))
            saved = {(r['friction'],r['strategy']):json.loads(r['payload']) for r in rows}
            if not saved.keys()<=expected or any(r.get('tracking_id')!=track['id'] or r.get('date')!=day
                        or r.get('model_version')!=VERSION for r in saved.values()):
                return None
            missing = len(expected-saved.keys())
            invalid = sum(r.get('phase') != 'simulated' or r.get('record_kind') != 'actual_observation'
                          or r.get('cash_valid') is not True or r.get('gap') is not None or not r.get('input_id')
                          or any(type(r.get(k)) not in (int,float) or not math.isfinite(r[k]) or r[k] <= 0
                                 for k in ('nav','price')) for r in saved.values())
            from .incident_facts import date_label
            summary = (f'A500 有 {missing} 组模拟账户缺少 {date_label(day)}的收盘记录。' if missing else '')
            if invalid:
                summary += f'另有 {invalid} 组当日收盘估值未通过核验。' if missing else f'A500 有 {invalid} 组模拟账户的当日收盘估值未通过核验。'
            return {'target':day,'tracking_version':track['id'],'missing':missing,'invalid':invalid,'total':len(expected),
                    'check_sha256': digest([check.get(k) for k in ('key','target','status','source','actual')]),
                    'summary':(summary+'实际持仓未受影响。') if summary else f'A500 的 {len(expected)} 组模拟账户已补齐 {date_label(day)}的收盘记录。'}
    except (OSError, KeyError, ValueError, TypeError, sqlite3.Error):
        return None


def account_gap_origin(primary, checks, close, at):
    """Find this session's opening account-check event in its completed inspection."""
    from .storage import connection
    if not primary or not (close['missing'] or close['invalid']):
        return None
    matching = [c for c in checks if c.get('target')==close['target'] and close['check_sha256']==digest(
        [c.get(k) for k in ('key','target','status','source','actual')])]
    if len(matching)!=1:
        return None
    check, = matching
    try:
        with connection(primary, readonly=True) as db:
            row = db.execute("""SELECT e.id,e.run_id,e.transition,e.payload,q.finished_at
                FROM quality_events e JOIN quality_reports q ON q.run_id=e.run_id JOIN runs w ON w.id=e.run_id
                WHERE e.issue_key=? AND json_extract(e.payload,'$.check.target')=?
                  AND json_extract(q.payload,'$.targets.CN.expected_session')=? AND julianday(q.finished_at)<=julianday(?)
                  AND w.mode='quality_'||q.mode AND w.status='complete' AND w.revision=q.snapshot_sha256
                  AND w.finished_at=q.finished_at AND json_extract(q.payload,'$.finished_at')=q.finished_at
                  AND json_extract(q.payload,'$.execution_status')='complete'
                ORDER BY q.finished_at DESC,e.rowid DESC LIMIT 1""",
                (check['key'],close['target'],close['target'],at.isoformat())).fetchone()
            if (not row or row['transition']!='new' or row['id']!=digest([row['run_id'],check['key'],'new'])
                    or datetime.fromisoformat(row['finished_at'])>at):
                return None
            event = json.loads(row['payload'])
            original = event['check']
            if (event['transition']!='new' or original.get('lifecycle')!='new' or original.get('assets')!=['159361']
                    or original.get('evaluated_in_run') is not True or original.get('status')!='action'
                    or any(original.get(k)!=check.get(k) for k in ('key','dataset','field','rule','target','source','actual'))):
                return None
            saved = db.execute("""SELECT j.value FROM quality_reports q,json_each(diagnostic_checks(q.payload)) j
                WHERE q.run_id=? AND json_extract(j.value,'$.key')=?""", (row['run_id'],check['key'])).fetchall()
            if len(saved)==1 and json.loads(saved[0][0])==original:
                return dict(run_id=row['run_id'], event_id=row['id'], first_seen=row['finished_at'])
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error):
        return None


def related_findings(primary, report, day, checks, at):
    findings = []
    for kind,symbol in (('accounts','159361'),('dividend','159209'),('recovery','runtime')):
        relevant = [c for c in checks if c.get('status') in {'action','unknown','limit'} and related_kind(c)==kind]
        if not relevant:
            continue
        gap = account_gap(primary,relevant,at) if kind=='accounts' else None
        summary = {'accounts':'A500 模拟账户的收盘记录仍需核实。','dividend':'红利质量ETF的研究用量化评分及其输入仍需核实。',
                   'recovery':'后台已恢复运行，本次恢复检查仍需核对研究评分或模拟账户。'}[kind]
        findings.append(dict(symbol=symbol,kind=kind,target=day,report_id=report['run_id'],checked_at=report['finished_at'],
            summary=gap['summary'] if gap else summary,checks=[{k:c.get(k) for k in (
                'key','dataset','field','rule','target','status','evaluated_in_run',*(['actual'] if kind=='dividend' else []))} for c in relevant]))
    return findings


def _inspected_index_wait(primary, day, version, failure, checked):
    """Resolve the exact capture cited by the inspected input, even after a retry."""
    from .notification_evidence import _score_at, only_index_close_unpublished
    from .notification_store import model_routes
    from .storage import connection
    if not primary or not checked or not isinstance(failure,dict) or not only_index_close_unpublished(failure, day):
        return None
    try:
        ref = failure['capture']
        file = Path(ref['path']).resolve()
        if (ref.get('kind') != 'dividend_macro_v1' or file.parent != (Path(primary).resolve().parent/(version+'-inputs'))
                or not file.name.startswith('macro-') or file.suffix != '.json'):
            return None
        with file.open('rb') as original:
            if hashlib.file_digest(original, 'sha256').hexdigest() != ref['sha256']:
                return None
        path = model_routes(primary)['159209']
        with connection(path, readonly=True) as db:
            row = db.execute("""SELECT t.id,t.attempted_at,t.payload,a.payload FROM score_attempts t
                JOIN score_admissions a ON a.id=json_extract(t.payload,'$.admission.id')
                WHERE t.target=? AND t.status='missing' AND a.target=t.target AND a.model_version=?
                AND julianday(t.attempted_at)<=julianday(?) AND julianday(a.checked_at)<=julianday(t.attempted_at)
                AND json_extract(t.payload,'$.source_failure.capture.sha256')=? ORDER BY t.rowid DESC LIMIT 1""",
                (day,version,checked,ref['sha256'])).fetchone()
        if not row or datetime.fromisoformat(row[1])>datetime.fromisoformat(checked):
            return None
        attempted, admission = map(json.loads, row[2:4])
        reasons = admission['reasons']
        if (attempted.get('target') != day or attempted.get('symbol') != '159209' or attempted.get('model_version') != version
                or attempted.get('status') != 'missing' or attempted.get('source_failure') != failure
                or attempted.get('admission') != admission or admission.get('record_id') is not None
                or digest({k:v for k,v in admission.items() if k!='id'}) != admission['id']
                or admission.get('status') != 'blocked' or len(reasons) != 1
                or reasons[0].get('rule') != 'required_inputs' or reasons[0].get('source_failure') != failure):
            return None
        score = _score_at(path,'159209','CN',day,datetime.fromisoformat(row[1]),include_change=False)
        proof = score.get('failure_evidence') or {}
        if (score['status'] != 'missing' or proof.get('kind') != 'score_attempt' or proof.get('id') != row[0]
                or proof.get('awaiting_index_close') is not True or proof.get('index_close_admission_id') != admission['id']):
            return None
        return dict(attempt_id=row[0], admission_id=admission['id'], source_sha256=ref['sha256'])
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        return None


def attach_dividend_wait(daily, groups, at, *, primary=None):
    from .history_dispositions import score_block_scope
    from .time_presentation import beijing_time
    for group in groups:
        wait = group.get('index_close_wait') or {}
        if (not wait or wait.get('scope_sha256')!=score_block_scope(group)
                or not (wait.get('attempt_id') or wait.get('source_sha256'))
                or not wait.get('admission_id') or at>=datetime.fromisoformat(wait['until'])):
            continue
        fields = ('key','dataset','field','rule','target','status')
        verified = {tuple(c.get(k) for k in fields):c for c in group['checks']}
        failure = group.get('grouping', {}).get('failure')
        version = (group.get('admission') or {}).get('model_version')
        def same_result(c, finding, receipts, *, failure=failure, fields=fields, verified=verified, version=version, wait=wait):
            if c.get('evaluated_in_run') is not True or c.get('target')!=wait['target'] or c.get('status')!='action':
                return False
            actual = c.get('actual') or {}
            if (c.get('dataset'),c.get('field'),c.get('rule')) == ('159209:model','index_total','freshness'):
                blocked = actual.get('blocked_by') if isinstance(actual,dict) else None
                if not isinstance(blocked,dict) or not failure or not version or blocked != dict(
                        symbol='159209', model_version=version, target=wait['target'], source_failure=blocked.get('source_failure')):
                    return False
                if primary:
                    receipt = _inspected_index_wait(primary,wait['target'],version,blocked['source_failure'],finding.get('checked_at'))
                    if receipt:
                        receipts.append(receipt)
                    return bool(receipt)
                return blocked['source_failure'] == failure
            match = verified.get(tuple(c.get(k) for k in fields))
            return bool(match and match.get('actual') == actual)
        for row in daily.get('calendar', ()):
            if row['date'] != wait.get('target'):
                continue
            for finding in row.get('research_score_findings', ()):
                receipts: list[dict] = []
                if (finding.get('kind')=='dividend' and finding['report_id']==group.get('evidence_report_id')
                        and finding['checks'] and all(same_result(c,finding,receipts) for c in finding['checks'])):
                    finding.update(publication_wait=wait,inspected_input_receipts=receipts,summary='红利质量ETF仍在等全收益指数的当日收盘值。'
                        '两家来源都已查询，仍未发布，研究用量化评分暂停。等待至'+beijing_time(wait['until'],markup=False)+'。')


def research_score_finding(report, day, checks):
    """Classify an inspected research field independently of any reviewed disposition."""
    found = [c for c in checks if a500_research_field(c) and c.get('status') in {'action','unknown','limit'}]
    if not found:
        return None
    score: dict = next((c for c in found if c['field']=='score'), {})
    actual = score.get('actual') or {}
    try:
        prior = date.fromisoformat(actual['date']) < date.fromisoformat(day)
    except (KeyError, TypeError, ValueError):
        prior = False
    paused = (isinstance(actual,dict) and score.get('status')=='action' and score.get('evaluated_in_run') is True
              and score.get('target')==day and prior
              and str(actual.get('reason','')).startswith('当期暂停出分'))
    if any(c.get('target') != day or c.get('evaluated_in_run') is not True for c in found):
        summary = '易方达中证A500ETF的研究评分检查仍待核实，本次未能确认所查日期的全部结果。'
    elif paused:
        summary = f'易方达中证A500ETF当日研究用量化评分暂停，最近一笔评分的交易日为 {actual["date"]}。'
    else:
        summary = '易方达中证A500ETF的研究用量化评分或其输入仍需核实。'
    return dict(symbol='159361', target=day, report_id=report['run_id'], checked_at=report['finished_at'],
                summary=summary, checks=[{k:c.get(k) for k in ('key','dataset','field','rule','target','status',
                                                               'evaluated_in_run','actual')} for c in found])


def _original_score(db, day, at, report, checks, row):
    from . import a500_pb_cycle_model as model
    from .observation_models import explain_model
    entry = json.loads(REGISTRY.read_bytes()).get(report['run_id'], {}).get('cn_indicators') or {}
    proof = entry.get('research_original')
    if (not proof or entry['day'] != day or entry['recheck']['snapshot_sha256'] != report.get('snapshot_sha256')
            or digest(sorted(checks, key=lambda c:c['key'])) != entry['recheck']['fields_sha256']
            or datetime.fromisoformat(proof['reviewed_at']) > at
            or (row['id'], row['snapshot_id']) != (proof['record_id'], proof['snapshot_id'])):
        return None
    origin = db.execute("""SELECT a.payload,s.payload FROM score_admissions a JOIN score_snapshots s ON s.id=a.snapshot_id
        WHERE a.id=? AND a.target=? AND a.model_version=? AND a.record_id=? AND a.snapshot_id=?""",
        (proof['admission_id'],day,model.VERSION,row['id'],row['snapshot_id'])).fetchone()
    if not origin:
        return None
    passed, snapshot = map(json.loads, origin)
    later = [json.loads(r[0]) for r in db.execute("""SELECT payload FROM score_admissions
             WHERE target=? AND model_version=? AND julianday(checked_at)>julianday(?) AND julianday(checked_at)<=julianday(?)
             ORDER BY checked_at""", (day,model.VERSION,row['observed_at'],at.isoformat()))]
    if ([r.get('id') for r in later] != proof['recheck_admissions']
            or any(r.get('status') != 'blocked' or r.get('record_id') is not None
                   or digest({k:v for k,v in r.items() if k != 'id'}) != r['id'] for r in later)):
        return None
    record = json.loads(row['payload'])
    if (passed.get('status') != 'passed' or passed['checked_at'] != row['observed_at']
            or digest({k:v for k,v in passed.items() if k != 'id'}) != proof['admission_id']
            or digest(snapshot) != row['snapshot_id'] or record.get('input_snapshot_id') != row['snapshot_id']
            or digest({k:v for k,v in record.items() if k != 'record_id'}) != row['id']
            or model.validate_snapshot(snapshot,day,datetime.fromisoformat(row['observed_at'])) != record['model_definition_id']):
        return None
    replay = explain_model(model,snapshot,day)
    if replay['factors'] != record['factors'] or replay['score'] != record['score']:
        return None
    return {'original_score':record['score'], 'record_id':row['id'], 'snapshot_id':row['snapshot_id'],
            'original_admission_id':passed['id'],
            'summary':f'易方达中证A500ETF当日量化评分为 {record["score"]:.2f} 分，后来用新数据复算时未通过评分输入核验。'}


def _reviewed_refusal_checks(primary, db, stopped, current, checks, at):
    from . import a500_pb_cycle_model as model
    from .a500_forward_review import rejected_score_input, scheduled_candidate
    from .a500_late_review import late_score_review
    from .incident_history import _reviewed_rejection_check
    from .x0599_runtime import monitor

    if not current or current.get('status') != 'blocked' or current.get('target') != stopped['target']:
        return None
    if current.get('snapshot_id'):
        candidate=scheduled_candidate(primary,current,at) or late_score_review(primary,current,at)
        if not candidate or not candidate.get('reviewed_attempts'):
            return None
        proof: dict | None
        proof=dict(attempts=candidate['reviewed_attempts'],definition_id=candidate['definition_id'],
                   last_original=candidate['last_original'])
        review_id=current['id']
        summary=candidate.get('summary') or '两版市净率都已核对。后续更新按时收到了数据，五年历史也能复算。当时的规则要求额外验证，A500 当天缺少一次研究用量化评分。'
    else:
        response=rejected_score_input(primary,current,at)
        proof=(response or {}).get('impact')
        if not proof or proof['overdue']:
            return None
        review_id=proof['impact_sha256']
        summary=response['summary']
    fields={c['field']:c for c in checks}
    day=stopped['target']
    if not all(_reviewed_rejection_check(fields[name],current,proof) for name in ('score','research_observation')):
        return None
    reason=fields['score']['actual']['reason']
    attempt=proof['attempts'][reason]
    rows=db.execute('SELECT id,payload FROM model_input_checks WHERE target=? AND checked_at=?',
                    (day,attempt['at'])).fetchall()
    if len(rows)!=1:
        return None
    row,=rows
    receipt=json.loads(row['payload'])
    replay=monitor(None,day,datetime.fromisoformat(attempt['at']),error=reason,model=model,score_only=True)['checks']
    original=[fields[k]['actual'] for k in ('market800_pb','factor:pb_cycle')]
    if (digest(receipt)!=row['id'] or receipt['target']!=day or receipt['symbol']!=model.SYMBOL
            or receipt['model_version']!=model.VERSION or receipt['checked_at']!=attempt['at']
            or receipt['reason']!=reason or receipt['status']!='issues' or receipt['checks']!=replay or original!=replay
            or any(fields[k].get('source')!=model.VERSION+'必需输入与计算' or fields[k].get('status')!='action'
                   or fields[k].get('evidence') or fields[k].get('new_evidence') or fields[k].get('current_impact')
                   for k in ('market800_pb','factor:pb_cycle'))):
        return None
    return dict(score_block_review_id=review_id,latest_admission_id=current['id'],
                input_check_id=row['id'], summary=summary)


def _scheduled_score(primary, db, stopped, checks, at):
    from . import a500_pb_cycle_model as model
    from .a500_forward_review import scheduled_candidate
    from .a500_late_review import late_score_review
    from .history_dispositions import score_block_review
    from .research_observation import LABEL, STAGE
    from .score_admission import read_admission
    from .x0599_runtime import monitor

    day = stopped['target']
    if not stopped.get('snapshot_id') or not (candidate := scheduled_candidate(primary, stopped, at) or
                                               late_score_review(primary,stopped,at)):
        return None
    fields = {c['field']:c for c in checks}
    research = fields['research_observation']['actual']
    if (fields['research_observation'].get('source') != LABEL or research.get('model_version') != model.VERSION
            or research.get('model_definition_id') != digest(model.definition()) or research.get('stage') != STAGE
            or research.get('score_qualification') != 'not_granted' or not research.get('tracking_id') or not research.get('archive_id')
            or research.get('preconditions') != dict(identity=True,current_score=False,current_history=False,valid_history=True)):
        return None
    misses = research.get('historical_missing_dates')
    if not isinstance(misses, list):
        return None
    for previous in misses:
        if not isinstance(previous, str) or previous >= day:
            return None
        admission = read_admission(db,previous,model.VERSION,now=at)
        if not admission or not (score_block_review(admission,at) or scheduled_candidate(primary,admission,at)
                                 or late_score_review(primary,admission,at)):
            return None
    # A refused score has no adopted inputs. Only the monitor's actual empty
    # projection, or the exact new snapshot used by this run, can explain it.
    reason = stopped['reasons'][0]['reason']
    source = model.VERSION + '必需输入与计算'
    if any(fields[key].get('source') != source for key in ('score','market800_pb','factor:pb_cycle')):
        return None
    row = db.execute('SELECT payload FROM score_qualification_snapshots WHERE id=?',(candidate['snapshot_id'],)).fetchone()
    if not row:
        return None
    snapshot = json.loads(row[0])
    if digest(snapshot) != stopped['snapshot_id']:
        return None
    factors = stopped['input_qualification']['candidate']['factors']
    projections = (monitor(data, day, at, observed, error=error, model=model, score_only=True)['checks']
                   for data,observed,error in ((None,None,reason),(snapshot,factors,None),(snapshot,factors,reason)))
    observed_checks = [(fields[name]['actual'], fields[name]['status']) for name in ('market800_pb','factor:pb_cycle')]
    if not any([(c,c['status']) for c in items] == observed_checks for items in projections):
        return None
    if candidate.get('met_deadline') is False:
        original=db.execute('SELECT id,payload FROM model_input_checks WHERE target=? AND checked_at=?',
                            (day,candidate['finished_at'])).fetchall()
        if len(original)!=1:
            return None
        log=json.loads(original[0]['payload'])
        if not (digest(log)==original[0]['id'] and log.get('reason')==reason and log.get('target')==day
                and log.get('model_version')==model.VERSION and log.get('checked_at')==candidate['finished_at']
                and [(c,c['status']) for c in log.get('checks', ())]==observed_checks):
            return None
        return dict(candidate=candidate,summary=candidate['summary'],score_block_review_id=stopped['id'],
                    latest_admission_id=stopped['id'],input_check_id=original[0]['id'])
    return {'candidate':candidate, 'summary':'易方达中证A500ETF已按时收到中证 800 市净率，五年数据能复算。'
            '当时的规则要求额外验证，当天缺少一次研究用量化评分。'}


def a500_score_checks(primary, report, day, checks, as_of):
    """Move only a reviewed model refusal/reevaluation to its own dated disclosure."""
    from .a500_pb_cycle_model import VERSION
    from .history_dispositions import reviewed_score_gap, score_block_review
    from .notification_store import model_routes
    from .score_admission import read_admission
    from .storage import connection

    selected = [c for c in checks if c.get('key') in _A500_CHECKS]
    if (not primary or not as_of or len(selected) != 4 or {c['key'] for c in selected} != _A500_CHECKS.keys()
            or not report.get('finished_at') or not report.get('run_id') or not day):
        return None
    if any(tuple(c.get(k) for k in ('dataset','field','rule')) != _A500_CHECKS[c['key']]
           or c.get('assets') != ['159361'] or c.get('target') != day or not (
           c.get('status') == 'action' or c.get('rule') == 'freshness' and c.get('status') == 'pass')
           or c.get('evaluated_in_run') is not True or not isinstance(c.get('actual'),dict) for c in selected):
        return None
    try:
        score = next(c['actual'] for c in selected if c['field'] == 'score')
        path = model_routes(primary)['159361']
        checked = datetime.fromisoformat(report['finished_at'])
        if checked > as_of:
            return None
        with connection(path, readonly=True) as db:
            stopped = read_admission(db,day,VERSION,now=checked)
            current = read_admission(db,day,VERSION,now=as_of)
            row = db.execute("""SELECT id,snapshot_id,date,payload,observed_at FROM score_records WHERE symbol='159361'
                AND model_version=? AND date<=? AND record_kind='original' AND julianday(observed_at)<=julianday(?)
                ORDER BY date DESC,observed_at DESC LIMIT 1""",(VERSION,day,as_of.isoformat())).fetchone()
            if (not row or not stopped or datetime.fromisoformat(row['observed_at']) > checked
                    or stopped['target'] != day or stopped['status'] != 'blocked'
                    or stopped['id'] != digest({k:v for k,v in stopped.items() if k != 'id'})
                    or len(stopped['reasons']) != 1 or stopped['reasons'][0]['rule'] != 'required_inputs'
                    or stopped['reasons'][0]['reason'] != score.get('reason') or score.get('date') != row['date']):
                return None
            if row['date'] == day:
                fact = _original_score(db,day,as_of,report,selected,row)
                if not fact:
                    return None
            else:
                registered = (reviewed_score_gap(db, '159361', stopped, as_of) or score_block_review(stopped,as_of)
                              if stopped == current else None)
                # A new run may repeat the same four findings. A changed field,
                # source, value, rule or new evidence requires a separate review.
                content = [{k:v for k,v in c.items() if k not in ('lifecycle','previous_run_id','checked_at')}
                           for c in sorted(selected,key=lambda c:c['key'])]
                if registered:
                    if digest(content) != registered.get('calendar_checks_sha256'):
                        return None
                    fact = {'summary':registered['summary']}
                else:
                    fact = (_scheduled_score(primary,db,stopped,selected,as_of) if stopped==current and stopped.get('snapshot_id')
                            else _reviewed_refusal_checks(primary,db,stopped,current,selected,as_of))
                    if not fact:
                        return None
    except (OSError, KeyError, StopIteration, ValueError, TypeError, sqlite3.Error):
        return None
    return dict(fact, symbol='159361', model_version=VERSION, target=day, report_id=report['run_id'],
                checked_at=report['finished_at'], admission_id=stopped['id'],
                checks=[{k:c[k] for k in ('key','dataset','field','rule','target','status')} for c in selected if c['status']=='action'])


def _same_publication(conn, source, target):
    row = conn.execute("""SELECT p.id FROM dashboard_publications p JOIN dashboard_runs d
        ON d.run_id=p.run_id AND d.key=p.key JOIN runs r ON r.id=p.run_id
        WHERE p.id=? AND p.key=? AND p.run_id=? AND p.revision=? AND p.published_at=?
        AND r.status='complete' AND r.revision=p.revision AND r.finished_at=p.published_at
        AND d.target=?""", (source['publication_id'], source['dataset'], source['run_id'], source['revision'],
                            source['published_at'], target)).fetchone()
    if not row:
        return False
    # The reviewed bytes include the original vendor response. Stream from SQLite
    # so the summary never expands a multi-year quote history into Python objects.
    with conn.blobopen('dashboard_publications', 'payload', row[0], readonly=True) as original:
        verified = hashlib.sha256()
        while block := original.read(65536):
            verified.update(block)
    return verified.hexdigest() == source['publication_sha256']


def restored_quote_windows(conn, day, column, cell, report, as_of):
    if not as_of or not cell.get('display_window_proof'):
        return None
    from .dashboard_metrics import expected_dates
    from .dxy_quote_calendar import DXY_CHANGE_POLICY, dxy_change_days
    try:
        entry = json.loads(REGISTRY.read_text()).get(report['run_id'], {}).get(column, {})
        if (entry.get('type') != 'restored_quote_windows' or entry['day'] != day
                or entry['snapshot_sha256'] != report.get('snapshot_sha256')
                or entry['calendar_policy'] != DXY_CHANGE_POLICY
                or datetime.fromisoformat(entry['reviewed_at']) > as_of):
            return None
        source = entry['source_receipt']
        issues = cell['detail_issues']
        if (source['dataset'] != 'DX-Y.NYB' or len(issues) != 1 or issues[0].get('pending')
                or issues[0]['dataset'] != source['dataset']
                or {c['key'] for c in issues[0]['checks']} != set(entry['keys'])
                or {c['field'] for c in issues[0]['checks']} != {'change:5', 'change:20'}
                or len(issues[0]['checks']) != len(entry['keys'])
                or any(c.get('rule') != 'observation_window' or c.get('status') != 'limit' or c.get('target') != day
                       or c.get('evaluated_in_run') is not True for c in issues[0]['checks'])
                or datetime.fromisoformat(source['published_at']) > datetime.fromisoformat(report['finished_at'])
                or not _same_publication(conn, source, day)):
            return None
        grid = dxy_change_days(day, 20)
        points = conn.execute("""SELECT json_extract(j.value,'$.date'),json_extract(j.value,'$.value')
            FROM dashboard_publications p, json_each(p.payload,'$.observations') j
            WHERE p.id=? AND json_extract(j.value,'$.date') IN (SELECT value FROM json_each(?))
            AND json_type(j.value,'$.value') IN ('integer','real') ORDER BY 1""",
            (source['publication_id'], json.dumps(grid))).fetchall()
        if [r[0] for r in points] != grid or any(not math.isfinite(r[1]) for r in points):
            return None
        windows = {}
        for period in (5, 20):
            window = grid[-(period+1):]
            start, end = points[-(period+1)][1], points[-1][1]
            excluded = sorted(set(expected_dates(window[0], day, 'ICE_DXY_WEEKDAYS')) - set(window))
            windows[str(period)] = dict(start_date=window[0], end_date=day, start_value=start, end_value=end,
                                        value=end-start, observations=len(window), excluded_dates=excluded)
        if windows != entry['windows']:
            return None
        return {'dataset': source['dataset'], 'publication_id': source['publication_id'],
                'received_at': source['published_at'], 'reviewed_at': entry['reviewed_at'], 'windows': windows}
    except (OSError, ValueError, KeyError, AttributeError, TypeError, sqlite3.Error):
        return None


def reviewed_recheck(conn, day, column, cell, report, as_of):
    if not as_of or cell['state'] != 'normal':
        return None
    try:
        entry = json.loads(REGISTRY.read_text()).get(report['run_id'], {}).get(column)
        return _confirm(conn, day, column, cell, report, as_of, entry)
    except (OSError, ValueError, KeyError, AttributeError, TypeError, sqlite3.Error):
        # An unreadable registration or source receipt leaves the historical failure visible.
        return None


def _confirm(conn, day, column, cell, report, as_of, entry):
    if not entry or entry['day'] != day or datetime.fromisoformat(entry['reviewed_at']) > as_of:
        return None
    issues = cell.get('detail_issues', [])
    checks = [c for i in issues for c in i['checks']]
    if (any(i.get('pending') for i in issues) or len(checks) != len(entry['keys'])
            or {c['key'] for c in checks} != set(entry['keys'])
            or any(c.get('target') != day or c.get('status') != 'action'
                   or c.get('evaluated_in_run') is not True for c in checks)):
        return None

    stamps = []
    for role, status in (('original', 'pass'), ('recheck', 'action')):
        expected = entry[role]
        # Match both the saved inspection and the completed worker run. SQL narrows
        # the checked projection to the exact affected fields of these two runs.
        rows = conn.execute("""
            SELECT r.finished_at,j.value FROM quality_reports r JOIN runs w ON w.id=r.run_id,
                json_each(diagnostic_checks(r.payload)) j
            WHERE r.run_id=? AND r.snapshot_sha256=? AND w.mode='quality_'||r.mode
                AND w.target=r.target AND w.status='complete' AND w.revision=r.snapshot_sha256
                AND w.finished_at=r.finished_at AND json_extract(r.payload,'$.run_id')=r.run_id
                AND json_extract(r.payload,'$.started_at')=w.started_at
                AND json_extract(r.payload,'$.finished_at')=r.finished_at
                AND json_extract(r.payload,'$.snapshot_sha256')=r.snapshot_sha256
                AND json_extract(r.payload,'$.execution_status')='complete'
                AND json_extract(r.payload,?)=? AND json_extract(r.payload,?)=1
                AND json_extract(j.value,'$.key') IN (SELECT value FROM json_each(?))
            ORDER BY json_extract(j.value,'$.key')""",
            (expected['run_id'], expected['snapshot_sha256'],
             '$.targets.' + column[:2].upper() + '.expected_session', day,
             '$.targets.' + column[:2].upper() + '.eligible', json.dumps(entry['keys']))).fetchall()
        fields = [json.loads(r['value']) for r in rows]
        if (len(rows) != len(entry['keys']) or sorted(c['key'] for c in fields) != sorted(entry['keys'])
                or any(c['target'] != day or c['status'] != status or not c.get('evaluated_in_run') for c in fields)
                or digest(fields) != expected['fields_sha256']):
            return None
        stamps.append(rows[0]['finished_at'])
    if (entry['recheck']['run_id'] != report['run_id'] or stamps[1] != report['finished_at']
            or not datetime.fromisoformat(stamps[0]) < datetime.fromisoformat(stamps[1])
            <= datetime.fromisoformat(entry['reviewed_at'])):
        return None
    source = entry.get('source_receipt')
    same_day = bool(source and {c.get('dataset') for c in checks} == {source['dataset']}
                    and datetime.fromisoformat(source['published_at']) <= datetime.fromisoformat(stamps[0])
                    and _same_publication(conn, source, day))
    if source and not same_day:
        return None
    return {'explanation': entry['explanation'], 'reviewed_at': entry['reviewed_at'],
            'original_data_verified': same_day, 'source_publication_id': source['publication_id'] if same_day else None,
            'original_run': entry['original']['run_id'], 'original_checked_at': stamps[0],
            'recheck_run': report['run_id'], 'rechecked_at': stamps[1]}
