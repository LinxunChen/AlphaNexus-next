import copy
import json

import numpy as np
import pandas as pd
import pytest

from investment_assistant import learned_ordinal_research as learner

MODELS = {'joint': dict(kind='conditional_joint', bandwidth=.5, penalty=4., width=.1)}
FEATURES = dict(columns=['state'], center=[0.], scale=[1.])


def fixture():
    train = pd.DataFrame({'state': [-1., 0., 1.]}, index=['2019-01-01', '2019-02-01', '2019-03-01'])
    labels = pd.DataFrame(dict(signal_date=train.index, exit_date=['2020-01-20', '2020-02-20', '2020-03-20'],
                               log_return=np.log1p([.1, .2, -.1]), log_excess=np.log1p([.1, .2, -.1]), drawdown=[-.1, -.2, -.3]))
    query = pd.DataFrame({'state': [-1., 0., .8]}, index=['2020-01-31', '2020-02-28', '2020-03-31'])
    return query, train, labels


def test_future_outcomes_cannot_change_prior_scores_and_seed_is_explicit():
    q, t, labels = fixture()
    got, audit, registry = learner.generate(q, t, labels, MODELS, FEATURES)
    changed = labels.copy()
    changed.loc[2, ['log_return', 'log_excess', 'drawdown']] = [.6, .6, -.8]
    other, _, _ = learner.generate(q, t, changed, MODELS, FEATURES)
    pd.testing.assert_frame_equal(got.iloc[:2], other.iloc[:2])
    assert got.joint.iloc[0] == 5 and audit.analytic_seed.iloc[0]
    assert registry['2020-02-28'] == ['2019-01-01', '2019-02-01']
    assert got.joint.iloc[-1] != other.joint.iloc[-1]


def test_same_close_maturity_is_available_and_truncation_is_causal():
    q, t, labels = fixture()
    q.index = ['2020-01-20', '2020-02-20', '2020-03-20']
    full, _, history = learner.generate(q, t, labels, MODELS, FEATURES)
    small, _, _ = learner.generate(q.iloc[:2], t.iloc[:2], labels.iloc[:2], MODELS, FEATURES)
    pd.testing.assert_frame_equal(full.iloc[:2], small)
    assert len(history['2020-02-20']) == 2


def test_risk_and_return_components_combine_exactly_before_mapping():
    h = np.array([[-1., .2, .1], [0., .4, .2], [1., .3, .3]])
    values = {}
    for kind in ['conditional_return', 'conditional_risk', 'conditional_joint']:
        values[kind] = learner.estimate(h, np.array([.2]), kind=kind, bandwidth=.5, penalty=4, width=1)
    def unpack(x):
        return np.arctanh((x['score'] - 5) / 5)
    assert unpack(values['conditional_joint']) == pytest.approx(unpack(values['conditional_return']) + 4 * unpack(values['conditional_risk']))
    assert 1 <= values['conditional_joint']['effective_n'] <= 3


@pytest.mark.parametrize('kind', ['conditional_relative_return', 'conditional_relative_joint'])
def test_relative_opportunity_ignores_common_mature_return_and_risk_levels(kind):
    h = np.array([[-1., .2, .1], [0., .4, .2], [1., .3, .3]])
    spec = dict(kind=kind, bandwidth=.5, penalty=1., width=.1)
    before = learner.estimate(h, np.array([.2]), **spec)
    shifted = h.copy()
    shifted[:, -2] += .8
    shifted[:, -1] += .2
    after = learner.estimate(shifted, np.array([.2]), **spec)
    assert after['score'] == pytest.approx(before['score'], abs=1e-13)
    assert after['reference_return'] == pytest.approx(before['reference_return'] + .8)
    assert after['reference_drawdown'] == pytest.approx(before['reference_drawdown'] + .2)
    assert before['reference_return'] == pytest.approx(.3)


