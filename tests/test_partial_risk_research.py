import copy
import json

import numpy as np
import pandas as pd
import pytest

from investment_assistant import learned_ordinal_cohorts as learner
from investment_assistant import linear_ordinal_estimate as linear
from investment_assistant import partial_risk_research as partial

FEATURES = {'state': dict(columns=['state'], center=[0.], scale=[1.])}
POLICIES = {'update': dict(mode='expanding')}


def model(mode='joint', use_partial=True):
    return dict(feature_set='state', policy='update', linear=dict(regularization=1., weighting='case_equal'),
        estimator=dict(kind='conditional_relative_return', bandwidth=1., penalty=0., width=.1),
        dual_speed=dict(mode=mode, use_partial=use_partial, anchor_column='base' if mode=='anchor' else None,
                        amplitude=1.25, penalty=4., width=.1))


def synthetic():
    dates = pd.date_range('2019-01-31', periods=16, freq='ME').strftime('%Y-%m-%d').to_numpy()
    prices = np.r_[np.linspace(100, 130, 12), 110., 85., 90., 95.]
    arrays = dict(dates=dates, opens=prices.copy(), closes=prices.copy(), decision_dates=dates[:-1],
        execution_indices=np.arange(1, 16), month_end_indices=np.arange(1, 16))
    features = pd.DataFrame(dict(state=np.linspace(-1, 1, 16)), index=dates)
    labels=[]
    for m in range(4):
        entry=m+1
        exit=m+12
        path=np.r_[1.,prices[entry:exit+1]/prices[entry]]
        labels.append(dict(signal_date=dates[m],entry_date=dates[entry],exit_date=dates[exit],
            log_return=float(np.log(path[-1])),log_excess=float(np.log(path[-1])),
            drawdown=float(np.min(path/np.maximum.accumulate(path)-1))))
    cohorts=[dict(id='a',subject='A',features=features,labels=pd.DataFrame(labels),path_inputs=arrays)]
    q=features.reindex(['2019-06-30','2020-01-31','2020-02-29','2020-03-31']).copy()
    q['base']=6.
    return q,cohorts


def test_partial_path_price_prefix_and_exit_boundary():
    q,cohorts=synthetic()
    pool=partial.paths(cohorts,FEATURES)
    before=partial.visible(pool,'2020-02-29')
    ids=[x['case_id'] for x in before]
    assert 'a:2019-01-31' not in ids and 'a:2019-02-28' not in ids
    assert all(x['observed_at']<='2020-02-29' for x in before)
    changed=copy.deepcopy(cohorts)
    mask=changed[0]['path_inputs']['dates']>'2020-02-29'
    changed[0]['path_inputs']['closes'][mask]*=.001
    other=partial.visible(partial.paths(changed,FEATURES),'2020-02-29')
    assert [(x['case_id'],x['lower']) for x in before]==[(x['case_id'],x['lower']) for x in other]
    assert partial.visible(pool,'2021-01-01')==[]


def test_duplicate_economic_origin_and_missing_original_state_rejected():
    _,cohorts=synthetic()
    other=copy.deepcopy(cohorts[0])
    other['id']='b'
    with pytest.raises(ValueError,match='counted twice'):
        partial.paths(cohorts+[other],FEATURES)
    cohorts[0]['features']=cohorts[0]['features'].iloc[1:]
    with pytest.raises(ValueError,match='original state'):
        partial.paths(cohorts,FEATURES)


def test_pressure_is_separate_from_mean_and_pool_mass_is_normalized():
    fit=linear.fit([[-1.,.1,.1],[1.,.3,.1]],entry_years=['2018','2019'],regularization=1.,weighting='case_equal')
    mean=linear.predict(fit,[0.],kind='conditional_relative_return',bandwidth=1.,penalty=0.,width=.1)
    active=[dict(case_id='x',states={'state':np.array([0.])},lower=.3,observed_at='2020-01-01')]
    args=dict(feature_set='state',base=None,mode='joint',use_partial=True,amplitude=1.25,penalty=4.,width=.1)
    got=partial.compose(mean,fit,active,**args)
    twice=partial.compose(mean,fit,active*2,**args)
    assert got['predicted_drawdown']==mean['predicted_drawdown']==pytest.approx(.1)
    assert got['stress_drawdown']==pytest.approx(.3) and got['stress_gap']==pytest.approx(.2)
    assert twice['score']==got['score'] and twice['stress_gap']==got['stress_gap']
    assert not got['partial_is_mature_training']


