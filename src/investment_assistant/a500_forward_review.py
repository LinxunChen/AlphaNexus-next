"""Verify scheduled A500 candidates against the original source, cutoff, admission and scalar formula."""
import gzip
import hashlib
import json
import math
import re
import sqlite3
import zlib
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from . import a500_pb_cycle_model as model
from . import factor_pb_receipts as receipts
from .factor_production import _active_route
from .factor_production_inputs import recompute_quant
from .market_clock import calendar, sessions, timing
from .market_notifications import score_deadline, session_brief_time
from .observation_models import explain_model
from .pipeline import digest
from .scoring_input_guard import quant_check
from .storage import connection

ROOT = Path(__file__).resolve().parents[2]
PLAN = ROOT / 'config/factor-library/a500-pb-qualification-preregistration-20261209.json'
IMPACT_REPORT = ROOT / 'data/local-artifacts/data-overview-20261210/a500-frozen-append/impact-1702.json'
IMPACT_SHA256 = '9f3454aa2b3e4a56fe49b5cf4364c8fa1d9b5e7179f5f4a76e8c5d4137aaebd5'
FIELDS = {'market800_pb','pb_cycle'}
EXPECTED_REJECTION = '当期暂停出分：中证800市净率与冻结值的重叠区间缺失或修订超出核验范围'
EVIDENCE_ERRORS = (AttributeError, EOFError, IndexError, KeyError, OSError, TypeError, ValueError, sqlite3.Error, zlib.error)


def check(condition, missing):
    if not condition:
        raise ValueError(missing)

def instant(text):
    t = datetime.fromisoformat(text)
    check(t.utcoffset() is not None, '时刻缺少时区')
    return t

def catalog_source_witnesses(inventory, grid):
    exchange = calendar(model.MARKET)
    witnesses: dict[tuple, dict] = {}
    for original in sorted(inventory, key=lambda r:instant(r['received_at'])):
        raw, values = receipts.raw_receipt(Path(original['path']), set(grid))
        check(raw == original, '原始供应商凭据变化')
        at = instant(raw['received_at'])
        local_day = at.astimezone(exchange.tz).date().isoformat()
        is_close = local_day in values and at >= exchange.session_close(local_day).to_pydatetime()
        for day,value in values.items():
            if day < local_day or day == local_day and is_close:
                witnesses.setdefault((day,value), raw)
    return witnesses

def worker_attempt(conn, run, day):
    complete = run['status'] == 'complete'
    if complete:
        row = conn.execute("""SELECT payload FROM score_attempts WHERE target=? AND attempted_at=?
                              AND status='complete' AND json_extract(payload,'$.admission.event_id')=?""",
                           (day,run['finished_at'],run['id'])).fetchall()
        check(len(row)==1, '缺少本班次的成功出分记录')
        attempt=json.loads(row[0][0])
        a=attempt['admission']
        original=conn.execute("""SELECT payload FROM score_records WHERE id=? AND symbol=? AND date=?
            AND model_version=? AND record_kind='original'""",(a['record_id'],model.SYMBOL,day,model.VERSION)).fetchone()
        stored=conn.execute('SELECT payload FROM score_admissions WHERE id=?',(a['id'],)).fetchone()
        check(stored and json.loads(stored[0])==a and a['status']=='passed' and a['target']==day
              and a['id']==digest({k:v for k,v in a.items() if k!='id'}) and original
              and json.loads(original[0])==a['input_qualification']['candidate']
              and a['record_id']==attempt['record_id'] and a['snapshot_id']==json.loads(original[0])['input_snapshot_id'],
              '本班次的原分、快照或评分回执不一致')
        return a
    items = conn.execute("""SELECT * FROM score_attempts WHERE target=? AND attempted_at=? AND status='missing'
                           AND reason=?""",(day,run['finished_at'],run['reason'])).fetchall()
    check(len(items)==1 and run['status']=='failed', '缺少唯一的失败作业与评分尝试')
    attempt=json.loads(items[0]['payload'])
    a=attempt['admission']
    check(attempt['status']=='missing' and attempt['target']==day and attempt['reason']==run['reason']
          and a['event_id']==run['id'] and a['target']==day and a['model_version']==model.VERSION
          and a['status']=='blocked' and a['record_id'] is None and a['id']==digest({k:v for k,v in a.items() if k!='id'}),
          '评分停算身份或指纹不符')
    row=conn.execute('SELECT * FROM score_admissions WHERE id=?',(a['id'],)).fetchone()
    check(row and json.loads(row['payload'])==a and all(row[k]==a[k] for k in
          ('target','checked_at','model_version','snapshot_id','record_id')), '正式准入回执缺失或不一致')
    return a

