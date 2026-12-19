"""Causal state, strict inputs and fixed-prefix observation contracts."""
import json

import numpy as np
import pandas as pd
import pytest

from investment_assistant import qqqm_models
from investment_assistant import qqqm_synthesis_model as model
from investment_assistant.market_clock import sessions
from investment_assistant.pipeline import digest
from investment_assistant.r006_model import algorithm_definition
from investment_assistant.score_notifications import enqueue_score


def sample():
    days = pd.DatetimeIndex(sessions("2001-01-02", "2012-12-31", "US"))
    n = np.arange(len(days))
    raw = {key: pd.Series(2+i*.3+np.sin(n/49+i)*.2+n*.0001, index=days)
           for i, key in enumerate(("DGS1MO", "DGS2", "DGS5", "T10YIE"))}
    own = days[days >= "2007-01-03"]
    raw["adj_close"] = pd.Series(100*np.exp(np.arange(len(own))*.0002+np.sin(np.arange(len(own))/11)*.01), index=own)
    return raw, own


def test_neutral_seed_and_missing_reset_require_full_state_warmup():
    x = pd.Series([10.]*45+[np.nan]+[10.]*25)
    y = model.smooth(x)
    assert y.iloc[:19].isna().all()
    assert y.iloc[19] == pytest.approx(10-5*(19/21)**20)
    assert y.iloc[45:65].isna().all()
    assert y.iloc[65] == pytest.approx(y.iloc[19])


def test_full_model_prefix_causality_and_stale_input_is_unknown():
    raw, days = sample()
    expected = model.map_inputs(raw, days)
    boundary = days[-45]
    prefix = model.map_inputs({k: v.loc[:boundary] for k, v in raw.items()}, days[days <= boundary])
    np.testing.assert_allclose(prefix.score, expected.loc[:boundary, "score"], rtol=0, atol=1e-12, equal_nan=True)
    broken = {**raw, "DGS1MO": raw["DGS1MO"].iloc[:-15]}
    assert pd.isna(model.map_inputs(broken, days).score.iloc[-1])
    with pytest.raises(ValueError, match="exact synthesis"):
        model.map_inputs({k: v for k, v in raw.items() if k != "DGS5"}, days)


def test_nested_explanation_reconstructs_state_and_final_score():
    raw, days = sample()
    mapped = model.map_inputs(raw, days)
    factors = model.explain_factors(raw, days, mapped, str(days[-1].date()))
    assert len(factors) == 4
    assert len(factors[-1]["components"]) == 4
    total = 5+sum(x["coefficient"]*(x["subscore"]-5) for x in factors)
    assert total == pytest.approx(mapped.score.iloc[-1], abs=1e-12)
    members = factors[-1]["components"]
    raw_macro = np.clip(5+sum(x["centered_contribution"] for x in members), 0, 10)
    assert raw_macro == pytest.approx(mapped.macro_raw.iloc[-1], abs=1e-12)
    assert all(x["coefficient"] == model.MACRO[x["id"]] for x in members)


def test_source_does_not_request_pe_and_rejects_prefix_revision(tmp_path, monkeypatch):
    from investment_assistant import qqqm_synthesis_sources as sources
    prefixes = tmp_path/"bundle/prefixes"
    prefixes.mkdir(parents=True)
    for key in sources.SERIES:
        (prefixes/(key+".receipt.json")).write_text(json.dumps({"observations": [{"observation_date": "2026-10-15", "value": 3.}]}))
    monkeypatch.setattr(sources, "collect_fred_release", lambda k: {"status": "unverified"})
    called = []
    def collect(key):
        called.append(key)
        return b"source", {"receipt_version": "test", "fetched_at": "2026-10-20T08:00:00+00:00",
                           "observations": [{"observation_date": "2026-10-15", "value": 3.}, {"observation_date": "2026-10-16", "value": 3.1}]}
    value = sources.capture(tmp_path/"bundle", tmp_path/"captures", "2026-10-19", collector=collect)
    assert set(called) == set(sources.SERIES) == set(value["series"])
    def revised(key):
        raw, item = collect(key)
        item["observations"][0]["value"] = 4.
        return raw, item
    with pytest.raises(ValueError, match="prefix revision"):
        sources.capture(tmp_path/"bundle", tmp_path/"captures", "2026-10-19", collector=revised)
    def removed(key):
        raw, item = collect(key)
        item["observations"] = item["observations"][1:]
        return raw, item
    with pytest.raises(ValueError, match="prefix revision"):
        sources.capture(tmp_path/"bundle", tmp_path/"captures", "2026-10-19", collector=removed)


def test_existing_r006_definition_and_silent_first_observation():
    assert digest(qqqm_models.for_version("QQQM-R006-v1").algorithm_definition()) == digest(algorithm_definition())
    # No DB access at all is allowed for a deliberately silent cutover record.
    enqueue_score(None, {"notification_baseline": True}, None)
    assert qqqm_models.for_version(model.VERSION) is model


def test_v2_history_does_not_label_flat_scores_as_quality_passed():
    from investment_assistant.score_history import diagnostics
    from investment_assistant.score_history_presentation import render_history
    days = sessions("2022-01-03", "2023-12-29", "US")
    points = [{"date": d, "score": 5., "raw_score": 5., "record_kind": "historical_rebuild"} for d in days]
    result = diagnostics(points, "US", True, "asset-score-quality-v2-research")
    assert result["status"] == "failed"
    assert not result["quality_v2"]["full"]["checks"]["central_range"]
    html = render_history({"status": "available", "points": points, "original_observations": 0, "diagnostics": result})
    assert "共同分数质量v2" in html and "未通过" in html
