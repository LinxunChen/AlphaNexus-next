"""A dated missed validation remains missed after the actual source and account recover."""
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from . import a500_forward_review as review
from . import a500_pb_cycle_model as model
from . import source_admission
from .history_dispositions import REGISTRY, ROOT, _read, _signature, _verified
from .notification_store import state_path
from .pipeline import digest
from .score_admission import read_admission
from .storage import connection


def _bound_json(path, expected):
    review.check(_verified(str(path),_signature(path),expected),'原件的签认指纹不同')
    return _read(str(path),_signature(path))


def _source_scope(policy):
    symbol=model.SYMBOL
    rules={k:v for k,v in policy['bindings'].items() if k in {'model-price/'+symbol,'model-price/'+symbol+'/tiingo'}
           or k.startswith(('model/'+symbol+'/','opening/'+symbol+'/'))}
    return {'version':policy['version'],'bindings':rules}


def _checked_review(db, key):
    row=db.execute('SELECT payload,reviewed_at FROM model_implementation_reviews WHERE id=?',(key,)).fetchone()
    actual=json.loads(row['payload'])
    review.check(digest(actual)==key and actual['reviewed_at']==row['reviewed_at'], '实现签认记录与指纹不符')
    proof=_bound_json(Path(actual['parity_path']),actual['parity_sha256'])
    review.check(proof['status']=='passed' and proof['daily_path_parity'] is True and proof['original_records_preserved'] is True
          and proof['model_definition_id']==actual['model_definition_id'] and proof['code_sha256']==actual['code_sha256']
          and proof['source_contract_sha256']==actual['source_contract_sha256'],'原模型与实现兼容验收不符')
    return actual,proof


def _compatible_rules(old, new, when):
    from . import factor_catalog as catalog
    before,after=_source_scope(old),_source_scope(new)
    review.check(before['version']==after['version'] and before['bindings'].keys()==after['bindings'].keys(),
                 '来源合同范围变化')
    release=catalog._release(when)
    pairs=(catalog._part(release,'source_replay_compatibility')['bindings']
           if 'source_replay_compatibility' in release['files'] else {})
    for key,prior in before['bindings'].items():
        current=after['bindings'][key]
        if prior==current:
            continue
        review.check(key=='model-price/'+model.SYMBOL and
                     {k:v for k,v in prior.items() if k!='implementation'}=={k:v for k,v in current.items() if k!='implementation'}
                     and pairs.get(key)==[catalog.fingerprint(prior),catalog.fingerprint(current)],
                     '本标的来源或计价方法变化，缺少这一对正式前后版本的兼容证据')


