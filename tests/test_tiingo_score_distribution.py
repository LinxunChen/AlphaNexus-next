import json
import runpy
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from investment_assistant import qqqm_calibrated_model as qqqm
from investment_assistant import score_distribution
from investment_assistant import tiingo_score_distribution as shape
from investment_assistant.market_clock import sessions
from investment_assistant.pipeline import digest


def test_changed_shape_or_dated_input_requires_another_investigation(tmp_path):
    dates = sessions("2022-01-01", "2023-12-31", "US")
    curve = pd.Series(5 + np.sin(np.arange(len(dates))/10), index=pd.Index(dates, name="date"), name="score")
    drivers = pd.DataFrame(dict(score=curve, adjusted_close=120, rolling_peak=120,
        rate_change=.0001, drawdown=.01, forecast=.17, rate=4.5, prior_rate=4.51,
        prior_rate_date="2021-09-23"), index=curve.index)
    review = score_distribution.review(curve.reset_index(), market="US", start=dates[0], end=dates[-1],
                                       rules=score_distribution.active_policy())
    facts = shape.diagnostic_facts("QQQM", curve, drivers, review)
    reviewed = tmp_path / "reviewed.json"
    reviewed.write_text(json.dumps({"QQQM":{"native":digest(facts)}}))
    def verdict(facts):
        return {item["status"] for item in shape.investigate(
            "QQQM", "native", facts, review, ["case.csv"], reviewed)["findings"].values()}
    assert verdict(facts) == {"explained"}
    changed = drivers.copy()
    changed.loc[dates[50], "rate"] = 4.75
    assert verdict(shape.diagnostic_facts("QQQM", curve, changed, review)) == {"unresolved"}
    changed.loc[dates[50], "score"] += .01
    with pytest.raises(AssertionError):
        shape.diagnostic_facts("QQQM", curve, changed, review)


def test_only_validated_return_prediction_may_extend_archived_rows(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / "scripts/rebuild_tiingo_score_quality.py"
    tools = runpy.run_path(str(script))
    definition = qqqm.algorithm_definition()
    dates = {"signal_date":"2021-10-29", "score":2.23, "prediction":.1095}
    plan = dict(symbol="QQQM", meta=dict(model_version=qqqm.VERSION, model_definition_id=digest(definition)),
                evidence=dict(rows=[dates]))
    record = dict(source=dict(prediction_target=definition["mapping"]["prediction"]["target"]),
                  rows=[dict(dates, return_prediction=.1095)])
    assert tools["archive_rows_match"](record, plan)
    for altered in [dict(dates, return_prediction=.1096), dict(dates, return_prediction=.1095, added=True)]:
        assert not tools["archive_rows_match"](dict(record, rows=[altered]), plan)
    assert not tools["archive_rows_match"](dict(record,source={}), plan)
    assert not tools["archive_rows_match"](record,dict(plan,symbol="BRK-B"))
    monkeypatch.setitem(tools["ref"].__globals__, "ROOT", tmp_path)
    contract = tmp_path / "cohort-contract.json"
    contract.write_text('{"cases":[]}')
    with pytest.raises(ValueError, match="sampling contract differs"):
        tools["frozen_design"]("QQQM", contract, True)
