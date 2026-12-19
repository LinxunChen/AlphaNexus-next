"""Small, report-bound evidence packets for market notifications and diagnosis."""

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta

from .asset_catalog import ASSETS
from .notification_store import model_routes
from .pipeline import digest
from .score_admission import read_admission, refresh_transport, score_eligible
from .score_brief import rounded, score_change
from .storage import connection
from .web_read_cache import projected_reads

MARKETS = {a['symbol']: a['market'] for a in ASSETS}
INSPECTION_GRACE = timedelta(minutes=60)
ATTEMPT_GRACE = timedelta(minutes=5)


def _changed_since(conn, checked, now):
    """Oldest persisted input change awaiting this report; restarts cannot reset it."""
    stamps = []
    tables = _tables(conn)
    for table, column in (('publications', 'published_at'), ('dashboard_publications', 'published_at'),
                          ('score_records', 'observed_at')):
        if table in tables:
            row = conn.execute(f'SELECT min({column}) FROM {table} WHERE {column}>? AND {column}<=?',
                               (checked, now.isoformat())).fetchone()
            if row and row[0]:
                stamps.append(datetime.fromisoformat(row[0]))
    if 'runs' in tables:
        row = conn.execute("SELECT min(coalesce(finished_at,started_at)) FROM runs WHERE mode NOT LIKE 'quality_%' AND coalesce(finished_at,started_at)>? AND coalesce(finished_at,started_at)<=?",
                           (checked, now.isoformat())).fetchone()
        if row and row[0]:
            stamps.append(datetime.fromisoformat(row[0]))
    return min(stamps) if stamps else None


def inspection_state(report, inspection, validity, now, due, *, changed_at=None):
    """Progress is not a data fault; a missing verdict still has a bounded wait."""
    checked = report.get('finished_at')
    last = datetime.fromisoformat(checked) if checked else due
    latest = dict(inspection) if inspection else {}
    newer = bool(latest and latest['id'] != report.get('run_id'))
    running = newer and latest['status'] == 'running'
    failed = ((not running and report.get('execution_status') in {'failed', 'partial'})
              or newer and latest['status'] in {'failed', 'interrupted'})
    current = (not validity and report and last >= due
               and report.get('execution_status') == 'complete' and not newer)
    if current:
        return {'status': 'current', 'summary': '本期检查已完成', 'last_success_at': checked}
    starts = [changed_at] if changed_at else []
    if newer and latest.get('started_at'):
        starts.append(datetime.fromisoformat(latest['started_at']))
    frozen = report.get('daily_health') or {}
    if frozen.get('valid_until') and now >= datetime.fromisoformat(frozen['valid_until']):
        starts.append(datetime.fromisoformat(frozen['valid_until']))
    since = min(starts) if starts else max(due, last)
    deadline = since + INSPECTION_GRACE
    overdue = now >= deadline
    status = 'failed' if failed else 'overdue' if overdue else 'running' if running else 'pending'
    summary = {'failed': '数据检查未完整执行，部分检查结论缺失。' if report.get('execution_status') == 'partial' else '数据检查失败，当前数据尚未完成复核。',
               'overdue': '数据检查超时，超过60分钟仍无有效复核结论。' if running else '数据检查持续缺失，等待超过60分钟仍无有效复核结论。',
               'running': '数据已变化，正在复核。' if validity else '正在执行数据检查。',
               'pending': '数据已变化，等待复核。' if validity else '等待本期数据检查。'}[status]
    # A previous report's cause cannot be attributed to a different execution.
    failure = report.get('failure') if not newer else None
    if failure and status in {'failed', 'overdue'}:
        from .inspection_failure import failure_cause
        summary = failure_cause(failure)
    return {'status': status, 'summary': summary, 'since': since.isoformat(), 'deadline': deadline.isoformat(),
            'last_success_at': checked if report.get('execution_status') == 'complete' else None,
            'run_id': latest.get('id'), 'reasons': validity, **({'failure': failure} if failure else {})}


def clean(value, *, limit=1200):
    """Never include raw responses, URLs, local file names, tokens or headers."""
    text = str(value or '')[:limit]
    text = re.sub(r'https?://\S+|(?:/Users/|/private/|/tmp/)\S+', '[已隐藏路径或URL]', text)
    text = re.sub(r'(?i)(?:bearer\s+\S+|[\"\x27]?(?:token|api[_-]?key|authorization|password|secret)[\"\x27]?\s*[:=]\s*[\"\x27]?[^\s,;\"\x27]+)', '[已隐藏凭据]', text)
    return text


