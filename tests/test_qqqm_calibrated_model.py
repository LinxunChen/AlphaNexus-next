"""Production wrapper keeps prediction, causal missing behavior and exact explanation."""
import json

import numpy as np
import pandas as pd
import pytest

from investment_assistant import qqqm_calibrated_model as model
from investment_assistant import qqqm_models
from investment_assistant.explanation import additive_explanation
from investment_assistant.market_clock import sessions
from investment_assistant.model_sources import NasdaqInputs


def test_prediction_order_prefix_missing_and_explanation():
    days = pd.DatetimeIndex(sessions('2020-01-02', '2024-12-31', 'US'))
    x = np.arange(len(days))
    inputs = dict(adj_close=pd.Series(100*np.exp(.0004*x+.22*np.sin(x/57)), index=days),
                  DGS2=pd.Series(2+np.sin(x/150), index=days))
    old = model.base.map_inputs(inputs, days)
    new = model.map_inputs(inputs, days)
    np.testing.assert_array_equal(new.prediction, old.prediction)
    np.testing.assert_array_equal(new.score.isna(), old.score.isna())
    valid = old.score.notna()
    assert np.array_equal(np.argsort(old.score[valid], kind='stable'), np.argsort(new.score[valid], kind='stable'))
    stop = days[700]
    pd.testing.assert_frame_equal(model.map_inputs({k:v.loc[:stop] for k,v in inputs.items()}, days[:701]),new.iloc[:701])
    target = str(days[-1].date())
    factors = model.explain_factors(inputs,days,new,target)
    assert len(factors)==4
    assert abs(additive_explanation({},factors)['score']-new.score.iloc[-1])<1e-12
    broken = dict(inputs,DGS2=inputs['DGS2'].iloc[:-20])
    assert pd.isna(model.map_inputs(broken,days).score.iloc[-1])
    assert model.MAPPING == model.algorithm_definition()['mapping']
    assert qqqm_models.for_version(model.VERSION,strict=True) is model


@pytest.mark.parametrize('version',[model.VERSION,model.base.VERSION])
def test_same_rd_source_dispatch(tmp_path,monkeypatch,version):
    (tmp_path/'admission.json').write_text(json.dumps(dict(model_version=version)))
    calls=[]
    def capture(bundle,cache,target):
        calls.append((bundle,cache,target))
        return {'series':{'DGS2':{}},'requested_target':target}
    monkeypatch.setattr('investment_assistant.qqqm_rd_sources.capture',capture)
    value=NasdaqInputs(tmp_path,tmp_path/'cache').fetch('2026-10-26')
    assert set(value['series'])=={'DGS2'} and len(calls)==1