def rejected(journal, run, admission, day):
    match = re.fullmatch(re.escape(EXPECTED_REJECTION)+r'；拒收回执 ([0-9a-f]{64})',run['reason'] or '')
    check(match and journal.is_file(), '当时记录拒收，缺少本批原始回执')
    assert match is not None
    check(admission['snapshot_id'] is None, '采集拒收时关联了评分快照')
    with closing(sqlite3.connect(journal.as_uri()+'?mode=ro',uri=True)) as conn:
        row=conn.execute('SELECT evidence FROM events WHERE sha256=? AND target=?',(match[1],day)).fetchone()
        check(row,'本批原件事件缺失')
        event=json.loads(row[0])
        check(digest(event)==match[1] and (event['schema'],event['asset'],event['subject'],event['field'],event['endpoint'],
              event['target'],event['limit']) == ('a500-pb-rejected-v1',model.SYMBOL,'000906','pb.mcw','cn/index/fundamental',day,1e-5),
              '拒收原件指纹或口径不符')
        check(event['baseline']['seed_sha256']==receipts.SEED_HASH and len(event['overlap'])==6
              and len({x['date'] for x in event['overlap']})==6, '拒收比较基准缺失')
        check(any(x['status'] in ('row_absent','null') and x['received'] is None
                  or x['status']=='revision_exceeds_limit' and abs(x['received']-x['old'])>1e-5
                  for x in event['overlap']), '缺少超过原阈值或缺行的比较')
        calls=event['calls']
        check(calls and calls[-1]['end_date']==day,'拒收请求的结束日不符')
        values={}
        for call in calls:
            check(call['provider_code']==1 and re.fullmatch(r'[0-9a-f]{64}',call['decoded_body_sha256'] or ''),
                  '供应商响应的业务码或正文指纹缺失')
            check(instant(run['started_at'])<=instant(call['requested_at'])<=instant(call['received_at'])<=instant(run['finished_at']),
                  '收件时点不在该次调度内')
            zipped=conn.execute('SELECT body_gzip FROM objects WHERE sha256=?',(call['object_sha256'],)).fetchone()
            check(zipped,'拒收正文缺失')
            body=gzip.decompress(zipped[0])
            check(hashlib.sha256(body).hexdigest()==call['object_sha256'],'拒收正文指纹不符')
            payload=json.loads(body)
            if call['representation']=='decoded_http_body':
                check(call['decoded_body_sha256']==call['object_sha256'] and payload['code']==1,'未绑定原始供应商成功响应')
                payload=payload['data']
            else:
                check(call['representation']=='allowlisted_rows','未知的拒收留证格式')
            for r in payload:
                d=r['date'][:10]
                check(r['stockCode']=='000906' and call['start_date']<=d<=call['end_date'] and d not in values,
                      '拒收响应主体或日期不符')
                values[d]=r.get('pb.mcw')
        for diff in event['overlap']:
            check(values.get(diff['date'])==diff['received'] and
                  (diff['date'] in values)==(diff['status']!='row_absent'),'已保存响应与拒收差额不符')
    return {'state':'source_rejection_verified','receipt_id':match[1],'response_count':len(calls),
            'calls':calls,'baseline':event['baseline'],'overlap':event['overlap'],'dates':sorted(values),
            'representations':[c['representation'] for c in calls],
            'differences':[r for r in event['overlap'] if r['status'] != 'matched']}


def matching_impact(primary, route, admission, proof, now):
    """Match a verified natural delivery to the independently audited two complete score windows."""
    from .factor_catalog import _release, eligible_fields
    body = IMPACT_REPORT.read_bytes()
    check(hashlib.sha256(body).hexdigest() == IMPACT_SHA256, '两版五年窗口复核凭据变化')
    review = json.loads(body)
    day = admission['target']
    check(instant('2026-12-10T17:15:00+08:00') <= now and day == review['day']
          and planned(primary,day) and route['model_definition_id'] == review['model_definition_id']
          and route['model_version'] == review['model'] and review['symbol'] == model.SYMBOL
          and review['same_display'] and not review['monthly_signal_day']
          and review['blocked_quant_fields'] == sorted(FIELDS)
          and all(r['points_by_cutoff'] == model.WINDOW for r in review['versions'].values()),
          '缺少当时可用的同交易日、同模型复核')
    reason, = admission['reasons']
    check(reason['rule'] == 'required_inputs' and reason['reason'] == EXPECTED_REJECTION+'；拒收回执 '+proof['receipt_id']
          and reason.get('source_failure') == dict(stage='fetch',classification='unclassified',
              error_type='ValueError',error_chain=['ValueError'],retryable=False)
          and admission.get('input_qualification') is None and admission.get('price_assessment') is None,
          '当次准入有其他故障')
    call, = proof['calls']
    days = review['complete_request_days']
    check(call['representation'] == 'decoded_http_body' and call['provider_code']==1
          and call['decoded_body_sha256']==call['object_sha256']==review['source_response_sha256']
          and call['start_date']==days[0] and call['end_date']==day and proof['dates']==days
          and proof['overlap']==review['overlap'] and proof['baseline']==review['prior_cache'],
          '本批供应商正文、字段、交易日、前置缓存或重叠差异不同')
    directory=primary.parent/(model.VERSION+'-inputs')/'market800-pb'
    base=review['prior_cache']
    stored=directory/(base['previous_verified_receipt']+'.json')
    old_files=(directory/'last-verified.json',primary.parent/
               'local-artifacts/a500-pb-revision-followup-20261209/local-vintage/inputs-frozen-state.json')
    check(any(p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest()==base['state_file_sha256'] for p in old_files)
          and digest(json.loads(stored.read_bytes()))==base['previous_verified_receipt'], '前置冻结状态或原件缺失')
    for at in (instant(admission['checked_at']),now):
        check(_release(at) and not any(r['field'] in FIELDS and r.get('model') in (None,model.VERSION)
              for r in eligible_fields(at,model.SYMBOL,'量化评分')), '两项输入的现有用途资格不同')
    return review