def test_anchor_is_matched_exactly_at_zero_partial_gap_and_seed_retains_base():
    q,cohorts=synthetic()
    models={'plain':model('anchor',False),'fast':model('anchor',True)}
    daily,audit,_,_=learner.generate(q,cohorts,models,FEATURES,POLICIES)
    assert daily.loc['2019-06-30','plain']==daily.loc['2019-06-30','fast']==6.
    fit=linear.fit([[-1.,.1,.1],[1.,.3,.1]],entry_years=['2018','2019'],regularization=1.,weighting='case_equal')
    mean=linear.predict(fit,[0.],kind='conditional_relative_return',bandwidth=1.,penalty=0.,width=.1)
    active=[dict(case_id='x',states={'state':np.array([0.])},lower=.01,observed_at='2020-01-01')]
    options=dict(feature_set='state',base=6.,mode='anchor',amplitude=1.25,penalty=4.,width=.1)
    assert partial.compose(mean,fit,active,use_partial=True,**options)['score']==partial.compose(mean,fit,active,use_partial=False,**options)['score']


def test_complete_fit_unchanged_future_prices_invisible_and_case_ids_disjoint():
    q,cohorts=synthetic()
    models={'fast':model()}
    daily,audit,registry,_=learner.generate(q,cohorts,models,FEATURES,POLICIES)
    for day in q.index:
        one,_,_,_=learner.generate(q.loc[[day]],cohorts,models,FEATURES,POLICIES)
        np.testing.assert_array_equal(daily.loc[day],one.loc[day])
        assert not set(registry[day]['update'])&set(registry[day]['partial_risk']['fast'])
    changed=copy.deepcopy(cohorts)
    changed[0]['path_inputs']['closes'][-2:]*=.01
    changed[0]['labels'].loc[3,['log_return','log_excess','drawdown']]=[.6,.6,-.8]
    other,other_audit,_,_=learner.generate(q,changed,models,FEATURES,POLICIES)
    pd.testing.assert_frame_equal(daily.iloc[:3],other.iloc[:3])
    assert audit.n.tolist()==[0,1,2,3]


def test_v5_binding_rebuilds_partial_identities_without_counting_them_as_training(tmp_path,monkeypatch):
    from investment_assistant import learned_ordinal_research as dispatch
    from investment_assistant import long_horizon_research as lh
    q,history=synthetic()
    models={'fast':model()}
    daily,_,registry,_=learner.generate(q,history,models,FEATURES,POLICIES)
    q['reference']=5.
    daily['reference']=5.
    paths={name:tmp_path/(name+'.json') for name in ['definition','availability_evidence','profile','inputs','bundle','forecasts']}
    paths.update({name:tmp_path/(name+'.csv') for name in ['query_features','features','daily_output']})
    for name in ['availability_evidence','inputs','bundle']:
        paths[name].write_text('{}')
    q.to_csv(paths['query_features'])
    daily.to_csv(paths['daily_output'])
    history[0]['features'].to_csv(paths['features'])
    paths['profile'].write_text(json.dumps(dict(asset='A',market='CN',currency='CNY',cash='cash')))
    cfg=dict(identity=dict(product_subject='B',market='CN',currency='CNY',cash='cash'),cohorts=[dict(id='a',subject='A',**{k:str(paths[k]) for k in ['profile','inputs','features']})],models=models,references=dict(reference='reference'),feature_sets=FEATURES,policies=POLICIES,budget=dict(max_daily_estimates=4))
    paths['definition'].write_text(json.dumps(cfg))
    rows=[dict(candidate_id='fast',signal_date=day,prediction=float(daily.loc[day,'fast']),baseline_prediction=None,training_signal_dates=[],training_case_ids=registry[day]['update'],partial_case_ids=registry[day]['partial_risk']['fast']) for day in q.index]
    paths['forecasts'].write_text(json.dumps(rows))
    plan=dict(source_mode='learned_ordinal_research',purpose='information_research',learned_ordinal_contract=str(learner.PARTIAL_CONTRACT.relative_to(learner.ROOT)))
    bundle=dict(asset='B',currency='CNY',cash='cash',candidates=[dict(id=x) for x in daily],learned_ordinal={k:str(paths[k]) for k in ['definition','availability_evidence','query_features','daily_output']})
    monkeypatch.setattr(lh,'load_inputs',lambda *_:history[0]['path_inputs'])
    monkeypatch.setattr(lh,'holding_labels',lambda *_:history[0]['labels'])
    dispatch.validate(plan,bundle,paths)
    with pytest.raises(ValueError,match='requires the v5'):
        dispatch.validate(dict(plan,learned_ordinal_contract=str(learner.LINEAR_CONTRACT.relative_to(learner.ROOT))),bundle,paths)
    rows[-1]['partial_case_ids'].append('a:2099-01-01')
    paths['forecasts'].write_text(json.dumps(rows))
    with pytest.raises(ValueError,match='partial risk identities'):
        dispatch.validate(plan,bundle,paths)
