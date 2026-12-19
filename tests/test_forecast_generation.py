"""Cross-market generation, matched numerical oracle, and immutable resume."""
import json

import numpy as np
import pandas as pd
import pytest

from investment_assistant import forecast_generation as gen
from investment_assistant import linear_forecasts as linear
from investment_assistant import long_horizon_research as lh
from investment_assistant.market_clock import sessions


def fixture(tmp_path, market):
    days = np.asarray(sessions('2014-01-01', '2021-12-31', market))
    months = pd.DatetimeIndex(days).to_period('M')
    starts = np.flatnonzero(np.r_[True, months[1:] != months[:-1]])
    ends = np.r_[starts[1:]-1, len(days)-1]
    decisions = [sessions(str((months[i]-1).start_time.date()), str((months[i]-1).end_time.date()), market)[-1] for i in starts]
    opens = 100*np.exp(np.arange(len(days))*.0002)
    np.savez(tmp_path/'prices.npz', dates=days, opens=opens, closes=opens*1.001,
             cash_daily_factor=np.full(len(days), 1.00003), decision_dates=np.asarray(decisions),
             execution_indices=starts, month_end_indices=ends)
    frame = pd.DataFrame({'x': np.sin(np.arange(len(decisions))*.3)}, index=decisions)
    frame.to_csv(tmp_path/'features.csv', index_label='signal_date', float_format='%.17g')
    (tmp_path/'source.txt').write_text('synthetic own-market close-known input; no real financial result')
    (tmp_path/'ledger.json').write_text(json.dumps(dict(family_id='test', trials=[dict(trial_id='C-1', candidate_id='C', status='planned')])))
    plan = dict(schema_version=gen.SCHEMA, asset='TEST-'+market, market=market,
                currency='USD' if market=='US' else 'CNY', cash='synthetic same-currency cash',
                sample_identity='synthetic native', historical_pit='synthetic_only', target=gen.TARGETS[0],
                inputs='prices.npz', features={'known': 'features.csv'}, origins=decisions, eligible_dates=decisions,
                horizons=[12,36], training=dict(minimum_n=8, fit_not_before='2018-01-01', eligible_dates=decisions,
                    states=[dict(feature='x', operator='lt', threshold=0., minimum_n=99)]),
                candidates=[dict(id='C', trial_id='C-1', features=['x'], ridge=.25)],
                budget=dict(max_fits=2, max_generated_rows=2*len(decisions), max_trials=1, max_complexity=2, max_solver_active_sets=4),
                ledger='ledger.json', provenance_files=['source.txt'])
    path=tmp_path/'plan.json'
    path.write_text(json.dumps(plan))
    return plan, path, frame


@pytest.mark.parametrize('market', ['US','CN'])
def test_shared_oracle_one_fit_maturity_coverage_and_immutable_resume(tmp_path, market, monkeypatch):
    plan, path, frame=fixture(tmp_path,market)
    directory=tmp_path/'generation'
    gen.freeze(path,directory)
    result=gen.run(directory)
    assert result['fits']==2 and result['currency']==plan['currency']
    actual=json.loads((directory/'forecasts.json').read_text())
    arrays=lh.load_inputs(tmp_path/'prices.npz',market)
    labels=lh.holding_labels(arrays,12)
    labels['log_excess']=np.expm1(labels.log_return)-np.expm1(labels.log_return-labels.log_excess)
    candidates=[dict(id='C',features=['x'],ridge=.25,fit_not_before='2018-01-01')]
    expected,_,fitted=linear.generate_linear(frame,labels,plan['origins'],plan['eligible_dates'],candidates,
                                           clock='known',horizon=12,minimum_training=8,max_fits=1)
    good=[r for r in actual if r['horizon_months']==12]
    np.testing.assert_allclose([r['prediction'] or np.nan for r in good],
                               [r['prediction'] or np.nan for r in expected],equal_nan=True)
    first=fitted['C']
    assert first['last_exit']<=first['calibration_date']
    assert all(r['training_signal_dates']==first['training_dates'] for r in good if r['prediction'] is not None)
    diagnostics=json.loads((directory/'training-diagnostics.json').read_text())
    assert all(r['coverage_status']=='limited' for r in diagnostics)
    assert diagnostics[0]['training_n'] != 60
    monkeypatch.setattr(linear,'fit_linear',lambda *a,**kw:pytest.fail('resume must not fit'))
    assert gen.run(directory)==result
    (directory/'forecasts.json').write_text('[]')
    with pytest.raises(ValueError,match='output differs'):
        gen.run(directory)


