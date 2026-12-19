"""The v18 macro estimator is not an additive, single-factor model."""

from copy import deepcopy

import pytest
from bs4 import BeautifulSoup

from investment_assistant import gold_score_detail as detail
from investment_assistant import gold_v18_model as gold
from investment_assistant.pipeline import digest
from investment_assistant.presentation import render_asset_navigation
from investment_assistant.score_numbers import change_number, precise, score_number
from investment_assistant.score_presentation import render_score


def example():
    day = "2026-12-11"
    info = dict(
        predicted_return=0.17273145392194386,
        reference_return=0.10655939699132133,
        predicted_drawdown=0.11759415576684079,
        reference_drawdown=0.11328288795574915,
        stress_gap=0.13805100443924603,
        mature_cases=136,
        unfinished_cases=12,
    )
    inputs = [
        dict(series_id=key, unit=spec[1], value=value, adopted_session=day, observation_date=d)
        for (key, spec), value, d in zip(
            detail.FIELDS.items(),
            (7.559, 2.81, 0.38, 0.06179178831867793),
            (day, "2026-12-09", "2026-12-09", "2026-12-10"),
            strict=True,
        )
    ]
    record = dict(
        symbol="518850",
        date=day,
        model_version=gold.VERSION,
        model_definition_id=digest(gold.definition()),
        score=0.000425179949816723,
        record_id="frozen",
        input_snapshot_id="receipt",
        explanation_version="exact-additive-v1",
        kind="exact_additive",
        factors=[dict(id="v18_return_risk", provenance_kind="final_model_output", reference=info, inputs=inputs)],
    )
    old = 0.0005054045025145726
    change = dict(
        status="available",
        from_date="2026-12-10",
        to_date=day,
        label="较前日变化",
        sessions=1,
        previous_score=old,
        score=record["score"] - old,
        factors=[dict(id="v18_return_risk")],
    )
    score = dict(
        date=day,
        value=record["score"],
        change=change,
        explanation=record,
        model_version=gold.VERSION,
        record_kind="original",
        observed_at="2026-12-11T09:03:05+00:00",
        status="current",
        summary="综合评分减分 5.000",
        change_summary="无变化",
    )
    return dict(symbol="518850", name="黄金ETF", score=score)


def test_v18_page_and_record_are_consistent_and_preserve_actual_evidence():
    asset = example()
    before = deepcopy(asset)
    page = BeautifulSoup(render_score(asset), "html.parser")
    panel = page.select_one(".panel.score")
    assert panel.select_one(".score-value").get_text(strip=True).startswith("<0.01")
    assert "微降" in panel.select_one(".score-change").text
    nav = BeautifulSoup(render_asset_navigation([asset], "518850"), "html.parser")
    assert nav.select_one("[data-kind=research] strong").text == "<0.01"
    assert "微降" in nav.select_one(".asset-tab-meta").text
    modal = page.select_one("#score-detail")
    assert modal.select_one(".factor-table") is None
    for value in (
        "7.27",
        "0.000425",
        "-0.000080",
        "17.27%",
        "10.66%",
        "11.76%",
        "11.33%",
        "13.81",
        "55.22",
        "2.81%",
        "+0.38",
        "+6.37%",
        "2026-12-09",
        "receipt",
        "frozen",
    ):
        assert value in modal.get_text()
    assert "减分 5.000" not in modal.text
    assert "stress_gap" not in modal.text
    public = detail.with_summaries(asset["score"])
    assert "7.27" in public["summary"]
    assert "-0.000080" in public["change_summary"]
    assert public["explanation"] is asset["score"]["explanation"]
    assert before == asset


def test_product_summary_keeps_unrelated_and_missing_scores_unchanged():
    score = example()["score"]
    for other in (dict(score, date="2026-12-10"), dict(score, model_version="old"), {"explanation": None}):
        assert detail.with_summaries(other) is other
    unavailable = dict(score, change={"status": "unavailable"}, change_summary="暂无可比分数")
    assert detail.with_summaries(unavailable)["change_summary"] == "暂无可比分数"


@pytest.mark.parametrize("failure", ["missing", "altered", "wrong_definition", "bad_number"])
def test_v18_incomplete_receipts_do_not_fabricate_a_decomposition(failure):
    asset = example()
    record = asset["score"]["explanation"]
    ref = record["factors"][0]["reference"]
    if failure == "missing":
        del ref["stress_gap"]
    elif failure == "altered":
        ref["stress_gap"] = 0
    elif failure == "bad_number":
        ref["predicted_return"] = float("nan")
    else:
        record["model_definition_id"] = "unbound"
    assert detail.breakdown(record) is None
    assert "不足以核对" in render_score(asset)
    assert "7.27" not in render_score(asset)


def test_old_gold_and_other_assets_never_get_v18_explanation():
    record = example()["score"]["explanation"]
    assert not detail.matches(dict(record, symbol="518880"))
    assert not detail.matches(dict(record, model_version="518850-DOWN-ATAN-MEM3-v1"))
    record["factors"][0]["inputs"][1]["unit"] = "ratio"
    html = detail.render(record, dict(status="unavailable", reason="缺少昨日原分"))
    assert "待核验" in html[0] and "缺少昨日原分" in html[1]


def test_precision_without_manufacturing_nonzero_scores_or_signed_zero():
    assert [score_number(x) for x in [0, 0.0004, 0.02, 4.29, 10]] == ["0.0", "<0.01", "0.02", "4.3", "10.0"]
    assert [change_number(x) for x in [0, -0.0, 0.00003, -0.00003, 0.75]] == ["持平", "持平", "微升", "微降", "+0.8"]
    assert precise(0.0, 6, signed=True) == "0.000000"
    assert float(precise(-1e-10, signed=True)) < 0
