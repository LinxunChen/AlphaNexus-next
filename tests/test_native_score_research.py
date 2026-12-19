"""Native adapter boundaries; evaluation semantics are covered by shared tests."""

import copy
import json

import numpy as np
import pandas as pd
import pytest

from investment_assistant.market_clock import sessions
from investment_assistant.native_score_research import (
    BASE_PROFILE,
    PROFILE,
    align_observations,
    native_frame,
    parity,
    prepare_case,
    read_supplement,
)
from investment_assistant.score_evaluation import evaluate_candidate, rank_candidates
from investment_assistant.score_experiments import candidate_pool


@pytest.fixture(scope="module")
def native_data():
    days = sessions("2023-12-14", "2026-10-16", "CN")
    source_days = ["2010-01-04", *sessions("2023-12-01", "2026-10-16", "CN")]
    data = {
        "etf": {"rows": [{"symbol": "563020", "market": "CN", "trade_date": day,
                          "open": 1.0, "close": 1.01, "adj_close": 0.9 + i / 10000}
                         for i, day in enumerate(days)]},
        "index": {"observations": [{"stockCode": "H30269", "date": day, "dyr.mcw": 0.06,
                                    "dyr.y5.mcw.cvpos": 0.8} for day in source_days]},
        "bond": {"observations": [{"date": day, "tcm_y10": 0.02} for day in source_days]},
        "cash": {"rows": [{"observation_date": day, "release_date": day, "observation_value": 3.0,
                           "market": "CN", "series_key": "cn_shibor_3m"} for day in reversed(source_days)]},
    }
    return data


def frame(data):
    return native_frame(data, asset="563020", index="H30269", as_of="2026-10-16", profile=json.loads(PROFILE.read_text()))


def test_observation_delay_carry_and_future_append_do_not_change_prefix():
    calendar = pd.bdate_range("2024-01-01", "2024-01-31")
    observed = pd.Series([4.0], index=["2024-01-03"])
    aligned = align_observations(observed, calendar, lag=2, carry=5)
    assert aligned.loc["2024-01-04"].isna().all()
    assert aligned.loc["2024-01-05", "value"] == 4
    assert aligned.loc["2024-01-05", "source_date"] == "2024-01-03"
    assert aligned.loc["2024-01-12", "value"] == 4
    assert pd.isna(aligned.loc["2024-01-15", "value"])
    more = pd.concat([observed, pd.Series([999.0], index=["2024-01-22"])])
    pd.testing.assert_frame_equal(aligned.loc[:"2024-01-22"], align_observations(more, calendar, lag=2, carry=5).loc[:"2024-01-22"])


def test_native_warmup_complete_periods_and_cash_units(native_data):
    values = frame(native_data)
    assert values.ma250.iloc[:249].isna().all()
    assert values.ma250.first_valid_index() == pd.Timestamp("2024-12-25")
    assert values.adj_open.iloc[0] == pytest.approx(values.adj_close.iloc[0] / 1.01)
    assert values.cn10y_ratio.iloc[-1] == 0.02
    pool = candidate_pool(json.loads(BASE_PROFILE.read_text()))
    own, atoms, candidates = prepare_case(values, pool, as_of="2026-10-16", full_pool=True)
    longer, _, smaller = prepare_case(values, pool, as_of="2026-10-16", full_pool=False)
    assert (len(candidates), len(smaller)) == (44, 8)
    assert (str(own.dates[0]), str(own.dates[-1]), len(own.execution_indices)) == ("2025-01-02", "2026-09-30", 21)
    assert (str(longer.dates[0]), len(longer.execution_indices)) == ("2024-01-02", 33)
    assert own.cash_daily_factor[0] == 1
    assert own.cash_daily_factor[1] == pytest.approx(1 + 0.03 / 365)
    weekend = np.flatnonzero(np.diff(pd.DatetimeIndex(own.dates).to_numpy(dtype="datetime64[D]")).astype(int) == 3)[0] + 1
    assert own.cash_daily_factor[weekend] == pytest.approx(1 + 0.03 * 3 / 365)
    monthly = {key: atoms.loc[pd.DatetimeIndex(own.decision_dates), key].to_numpy() for key in atoms}
    result = evaluate_candidate(own, {"dividend_yield::high": 1}, monthly, universe=list(atoms), aliases={},
                                identity={"candidate_id": "synthetic", "experiment_id": "test"}, diagnostics=False)
    assert result["checks"]["rolling_stage"] is None
    assert result["checks"]["consecutive_years"] is None
    assert not rank_candidates([result])
    assert parity(own, np.stack([np.full(21, 5.0), np.linspace(0, 10, 21)]))["status"] == "passed"


