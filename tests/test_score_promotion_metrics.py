import json
from math import ceil, sqrt
from statistics import mean, stdev

import pandas as pd
import pytest

from investment_assistant import score_promotion_metrics as metrics
from investment_assistant.market_clock import sessions
from investment_assistant.score_promotion_metrics import evaluate_daily_promotion, evaluate_replacement


@pytest.fixture(scope="module")
def history():
    days = sessions("2019-01-02", "2021-12-31", "US")
    scores = [3.0, 5.0, 7.0]
    return [
        {
            "date": day,
            "score": scores[i % 3],
            "open": 100 / (1 + 0.1 * (scores[(i - 1) % 3] - 4)),
            "close": 100.0,
            "cash_factor": 1.0,
        }
        for i, day in enumerate(days)
    ]


def assess(rows, **options):
    return evaluate_daily_promotion(rows, market="US", **options)


def cleared(result):
    dist = result["distribution"]
    return {
        "evidence_id": dist["evidence_id"],
        "resolved_triggers": dist["triggers"],
        "evidence": "test-investigation.json",
        "conclusion": "核实冻结的三分值输入和重算结果",
    }


def test_daily_ratings_and_distribution_require_current_investigation(history):
    first = assess(history)
    assert first["rank"]["passed"] and first["value"]["passed"]
    assert first["rank"]["stress"]["supported"] == first["rank"]["stress"]["checks"]
    assert first["rank"]["differences"]["spread"] == pytest.approx(0.4)
    assert first["distribution"]["status"] == "pending"
    assert set(first["distribution"]["triggers"]) == {"full_concentration", "recent_concentration"}
    # Copying the list of triggers does not establish any of their causes.
    assert assess(history, investigation=cleared(first))["distribution"]["status"] == "pending"
    bad = [*history[:-1], dict(history[-1], score=8)]
    assert assess(bad, investigation=cleared(first))["distribution"]["status"] == "pending"
    failed = dict(cleared(first), status="failed")
    assert assess(history, investigation=failed)["distribution"]["status"] == "failed"


def test_unmatured_days_contribute_only_to_distribution_and_keep_missing_dates(history):
    rows = [dict(v) for v in history[:150]]
    rows[0]["score"] = None
    rows[1]["score"] = 4
    rows[2]["score"] = 6
    r = assess(rows)
    assert r["mature_days"] == 0 and r["rank"]["status"] == "insufficient"
    dist = r["distribution"]
    assert dist["full"]["missing_n"] == 1 and dist["full"]["n"] == 149
    assert dist["support"]["middle"]["days"] == sum(v["score"] is not None and 4 <= v["score"] <= 6 for v in rows)
    assert dist["support"]["high"]["missing_months"] == 0
    json.dumps(r, allow_nan=False)


def test_partial_failure_and_shortage_both_survive(history):
    rows = [dict(v, score=3 if i % 2 else 5) for i, v in enumerate(history)]
    for i in range(1, len(rows)):
        rows[i]["open"] = 100 / (1.2 if rows[i - 1]["score"] == 5 else 1.0)
    result = assess(rows)
    value = result["value"]
    assert value["status"] == "failed"
    assert any("中档收益偏差" in msg for msg in value["reasons"])
    assert any("高档0笔、0个月，缺12笔、6个月" == msg for msg in value["reasons"])
    assert result["distribution"]["status"] == "insufficient"
    assert result["distribution"]["unresolved_triggers"]


def test_actual_month_delete_checks_hold_membership_fixed(history):
    rows = [dict(v) for v in history]
    for previous, current in zip(rows, rows[1:], strict=False):
        gain = {3: 0.02, 5: 0.04, 7: 0.01}[previous["score"]]
        if previous["date"].startswith("2020-01") and previous["score"] == 7:
            gain = 3.0
        current["open"] = 100 / (1 + gain)
    result = assess(rows)["rank"]
    assert result["differences"]["spread"] > 0.02
    assert result["status"] == "failed"
    assert any(v["removed"] == ["2020-01"] for v in result["stress"]["failures"])


def test_invalid_or_incomplete_native_history_blocks(history):
    for rows in ([*history[:10], *history[11:]], [history[0], history[0]], [dict(history[0], score=11)]):
        with pytest.raises(ValueError):
            assess(rows)
    broken = [*history[:7], dict(history[7], cash_factor=None), *history[8:]]
    with pytest.raises(ValueError, match="价格或现金"):
        assess(broken)
    r = assess(history, through=history[3]["date"])
    assert r["distribution"]["full"]["n"] == 4


def test_replacement_uses_common_days_preserves_ties_and_checks_repair(history):
    old = {v["date"]: 6 + 0.3 * v["score"] for v in history}
    params = dict(market="US", mode="mapping", target="repair", repair={"kind": "coverage"})
    fixed = evaluate_replacement(history, old, **params)
    assert fixed["passed"] and fixed["repair"]["new_met_target"]
    old[history[-1]["date"]] = 0.0
    assert evaluate_replacement(history, old, **params)["status"] == "failed"
    only = dict(list(old.items())[:5])
    rank = evaluate_replacement(history, only, market="US", mode="ranking", target="advantage")
    assert rank["common_mature_days"] == 5
    assert rank["status"] == "insufficient"
    assert rank["support"]["old"]["middle"]["missing_months"] >= 5


def test_rank_upgrade_and_no_middle_error_improvement(history):
    reversed_scores = {v["date"]: 10 - v["score"] for v in history}
    rank = evaluate_replacement(history, reversed_scores, market="US", mode="ranking", target="spread")
    assert rank["passed"] and rank["spread_gain"] == pytest.approx(0.8)
    old = {v["date"]: v["score"] for v in history}
    center = evaluate_replacement(history, old, market="US", mode="mapping", target="middle_error")
    assert center["status"] == "failed" and center["middle_error_reduction"] == pytest.approx(0)


