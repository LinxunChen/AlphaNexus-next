import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime

import pytest

from investment_assistant import history_dispositions as history
from investment_assistant.pipeline import digest
from investment_assistant.quality import _recovered_baseline

NOW=datetime(2026,11,17,tzinfo=UTC)

def baseline():
 return {'key':'baseline-key','dataset':'X:model','field':'comparison_baseline','rule':'evaluation','status':'unknown','target':'2026-11-13','actual':{'symbol':'X','target':'2026-11-13','model_version':'v1','error_type':None},'expected':'same version score and snapshot','impact':'comparison','evidence':None,'evaluated_in_run':False,'last_evaluated_run_id':'original-run','last_snapshot_sha256':'original-snapshot'}

def captured():
 snap={'value':123}
 sid=digest(snap)
 return {'snapshots':[{'id':sid,'payload':snap,'collected_at':'2026-11-16T00:00:00+00:00'}],'records':[{'id':'original-score','snapshot_id':sid,'symbol':'X','date':'2026-11-13','model_version':'v1','record_kind':'original','observed_at':'2026-11-16T00:00:00+00:00','payload':{'model_definition_id':'definition'}}]}

def test_late_baseline_presence_is_rechecked_without_claiming_timely_original():
 old=baseline()
 saved=captured()
 before=deepcopy((old,saved))
 result=_recovered_baseline(old,saved,NOW,'v1','definition')
 assert result['target']=='2026-11-13' and result['record_id']=='original-score'
 assert (old,saved)==before

@pytest.mark.parametrize('fault',['date','version','definition','snapshot','future','kind','error','check_target'])
def test_changed_scope_or_incomplete_evidence_never_clears_old_baseline(fault):
 old=baseline()
 saved=captured()
 row=saved['records'][0]
 if fault=='date':
     row['date']='2026-11-16'
 if fault=='version':
     row['model_version']='v2'
 if fault=='definition':
     row['payload']['model_definition_id']='new-definition'
 if fault=='snapshot':
     saved['snapshots'][0]['payload']['value']=124
 if fault=='future':
     row['observed_at']='2026-11-18T00:00:00+00:00'
 if fault=='kind':
     row['record_kind']='controlled'
 if fault=='error':
     old['actual']['error_type']='IOError'
 if fault=='check_target':
     old['target']='2026-11-16'
 assert _recovered_baseline(old,saved,NOW,'v1','definition') is None


def registry_and_checks(tmp_path):
 proof=tmp_path/'evidence.json'
 proof.write_text('preserved source proof')
 evidence=[{'path':str(proof),'sha256':hashlib.sha256(proof.read_bytes()).hexdigest()}]
 identity={'symbol':'X','model_version':'v1','model_definition_id':'definition','tracking_id':'tracking'}
 support={'key':'score-gap','dataset':'score-effect:X','field':'daily_originals','rule':'effect_evidence','status':'action','expected':'original scores','impact':'effect','evidence':None,'actual':{**identity,'missing_dates':['2026-11-13']}}
 entry={**identity,'id':'registered-gap','dataset':support['dataset'],'field':support['field'],'rule':support['rule'],'dates':['2026-11-13'],'expected':support['expected'],'impact':support['impact'],'check_evidence':None,'evidence':evidence,'responsibility':[{'symbol':'X','date':'2026-11-13','owner':'project'}],'reviewed_at':NOW.isoformat()}
 old=baseline()
 link={'id':'registered-baseline','date':'2026-11-13','reviewed_at':NOW.isoformat(),'original_disposition_id':entry['id'],'check_signature':{k:old.get(k) for k in history.BASELINE_FIELDS},'evidence':evidence}
 registry=tmp_path/'registry.json'
 registry.write_text(json.dumps({'version':1,'entries':[entry],'baseline_checks':[link]}))
 return registry,[support,old]

def test_exact_carried_baseline_only_is_registered_and_raw_fact_unchanged(tmp_path):
 registry,checks=registry_and_checks(tmp_path)
 original=deepcopy(checks)
 result=history.project(checks,registry=registry)
 assert set(result['inactive_keys'])=={'score-gap','baseline-key'}
 assert checks==original and checks[1]['status']=='unknown'
 new=deepcopy(checks)
 new[0]['actual']['missing_dates'].append('2026-11-16')
 result=history.project(new,registry=registry)
 assert result['checks'][0]['actual']['missing_dates']==['2026-11-16']
 assert result['inactive_keys']==['baseline-key']