def _tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _mark_publisher_wait(conn, scores, report_id, now):
    """Only a publisher receipt covering all specifically missing observations explains a wait."""
    from .source_release import release_status
    waiting = {}
    rows = conn.execute("""SELECT j.value FROM quality_reports r,json_each(diagnostic_checks(r.payload)) j
        WHERE r.run_id=? AND json_extract(j.value,'$.status')='wait'""", (report_id,))
    for row in rows:
        check = json.loads(row[0])
        proof = check.get('evidence')
        if not isinstance(proof, dict):
            continue
        receipt = proof.get('release_evidence') or proof
        key, day = receipt.get('series_id'), receipt.get('last_observation_date')
        if not key or not day or key not in {check.get('dataset'), check.get('field')}:
            continue
        saved = {'release_evidence': receipt, 'observations': [{'date': day, 'value': receipt.get('last_value')}]}
        if (release_status(saved, key, now, day) or {}).get('status') == 'wait':
            waiting[key] = day
    for score in scores:
        missing = score.get('missing_inputs')
        if (score['status'] == 'missing' and missing and all(
                v.get('series') in waiting and v.get('dates') and min(v['dates']) > waiting[v['series']]
                for v in missing)):
            score.update(status='not_due', brief_reason='来源尚未发布量化评分所需的数据。')


def only_index_close_unpublished(failure, target):
    """Both vendors answered for this session, and the current total index is the sole gap."""
    delivery = failure.get('index_delivery')
    return (isinstance(delivery, dict) and failure.get('source') == 'lixinger+csindex'
            and failure.get('stage') == 'values' and failure.get('classification') == 'missing_required_values'
            and failure.get('symbol') == '159209' and failure.get('target') == target
            and failure.get('missing') == [{'series': 'index_total', 'field': 'r_cp', 'dates': [target]}]
            and delivery.get('target') == target and delivery.get('status') == 'both_missing'
            and delivery.get('lixinger') == delivery.get('csindex') == 'missing')


