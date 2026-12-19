import json
from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest
from factor_evidence_fixture import make_native_sources

from investment_assistant.market_clock import session_close_at
from investment_assistant.score_promotion_provenance import verify_daily_factors, verify_daily_market
from investment_assistant.score_promotion_research import reference


@pytest.fixture
def sample(tmp_path):
    field = dict(field="a", source="publisher", source_version="r1", qualification_id="l2-a", role="required")
    optional = {**field, "field": "b", "qualification_id": "l2-b", "role": "optional"}
    study = dict(
        asset="QQQM",
        market="US",
        model_version="v",
        model_definition_id="model",
        algorithm_definition_id="algo",
        factor_inputs=[field, optional],
    )
    rows = [
        dict(date=d, score=s, open=101.11, close=105.88, cash_factor=1.0001)
        for d, s in (("2020-12-23", 5), ("2020-12-24", 8))
    ]
    sources = make_native_sources(tmp_path, study, rows)
    return study, rows, {k: Path(v["path"]) for k, v in sources.items()}


def save(path, data):
    path.write_text(json.dumps(data))


def test_stage_specific_scores_missing_and_optional(sample):
    study, rows, paths = sample
    path = paths["point_in_time"]
    manifest = json.loads(path.read_text())
    for d in manifest["days"]:
        d["inputs"].pop()
        d["mapped_score"] += 1
    save(path, manifest)
    verify_daily_factors(path, rows, study, stage="algorithm")
    verify_daily_factors(path, [{**r, "score": r["score"] + 1} for r in rows], study, stage="mapped")
    with pytest.raises(ValueError, match="冻结值"):
        verify_daily_factors(path, rows, study, stage="mapped")
    with pytest.raises(ValueError, match="缺分状态"):
        verify_daily_factors(path, [dict(rows[0], score=""), rows[1]], study, stage="algorithm")
    manifest["days"] = manifest["days"][1:]
    save(path, manifest)
    with pytest.raises(ValueError, match="缺少当日"):
        verify_daily_factors(path, rows, study, stage="algorithm")


@pytest.mark.parametrize(
    "case",
    [
        "catalog",
        "subject",
        "model",
        "wrong_source",
        "missing",
        "unlisted",
        "future_release",
        "future_date",
        "nonfinite",
        "duplicate",
        "tamper",
    ],
)
def test_pit_does_not_inherit_or_backdate_fields(sample, case):
    study, rows, paths = sample
    path = paths["point_in_time"]
    manifest = json.loads(path.read_text())
    data = Path(manifest["observations"]["path"])
    original = json.loads(data.read_text())
    current = manifest["days"][-1]
    value = original["observations"][-2]
    if case == "catalog":
        manifest = {"levels": {"L1": [], "L2": [], "L3": []}}
    elif case == "subject":
        manifest["subject"] = "SPY"
    elif case == "model":
        manifest["model_definition_id"] = "old"
    elif case == "wrong_source":
        value["source_version"] = "later-revision"
    elif case == "missing":
        current["inputs"].pop(0)
    elif case == "unlisted":
        value["field"] = "unapproved"
    elif case == "future_release":
        # Dec 24 was an early US close, so 16:00 EST would be too late.
        value["source_available_at"] = (session_close_at(current["date"], "US") + timedelta(seconds=1)).isoformat()
    elif case == "future_date":
        value["observation_date"] = "2020-12-25"
    elif case == "nonfinite":
        value["value"] = float("nan")
    elif case == "duplicate":
        current["inputs"].append(current["inputs"][0])
    elif case == "tamper":
        value["value"] += 1
    save(data, original)
    if "observations" in manifest and case != "tamper":
        manifest["observations"] = reference(data)
    save(path, manifest)
    with pytest.raises(ValueError):
        verify_daily_factors(path, rows, study, stage="algorithm")


def test_market_archive_npz_and_dated_cash(sample, tmp_path):
    study, rows, paths = sample
    data = tmp_path / "research-inputs.npz"
    np.savez(
        data,
        dates=[r["date"] for r in rows],
        opens=[r["open"] for r in rows],
        closes=[r["close"] for r in rows],
        cash_daily_factor=[r["cash_factor"] for r in rows],
    )
    for kind in ("adjusted_prices", "cash"):
        path = paths[kind]
        manifest = json.loads(path.read_text())
        manifest["data"] = reference(data)
        save(path, manifest)
    score_path = tmp_path / "scores.csv"
    score_path.touch()
    verify_daily_market(paths["adjusted_prices"], paths["cash"], rows, study, score_path=score_path)
    with pytest.raises(ValueError, match="自身交易历史始于 2020-10-13"):
        verify_daily_market(
            paths["adjusted_prices"], paths["cash"], [dict(rows[0], date="2019-12-23")], study, score_path=score_path
        )
    with pytest.raises(ValueError, match="同日"):
        verify_daily_market(
            paths["adjusted_prices"],
            paths["cash"],
            [dict(rows[0], cash_factor=1), rows[1]],
            study,
            score_path=score_path,
        )


@pytest.mark.parametrize(
    "case", ["late_price", "self_proof", "missing_day", "duplicate", "currency", "subject", "basis"]
)
def test_market_cannot_use_score_csv_or_other_price_and_cash(sample, tmp_path, case):
    study, rows, paths = sample
    kind = "cash" if case == "currency" else "adjusted_prices"
    path = paths[kind]
    manifest = json.loads(path.read_text())
    data = Path(manifest["data"]["path"])
    scores = tmp_path / "scores.csv"
    scores.touch()
    if case == "late_price":
        rows[0]["open"] += 0.001
    elif case == "self_proof":
        scores = data
    elif case in ("missing_day", "duplicate"):
        lines = data.read_text().splitlines()
        data.write_text("\n".join(lines[:-1] if case == "missing_day" else [*lines, lines[-1]]) + "\n")
        manifest["data"] = reference(data)
    elif case == "currency":
        manifest["currency"] = "CNY"
    elif case == "subject":
        manifest["subject"] = "SPY"
    elif case == "basis":
        manifest["price_basis"] = "unadjusted"
    save(path, manifest)
    with pytest.raises(ValueError):
        verify_daily_market(paths["adjusted_prices"], paths["cash"], rows, study, score_path=scores)


def test_first_ready_requires_actual_time_and_rejects_latest_revised(sample):
    study, rows, paths = sample
    study["signal_clock"] = "first_ready"
    path = paths["point_in_time"]
    manifest = json.loads(path.read_text())
    for day in manifest["days"]:
        day["decision_at"] = session_close_at(day["date"], "US").isoformat()
    save(path, manifest)
    verify_daily_factors(path, rows, study, stage="mapped")
    with pytest.raises(ValueError, match="诊断研究"):
        verify_daily_factors(path, rows, dict(study, mode="latest_revised"), stage="mapped")
    manifest["days"][0]["decision_at"] = "2020-12-24T09:00:01+08:00"
    save(path, manifest)
    with pytest.raises(ValueError, match="允许班次"):
        verify_daily_factors(path, rows, study, stage="mapped")