def test_one_ulp_apart_csv_scores_do_not_become_a_false_tie(history):
    # Regression: these adjacent native QQQM scores were collapsed by pandas.to_numeric.
    rows = [dict(v) for v in history]
    rows[0]["score"], rows[1]["score"] = "4.1400132270731724", "4.1400132270731733"
    old = {v["date"]: float(v["score"]) for v in rows}
    result = evaluate_replacement(rows, old, market="US", mode="mapping", target="middle_error")
    assert result["order_and_ties_preserved"]


def test_holding_sharpe_uses_next_open_and_daily_differential_returns(history):
    rows = [dict(r, cash_factor=1.0001) for r in history[:400]]
    frame, _ = metrics._input(rows, "US", None)
    sell = frame.index.searchsorted(frame.index[1] + pd.DateOffset(years=1))
    realized = metrics._outcomes(frame).iloc[0]
    daily_excess = [rows[1]["close"] / rows[1]["open"] - 1.0] + [-0.0001] * (sell - 1)
    assert realized.holding_sharpe == pytest.approx(mean(daily_excess) / stdev(daily_excess) * sqrt(252))
    flat, _ = metrics._input([dict(r, open=100.0) for r in history[:400]], "US", None)
    assert pd.isna(metrics._outcomes(flat).iloc[0].holding_sharpe)


@pytest.fixture
def risk_comparison(history, monkeypatch):
    # Isolate the risk rule by fixing the already matured outcomes on shared dates.
    frame, _ = metrics._input(history, "US", None)
    outcomes = metrics._outcomes(frame)
    outcomes["excess"] = outcomes.score.map({3.0: 0.0, 5.0: 0.1, 7.0: 0.2})
    outcomes["holding_drawdown"] = outcomes.score.map({3.0: 0.16, 5.0: 0.04, 7.0: 0.08})
    outcomes["holding_sharpe"] = outcomes.score.map({3.0: 0.9, 5.0: 1.0, 7.0: 1.1})
    outcomes["loss_frequency"] = outcomes["loss_burden"] = 0.0
    monkeypatch.setattr(metrics, "_outcomes", lambda frame: outcomes)
    old = {r["date"]: {3.0: 5.0, 5.0: 7.0, 7.0: 3.0}[r["score"]] for r in history}

    def compare():
        return evaluate_replacement(history, old, market="US", mode="ranking", target="advantage")

    return outcomes, old, compare


def test_compensation_requires_both_high_return_and_holding_sharpe(risk_comparison):
    outcomes, _, compare = risk_comparison
    accepted = compare()
    assert accepted["passed"] and accepted["drawdown_compensation_required"]
    cohort = accepted["high_group_comparison"]
    assert cohort["old"]["holding_drawdown"] < cohort["new"]["holding_drawdown"] < cohort["all"]["holding_drawdown"]
    high = outcomes.score.eq(7)
    outcomes.loc[high, "holding_sharpe"] = 1.0
    failed = compare()
    assert failed["status"] == "failed" and any("逐笔平均持有夏普" in s for s in failed["reasons"])
    outcomes.loc[outcomes.index[high][0], "holding_sharpe"] = float("nan")
    assert compare()["status"] == "insufficient"
    outcomes.loc[high, "holding_drawdown"] = 0.04
    assert compare()["passed"]
    outcomes.loc[high, ["holding_drawdown", "holding_sharpe", "excess"]] = [0.08, 1.2, 0.1]
    assert any("一年平均超现金收益" in s for s in compare()["reasons"])


def test_tail_budget_uses_ceil_fraction_and_common_buy_points(risk_comparison):
    outcomes, old, compare = risk_comparison
    high_dates = outcomes.index[outcomes.score.eq(7)]
    deepest = high_dates[: ceil(0.05 * len(high_dates))]
    outcomes.loc[deepest, "holding_drawdown"] = 0.45
    result = compare()
    cohort = result["high_group_comparison"]
    assert cohort["new"]["tail_n"] == len(deepest)
    assert cohort["new"]["tail_drawdown"] == pytest.approx(0.45)
    assert cohort["new"]["holding_drawdown"] < cohort["all"]["holding_drawdown"]
    assert any("最深5%" in s for s in result["reasons"])
    for mode in ("rank", "value"):
        assert any("最深5%" in s for s in metrics._quality(outcomes, mode)["reasons"])
    for day in deepest:
        del old[str(day.date())]
    common = compare()
    assert common["passed"]
    assert common["common_mature_days"] == len(outcomes) - len(deepest)
    assert common["high_group_comparison"]["all"]["tail_drawdown"] == pytest.approx(0.16)


def test_return_and_sharpe_cannot_compensate_terminal_principal_loss(risk_comparison):
    outcomes, _, compare = risk_comparison
    # The candidate meets the unconditional risk budget; the old high group never lost principal.
    outcomes.loc[outcomes.score.eq(3), ["loss_frequency", "loss_burden"]] = [1.0, 0.10]
    one_high = outcomes.index[outcomes.score.eq(7)][0]
    outcomes.loc[one_high, ["loss_frequency", "loss_burden"]] = [1.0, 0.01]
    result = compare()
    assert result["status"] == "failed"
    assert len([s for s in result["reasons"] if "超过旧版高组" in s]) == 2
    assert not any("超过全体买点" in s for s in result["reasons"])