def candidate(conn, run, admission, day, window, witnesses, route, cutoff, inputs_root, *, check_revision=False):
    q=admission['input_qualification']
    sid=admission['snapshot_id']
    scored=admission['status']=='passed'
    table='score_snapshots' if scored else 'score_qualification_snapshots'
    row=conn.execute(f'SELECT * FROM {table} WHERE id=?',(sid,)).fetchone()
    check(row and (scored or row['collected_at']==admission['checked_at']), '冻结的用途准入快照缺失')
    snap=json.loads(row['payload'])
    check(digest(snap)==sid==q['snapshot_sha256'] and snap['kind']=='current_capture'
          and snap['requested_target']==day and snap['symbol']==model.SYMBOL and not (set(snap.get('source_errors',{})) - {'cash'}),
          '快照指纹、目标、种类或原件完整性不符')
    capture=Path(snap['capture_path'])
    capture=(capture if capture.is_absolute() else ROOT/capture).resolve()
    check(capture.parent == inputs_root and re.fullmatch(r'[0-9a-f]{64}\.json',capture.name), '采集包不在模型原件目录')
    original=json.loads(capture.read_bytes())
    check(digest(original)==capture.stem and original['snapshot']=={k:v for k,v in snap.items() if k!='capture_path'},
          '采集包与冻结快照不符')
    pb=snap['series']['market800_pb']
    source=original['market800_pb']
    check((pb['object'],pb['source'],pb['unit'],pb['source_version'])==
          ('000906','lixinger','times','cn/index/fundamental;pb.mcw;v1')
          and source['parameters']['endDate']==day and source['parameters']['stockCodes']==['000906']
          and source['parameters']['metricsList']==['pb.mcw'] and source['endpoint']=='cn/index/fundamental'
          and source['seed_sha256']==receipts.SEED_HASH and source['collected_at']==pb['collected_at'],
          '中证800供应商交付未与此冻结包绑定')
    check(instant(run['started_at'])<=instant(pb['collected_at'])<=instant(snap['collected_at'])
          <=instant(q['checked_at'])<=instant(admission['checked_at'])<=instant(run['finished_at'])<=cutoff,
          '自然班次的采集、冻结或落库超出截止')
    check(instant(run['started_at'])>=calendar('CN').session_close(day).to_pydatetime()
          and run['mode']==model.VERSION+'-scheduled', '不是收盘后的自然调度')
    definition = model.validate_snapshot(snap,day,instant(q['checked_at']))
    check(definition==route['model_definition_id']==q['candidate']['model_definition_id']
          and q['candidate']['symbol']==model.SYMBOL and q['candidate']['model_version']==model.VERSION,
          '模型交易日或定义不符')
    check((q['status']=='passed' and scored and not q['invalid'] or
           q['status']=='blocked' and not scored and set(q['invalid'])==FIELDS) and not q['unverified'] and
          q==quant_check(q['candidate'],snap,instant(q['checked_at'])), '停算原因超出两项登记的用途资格，或回放不一致')
    explained={**q['candidate'],**explain_model(model,snap,day)}
    replay=recompute_quant(explained,snap)
    check(all(replay[k] for k in ('inputs_match','score_matches','factors_match'))
          and q['candidate']['factors']==(explained['factors'] if scored else model.calculate(snap,day)), '候选输入、因子与原计算不符')
    values={p['date']:p['value'] for p in pb['observations']}
    check(len(values)==len(pb['observations']), '冻结 PB 日期重复')
    if check_revision:
        run_clock = timing(instant(run['started_at']), 'CN')
        check(run_clock['eligible'] and run_clock['expected_session'] == day, '作业不在当日自然收件时段')
        verify_source_revision(source, values, inputs_root / 'market800-pb')
    raw, derived=receipts.assess_window(window,values,witnesses,cutoff)
    fields={f['field']:f for f in q['fields']}
    check(len(q['fields'])==2 and set(fields)==FIELDS
          and fields['market800_pb']['observation_date']==window[-1] and fields['market800_pb']['adopted_session']==day
          and fields['market800_pb']['value']==raw['value'] and fields['market800_pb']['collected_at']==pb['collected_at']
          and fields['pb_cycle']['observation_date']==day and fields['pb_cycle']['value']==replay['value'],
          '实际采用的日期或字段值与冻结窗口不符')
    check(raw['timely'] and derived['timely'] and len(window)==model.WINDOW
          and all(math.isfinite(values[d]) and values[d]>0 for d in window)
          and math.isclose(derived['value'],replay['value'],abs_tol=1e-8,rel_tol=0),
          '缺少完整的按时合口径供应商窗口，或独立标量计算不同')
    return {'state':'timely_frozen_candidate','production_original':scored,'snapshot_id':sid,'capture_id':capture.stem,
            'policy':source.get('comparison_policy'),'candidate_value':derived['value'],
            'received_at':max((r['received_at'] for r in source.get('delivery_times',())),default=source['collected_at']),
            'pb':raw['value'],
            'observation_date':raw['observation_date'],'covered_points':derived['points_by_cutoff'],
            'window_sha256':derived['window_sha256']}