@pytest.mark.parametrize("defect", ["duplicate", "missing", "wrong_subject", "nonpositive"])
def test_bad_native_prices_never_silently_replaced(native_data, defect):
    data = copy.deepcopy(native_data)
    bars = data["etf"]["rows"]
    if defect == "duplicate":
        bars.append(bars[-1])
    elif defect == "missing":
        del bars[20]
    elif defect == "wrong_subject":
        bars[0]["symbol"] = "515180"
    else:
        bars[0]["open"] = 0
    with pytest.raises(ValueError):
        frame(data)


def test_factor_or_cash_gap_inside_period_stops_instead_of_neutral_fill(native_data):
    values = frame(native_data)
    pool = candidate_pool(json.loads(BASE_PROFILE.read_text()))
    values.loc["2025-03-31", "dividend_yield"] = np.nan
    with pytest.raises(ValueError, match="factor gap"):
        prepare_case(values, pool, as_of="2026-10-16", full_pool=True)
    values = frame(native_data)
    values.loc["2025-03-31", "cash_percent"] = np.nan
    with pytest.raises(ValueError, match="cash input"):
        prepare_case(values, pool, as_of="2026-10-16", full_pool=True)


def test_uncertified_early_vendor_percentile_does_not_bypass_full_five_years(native_data):
    data = copy.deepcopy(native_data)
    data["index"]["observations"] = data["index"]["observations"][1:]
    values = frame(data)
    assert values.dividend_percentile_5y.isna().all()


def test_supplement_fingerprint_and_identity_are_checked(tmp_path):
    (tmp_path / "manifest.json").write_text(json.dumps({"asset": "515180", "index": "000922", "files": {"etf.json.gz": "wrong"}}))
    (tmp_path / "etf.json.gz").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="fingerprint"):
        read_supplement(tmp_path)


def test_preregistration_precedes_every_actual_evaluation(native_data, tmp_path, monkeypatch):
    import investment_assistant.native_score_research as adapter

    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "manifest.json").write_text("frozen-source")
    output = tmp_path / "experiment"

    def create(path):
        path.mkdir()
        return path

    monkeypatch.setattr(adapter, "ROOT", tmp_path)
    monkeypatch.setattr(adapter, "output_directory", create)
    monkeypatch.setattr(adapter, "read_capture", lambda _: ({"as_of": "2026-10-16"}, native_data))
    called = []

    def evaluate(*args, **kwargs):
        saved = json.loads((output / "preregistration.json").read_text())
        assert saved["evaluation_started"] is False
        assert len(saved["candidate_pool"]) == 44
        assert saved["case_evaluations"] == 52
        assert saved["standard_sha256"] == adapter.sha(adapter.STANDARD)
        assert saved["adapter_sha256"] == adapter.sha(adapter.Path(adapter.__file__))
        called.append(kwargs["case_id"])
        return {"case_id": kwargs["case_id"], "results": []}

    monkeypatch.setattr(adapter, "evaluate_case", evaluate)
    result = adapter.run_native_research(snapshot, output)
    assert called == ["563020-native-common", "563020-native-valuation"]
    assert result["case_evaluations"] == 52
    assert result["formal_promotion"] is False
