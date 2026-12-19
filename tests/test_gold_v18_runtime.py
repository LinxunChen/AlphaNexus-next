import copy
import json
import sqlite3
from datetime import UTC, datetime

import pandas as pd
import pytest

from investment_assistant import gold_v18_model as model
from investment_assistant import gold_v18_sources, observation_models, score_refresh
from investment_assistant.pipeline import digest
from investment_assistant.storage import initialize


def test_filed_definition_and_month_end_fences():
    assert digest(model.definition()) == "fa0f15dbc39db32b0c7961dc97843842725630b32c42feef09bcc3a824d9e1c4"
    assert gold_v18_sources.origin_days("2026-12-31") == []
    assert gold_v18_sources.origin_days("2027-01-04") == ["2026-12-31"]
    market = list(model.bundle()["cash_factors"])
    rows = [{"date": day, "adj_open": 1.1, "adj_close": 1.2} for day in market]
    data = {"series": {"cash": {"observations": [{"date": "2026-12-02", "value": 1.4}]}}, "prices": rows}
    native = model.native_path(data, market[-1])
    assert native["decision_dates"][-1] == "2026-11-30"
    assert native["dates"][native["month_end_indices"][-1]] == "2026-11-30"
    assert native["dates"][native["execution_indices"][-1]] == "2026-12-01"


def test_cash_history_and_historical_gaps_are_preserved():
    recorded = model.bundle()["historical_scores"]
    snapshot = {"prices": [{"date": model.FROZEN_THROUGH}]}
    computed = model.frames(snapshot).iloc[:, 0]
    assert len(computed) == 1457 and computed.isna().sum() == 8
    assert computed.loc[pd.Timestamp(model.FROZEN_THROUGH)] == recorded[model.FROZEN_THROUGH]
    assert set(computed.index[computed.isna()].strftime("%Y-%m-%d")) == {d for d, v in recorded.items() if v is None}


def test_live_source_dispatch_leaves_legacy_source_contract_intact(tmp_path):
    path = tmp_path / "active.sqlite"
    initialize(tmp_path / "research.sqlite")
    initialize(path, symbol=model.SYMBOL)
    with sqlite3.connect(tmp_path / "research.sqlite") as conn:
        conn.execute("CREATE TABLE observation_models(symbol,path)")
        conn.execute("INSERT INTO observation_models VALUES(?,?)", (model.SYMBOL, str(path)))
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE model_activation(payload)")
        conn.execute("INSERT INTO model_activation VALUES(?)", (json.dumps({"model_version": model.VERSION}),))
    source = observation_models.inputs_for_active_model(tmp_path / "research.sqlite", symbol="518850")
    assert isinstance(source, gold_v18_sources.GoldV18Inputs)
    assert source.primary == tmp_path / "research.sqlite" and source.symbol == "518850"


def test_revised_fx_or_training_receipt_does_not_reuse_same_score():
    raw = {
        "kind": "current_capture",
        "symbol": "518850",
        "source": "tushare_cn_fund_market",
        "source_version": "test",
        "prices": [],
        "v18_origin_receipts": {},
        "series": {k: {"value": 1.5, "evidence": {"receipt_id": "old"}} for k in model.MACRO_KEYS},
    }
    raw["series"]["cash"] = {"source": "tushare", "source_version": "shibor.3m;percent;v1", "observations": []}
    base = score_refresh.data_revision(raw)
    recaptured = {**raw, "collected_at": datetime.now(UTC).isoformat()}
    assert score_refresh.data_revision(recaptured) == base
    corrected = copy.deepcopy(raw)
    corrected["series"]["ECB_FIXED6_CHANGE"]["value"] = 1.6
    assert score_refresh.data_revision(corrected) != base
    corrected = copy.deepcopy(raw)
    corrected["v18_origin_receipts"] = {"2026-12-31": {"DFII10": {"receipt_id": "new"}}}
    assert score_refresh.data_revision(corrected) != base


def test_stale_macro_versions_cannot_be_used_as_current():
    fields = {k: {"source": "test", "target": "2026-12-07", "value": 0.1} for k in model.MACRO_KEYS}
    with pytest.raises(ValueError, match="不一致"):
        model.estimate({"prices": [{"date": "2026-12-08", "adj_close": 7.5}], "series": fields}, "2026-12-08")