def verify_source_revision(source, values, directory):
    """Use the installed source review and the same six observations from this capture."""
    from . import a500_pb_cycle_sources as adapter
    if source.get('frozen_append'):
        verify_frozen_append(adapter, source, values, directory)
        return
    archive = getattr(adapter, 'revision_archive', None)
    review = getattr(adapter, 'REVIEW', None)
    if not callable(archive) or not isinstance(review, dict):
        raise ValueError('缺少对应历史版本的市净率修订核验器')
    marker = source['reviewed_revision']
    # The adapter may create a transition only if expected=None. This reader
    # requires an existing, nonempty marker and only calls its read-only branch.
    check(isinstance(marker, dict) and marker.get('transition_sha256')
          and archive(directory, expected=marker) == marker
          and instant(marker['adopted_at']) <= instant(source['collected_at'])
          and values[review['date']] == review['new'], '当时采用的市净率修订缺少核准原件')
    diffs = source['overlap_differences']
    rows = {r['date'][:10]:r.get('pb.mcw') for r in source['rows'] if r['stockCode'] == '000906'}
    check(len(diffs) == 6 and all(abs(delta) <= 1e-5 and rows[day] - values[day] == delta
                                  for day, delta in diffs.items()), '供应商原件与冻结的重叠值仍有未核准修订')
    for change in source.get('overlap_revisions', ()):
        day = change['date']
        check(day in diffs and rows[day] == change['received']
              and str(Decimal(str(change['received'])) - Decimal(str(change['old']))) == change['difference'],
              '修订与原始回执不一致')
        if change['disposition'] == 'adopted_reviewed_revision':
            check((day,change['old'],change['received']) == (review['date'],review['old'],
                  review['new']) and values[day] == change['received'], '出现尚未核定的修订')
        else:
            check(change['disposition'] == 'original_retained_within_existing_tolerance'
                  and abs(change['received'] - change['old']) <= 1e-5 and values[day] == change['old'],
                  '出现未经核验的差额')


def daily_input_receipt(record, snapshot, now):
    """Bind today's score to the actual post-close delivery, adopted window and frozen original."""
    from .a500_pb_cycle_sources import LATEST_SCHEMA, frozen_review, receipt_model
    day = record['date']
    active = receipt_model(record.get('model_version', model.VERSION))
    definition = active.validate_snapshot(snapshot,day,now)
    check(snapshot['kind']=='current_capture' and record['model_definition_id']==definition,
          '缺少当前班次的 A500 市净率原件或模型版本不同')
    capture = Path(snapshot['capture_path'])
    if not capture.is_absolute():
        capture = ROOT / capture
    original = json.loads(capture.read_bytes())
    check(digest(original)==capture.stem and original['snapshot']=={k:v for k,v in snapshot.items() if k!='capture_path'},
          '评分使用的市净率快照与采集原件不一致')
    source = original['market800_pb']
    pb = snapshot['series']['market800_pb']
    check(source.get('comparison_policy')==LATEST_SCHEMA and source['parameters']['endDate']==day
          and source['parameters']['stockCodes']==['000906'] and source['parameters']['metricsList']==['pb.mcw']
          and source['endpoint']=='cn/index/fundamental' and source['collected_at']==pb['collected_at']
          and source['seed_sha256']==receipts.SEED_HASH, '缺少对应交易日中证800市净率的新版收件记录')
    close = calendar('CN').session_close(day).to_pydatetime()
    cutoff = min(now, score_deadline('CN',day))
    times = source['delivery_times']
    check(times and all(close<=instant(t['requested_at'])<=instant(t['received_at'])<=cutoff for t in times),
          f"当日收盘至{score_deadline('CN',day):%H:%M}之间没有收到这批中证800市净率")
    values = {r['date']:r['value'] for r in pb['observations']}
    verify_source_revision(source,values,capture.parent/'market800-pb')
    review = frozen_review(capture.parent/'market800-pb',source['frozen_append'])['review']
    check(review['model_definition_id']==definition and review['window_end']==sorted(values)[-1-active.LAG],
          '市净率收件的模型或窗口与本次评分不一致')
    return dict(policy=LATEST_SCHEMA, receipt=source['frozen_append']['sha256'], capture=capture.stem,
                received_at=max(instant(t['received_at']) for t in times).isoformat())


