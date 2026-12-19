import copy
import json

import numpy as np
import pandas as pd
import pytest

from investment_assistant import learned_ordinal_cohorts as learner

FEATURES = {'old': dict(columns=['state'], center=[0.], scale=[1.]),
            'macro': dict(columns=['state', 'macro'], center=[0., 0.], scale=[1., 1.])}
POLICIES = {'update': dict(mode='expanding'), 'frozen': dict(mode='fixed_cutoff', cutoff='2020-02-20')}
MODELS = {name: dict(feature_set=feature, policy=policy,
                     estimator=dict(kind='conditional_return', bandwidth=.5, penalty=0., width=.1))
          for name, feature, policy in [('old', 'old', 'update'), ('new', 'macro', 'update'),
                                        ('frozen', 'macro', 'frozen')]}


def fixture():
    features = pd.DataFrame({'state': [-1., 0., 1.], 'macro': [0., .5, -.5]},
                            index=['2019-01-01', '2019-02-01', '2019-03-01'])
    labels = pd.DataFrame(dict(signal_date=features.index,
        entry_date=['2019-01-02', '2019-02-04', '2019-03-04'],
        exit_date=['2020-01-20', '2020-02-20', '2020-03-20'],
        log_return=np.log1p([.1, .2, -.1]), log_excess=np.log1p([.1, .2, -.1]), drawdown=[-.1, -.2, -.3]))
    query = pd.DataFrame({'state': [-1., 0., .8], 'macro': [0., .5, -.4]},
                         index=['2020-01-20', '2020-02-20', '2020-03-20'])
    return query, [dict(id='proxy', subject='A', labels=labels, features=features)]


def test_freeze_future_maturity_and_explicit_seed():
    query, cohorts = fixture()
    got, audit, registry, _ = learner.generate(query, cohorts, MODELS, FEATURES, POLICIES)
    changed = copy.deepcopy(cohorts)
    changed[0]['labels'].loc[2, ['log_return', 'log_excess', 'drawdown']] = [.6, .6, -.8]
    other, _, _, _ = learner.generate(query, changed, MODELS, FEATURES, POLICIES)
    pd.testing.assert_frame_equal(got.iloc[:2], other.iloc[:2])
    assert got.frozen.equals(other.frozen) and got.new.iloc[-1] != other.new.iloc[-1]
    assert audit.loc[audit.date.eq('2020-01-20'), 'analytic_seed'].all()
    assert registry['2020-03-20']['frozen'] == ['proxy:2019-01-01', 'proxy:2019-02-01']
    assert len(registry['2020-03-20']['update']) == 3


def test_distinct_subjects_have_unambiguous_case_ids_and_no_same_subject_duplication():
    query, cohorts = fixture()
    second = copy.deepcopy(cohorts[0])
    second.update(id='native', subject='B')
    _, audit, registry, _ = learner.generate(query, cohorts+[second], MODELS, FEATURES, POLICIES)
    assert len(registry['2020-01-20']['update']) == 2
    assert audit.cohort_counts.iloc[0] == dict(proxy=1, native=1)
    second['subject'] = 'A'
    with pytest.raises(ValueError, match='counted twice'):
        learner.generate(query, cohorts+[second], MODELS, FEATURES, POLICIES)


def test_prefix_and_v1_single_subject_agree():
    from investment_assistant import learned_ordinal_research as v1
    query, cohorts = fixture()
    got, _, _, _ = learner.generate(query, cohorts, MODELS, FEATURES, POLICIES)
    small, _, _, _ = learner.generate(query.iloc[:2], cohorts, MODELS, FEATURES, POLICIES)
    pd.testing.assert_frame_equal(got.iloc[:2], small)
    previous, _, _ = v1.generate(query, cohorts[0]['features'], cohorts[0]['labels'],
                                 {'old': MODELS['old']['estimator']}, FEATURES['old'])
    pd.testing.assert_series_equal(got.old, previous.old)


def test_missing_feature_cannot_shrink_case_queue():
    query, cohorts = fixture()
    cohorts[0]['features'] = cohorts[0]['features'].iloc[:2]
    with pytest.raises(ValueError, match='cannot shrink'):
        learner.generate(query, cohorts, MODELS, FEATURES, POLICIES)


def test_supported_model_future_labels_and_years_are_invisible():
    query, cohorts = fixture()
    models = copy.deepcopy(MODELS)
    for model in models.values():
        model['estimator']['kind'] = 'conditional_relative_joint'
        model['support'] = dict(mode='nearest_similarity_entry_year', prior_years=1., risk_quantile=.75)
    got, audit, _, _ = learner.generate(query, cohorts, models, FEATURES, POLICIES)
    altered = copy.deepcopy(cohorts)
    altered[0]['labels'].loc[2, ['log_return', 'log_excess', 'drawdown', 'entry_date']] = [.6, .6, -.8, '2020-03-04']
    other, other_audit, _, _ = learner.generate(query, altered, models, FEATURES, POLICIES)
    pd.testing.assert_frame_equal(got.iloc[:2], other.iloc[:2])
    pd.testing.assert_frame_equal(audit[audit.date.le(query.index[1])], other_audit[other_audit.date.le(query.index[1])])
    assert not got.iloc[-1].equals(other.iloc[-1])