def _checked_implementations(db, fixed, packet_path, first, route, now):
    from .x0599_runtime import activation_valid
    check=review.check
    # Verify the individually signed decision for the natural late capture, independent of today's contract.
    frozen,baseline=_checked_review(db,fixed['current_review'])
    check(frozen['source_contract_sha256']==fixed['approved_contract'] and
          frozen['model_definition_id']==route['model_definition_id']==digest(model.definition()) and
          frozen['code_sha256']['a500_pb_cycle_sources.py']==baseline['collector_sha256']==fixed['current_adapter'],
          '首份迟到收件未绑定相同模型、来源或采集器')
    at_first=db.execute('SELECT id FROM model_implementation_reviews WHERE julianday(reviewed_at)<=julianday(?) '
                        'ORDER BY rowid DESC LIMIT 1',(first['at'],)).fetchone()
    check(at_first and at_first[0]==fixed['current_review'],'首份收件当时适用其他签认')
    old=_bound_json(packet_path.parent/'config/source-admission.json',fixed['approved_contract'])
    check(source_admission._hash(_source_scope(old))==frozen['source_contract_scope_sha256'],'当时的标的来源范围错误')
    # The three pre-deadline refusals used the earlier collector, as recorded by the approved transition.
    prior,_=_checked_review(db,baseline['previous_review'])
    old_cutoff=_bound_json(Path(frozen['parity_path']).with_name('source-admission.json'),prior['source_contract_sha256'])
    check(prior['activation_id']==frozen['activation_id'] and prior['model_definition_id']==frozen['model_definition_id']
          and source_admission._hash(_source_scope(old_cutoff))==prior['source_contract_scope_sha256'],'截止前的来源或模型变化')
    for failed in fixed['verified_rejections']:
        signer=db.execute('SELECT id FROM model_implementation_reviews WHERE julianday(reviewed_at)<=julianday(?) '
                          'ORDER BY rowid DESC LIMIT 1',(failed['finished_at'],)).fetchone()
        check(signer and signer[0]==baseline['previous_review'],'截止前拒收未绑定当时适用的实现')

    stamp=now.isoformat()
    activation=db.execute('SELECT id,payload FROM model_activation WHERE julianday(activated_at)<=julianday(?) '
                          'ORDER BY julianday(activated_at) DESC,rowid DESC LIMIT 1',(stamp,)).fetchone()
    check(activation and digest(json.loads(activation['payload']))==activation['id']==frozen['activation_id'],
          '当时的研究观察激活已经改变')
    rows=db.execute('SELECT id FROM model_implementation_reviews WHERE rowid>'
                    '(SELECT rowid FROM model_implementation_reviews WHERE id=?) AND julianday(reviewed_at)<=julianday(?) '
                    'ORDER BY julianday(reviewed_at),rowid',(fixed['current_review'],stamp)).fetchall()
    # Once a newer deployment exists, the installed files describe a different instant.
    # Only the existence of that boundary is used. Its payload cannot prove or revoke an earlier receipt.
    historical=db.execute('SELECT EXISTS(SELECT 1 FROM model_implementation_reviews WHERE julianday(reviewed_at)>julianday(?)) '
                          'OR EXISTS(SELECT 1 FROM model_activation WHERE julianday(activated_at)>julianday(?))',
                          (stamp,stamp)).fetchone()[0]
    old_originals={(r['id'],r['snapshot'],r['date'],r['score']) for r in baseline['original_replays']}
    previous=frozen
    for row in rows:
        current,after=_checked_review(db,row['id'])
        location=Path(current['parity_path'])
        check(location.parent.name=='after' and after['symbol']==model.SYMBOL and
              current['activation_id']==previous['activation_id']==after['activation_id'] and
              current['model_definition_id']==frozen['model_definition_id'] and
              all(current['code_sha256'][name]==frozen['code_sha256'][name]
                  for name in ('a500_pb_cycle_model.py','a500_pb_cycle_sources.py','x0599_runtime.py')),
              '后续签认与冻结评分、窗口或源实现不一致')
        before=_read(str(location.parent.parent/'before'/location.name),_signature(location.parent.parent/'before'/location.name))
        check(before['source_contract_sha256']==previous['source_contract_sha256'] and
              before['code_sha256']==previous['code_sha256'] and before['activation_id']==current['activation_id']
              and before['model_definition_id']==current['model_definition_id'] and
              all(before[k]==after[k] for k in ('originals','replayed','protected')) and
              old_originals<={tuple(r) for r in after['originals']} and
              set(after['replayed'])=={r[0] for r in after['originals']},'兼容验收没有逐笔保全当时原分和账户')
        # Identical signed bytes are already verified at the earlier review.
        updated=old
        if current['source_contract_sha256']!=previous['source_contract_sha256']:
            # Each immutable rehearsal is timestamped before signing. The signed content hash selects its bytes.
            updated=None
            prepared=location.parents[3]/'rehearsals'
            for policy_path in prepared.glob('*/candidate/config/source-admission.json'):
                stage=policy_path.parents[2].name
                try:
                    created=datetime.strptime(stage,'%Y%m%dT%H%M%S%fZ').replace(tzinfo=UTC)
                except ValueError:
                    continue
                if created<=review.instant(current['reviewed_at']) and _verified(str(policy_path),_signature(policy_path),current['source_contract_sha256']):
                    updated=_read(str(policy_path),_signature(policy_path))
                    break
            check(updated,'缺少签认当时可用的正式来源合同原件')
        check(source_admission._hash(_source_scope(updated))==current['source_contract_scope_sha256'],
              '现行或中间签认与适用来源范围不符')
        _compatible_rules(old,updated,review.instant(current['reviewed_at']))
        previous,old=current,updated
    if not historical and rows:
        from .factor_catalog import _release
        if _release(now) != _release(None) and previous['source_contract_sha256'] != source_admission.load_contract()[1]:
            # Old decisions can be read while a newer candidate is under review. Authenticate the
            # complete archived implementation paired with that decision before using its contract.
            archive = Path(previous['parity_path']).parents[3] / 'runtime-rehearsals'
            for tree in archive.glob('*'):
                policy = tree / 'config/source-admission.json'
                if not policy.is_file() or not _verified(str(policy),_signature(policy),previous['source_contract_sha256']):
                    continue
                files = [(tree/'src/investment_assistant'/name,sha) for name,sha in previous['code_sha256'].items()]
                if all(path.is_file() and _verified(str(path),_signature(path),sha) for path,sha in files):
                    historical = True
                    break
    if not historical:
        check(digest(activation_valid(db))==frozen['activation_id']
              and source_admission.review_contract_matches(previous,model.SYMBOL),'现行模型或正式来源签认不匹配')
    return old, historical