def verify_frozen_append(adapter, source, values, directory):
    marker = source['frozen_append']
    target = source['parameters']['endDate']
    check(marker['target']==target and source['comparison_policy'] in (adapter.APPEND_SCHEMA,adapter.LATEST_SCHEMA)
          and not source.get('reviewed_revision'), '冻结追加方式或日期不同')
    event = adapter.frozen_review(directory,marker)
    check(event['schema'] == source['comparison_policy'], '原始收件与修订规则不同')
    check((event['asset'],event['subject'],event['field'],event['endpoint']) ==
          (model.SYMBOL,'000906','pb.mcw','cn/index/fundamental'), '冻结追加的标的或来源不同')
    base=event['baseline']
    active=adapter.receipt_model(base.get('scoring_model', model.VERSION))
    path=adapter.append_journal(directory,target).resolve()
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        def material(key):
            row=db.execute('SELECT body_gzip FROM objects WHERE sha256=?',(key,)).fetchone()
            raw=gzip.decompress(row[0])
            check(hashlib.sha256(raw).hexdigest()==key, '冻结比较原件损坏')
            return raw
        if event['schema'] == adapter.LATEST_SCHEMA and base['previous_verified_receipt'] is None:
            check(base['state_content_sha256'] is None and base['state_file_sha256'] is None
                  and base['seed_sha256'] == adapter.SEED_HASH, '起始版本与登记原件不符')
            state: dict = {'content': {'values': {}}}
        else:
            state=json.loads(material(base['prior_state_bytes']))
            check(base['state_file_sha256']==base['prior_state_bytes'] and state['sha256']==digest(state['content'])
                  ==base['state_content_sha256'] and state['content']['seed_sha256']==base['seed_sha256']==receipts.SEED_HASH
                  and state['content']['receipt']==base['previous_verified_receipt']
                  ==digest(json.loads(material(base['prior_receipt_bytes']))), '前置冻结状态或收件损坏')
        deliveries=[]
        delivered={}
        grid=sessions(model.PB_START,target,'CN')
        for call in event['calls']:
            check(call['representation']=='decoded_http_body' and call['provider_code']==1
                  and call['object_sha256']==call['decoded_body_sha256']
                  and instant(call['requested_at'])<=instant(call['received_at'])<=instant(source['collected_at']),
                  '未查到截止前的原始成功响应')
            raw=material(call['object_sha256'])
            body=json.loads(raw)
            check(body['code']==1,'来源拒收')
            rows=body['data']
            q=dict(stockCodes=['000906'],metricsList=['pb.mcw'],startDate=call['start_date'],endDate=call['end_date'])
            deliveries.append((q,rows,dict(call,original=raw)))
            delivered.update(adapter.parse_rows(rows,q['startDate'],q['endDate'],set(grid)))
    check([q for q,_,_ in deliveries]==source['requests'] and [r for _,rows,_ in deliveries for r in rows]==source['rows'],
          '本次收件的对象、字段、区间或原值不符')
    earlier=state['content'].get('frozen_append')
    prior_review=adapter.frozen_review(directory,earlier)['review'] if earlier else {}
    bounds=prior_review.get('retained_ranges',{})
    old={**adapter.frozen_pb(),**state['content']['values']}
    correction = base.get('correction_policy')
    check(correction in (None, adapter.CORRECTION_POLICY), '未知的修订恢复规则')
    if event['review'].get('restored_refusals'):
        bounds, restored = adapter.checked_refusal_bounds(directory, grid[-active.WINDOW-active.LAG], bounds,
            base['prior_refusals'], prior_review, old, delivered, deliveries, correction=bool(correction))
        check(restored == event['review']['restored_refusals'], '拒收批次的恢复依据与本次原件不符')
    elif event['schema'] == adapter.LATEST_SCHEMA:
        bounds,_ = adapter.refusal_bounds(directory,grid[-active.WINDOW-active.LAG],bounds,base['prior_refusals'])
    refs = sorted(set(base.get('prior_refusals', ())) - set(prior_review.get('restored_refusals', ())))
    review=adapter.compare_frozen(grid,old,delivered,deliveries,bounds,policy=event['schema'],previous_review=prior_review,
                                  directory=directory, prior_refusals=refs, state_sha=base.get('state_file_sha256'),
                                  scoring_model=active, latest_valid=base.get('revision_mode') == 'latest_valid')
    if event['review'].get('restored_refusals'):
        review['restored_refusals'] = restored
    if event['schema'] == adapter.LATEST_SCHEMA:
        actual = source['delivery_times']
        check(len(actual)==len(event['calls']) and all(
            clock['decoded_body_sha256']==call['object_sha256'] and
            instant(clock['requested_at'])<=instant(clock['received_at'])<=instant(source['collected_at'])
            for clock,call in zip(actual,event['calls'], strict=False)), '本次收件时间或原件不符')
    overlap=sorted(d for d in grid if old.get(d) is not None)[-6:]
    check(event['overlap']==adapter.overlap_differences(overlap,old,delivered,policy=event['schema'])
          and review==event['review']
          and values=={d:review['appended'].get(d,old.get(d)) for d in grid}
          and source['overlap_differences']=={d:(delivered[d]-values[d] if delivered.get(d) is not None else None) for d in overlap},
          '冻结历史、追加值或实算影响与本次收件不一致')