@pytest.mark.parametrize('defect', ['budget','log','training_pool','ledger','plan_change'])
def test_invalid_or_mutated_generation_is_rejected_without_live_writes(tmp_path,defect):
    plan,path,_=fixture(tmp_path,'US')
    if defect=='budget':
        plan['budget']['max_fits']=1
    if defect=='log':
        plan['target']=gen.TARGETS[1]
    if defect=='training_pool':
        plan['training']['eligible_dates']=['1900-01-01']
    if defect=='ledger':
        plan['candidates'][0]['trial_id']='not-registered'
    path.write_text(json.dumps(plan))
    directory=tmp_path/'out'
    if defect!='plan_change':
        with pytest.raises(ValueError):
            gen.freeze(path,directory)
        assert not directory.exists()
    else:
        gen.freeze(path,directory)
        value=json.loads((directory/'registration.json').read_text())
        value['plan']['training']['minimum_n']=60
        (directory/'registration.json').write_text(json.dumps(value))
        with pytest.raises(ValueError,match='registration differs'):
            gen.run(directory)


def test_legacy_date_conversion_uses_explicit_companion_without_loading_object_arrays(tmp_path):
    plan,_,_=fixture(tmp_path,'CN')
    with np.load(tmp_path/'prices.npz',allow_pickle=False) as z:
        arrays={k:z[k].copy() for k in z.files}
    pd.DataFrame({'date':arrays['dates']}).to_csv(tmp_path/'dates.csv',index=False)
    arrays['dates']=arrays['dates'].astype(object)
    np.savez(tmp_path/'legacy.npz',**arrays)
    before=(tmp_path/'legacy.npz').read_bytes()
    converted=tmp_path/'converted'
    value=gen.canonical_inputs(tmp_path/'legacy.npz',tmp_path/'dates.csv',converted,'CN')
    assert value['changes_live_state'] is False
    result=lh.load_inputs(converted/'inputs.npz','CN')
    np.testing.assert_array_equal(result['closes'],arrays['closes'])
    assert (tmp_path/'legacy.npz').read_bytes()==before
    assert (converted/'original.npz').read_bytes()==before


def test_training_diagnostic_is_available_before_any_fit(tmp_path,monkeypatch):
    _,path,_=fixture(tmp_path,'US')
    monkeypatch.setattr(linear,'fit_linear',lambda *a,**kw:pytest.fail('preflight must not fit'))
    result=gen.freeze(path,tmp_path/'out')
    assert len(result['training_preflight'])==2
    assert all(r['coverage_status']=='limited' for r in result['training_preflight'])


def test_two_states_of_an_extra_feature_keep_unique_diagnostic_columns(tmp_path):
    plan,path,frame=fixture(tmp_path,'CN')
    frame['state']=np.cos(np.arange(len(frame))*.2)
    frame.to_csv(tmp_path/'features.csv',index_label='signal_date')
    plan['training']['states']=[dict(feature='state',operator=op,threshold=0.,minimum_n=1) for op in ['lt','ge']]
    path.write_text(json.dumps(plan))
    directory=tmp_path/'states'
    gen.freeze(path,directory)
    result=gen.run(directory)
    assert result['fits']==2
    for row in json.loads((directory/'training-diagnostics.json').read_text()):
        assert sum(state['n'] for state in row['states'])==row['training_n']
        assert set(row['ranges'])=={'x','state'}


def test_current_overview_refresh_preserves_history_and_does_not_certify_deployment(tmp_path):
    from investment_assistant.score_research_workflow import refresh_overview
    old='Historical limitation remains.\n'
    (tmp_path/'OVERVIEW.md').write_text(old)
    (tmp_path/'CURRENT.md').write_text('Original current records.\n')
    entry=dict(conclusion='no upgrade',next_steps='observe',restart_conditions='new evidence',latest_report='/frozen/report.md')
    refresh_overview(tmp_path,entry)
    first=(tmp_path/'OVERVIEW.md').read_text()
    refresh_overview(tmp_path,entry)
    assert (tmp_path/'OVERVIEW.md').read_text()==first
    assert old in first and '实际路由未在研究收尾核验' in first
    assert (tmp_path/'CURRENT.md').read_text()=='Original current records.\n'