def historical_index_conflict(failure, target):
    """Allow a fresh cross-check in a remaining slot, never authorize a value."""
    if not isinstance(failure, dict) or not _index_delivery_reason(failure, target):
        return False
    kind = failure.get('classification')
    if kind == 'source_value_conflict':
        dates = failure.get('conflicts')
    elif kind == 'index_conflict_pending':
        dates = failure.get('disputed_dates')
    else:
        return False
    return (failure.get('stage') == 'values' and failure.get('api') == 'cn/index/fundamental+index-perf'
            and isinstance(dates, (dict, list)) and bool(dates)
            and all(isinstance(d, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', d) and d < target for d in dates))


def _index_admission_in_progress(conn, admission, now):
    """A retry commits its admission before its final attempt. Verify this writer and its own capture."""
    from .dividend_index import DividendIndex
    from .market_clock import sessions
    from .source_errors import SourceReadError

    target, version = admission['target'], admission['model_version']
    reasons = admission.get('reasons') or []
    if (admission['status'] != 'blocked' or admission.get('record_id') or len(reasons) != 1
            or reasons[0].get('rule') != 'required_inputs' or not admission.get('event_id')
            or digest({k:v for k,v in admission.items() if k!='id'}) != admission['id']):
        return False
    failure = reasons[0].get('source_failure') or {}
    if not only_index_close_unpublished(failure, target) or not failure.get('capture'):
        return False
    writer = conn.execute("""SELECT 1 FROM runs WHERE id=? AND target=? AND mode IN (?,?)
        AND started_at<=? AND ((status='running' AND finished_at IS NULL) OR finished_at>?)""",
        (admission['event_id'],target,version+'-manual',version+'-scheduled',admission['checked_at'],now.isoformat())).fetchone()
    if not writer:
        return False
    try:
        original = DividendIndex.read_receipt(failure['capture'])
        if original['target'] != target or datetime.fromisoformat(original['collected_at']) > datetime.fromisoformat(admission['checked_at']):
            return False
        days = sessions(original['parameters']['startDate'], target, 'CN')
        DividendIndex.resolve(original, days, {}, {})
    except SourceReadError as exc:
        return exc.evidence == {k:v for k,v in failure.items() if k!='capture'}
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        pass
    return False


def _index_delivery_reason(failure, target):
    delivery = failure.get('index_delivery')
    if (not isinstance(delivery, dict) or failure.get('source') != 'lixinger+csindex'
            or failure.get('symbol') != '159209' or failure.get('target') != target
            or delivery.get('target') != target):
        return None
    kind = (failure.get('classification'), delivery.get('status'))
    if kind == ('source_value_conflict', 'conflict'):
        return '全收益指数点位核对不一致。'
    if kind == ('index_conflict_pending', 'conflict_pending'):
        return '此前全收益指数点位不一致，仍待两处来源核实。'
    if only_index_close_unpublished(failure, target):
        return '两处来源均缺少当日全收益指数收盘值。'
    missing = failure.get('missing') or []
    if (kind == ('missing_required_values', 'source_unavailable') and len(missing) == 1
            and missing[0].get('series') == 'index_total' and missing[0].get('field') == 'r_cp'
            and target in missing[0].get('dates', ())):
        return {
            ('missing', 'unavailable'): '理杏仁未返回当日全收益点位，中证接口读取失败。',
            ('unavailable', 'missing'): '中证未返回当日全收益点位，理杏仁接口读取失败。',
            ('unavailable', 'unavailable'): '理杏仁和中证接口均读取失败，未能核实当日全收益点位。',
        }.get((delivery.get('lixinger') or '', delivery.get('csindex') or ''))
    return None


def quant_failure_brief_reason(score):
    """Project a bound score-attempt receipt, including ones saved in older briefs."""
    proof = score.get('failure_evidence') or {}
    if (score.get('symbol') != '159361' or score.get('status') not in {'missing', 'blocked'}
            or score.get('expected_model_version') != 'A500-PB-CYCLE-OBS-v1'
            or proof.get('kind') != 'score_attempt' or not proof.get('id')
            or not score.get('target') or proof.get('target') != score['target']
            or proof.get('model_version') != score['expected_model_version']):
        return None
    return quant_input_failure_reason(score['symbol'], proof['model_version'], proof.get('classification'), score.get('reason'))


def quant_input_failure_reason(symbol, version, classification, reason):
    if symbol != '159361' or version != 'A500-PB-CYCLE-OBS-v1':
        return None
    reason = reason or ''
    if reason.startswith('当期暂停出分：中证800市净率比较未通过：'):
        if '历版差额超限' in reason:
            return '理杏仁修订了历史市净率，单日差额或五年窗口累计差额超过允许范围。这批数据已保存，等待复核。'
        if '缺值' in reason or '缺少有效' in reason:
            return '理杏仁本次返回的数据缺少评分要用的市净率，五年窗口无法算全。'
    if reason.startswith('当期暂停出分：中证800市净率：'):
        if '18:00' in reason or '19:30' in reason:
            return '在当天评分截止前，没有收到这批市净率。'
        return '这次评分使用的市净率无法和对应的供应商原件一起复算。后台已记录当次收件和具体错误。'
    # Earlier receipts combine missing overlap and changed values in one error.
    # Keep its uncertainty, and never forward exception text to a notification.
    return {
        ('unclassified', '当期暂停出分：中证800市净率与冻结值的重叠区间缺失或修订超出核验范围'):
            '重新取得的中证800市净率与已保存的历史记录未能对上。',
        (None, '当期暂停出分：评分输入用途资格未通过：market800_pb、pb_cycle'):
            '中证800市净率和估值周期指标尚未通过量化评分所需的核验。',
    }.get((classification, reason))


def _score_at(path, symbol, market, target, now, activation_error=None, *, include_change=True):
    active_model_version = None
    item = {'symbol': symbol, 'target': target, 'status': 'missing', 'score': None,
            'reason': '当期量化评分尚未完成', 'labels': []}
    try:
        with connection(path, readonly=True) as conn:
            tables = _tables(conn)
            if 'model_activation' in tables:
                active = conn.execute('SELECT payload FROM model_activation ORDER BY rowid DESC LIMIT 1').fetchone()
                if active:
                    activation = json.loads(active[0])
                    active_model_version = activation.get('model_version')
                    item.update(stage=activation.get('stage'), score_qualification=activation.get('score_qualification'),
                                model_version=activation.get('model_version'))
            rows = conn.execute("SELECT payload,observed_at FROM score_records WHERE symbol=? AND date<=? AND record_kind='original' AND julianday(observed_at)<=julianday(?) ORDER BY date DESC,rowid DESC",
                                (symbol, target, now.isoformat())) if 'score_records' in tables else iter(())
            first = next(rows, None)
            record = json.loads(first[0]) if first else None
            admission = read_admission(conn, target, now=now)
            item['expected_model_version'] = (admission or {}).get('model_version') or active_model_version
            from .score_outcomes import read
            outcome = read(conn,symbol,'quant',target,item['expected_model_version'],now)
            if outcome:
                item['business_outcome'] = outcome
            if record and first is not None:
                item.update(observed_at=first['observed_at'], date=record['date'], model_version=record['model_version'],
                            stage=record.get('stage', item.get('stage')),
                            score_qualification=record.get('score_qualification', item.get('score_qualification')),
                            record_id=record['record_id'], snapshot_id=record['input_snapshot_id'])
            if activation_error is None and 'model_activation' in tables:
                from .x0599_runtime import activation_valid
                try:
                    activation_valid(conn)
                except (OSError, ValueError, TypeError, KeyError):
                    activation_error = '模型版本或原核验资料尚未通过复核'
            if (record and record['date'] == target and not activation_error
                    and admission and admission.get('model_version') == record['model_version']
                    and score_eligible(conn, record, now=now)):
                item.update(status='current', score=record['score'], reason=None)
                if include_change:
                    from .score_brief import quant_basis
                    if basis := quant_basis(record):
                        item['quant_basis'] = basis
                    try:
                        item.update(score_change(record, (json.loads(r[0]) for r in rows), market,
                                                 lambda p: read_admission(conn, p['date'], p['model_version'], now=now)
                                                 and score_eligible(conn, p, now=now)))
                    except (ValueError, KeyError, TypeError, sqlite3.Error):
                        # A broken historical comparison does not invalidate today's checked original.
                        item.update(change=None, previous_score=None, previous_date=None, sessions=None, crossing=None)
                    item['labels'] = (['score_change'] if item['change'] is not None and abs(item['change']) >= 1 else []) + (['high_score'] if rounded(record['score']) >= 6 else [])
            elif record and record['date'] == target and not admission and not activation_error:
                item.update(status='unverified', reason='本期原始量化评分的核验记录暂缺')
            elif activation_error:
                item.update(status='blocked', reason=activation_error)
            elif admission:
                if record and record['date'] == target:
                    item['status'] = 'blocked'
                item['reason'] = '；'.join(clean(r.get('reason') or r.get('rule')) for r in admission['reasons']) or '当期量化评分身份或输入尚未通过复核'
            if (record and record['date'] == target and item['status'] != 'current'
                    and not activation_error and admission and admission['status'] == 'passed'):
                item['reason'] = '当期原始量化评分未通过记录与输入核对'
                item['failure_evidence'] = {'kind': 'score_admission', 'id': admission['id'],
                    'target': target, 'model_version': admission['model_version'],
                    'classification': 'record_or_input_unverified'}
            if item['status'] == 'current' and refresh_transport(admission):
                item['refresh_note'] = '本期量化评分已核验，随后复取连接失败。'
            attempt = None
            if 'score_attempts' in tables:
                attempt = conn.execute('SELECT id,attempted_at,status,reason,payload FROM score_attempts WHERE target=? AND attempted_at<=? ORDER BY rowid DESC LIMIT 1',
                                       (target, now.isoformat())).fetchone()
                if attempt and item['status'] != 'current' and not activation_error:
                    attempt_payload = json.loads(attempt['payload'])
                    previous_admission = attempt_payload.get('admission') or {}
                    if (symbol == '159209' and admission and previous_admission.get('id')
                            and admission['id'] != previous_admission['id']
                            and only_index_close_unpublished(attempt_payload.get('source_failure') or {}, target)
                            and datetime.fromisoformat(admission['checked_at']) >= datetime.fromisoformat(attempt['attempted_at'])):
                        # The new verdict is visible before its attempt. Do not report the obsolete index gap.
                        item['brief_reason'] = item['reason']
                        item['failure_evidence'] = {'kind': 'score_admission', 'id': admission['id'],
                            'target': target, 'model_version': admission['model_version']}
                        if _index_admission_in_progress(conn, admission, now):
                            item['failure_evidence'].update(awaiting_index_close=True, index_close_admission_id=admission['id'],
                                source_sha256=admission['reasons'][0]['source_failure']['capture']['sha256'])
                        return item
                    if (attempt['status'] in {'missing', 'failed'} and attempt['reason']
                            and attempt_payload.get('model_version') in {None, active_model_version or item.get('model_version')}):
                        item['reason'] = clean(attempt['reason']) or item['reason']
                        failure = attempt_payload.get('source_failure') or {}
                        if failure.get('classification') == 'missing_required_values':
                            fields = {(v.get('series'), v.get('field')) for v in failure.get('missing', [])}
                            if fields == {('index_total', 'r_cp')}:
                                item['brief_reason'] = '缺少全收益指数收盘值。'
                            else:
                                item['brief_reason'] = '量化评分所需的数据仍有缺项。'
                            item['missing_inputs'] = [{'series': v.get('series'), 'dates': v.get('dates', [])}
                                                      for v in failure.get('missing', [])]
                        item['failure_evidence'] = {'kind': 'score_attempt', 'id': attempt['id'],
                            'attempted_at': attempt['attempted_at'], 'target': target,
                            'model_version': attempt_payload.get('model_version'),
                            'classification': (attempt_payload.get('source_failure') or {}).get('classification')}
                        if market == 'CN' and target >= '2026-12-15' and (
                                failure.get('retryable') is True or
                                (symbol == '159209' and historical_index_conflict(failure, target))):
                            item['awaiting_publication'] = True
                        if failure.get('classification') == 'daily_factor_dates':
                            item['brief_reason'] = 'ETF 行情和复权因子的交易日没有对齐，已暂停本期量化评分。'
                        elif failure.get('classification') == 'target_not_published' and failure.get('source') == 'tushare':
                            item['brief_reason'] = '截至简报发送时，ETF 当天的收盘行情或复权因子仍未收齐。'
                        elif failure.get('classification') == 'revision_confirmation':
                            item['brief_reason'] = '历史市净率有修订，尚未通过两次收件和评分影响核验。'
                        elif brief_reason := quant_failure_brief_reason(item):
                            item['brief_reason'] = brief_reason
                        if symbol == '159209' and (index_reason := _index_delivery_reason(failure, target)):
                            item['brief_reason'] = index_reason
                            # A newer admission can exist before its attempt is committed.
                            if (only_index_close_unpublished(failure, target) and admission and admission['status'] == 'blocked'
                                    and admission['id'] == previous_admission.get('id')
                                    and len(admission['reasons']) == 1
                                    and admission['reasons'][0].get('source_failure') == failure):
                                item['failure_evidence']['awaiting_index_close'] = True
                                item['failure_evidence']['index_close_admission_id'] = admission['id']
            if (market == 'US' and {'score_records', 'score_admissions', 'score_attempts'} <= tables
                    and not activation_error and item['status'] != 'current'):
                from .refresh_policy import MISSING_PRICE_BATCH
                if not attempt and not admission:
                    item['awaiting_publication'] = True
                elif attempt and admission and attempt['status'] == 'missing':
                    data = json.loads(attempt['payload'])
                    reasons = admission.get('reasons') or []
                    failure = data.get('source_failure') or {}
                    if ((data.get('admission') or {}).get('id') == admission['id'] and len(reasons) == 1
                            and (reasons[0].get('reason') == MISSING_PRICE_BATCH or
                                 (failure.get('classification') == 'target_not_published' and
                                  failure.get('target') == target and failure == reasons[0].get('source_failure')))):
                        item['awaiting_publication'] = True
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        item.update(status='unverified', score=None, labels=[], reason='量化评分证据无法读取，需要复核')
    return item


def mark_index_close_wait(groups, primary, now):
    """Project the actual two-publisher wait against its bound score attempt and permitted deadline."""
    from .dividend_brief_schedule import BEIJING, index_close_brief_cutoff
    from .history_dispositions import score_block_scope
    from .market_notifications import INDEPENDENT_INDEX_WAIT_FIRST_SESSION, _index_close_wait_until, session_brief_time

    day = now.astimezone(BEIJING).date().isoformat()
    regular = session_brief_time('CN', day)
    for group in groups:
        group.pop('index_close_wait', None)
        group.pop('index_close_due', None)
    if not primary:
        return
    candidates = [g for g in groups if g.get('assets') == ['159209'] and g.get('blocking') == ['159209']
                  and g.get('status') == 'active' and g.get('role') == 'score_context'
                  and not g.get('program_review_pending') and not g.get('user_action_id')
                  and g.get('grouping',{}).get('basis') == 'bound_missing_inputs'
                  and only_index_close_unpublished(g['grouping'].get('failure') or {}, day)]
    if not candidates:
        return
    now = now.astimezone(UTC)
    try:
        routes = model_routes(primary)
    except (OSError, ValueError, sqlite3.Error):
        return
    if '159209' not in routes:
        return
    score = _score_at(routes['159209'], '159209', 'CN', day, now, include_change=False)
    proof = score.get('failure_evidence') or {}
    if (proof.get('kind') not in {'score_attempt','score_admission'} or not proof.get('id') or proof.get('target') != day
            or proof.get('awaiting_index_close') is not True or not proof.get('index_close_admission_id')
            or not proof.get('model_version') or score.get('date') == day or score['status'] != 'missing'):
        return
    until = regular if now < regular else None
    if regular <= now < index_close_brief_cutoff(day):
        scores = [score]
        relevant = groups
        if day < INDEPENDENT_INDEX_WAIT_FIRST_SESSION:
            cn = {s for s in routes if MARKETS.get(s) == 'CN'}
            scores.extend(_score_at(routes[s], s, 'CN', day, now, include_change=False) for s in cn if s != '159209')
            relevant = [g for g in groups if cn.intersection(g.get('assets', []))]
        packet = {'scores': scores, 'issue_groups': relevant}
        until = _index_close_wait_until({'market':'CN','session':day,'evidence':packet}, now)
    for group in candidates:
        admission = group.get('admission') or {}
        failure = group['grouping']['failure']
        reasons = admission.get('reasons') or []
        if (admission.get('id') != proof['index_close_admission_id'] or admission.get('record_id') is not None
                or digest({k:v for k,v in admission.items() if k != 'id'}) != admission.get('id')
                or admission.get('model_version') != proof['model_version'] or len(reasons) != 1
                or reasons[0].get('rule') != 'required_inputs' or reasons[0].get('source_failure') != failure):
            continue
        def same_cause(check, *, failure=failure, reasons=reasons):
            actual = check.get('actual') or {}
            if check.get('target') != day or check.get('status') != 'action':
                return False
            if check.get('rule') == 'current_score':
                return (check.get('dataset') == '159209:model' and actual.get('reason') == reasons[0].get('reason')
                        and (not check.get('evidence') or check['evidence'] == proof or
                             check['evidence'] == {k:v for k,v in proof.items() if k != 'index_close_admission_id'}))
            if check.get('rule') == 'freshness':
                return actual.get('blocked_by') == dict(symbol='159209',model_version=proof['model_version'],
                                                        target=day,source_failure=failure)
            conditions = actual.get('preconditions') or {}
            return (check.get('rule') == 'research_observation_integrity' and
                    (actual.get('quality') or {}).get('standard_id') == 'research-observation-integrity-v1'
                    and conditions.get('identity') is True and conditions.get('valid_history') is True
                    and conditions.get('current_score') is False)
        if group.get('checks') and all(same_cause(check) for check in group['checks']):
            receipt = dict(target=day,admission_id=admission['id'],scope_sha256=score_block_scope(group))
            if proof['kind'] == 'score_attempt':
                receipt['attempt_id'] = proof['id']
            else:
                receipt['source_sha256'] = proof['source_sha256']
            if until:
                group['index_close_wait'] = dict(receipt,until=until.isoformat())
            else:
                group['index_close_due'] = receipt


def append_score_issue(incidents, score, target, *, due):
    """Bind a missing-result check to this target and actual score receipt."""
    proof = score.get('failure_evidence')
    if score['status'] in {'current', 'not_due'} or not proof and not due or any(
            c.get('dataset') == score['symbol'] + ':model' and c.get('rule') == 'current_score'
            and c.get('target') == target and c.get('status') == 'action'
            for incident in incidents for c in incident.get('checks', [])):
        return
    proof = proof or {'kind':'expected_score','target':target}
    source = str(score.get('expected_model_version') or score.get('model_version') or score['symbol']) + '必需输入与计算'
    check_key = digest([score['symbol'], 'current_score', 'live_score_attempt'])
    check = {'key': check_key, 'dataset': score['symbol'] + ':model', 'field': 'score',
             'rule': 'current_score', 'status': 'unknown' if score['status']=='unverified' else 'action', 'target': target, 'source': source,
             'actual': {'date': score.get('date'), 'reason': score['reason'],
                        'classification': proof.get('classification'), 'result_status':score['status']}, 'evidence': proof}
    incidents.append({'id': digest([check_key, target, source]), 'source': source, 'category': 'data',
        'scope': 'today', 'verification': 'confirmed', 'assets': [score['symbol']],
        'datasets': [check['dataset']], 'summary': score['reason'], 'repair_keys': [], 'checks': [check]})


class EvidenceReader:
    def __init__(self, primary):
        self.primary = primary

    def late_score(self, market, target, symbol, now):
        with projected_reads(self.primary):
            path = model_routes(self.primary).get(symbol)
            if path is not None and MARKETS.get(symbol) == market:
                return _score_at(path, symbol, market, target, now)
        return None

    def __call__(self, market, target, now, due):
        # An unreadable score/report snapshot cannot silence an independently bound source receipt.
        from .market_notifications import _unverified_evidence
        try:
            with projected_reads(self.primary):
                result = self._packet(market, target, now, due)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error):
            result = _unverified_evidence(self.primary, market, target)
        return self.with_source_notices(result, now)

    def with_source_notices(self, result, now):
        market = result['market']
        from .notification_corrections import outstanding_source_since
        from .source_notices import read_source_notices
        try:
            since = outstanding_source_since(self.primary, market, now=now)
            result['source_notices'] = read_source_notices(self.primary, now, market=market,
                                                          since=since if since and since <= now else None)
            if result['source_notices']:
                from .incident_history import apply_source_notices
                result['issue_groups'] = apply_source_notices(result['issue_groups'], result['source_notices'])
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error) as exc:
            # A notice projection failure cannot invalidate independently verified original scores.
            result['source_notices'] = []
            result['source_notice_read_error'] = type(exc).__name__
        return result

    def _packet(self, market, target, now, due):
        from .issue_explanations import build_groups, implementation_files, policy_version, read_context
        policy = policy_version()
        registered = model_routes(self.primary)
        routes = {s: registered[s] for s in MARKETS if s in registered and MARKETS[s] == market}
        activation_guards: dict[str, str | None] = {}
        for symbol, path in routes.items():
            if not path.exists():
                continue
            try:
                with connection(path, readonly=True) as conn:
                    tables = _tables(conn)
                    if 'model_activation' in tables:
                        from .x0599_runtime import activation_valid
                        try:
                            activation_valid(conn)
                        except (OSError, ValueError, KeyError, TypeError) as exc:
                            files = implementation_files([{'rule': 'current_score', 'status': 'action',
                                                           'actual': {'reason': str(exc)}}])
                            activation_guards[symbol] = ('研究观察模型计算实现变化，须重新核验：' + '、'.join(files)
                                                         if files else '模型版本或原核验资料尚未通过复核')
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                # Let the score read report this model's unavailable evidence and keep the other symbols.
                activation_guards[symbol] = None
        with connection(self.primary, readonly=True) as conn:
            row = conn.execute("SELECT run_id,finished_at,json_extract(payload,'$.execution_status') execution_status,json_extract(payload,'$.daily_health') daily_health,json_extract(payload,'$.input_fingerprint') input_fingerprint,json_extract(payload,'$.failure') failure FROM quality_reports WHERE finished_at<=? ORDER BY finished_at DESC,rowid DESC LIMIT 1", (now.isoformat(),)).fetchone() if 'quality_reports' in _tables(conn) else None
            from .incident_history import read_authorization_issues
            recent = [i for i in read_authorization_issues(conn, now) if any(MARKETS.get(s) == market for s in i['assets'])]
            report = {**dict(row), 'daily_health': json.loads(row['daily_health'] or '{}'),
                      'failure': json.loads(row['failure'] or 'null')} if row else {}
            inspection = conn.execute("SELECT id,status,started_at,finished_at FROM runs WHERE mode LIKE 'quality_%' AND started_at<=? ORDER BY rowid DESC LIMIT 1", (now.isoformat(),)).fetchone()
        from .daily_health import report_validity
        from .quality_store import input_fingerprint
        with connection(self.primary, readonly=True) as conn:
            inputs = input_fingerprint(conn) if report.get('input_fingerprint') is not None else None
            from .inspection_recovery import current_daily
            if report:
                report['daily_health'] = current_daily(conn, report, now)
        validity, _ = report_validity(report, now, {market: {'expected_session': target}}, inputs)
        with connection(self.primary, readonly=True) as conn:
            changed_at = _changed_since(conn, report['finished_at'], now) if validity and report else None
        progress = inspection_state(report, inspection, validity, now, due, changed_at=changed_at)
        from .yahoo_cooldown import YahooCooldown
        cooldown = YahooCooldown(self.primary.parent / 'provider-state').status(now)
        scores = []
        for symbol, path in routes.items():
            item = _score_at(path, symbol, market, target, now, activation_guards.get(symbol, ''))
            scores.append(item)
        symbols = {a['symbol'] for a in ASSETS if a['market'] == market}
        daily = report.get('daily_health') or {}
        incidents = []
        retained_checks: list = []
        for issue in daily.get('incidents', []):
            if issue['scope'] != 'today' or not symbols.intersection(issue.get('assets', [])):
                continue
            # A carried failure was not rechecked in this run. Current score attempts
            # below provide independent evidence even if the entire inspection failed.
            checks = [c for c in issue.get('checks', []) if c.get('evaluated_in_run') is not False]
            retained_checks.extend(c['key'] for c in issue.get('checks', []) if c.get('evaluated_in_run') is False)
            if issue.get('checks') and not checks:
                continue
            incidents.append({k: issue.get(k) for k in ('id', 'source', 'category', 'verification', 'assets', 'datasets', 'repair_keys', 'checks', 'extent')}
                             | {'checks': checks, 'summary': clean(issue.get('summary')), 'handling': clean(issue.get('handling'))})
        inspected = progress['status'] == 'current'
        if progress['status'] in {'failed', 'overdue'}:
            incidents.append({'id': 'inspection:' + market, 'source': '程序检查', 'category': 'inspection',
                              'summary': progress['summary'], 'assets': sorted(symbols), 'repair_keys': [],
                              'checks': [{'key': 'inspection:' + market, 'dataset': '', 'field': 'inspection',
                                          'rule': 'inspection_status', 'status': 'action', 'target': target,
                                          'actual': progress}]})
        result = {'market': market, 'session': target, 'scores': scores,
                  'has_models': bool(routes),
                  'report_id': report.get('run_id'), 'checked_at': report.get('finished_at'),
                  'inspection': progress,
                  'incidents': incidents, 'retained_checks': retained_checks, 'ready': inspected and not retained_checks and bool(scores) and all(s['status'] == 'current' for s in scores) and not incidents,
                  'attempted': inspected or now >= due + ATTEMPT_GRACE,
                  'repairable': [{'incident_id': i['id'], 'keys': i['repair_keys']} for i in incidents if i['repair_keys']]}
        result['source_cooldown'] = {k: cooldown.get(k) for k in ('status', 'retry_at')}
        check_keys = sorted({c['key'] for i in incidents for c in i.get('checks', [])})
        context = read_context(self.primary, now, result['report_id'], check_keys=check_keys)
        context['models'] = {s: m for s, m in context['models'].items() if MARKETS.get(s) == market}
        for score in scores:
            model = context['models'].setdefault(score['symbol'], {'dependencies':{},'version':score.get('model_version')})
            model['session_status'] = {'target':target,'status':score['status']}
            if score['status'] == 'current':
                model['verified_score'] = {k:score[k] for k in ('date','score','record_id','model_version')}
        result['models'] = context['models']
        result['policy_version'] = policy
        result['attempts'] = [a for a in context['attempts'] if any(
            a['dataset'] in i.get('datasets', []) for i in incidents)]
        if report.get('run_id') and any(s.get('missing_inputs') for s in scores):
            with connection(self.primary, readonly=True) as conn:
                _mark_publisher_wait(conn, scores, report['run_id'], now)
        for score in scores:
            error = activation_guards.get(score['symbol'])
            if not error or any(c.get('dataset') == score['symbol'] + ':model'
                    and c.get('rule') == 'current_score' and c.get('target') == target
                    and isinstance(c.get('actual'), dict) and c['actual'].get('reason') == error
                    for c in context['checks']):
                continue
            source = str(score.get('model_version') or score['symbol']) + '必需输入与计算'
            check_key = digest([score['symbol'], 'current_score', 'live_activation_guard'])
            check = {'key': check_key, 'dataset': score['symbol'] + ':model', 'field': 'score',
                     'rule': 'current_score', 'status': 'action', 'target': target, 'source': source,
                     'actual': {'date': score.get('date'), 'reason': error},
                     'evidence': {'kind': 'live_model_activation_guard'}}
            incidents.append({'id': digest([check_key, target, source]), 'source': source,
                              'category': 'compatibility', 'scope': 'today', 'verification': 'confirmed',
                              'assets': [score['symbol']], 'datasets': [check['dataset']],
                              'summary': error, 'repair_keys': [], 'checks': [check]})
        from .market_notifications import session_brief_time
        brief_due = now >= session_brief_time(market, target)
        for score in scores:
            append_score_issue(incidents, score, target, due=brief_due)
        from .incident_history import project_ai_input_issues
        presented = list(incidents)
        project_ai_input_issues(self.primary, market, target, now, presented)
        result['issue_groups'] = build_groups(
            presented, checks=context['checks'], models=context['models'],
            attempts=result['attempts'], cooldown=cooldown, recent=recent, now=now, primary=self.primary)
        for score in scores:
            block = next((g for g in result['issue_groups'] if g['status'] != 'recovered'
                          and score['symbol'] in g.get('blocking', [])), None)
            if block and score['status'] == 'current':
                score.update(status='blocked', score=None, labels=[], reason=block['cause'] or block['title'])
        protected = {m['incident_id'] for g in result['issue_groups'] if g['kind'] in {'compatibility', 'protection'}
                     for m in g['members']}
        result['repairable'] = [r for r in result['repairable'] if r['incident_id'] not in protected]
        keys = [c['key'] for i in incidents for c in i.get('checks', [])][:24]
        result['details'] = []
        if keys and report:
            with connection(self.primary, readonly=True) as conn:
                placeholders = ','.join('?' for _ in keys)
                for row in conn.execute(f"""SELECT json_extract(j.value,'$.key') key,
                    json_extract(j.value,'$.dataset') dataset,json_extract(j.value,'$.field') field,json_extract(j.value,'$.status') status,
                    json_extract(j.value,'$.target') target,json_extract(j.value,'$.actual') actual,
                    json_extract(j.value,'$.expected') expected,json_extract(j.value,'$.evidence.release_evidence') release
                    FROM quality_reports r,json_each(diagnostic_checks(r.payload)) j
                    WHERE r.run_id=? AND json_extract(j.value,'$.key') IN ({placeholders})""", [report['run_id'], *keys]):
                    result['details'].append({key: clean(row[key]) for key in row.keys()})
        # A new report ID alone is not new diagnostic evidence. Identity and
        # values still enter the cache key above and are preserved for audit.
        result['fingerprint'] = digest({
            **{k: result[k] for k in ('incidents', 'details', 'policy_version', 'ready', 'attempted')},
            # Display copy must not reopen a diagnosis or invalidate a repair command.
            'scores': [{k: v for k, v in s.items() if k != 'quant_basis'} for s in scores],
            'source_outcomes': [{k: a.get(k) for k in ('dataset', 'status', 'reason', 'interface')}
                                for a in result['attempts']]})
        return result