def registered_days(primary):
    path = primary.parent / 'local-artifacts/a500-pb-qualification-20261209/preregistration.json'
    registered = json.loads(path.read_bytes())
    contents = PLAN.read_bytes()
    plan = json.loads(contents)
    check(registered['file_sha256'] == hashlib.sha256(contents).hexdigest() and registered['content'] == plan
          and registered['sha256'] == digest(plan) and plan['all_sessions_required']
          and plan['sessions'] == sessions(plan['validation_start'], plan['validation_end'], 'CN')
          and len(plan['sessions']) == plan['minimum_sessions']
          and {r['rule']['field'] for r in plan['candidates'].values()} == FIELDS,
          '预登记的市场、日期或字段发生变化')
    return plan['sessions']


def planned(primary, day):
    try:
        from .a500_pb_cycle_sources import latest_policy
        return day in latest_policy()['sessions'] or day in registered_days(primary)
    except EVIDENCE_ERRORS:
        return False


def scheduled_candidate(primary, admission, now):
    """Re-read the original run before classifying this period as a qualification wait."""
    return _scheduled_capture(primary,admission,now,late=False)


def cutoff_capture(primary, admission, now):
    """At most one deadline verdict per natural session. A later attempt has its own receipt."""
    from .a500_pb_cycle_sources import latest_policy
    day = admission['target']
    deadline = session_brief_time('CN', day)
    cutoff = min(deadline, now)
    try:
        route = _active_route(primary, model.SYMBOL, cutoff)
        check(route and route['model_version'] == model.VERSION, '模型版本不同')
        inputs = (primary.parent / (model.VERSION + '-inputs')).resolve()
        with connection(Path(route['path']),readonly=True) as conn:
            runs = conn.execute("""SELECT * FROM runs WHERE target=? AND mode=?
                AND julianday(finished_at)<=julianday(?) ORDER BY julianday(finished_at),rowid""",
                (day,model.VERSION+'-scheduled',cutoff.isoformat())).fetchall()
            observing = day in latest_policy()['sessions'] and now >= deadline
            if not runs and not observing:
                return None
            run_ids = [r['id'] for r in runs]
            identity = digest([model.SYMBOL,model.VERSION,day,deadline.isoformat(),route['model_definition_id'],run_ids])
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='verified_score_deadlines'").fetchone():
                row = conn.execute('SELECT evidence,sha256 FROM verified_score_deadlines WHERE id=?',(identity,)).fetchone()
                if row:
                    saved = json.loads(row[0])
                    check(digest(saved)==row[1] and saved['identity']==identity, '截止回执损坏')
                    return saved
            grid = sessions(model.PB_START,day,'CN')
            window = grid[-model.WINDOW-model.LAG:-model.LAG]
            witnesses = catalog_source_witnesses(receipts.audit(primary,day,day,cutoff)['sources'],grid) if runs else {}
            arrivals, failures = [], []
            for run in runs:
                try:
                    check(_active_route(primary,model.SYMBOL,instant(run['started_at']))==route, '班次所属模型不同')
                    decision = worker_attempt(conn,run,day)
                    result = candidate(conn,run,decision,day,window,witnesses,route,cutoff,inputs,check_revision=True)
                    if day in latest_policy()['sessions']:
                        check(result['policy']==latest_policy()['schema'], '本班次使用旧规则')
                    arrivals.append(dict(at=run['finished_at'],run_id=run['id'],admission=decision['id'],
                        capture_id=result['capture_id'],snapshot=result['snapshot_id'],policy=result['policy'],
                        received_at=result['received_at'],pb=result['pb'],observation_date=result['observation_date'],value=result['candidate_value'],window_sha256=result['window_sha256'],
                        **({'original_record_id':decision['record_id']} if result['production_original'] else {})))
                except EVIDENCE_ERRORS as exc:
                    failures.append(dict(run_id=run['id'],at=run['finished_at'],reason=run['reason'] or
                                         (str(exc) if type(exc) is ValueError else '复算所需的原件或回执不完整')))
        if not arrivals and not observing:
            return None
        return dict(identity=identity,day=day,symbol=model.SYMBOL,model_version=model.VERSION,
                    definition_id=route['model_definition_id'],cutoff=deadline.isoformat(),arrivals=arrivals,
                    other_attempts=failures,covered_points=model.WINDOW if arrivals else 0)
    except EVIDENCE_ERRORS:
        return None


def record_deadline(primary, now, *, day=None):
    """Write once after the deadline, separately from the immutable runs and business scores."""
    day = day or timing(now,'CN')['expected_session']
    if now < session_brief_time('CN',day) or not planned(primary,day):
        return
    route = _active_route(primary, model.SYMBOL, session_brief_time('CN',day))
    if not route or route['model_version'] != model.VERSION:
        return
    proof = cutoff_capture(primary, {'target':day}, now)
    if proof:
        with connection(Path(route['path']),readonly=True) as conn:
            if (conn.execute("SELECT 1 FROM sqlite_master WHERE name='verified_score_deadlines'").fetchone()
                    and conn.execute('SELECT 1 FROM verified_score_deadlines WHERE id=?',(proof['identity'],)).fetchone()):
                return True
        with connection(Path(route['path'])) as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS verified_score_deadlines(id TEXT PRIMARY KEY,evidence TEXT,sha256 TEXT)')
            conn.execute('INSERT OR IGNORE INTO verified_score_deadlines VALUES(?,?,?)',
                         (proof['identity'],json.dumps(proof),digest(proof)))
        return True


