from copy import deepcopy

import pytest

from investment_assistant.issue_explanations import build_groups
from investment_assistant.issue_group_presentation import push_groups, render_groups
from investment_assistant.research_observation import inspect

TARGET='2026-11-13'
VERSION='159209-PCDD-RESEARCH-OBS-v1'

def context():
    failure=dict(source='lixinger',api='cn/index/fundamental+macro',classification='missing_required_values',stage='values',symbol='159209',target=TARGET,
                 missing=[dict(series='index_total',field='r_cp',dates=['2026-11-12',TARGET])],capture=dict(path='retained.json',sha256='receipt'))
    return {'159209':dict(version=VERSION,model_definition_id='definition',dependencies={},admission=dict(status='blocked',target=TARGET,model_version=VERSION,reasons=[dict(rule='required_inputs',source_failure=failure)]))}

def asset():
    return dict(symbol='159209',market_timing=dict(expected_session=TARGET),score=dict(model_version=VERSION,status='stale',explanation=dict(model_definition_id='definition')),
                score_history=dict(model_version=VERSION,archive_id='archive',points=[dict(date='2026-11-03',score=None,record_kind='missing'),dict(date='2026-11-11',score=3.7,record_kind='original')]),
                tracking=dict(model_version=VERSION,model_definition_id='definition',tracking_id='tracking'))

class Audit:
    def __init__(self):self.checks=[]
    def add(self,dataset,field,rule,status,actual,expected,**kw):
        self.checks.append(dict(key='research',dataset=dataset,field=field,rule=rule,status=status,actual=actual,expected=expected,target=kw['period'],source=kw['source']))

def groups(value=None,models=None):
    models=models or context()
    audit=Audit()
    inspect(audit,value or asset())
    failure=context()['159209']['admission']['reasons'][0]['source_failure']
    source=dict(key='input',dataset='159209:model',field='index_total',rule='freshness',status='action',target=TARGET,source=VERSION+'必需输入与计算',
                actual=dict(blocked_by=dict(symbol='159209',model_version=VERSION,target=TARGET,source_failure=failure)))
    rows=[source,*audit.checks]
    incidents=[dict(id=c['key'],source=c['source'],category='data',assets=['159209'],datasets=[c['dataset']],checks=[c],repair_keys=['model:159209'],summary='unavailable') for c in rows]
    return build_groups(incidents,checks=rows,models=models),rows

def test_same_missing_input_has_one_confirmed_root_without_changing_verdicts():
    result,rows=groups()
    assert len(result)==1
    root=result[0]['root_cause']
    assert root['category']=='source_acquisition' and root['confirmed'] is True
    assert root['source']=='lixinger' and root['interfaces']==['cn/index/fundamental+macro']
    assert {c['key'] for c in result[0]['checks']}=={'input','research'}
    assert all(c['status']=='action' for c in rows)
    web = render_groups(result)
    assert '招商红利质量ETF · 缺少全收益指数收盘值' in web and '影响量化评分' in web
    assert '必需输入缺失' in push_groups(result)
    assert '原因待确认' not in web

@pytest.mark.parametrize('change',['identity','invalid_score','definition','target','healthy_source'])
def test_independent_integrity_failures_and_mismatched_admissions_stay_separate(change):
    value=asset()
    models=context()
    if change=='identity':
        value['score_history']['model_version']='other'
    elif change=='invalid_score':
        value['score_history']['points'][-1]['score']=20
    elif change=='definition':
        models['159209']['model_definition_id']='other'
    elif change=='target':
        models['159209']['admission']['target']='2026-11-12'
    else:
        models['159209']['admission']['status']='passed'
    result,rows=groups(value,models)
    assert len(result)==2
    assert all(c['status']=='action' for c in rows)

def test_unproven_legacy_integrity_does_not_merge_from_similar_wording():
    result,rows=groups()
    legacy=deepcopy(rows[1])
    legacy['actual'].pop('preconditions',None)
    from investment_assistant.input_failure import bound_failure
    assert bound_failure(legacy,context(),['159209']) is None


@pytest.mark.parametrize('mismatch', [None, 'model', 'definition', 'target', 'identity', 'history'])
def test_required_input_refusal_and_bound_research_check_share_one_incident(mismatch):
    symbol = '159361'
    version = 'A500-PB-CYCLE-OBS-v1'
    value = asset()
    value['symbol'] = symbol
    for section in ('tracking', 'score', 'score_history'):
        value[section]['model_version'] = version
    if mismatch == 'history':
        value['score_history']['points'][-1]['score'] = 20
    if mismatch == 'identity':
        value['tracking']['tracking_id'] = None
    audit = Audit()
    inspect(audit, value)
    reason = '当期暂停出分：中证800市净率与冻结值的重叠区间缺失或修订超出核验范围'
    admission = dict(id='admission', status='blocked', target=TARGET, model_version=version,
                     reasons=[dict(rule='required_inputs', reason=reason,
                                   source_failure=dict(classification='unclassified'))])
    model = dict(version=version, model_definition_id='definition', dependencies={}, admission=admission)
    if mismatch == 'model':
        audit.checks[0]['actual']['model_version'] = 'old-version'
    if mismatch == 'definition':
        model['model_definition_id'] = 'other'
    if mismatch == 'target':
        audit.checks[0]['target'] = '2026-11-12'
    current = dict(key='current', dataset=symbol + ':model', field='score', rule='current_score', status='action',
                   target=TARGET, source=version + '必需输入与计算', actual=dict(date='2026-11-12', reason=reason))
    checks = [current, *audit.checks]
    incidents = [dict(id=c['key'], source=c['source'], category='data', assets=[symbol], datasets=[c['dataset']],
                      checks=[c], repair_keys=[], summary='待核') for c in checks]
    result = build_groups(incidents, checks=checks, models={symbol: model})
    assert sum(len(g['checks']) for g in result) == 2
    if mismatch:
        assert len(result) == 2
    else:
        assert len(result) == 1
        assert result[0]['role'] == 'score_context'
        assert '重新取得的中证800市净率与已保存的历史记录未能对上' in result[0]['incident']['summary']
        assert render_groups(result).count('<article class="source-problem"') == 1