def test_equal_states_have_no_relative_opportunity_and_future_labels_stay_unavailable():
    h = np.array([[0., .2, .1], [0., .8, .3]])
    spec = dict(kind='conditional_relative_joint', bandwidth=.5, penalty=1., width=.1)
    assert learner.estimate(h, np.array([1.]), **spec)['score'] == pytest.approx(5.)
    q, t, labels = fixture()
    models = {'relative': spec}
    before, audit, _ = learner.generate(q, t, labels, models, FEATURES)
    changed = labels.copy()
    changed.loc[2, 'log_return'] = .8
    after, _, _ = learner.generate(q, t, changed, models, FEATURES)
    pd.testing.assert_frame_equal(before.iloc[:2], after.iloc[:2])
    assert before.iloc[0, 0] == 5 and audit.analytic_seed.iloc[0]


@pytest.mark.parametrize('field,value', [('bandwidth', 0), ('width', 0), ('penalty', -1)])
def test_illegal_numerics_are_rejected(field, value):
    spec = dict(MODELS['joint'], **{field: value})
    with pytest.raises(ValueError):
        learner.estimate(np.array([[0., .1, .2], [1., .2, .3]]), np.array([0.]), **spec)


def test_missing_feature_never_shrinks_training_labels():
    q, t, labels = fixture()
    with pytest.raises(ValueError, match='original known features'):
        learner.generate(q, t.iloc[:2], labels, MODELS, FEATURES)


def test_learned_mode_keeps_qqq_source_clock_guard(monkeypatch):
    from investment_assistant import valuation_research_inputs as clocks
    monkeypatch.setattr(learner, 'validate', lambda *_: [])
    with pytest.raises(ValueError, match='QQQ primary clock'):
        clocks.validate_registration(dict(source_mode=learner.MODE, asset='QQQ', clocks=['wrong'],
                                          evaluation_standard='research/contracts/score-review-standard-v6.json',
                                          selection=dict(primary_clock='wrong')), {}, {})


def test_bound_validation_rejects_forged_values_and_training_members(tmp_path, monkeypatch):
    from investment_assistant import long_horizon_research as lh
    q, t, labels = fixture()
    daily, _, registry = learner.generate(q, t, labels, MODELS, FEATURES)
    daily['reference'] = q.state
    paths = {name: tmp_path / (name + '.json') for name in ['definition', 'availability_evidence', 'training_inputs', 'forecasts', 'bundle']}
    for name in ['query_features', 'training_features', 'daily_output']:
        paths[name] = tmp_path / (name + '.csv')
    q.to_csv(paths['query_features'])
    t.to_csv(paths['training_features'])
    daily.to_csv(paths['daily_output'])
    config = dict(training_identity=dict(subject='proxy', product_subject='native', market='CN', currency='CNY', cash='cash', frozen_before='2020-03-20'),
                  references=dict(reference='state'), models=MODELS, features=FEATURES, budget=dict(max_daily_estimates=3))
    paths['definition'].write_text(json.dumps(config))
    for name in ['availability_evidence', 'training_inputs', 'bundle']:
        paths[name].write_text('{}')
    rows = [dict(candidate_id='joint', signal_date=day, prediction=float(daily.loc[day, 'joint']), baseline_prediction=None, training_signal_dates=registry[day]) for day in q.index]
    paths['forecasts'].write_text(json.dumps(rows))
    plan = dict(source_mode=learner.MODE, purpose='information_research', learned_ordinal_contract=str(learner.CONTRACT.relative_to(learner.ROOT)))
    bundle = dict(currency='CNY', cash='cash', candidates=[dict(id=x) for x in daily], learned_ordinal={k: str(v) for k, v in paths.items() if k not in ['forecasts', 'bundle']})
    monkeypatch.setattr(lh, 'load_inputs', lambda *_: dict(dates=['2020-03-20']))
    monkeypatch.setattr(lh, 'holding_labels', lambda *_: labels)
    learner.validate(plan, bundle, paths)
    bad = copy.deepcopy(rows)
    bad[0]['training_signal_dates'].append('2019-03-01')
    paths['forecasts'].write_text(json.dumps(bad))
    with pytest.raises(ValueError, match='mature frozen reconstruction'):
        learner.validate(plan, bundle, paths)
    paths['forecasts'].write_text(json.dumps(rows))
    daily.iloc[-1, 0] += .01
    daily.to_csv(paths['daily_output'])
    with pytest.raises(ValueError, match='exact bound generation'):
        learner.validate(plan, bundle, paths)