def observe_due_sessions(primary, now, observed):
    """Catch up after a restart using the original cutoff, independent of brief dispatch."""
    from .a500_pb_cycle_sources import latest_policy
    for day in latest_policy()['sessions']:
        if day not in observed and now >= session_brief_time('CN',day):
            if record_deadline(primary,now,day=day):
                observed.add(day)


def _scheduled_capture(primary, admission, now, *, late):
    day = admission['target']
    try:
        if not planned(primary, day):
            return None
        cutoff = session_brief_time('CN', day)
        as_of = now if late else min(cutoff, now)
        route = _active_route(primary, model.SYMBOL, as_of)
        check(route and route['model_version'] == model.VERSION, '当期模型无法核实')
        inputs = (primary.parent / (model.VERSION + '-inputs')).resolve()
        with connection(Path(route['path']), readonly=True) as conn:
            run = conn.execute('SELECT * FROM runs WHERE id=? AND target=? AND mode=? AND julianday(finished_at)<=julianday(?)',
                               (admission['event_id'], day, model.VERSION + '-scheduled', as_of.isoformat())).fetchone()
            check(run and _active_route(primary, model.SYMBOL, instant(run['started_at'])) == route,
                  '未找到截止前同一版本的定时作业')
            if late:
                check(cutoff<instant(run['started_at']), '仅适用截止后的补收')
            check(worker_attempt(conn,run,day) == admission, '定时作业与该笔停算回执不一致')
            attempt_id = conn.execute("SELECT id FROM score_attempts WHERE target=? AND attempted_at=? AND status='missing' AND reason=?",
                                      (day,run['finished_at'],run['reason'])).fetchone()[0]
            original = conn.execute("SELECT 1 FROM score_records WHERE symbol=? AND model_version=? AND date=? "
                                    "AND record_kind='original' AND julianday(observed_at)<=julianday(?) LIMIT 1",
                                    (model.SYMBOL,model.VERSION,day,now.isoformat())).fetchone()
            check(not original, '同日已有新原分，需重新核对评分状态')
            grid = sessions(model.PB_START, day, 'CN')
            end = grid.index(day) - model.LAG + 1
            inventory = receipts.audit(primary, day, day, as_of)['sources']
            witnesses = catalog_source_witnesses(inventory, grid)
            result = candidate(conn, run, admission, day, grid[end-model.WINDOW:end], witnesses, route,
                               as_of, inputs, check_revision=True)
            arrivals = [dict(at=run['finished_at'], capture_id=result['capture_id'], policy=result['policy'],
                             snapshot=result['snapshot_id'], value=result['candidate_value'])]
            reviewed_attempts = {}
            late_captures = [result['capture_id']] if late else []
            late_attempts = [{'id':attempt_id,'at':run['finished_at']}] if late else []
            others = conn.execute('SELECT * FROM runs WHERE target=? AND id!=? AND mode=? '
                                  'AND julianday(finished_at)<=julianday(?)',
                                  (day, run['id'], run['mode'], now.isoformat()))
            for other in others:
                check(other['status'] == 'failed'
                      and _active_route(primary,model.SYMBOL,instant(other['started_at'])) == route,
                      '同日还有其他作业结果需要核实')
                other_decision = worker_attempt(conn,other,day)
                if not other_decision['snapshot_id']:
                    journal=inputs/'market800-pb/rejected-pb.sqlite3'
                    proof=rejected(journal,other,other_decision,day)
                    matching_impact(primary,route,other_decision,proof,now)
                    check(instant(other['finished_at'])<=instant(run['started_at']), '之后出现新的采集拒收')
                    if late:
                        check(instant(other['finished_at'])<=cutoff, '截止后还有另一笔失败')
                    previous_id=conn.execute('SELECT id FROM score_attempts WHERE target=? AND attempted_at=? AND reason=?',
                                             (day,other['finished_at'],other['reason'])).fetchone()[0]
                    reviewed_attempts[other['reason']]={'id':previous_id,'at':other['finished_at']}
                    continue
                check(other['reason']==run['reason'], '同日有其他停算原因')
                if late:
                    check(instant(other['started_at'])>cutoff,'截止前已有其他候选，须复核原截止事实')
                previous=candidate(conn, other, other_decision, day, grid[end-model.WINDOW:end], witnesses, route,
                                   as_of, inputs, check_revision=True)
                arrivals.append(dict(at=other['finished_at'], capture_id=previous['capture_id'], policy=previous['policy'],
                                     snapshot=previous['snapshot_id'], value=previous['candidate_value']))
                if late:
                    check(previous['window_sha256']==result['window_sha256'],'截止后有不同的评分输入窗口')
                    late_captures.append(previous['capture_id'])
                    prior_id=conn.execute('SELECT id FROM score_attempts WHERE target=? AND attempted_at=? AND reason=?',
                                          (day,other['finished_at'],other['reason'])).fetchone()[0]
                    late_attempts.append({'id':prior_id,'at':other['finished_at']})
            last=conn.execute("SELECT max(date) FROM score_records WHERE symbol=? AND model_version=? "
                              "AND record_kind='original' AND julianday(observed_at)<=julianday(?)",
                              (model.SYMBOL,model.VERSION,now.isoformat())).fetchone()[0]
        return {'day': day, 'run_id': run['id'], 'attempt_id':attempt_id, 'finished_at':run['finished_at'],
                'definition_id':route['model_definition_id'], 'admission_id': admission['id'], 'cutoff': cutoff.isoformat(),
                'reviewed_attempts':reviewed_attempts,'last_original':last,
                'arrivals':sorted(arrivals, key=lambda row: instant(row['at'])),
                **({'late_capture_ids':late_captures,'late_attempts':late_attempts} if late else {}),
                **{key: result[key] for key in ('snapshot_id','capture_id','observation_date','covered_points','window_sha256')}}
    except EVIDENCE_ERRORS:
        return None