@pytest.mark.parametrize('entry_timing', [None, 'next_session_close'])
@pytest.mark.parametrize('contract_version', [2, 3])
def test_bound_validation_rejects_future_ids_identity_and_forged_score(tmp_path, monkeypatch, entry_timing, contract_version):
    from investment_assistant import learned_ordinal_research as v1
    from investment_assistant import long_horizon_research as lh
    query, cohorts = fixture()
    daily, _, registry, _ = learner.generate(query, cohorts, MODELS, FEATURES, POLICIES)
    daily['reference'] = 5.
    query['reference'] = 5.
    names = ['definition', 'availability_evidence', 'inputs', 'profile', 'forecasts', 'bundle']
    paths = {name: tmp_path/(name+'.json') for name in names}
    paths.update({name: tmp_path/(name+'.csv') for name in ['query_features', 'features', 'daily_output']})
    query.to_csv(paths['query_features'])
    cohorts[0]['features'].to_csv(paths['features'])
    daily.to_csv(paths['daily_output'])
    identity = dict(product_subject='B', market='CN', currency='CNY', cash='cash')
    profile = dict(asset='A', market='CN', currency='CNY', cash='cash')
    paths['profile'].write_text(json.dumps(profile))
    config = dict(identity=identity, cohorts=[dict(id='proxy', subject='A',
        **{key: str(paths[key]) for key in ['profile', 'inputs', 'features']})],
        references=dict(reference='reference'), models=MODELS, feature_sets=FEATURES,
        policies=POLICIES, budget=dict(max_daily_estimates=9))
    paths['definition'].write_text(json.dumps(config))
    if entry_timing:
        config['cohorts'][0]['holding_execution'] = entry_timing
        paths['definition'].write_text(json.dumps(config))
    for name in ['availability_evidence', 'inputs', 'bundle']:
        paths[name].write_text('{}')
    rows = [dict(candidate_id=cid, signal_date=day, prediction=float(daily.loc[day, cid]),
        baseline_prediction=None, training_signal_dates=[],
        training_case_ids=registry[day][spec['policy']]) for cid, spec in MODELS.items() for day in query.index]
    paths['forecasts'].write_text(json.dumps(rows))
    contract = learner.CONTRACT if contract_version == 2 else learner.SUPPORTED_CONTRACT
    plan = dict(source_mode=v1.MODE, purpose='information_research',
                learned_ordinal_contract=str(contract.relative_to(learner.ROOT)))
    bundle = dict(asset='B', currency='CNY', cash='cash', candidates=[dict(id=x) for x in daily],
                  learned_ordinal={key: str(paths[key]) for key in ['definition', 'availability_evidence', 'query_features', 'daily_output']})
    monkeypatch.setattr(lh, 'load_inputs', lambda *_: dict(dates=['2020-03-20']))
    timings = []
    def holding_labels(*_, **kwargs):
        timings.append(kwargs.get('entry_timing', 'next_session_open'))
        return cohorts[0]['labels']
    monkeypatch.setattr(lh, 'holding_labels', holding_labels)
    v1.validate(plan, bundle, paths)
    assert timings[-1] == (entry_timing or 'next_session_open')
    if entry_timing:
        # A cohort becomes native only with the same actual entry convention.
        paths['profile'].write_text(json.dumps(dict(profile, asset='B')))
        config['cohorts'][0]['subject'] = 'B'
        paths['definition'].write_text(json.dumps(config))
        with pytest.raises(ValueError, match='holding execution differ'):
            v1.validate(plan, bundle, paths)
        paths['profile'].write_text(json.dumps(profile))
        config['cohorts'][0]['subject'] = 'A'
        paths['definition'].write_text(json.dumps(config))
    bad = copy.deepcopy(rows)
    bad[0]['training_case_ids'].append('proxy:2019-03-01')
    paths['forecasts'].write_text(json.dumps(bad))
    with pytest.raises(ValueError, match='maturity membership'):
        v1.validate(plan, bundle, paths)
    paths['forecasts'].write_text(json.dumps(rows))
    paths['profile'].write_text(json.dumps(dict(profile, cash='other')))
    with pytest.raises(ValueError, match='identity/cash'):
        v1.validate(plan, bundle, paths)
    paths['profile'].write_text(json.dumps(profile))
    daily.iloc[-1, 0] += .01
    daily.to_csv(paths['daily_output'])
    with pytest.raises(ValueError, match='bound reconstruction'):
        v1.validate(plan, bundle, paths)