@pytest.mark.parametrize('fault',['fresh','date','new_run','snapshot','impact','model','missing_support','evidence','signature'])
def test_new_fault_or_changed_identity_reopens_baseline(tmp_path,fault):
 registry,checks=registry_and_checks(tmp_path)
 old=checks[1]
 if fault=='fresh':
     old['evaluated_in_run']=True
 if fault=='date':
     old['actual']['target']=old['target']='2026-11-16'
 if fault=='new_run':
     old['last_evaluated_run_id']='new-inspection'
 if fault=='snapshot':
     old['last_snapshot_sha256']='new-snapshot'
 if fault=='impact':
     old['current_impact']=True
 if fault=='model':
     checks[0]['actual']['model_definition_id']='new-definition'
 if fault=='missing_support':
     checks=checks[1:]
 if fault=='evidence':
     (tmp_path/'evidence.json').write_text('changed evidence')
 if fault=='signature':
  value=json.loads(registry.read_text())
  value['baseline_checks'][0]['check_signature']={}
  registry.write_text(json.dumps(value))
 assert 'baseline-key' not in history.project(checks,registry=registry)['inactive_keys']


def test_duplicate_key_cannot_hide_a_new_date_using_an_old_disposition(tmp_path):
 registry,checks=registry_and_checks(tmp_path)
 new=deepcopy(checks[0])
 new['actual']['missing_dates']=['2026-11-16']
 result=history.project([new,*checks],registry=registry)
 assert not result['inactive_keys'] and result['action']==2


def retired_case(tmp_path):
    registry, (support, old) = registry_and_checks(tmp_path)
    successor = deepcopy(support)
    successor.update(status='pass', evaluated_in_run=True, target='new-track')
    successor['actual'].update(model_version='v2', model_definition_id='new-definition',
                               tracking_id='new-track', missing_dates=[])
    proof = tmp_path / 'retired.json'
    proof.write_text(json.dumps({
        'run': old['last_evaluated_run_id'], 'snapshot': old['last_snapshot_sha256'],
        'original': support, 'successor': {k:successor['actual'][k] for k in history.IDENTITY},
        'verified_score': {'day':'2026-11-14', 'version':'v2', 'record':'a'*64, 'accounts':9},
    }))
    data = json.loads(registry.read_text())
    data['baseline_checks'][0]['retired_support'] = {
        'path':str(proof), 'sha256':hashlib.sha256(proof.read_bytes()).hexdigest()}
    registry.write_text(json.dumps(data))
    return registry, successor, old, proof


def test_retired_model_keeps_only_exact_archived_baseline_in_history(tmp_path):
    registry, current, old, _ = retired_case(tmp_path)
    before = deepcopy([current,old])
    result = history.project([current,old],registry=registry)
    assert result['inactive_keys'] == ['baseline-key']
    assert result['checks'] == [current]
    assert [current,old] == before


@pytest.mark.parametrize('fault', ['new_report','snapshot','active','missing','late','version','definition',
                                  'duplicate','evidence','conflict','fresh','archive','unverified'])
def test_retired_model_reopens_changed_or_unsupported_baseline(tmp_path, fault):
    registry, current, old, proof = retired_case(tmp_path)
    checks = [current, old]
    if fault == 'new_report': old['last_evaluated_run_id'] = 'new'
    if fault == 'snapshot': old['last_snapshot_sha256'] = 'different'
    if fault == 'active': old['current_impact'] = True
    if fault == 'missing': checks = [old]
    if fault == 'late': current['evaluated_in_run'] = False
    if fault == 'version': current['actual']['model_version'] = 'v3'
    if fault == 'definition': current['actual']['model_definition_id'] = 'altered'
    if fault == 'duplicate': checks.append(deepcopy(current))
    if fault == 'evidence': proof.write_text('{}')
    if fault == 'conflict': current['actual']['missing_dates'] = ['2026-11-14']
    if fault == 'fresh': old['evaluated_in_run'] = True
    if fault in ('archive','unverified'):
        doc = json.loads(proof.read_text())
        if fault == 'archive': doc['original']['actual']['missing_dates'] = ['2026-11-15']
        if fault == 'unverified': doc['verified_score']['version'] = 'v3'
        proof.write_text(json.dumps(doc))
        data = json.loads(registry.read_text())
        data['baseline_checks'][0]['retired_support']['sha256'] = hashlib.sha256(proof.read_bytes()).hexdigest()
        registry.write_text(json.dumps(data))
    assert 'baseline-key' not in history.project(checks,registry=registry)['inactive_keys']
