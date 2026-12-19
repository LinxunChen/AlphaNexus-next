"""Timing variants preserve historical dispatch and reject missing and future inputs."""

import numpy as np
import pandas as pd
import pytest

from investment_assistant import qqqm_latest_model as rd
from investment_assistant import qqqm_models, sg041_today_model as sg, timing_candidates as tc
from investment_assistant.market_clock import sessions
from investment_assistant.observation_models import explain_model, model_for_version
from investment_assistant.pipeline import digest
from investment_assistant.score_release_workflow import qqqm_timing_route


def test_routes_and_approval_identity():
    for symbol, adapter, dispatch in [("563020", sg, model_for_version), ("QQQM", rd, qqqm_models.for_version)]:
        ids = tc.identities(symbol)
        assert dispatch(ids["model_version"]) is adapter
        assert dispatch(ids["prior_version"]) is adapter.prior
        definition = adapter.definition() if adapter is sg else adapter.algorithm_definition()
        assert digest(definition) == ids["model_definition_id"]
        assert qqqm_timing_route(ids) == (symbol == "QQQM")
        assert not qqqm_timing_route(dict(ids, model_definition_id=ids["prior_definition_id"]))
    assert not qqqm_timing_route({"asset": "QQQM", "model_version": rd.VERSION})


def test_dividend_uses_only_today_and_includes_today_in_ma():
    days = sessions(sg.HISTORY_START, "2026-12-14", "CN")[-250:]
    day = days[-1]
    rows = [dict(date=d, adj_close=1 if d != day else 1.1) for d in days]
    dy = dict(object="H30269", observations=[dict(date=days[-3], value=0.02), dict(date=day, value=0.05)])
    snap = dict(prices=rows, series={"dy": dy})
    price, dividend = sg.calculate(snap, day)
    assert price["reference"]["reference_price"] == pytest.approx(1.0004)
    assert dividend["inputs"][0]["observation_date"] == day and dividend["subscore"] == 5
    assert dividend["reference"]["lag_sessions"] == dividend["reference"]["carry_sessions"] == 0
    assert explain_model(sg, snap, day)["score"] == pytest.approx(sg.raw_scores(sg.frames(snap)).iloc[-1])
    dy["observations"][-1]["value"] = None
    with pytest.raises(ValueError):
        sg.calculate(snap, day)
    assert sg.raw_usage(dy, day)["source_date"] is None
    dy["observations"].append(dict(date=day, value=0.05))
    with pytest.raises(ValueError):
        sg.frames(snap)


def test_rate_endpoints_use_distinct_information_sets():
    days = pd.DatetimeIndex(sessions("2025-06-02", "2026-12-15", "US"))
    price = pd.Series(np.linspace(10, 15, len(days)), index=days)
    raw = pd.Series(np.linspace(3, 4, len(days)), index=days)
    inputs = dict(adj_close=price, DGS2=raw)
    day, prior = map(lambda i: str(days[i].date()), [-1, -64])
    receipt = dict(
        requested_target=day,
        series={"DGS2": {"observations": [dict(date=day, value=4.0)]}},
        rate_endpoint_receipts={prior: {"period": str(days[-66].date())}},
    )
    rd.bind_capture(inputs, receipt, day)
    result = rd.map_inputs(inputs, days)
    assert result.loc["2026-11-11"].notna().all()
    assert result.attrs["periods"][days.get_loc("2026-11-11")] == pd.Timestamp("2026-11-09")
    assert result.iloc[-1].RATE2_D63 == pytest.approx(-(4 - raw.iloc[-66]) / 100)
    now, early = rd.explain_factors(inputs, days, result, day)[1]["inputs"]
    assert now["observation_date"] == day and early["adopted_session"] == prior
    assert early["observation_date"] == str(days[-66].date()) and early["carry_sessions"] == 2
    assert now["lag_sessions"] == early["lag_sessions"] == 0
    raw.iloc[-64] += 10
    assert rd.map_inputs(inputs, days).iloc[-1].score == result.iloc[-1].score
    raw.iloc[-66] = np.nan
    assert pd.isna(rd.map_inputs(inputs, days).iloc[-1].score)
    with pytest.raises(ValueError):
        rd.bind_capture(
            inputs, dict(receipt, series={"DGS2": {"observations": [dict(date="2026-12-16", value=1.0)]}}), day
        )
    with pytest.raises(ValueError):
        rd.bind_capture(
            inputs, dict(receipt, series={"DGS2": {"observations": [dict(date=day, value=4.0, withdrawn=True)]}}), day
        )
    with pytest.raises(ValueError):
        rd.map_inputs(inputs, days.delete(-20))