def rejected_score_input(primary, admission, now):
    """Describe only the supplier response tied to the current run and its stopped score."""
    try:
        day = admission['target']
        active = _active_route(primary, model.SYMBOL, now)
        check(active and active['model_version'] == model.VERSION, '模型不符')
        with connection(Path(active['path']), readonly=True) as conn:
            run = conn.execute('SELECT * FROM runs WHERE id=? AND target=? AND mode=? AND julianday(finished_at)<=julianday(?)',
                               (admission['event_id'],day,model.VERSION+'-scheduled',now.isoformat())).fetchone()
            check(run and worker_attempt(conn,run,day) == admission
                  and _active_route(primary,model.SYMBOL,instant(run['started_at'])) == active, '拒收作业或准入不符')
            journal = (primary.parent/(model.VERSION+'-inputs')/'market800-pb/rejected-pb.sqlite3').resolve()
            proof = rejected(journal,run,admission,day)
            assessed = None
            try:
                impact = matching_impact(primary,active,admission,proof,now)
                deadline = session_brief_time('CN', day)
                others = conn.execute('SELECT * FROM runs WHERE target=? AND mode=? AND julianday(started_at)<=julianday(?)',
                                      (day,run['mode'],now.isoformat())).fetchall()
                attempts = {}
                for other in others:
                    check(other['finished_at'] and instant(other['finished_at']) <= now
                          and _active_route(primary,model.SYMBOL,instant(other['started_at'])) == active,
                          '当日还有其他调度需要核实')
                    a = worker_attempt(conn,other,day)
                    p = proof if a == admission else rejected(journal,other,a,day)
                    matching_impact(primary,active,a,p,now)
                    attempt = conn.execute('SELECT id FROM score_attempts WHERE target=? AND attempted_at=? AND reason=?',
                                           (day,other['finished_at'],other['reason'])).fetchone()
                    attempts[other['reason']] = {'id':attempt[0], 'at':other['finished_at']}
                check(not conn.execute("SELECT 1 FROM score_records WHERE symbol=? AND model_version=? AND date=? "
                        "AND record_kind='original' AND julianday(observed_at)<=julianday(?) LIMIT 1",
                        (model.SYMBOL,model.VERSION,day,now.isoformat())).fetchone(), '当日已有原分')
                last = conn.execute("SELECT max(date) FROM score_records WHERE symbol=? AND model_version=? "
                                    "AND record_kind='original' AND julianday(observed_at)<=julianday(?)",
                                    (model.SYMBOL,model.VERSION,now.isoformat())).fetchone()[0]
                assessed = dict(impact_sha256=IMPACT_SHA256,definition_id=active['model_definition_id'],
                                attempts=attempts,deadline=deadline.isoformat(),overdue=now>=deadline,
                                last_original=last,display=impact['versions']['frozen']['display'])
            except EVIDENCE_ERRORS:
                pass
        changes = []
        for row in proof['differences']:
            if row['status'] in ('row_absent','null') and row['received'] is None:
                changes.append(row['date'] + ' 的市净率缺值')
            elif row['status'] == 'revision_exceeds_limit' and row['old'] > 0 and abs(row['received'] - row['old']) > 1e-5:
                direction = '上调' if row['received'] > row['old'] else '下调'
                pct = abs(100 * (row['received'] - row['old']) / row['old'])
                changes.append(f"{row['date']} 的市净率{direction}约 {pct:.5g}%")
            else:
                return None
        if changes:
            summary = '理杏仁提供的中证 800 数据中，' + '，'.join(changes) + '。'
            if assessed:
                summary += f"修订前后都算出 {assessed['display']} 分，实际持仓未受影响。"
                if assessed['overdue']:
                    summary += '系统当时未在 18:00 前存好验证数据，这一天缺少后台观察样本。'
            else:
                summary += '系统暂停使用这批数据，当天的研究用量化评分缺了一次。'
            return {'receipt':proof['receipt_id'],'day':day,'summary':summary,
                    **({'impact':assessed} if assessed else {})}
    except EVIDENCE_ERRORS:
        return None