def _check_input_at_capture(snapshot, policy):
    # A500's archived native price plus the two model series came from the signed natural collection.
    symbol=model.SYMBOL
    review.check(snapshot['symbol']==symbol and set(snapshot['series'])=={'market800_pb','cash'},'历史收件范围不同')
    inputs={'model-price/'+symbol:snapshot, **{'model/'+symbol+'/'+key:value for key,value in snapshot['series'].items()}}
    for binding,payload in inputs.items():
        rule=policy['bindings'][binding]
        review.check(rule['status']=='existing_primary' and rule['implementation'] and
                     all(payload.get(k)==v for k,v in rule['expected'].items()),'历史收件的正式来源或计量口径不同')


def late_score_review(primary, admission, now):
    from .web_read_cache import request_proof
    return request_proof((_late_score_review, primary, digest(admission), now),
                         lambda: _late_score_review(primary, admission, now))


def _late_score_review(primary, admission, now):
    """A new day, source revision, missing ledger evidence or differing score cannot inherit this disposition."""
    try:
        day=admission['target']
        entry=_read(str(REGISTRY),_signature(REGISTRY)).get('missed_research_sessions',{}).get(day)
        if not entry or review.instant(entry['reviewed_at'])>now:
            return None
        path=ROOT/entry['file']
        if not _verified(str(path),_signature(path),entry['sha256']):
            return None
        fixed=_read(str(path),_signature(path))
        route=review._active_route(primary,model.SYMBOL,now)
        check=review.check
        reason,=admission['reasons']
        check(reason['rule']=='required_inputs' and reason['reason']=='当期暂停出分：评分输入用途资格未通过：market800_pb、pb_cycle'
              and not reason.get('source_failure') and not admission.get('record_id'),
              '当前停算不止两项用途资格')
        check(fixed['target']==day and fixed['cutoff_qualification_passed'] is False and
              fixed['planned_days']==review.registered_days(primary) and fixed['official_score'] is None and
              review.instant(fixed['cutoff'])==review.session_brief_time('CN',day) and fixed['late_captures'] and
              route['model_version']==model.VERSION,
              '恢复依据、预登记或来源口径已变化')
        first=fixed['late_captures'][0]
        with connection(Path(route['path']),readonly=True) as db:
            check(read_admission(db,day,model.VERSION,now=now)==admission
                  and not db.execute("SELECT 1 FROM runs WHERE target=? AND mode=? AND julianday(started_at)<=julianday(?) "
                                     "AND (finished_at IS NULL OR julianday(finished_at)>julianday(?)) LIMIT 1",
                                     (day,model.VERSION+'-scheduled',now.isoformat(),now.isoformat())).fetchone(),'当前另有评分作业')
            policy,historical=_checked_implementations(db,fixed,path,first,route,now)
            ledger=fixed['account_close']
            row=db.execute("SELECT 1 FROM runs WHERE id=? AND target=? AND mode='tracking-close' AND status='complete' "
                           'AND julianday(finished_at)<=julianday(?)',(ledger['run_id'],day,now.isoformat())).fetchone()
            accounts=[[r['strategy'],r['friction'],json.loads(r['payload'])] for r in db.execute(
                'SELECT strategy,friction,payload FROM tracking_accounts WHERE version=? AND date=? ORDER BY strategy,friction',
                (ledger['tracking_id'],day))]
            source=db.execute('SELECT payload FROM tracking_inputs WHERE id=?',(ledger['input_id'],)).fetchone()
            check(row and source and digest(json.loads(source[0]))==ledger['input_id'] and len(accounts)==ledger['rows']==9
                  and digest(accounts)==ledger['rows_sha256'],'当日模拟账户原记录变化')
            prior=db.execute('SELECT payload FROM score_admissions WHERE id=? AND target=? AND model_version=? AND snapshot_id=?',
                             (first['admission_id'],day,model.VERSION,first['snapshot_id'])).fetchone()
            check(prior and json.loads(prior['payload'])['event_id']==first['run_id'],'首次迟到收件缺失')
        brief=fixed['brief']
        with closing(sqlite3.connect(state_path(primary).resolve().as_uri()+'?mode=ro',uri=True)) as notices:
            message=notices.execute('SELECT m.payload,m.receipt FROM messages m JOIN score_brief_gaps g ON g.original_message=m.id '
                "WHERE m.id=? AND m.status='accepted' AND g.market='CN' AND g.session=? AND g.symbol=? AND g.model=? "
                "AND g.original_status='missing'",(brief['message_id'],day,model.SYMBOL,model.VERSION)).fetchone()
            check(message and hashlib.sha256(json.loads(message[0])['content'].encode()).hexdigest()==brief['content_sha256']
                  and json.loads(message[0])['score_brief_as_of']==brief['score_brief_as_of']
                  and json.loads(message[1])['send_finished_at']==brief['accepted_at'], '当日缺分简报回执变化')
        captured=review._scheduled_capture(primary,admission,now,late=True)
        check(captured and captured['window_sha256']==first['window_sha256'] and captured['covered_points']==model.WINDOW
              and set(captured['reviewed_attempts'])=={review.EXPECTED_REJECTION+'；拒收回执 '+r['rejection_id']
                  for r in fixed['verified_rejections']},'另有未归因的拒收或新窗口')
        folder=primary.parent/(model.VERSION+'-inputs')
        prior_rows={r['date']:r for r in first['source_rows']}
        for capture_id in captured['late_capture_ids']:
            packet=json.loads((folder/(capture_id+'.json')).read_bytes())
            check(digest(packet)==capture_id,'采集原件变化')
            if historical:
                _check_input_at_capture(packet['snapshot'],policy)
            else:
                source_admission.recheck_all(source_admission.admit_model(packet['snapshot']))
            score=float(model.raw_scores(model.frames(packet['snapshot'])).iloc[-1])
            check(score==first['candidate_score'],'补收后候选分发生变化')
            current_rows=packet['market800_pb']['rows']
            check(current_rows and all(prior_rows.get(r['date'])==r for r in current_rows)
                  and captured['definition_id']==route['model_definition_id'],'当日补收后出现新修订')
        return dict(captured,met_deadline=False,first_late_at=first['at'],missed_brief=brief['message_id'],
                    summary=entry['summary'],next_review=entry['next_review'])
    except review.EVIDENCE_ERRORS:
        return None
