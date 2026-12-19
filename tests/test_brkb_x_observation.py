"""Fixed BRK-B X formula, US availability, revision and source boundary regressions."""

import copy
import math
from datetime import UTC, datetime

import pandas as pd
import pytest

from investment_assistant import brkb_x_model as model
from investment_assistant.brkb_x_sources import canonical_filing_sha, parse_release
from investment_assistant.explanation import additive_explanation
from investment_assistant.market_clock import sessions
from investment_assistant.score_refresh import data_revision

NOW = datetime(2026, 10, 26, 8, tzinfo=UTC)


def snapshot():
    reports = []
    for p in pd.period_range("2004Q1", "2026Q2", freq="Q"):
        end = p.end_time.date().isoformat()
        effective = (pd.Timestamp(end) + pd.Timedelta(days=40)).date().isoformat()
        reports.append(
            dict(
                accession=str(p),
                report_date=end,
                effective_date=effective,
                reported_operating_ytd_million=(1000 + p.year) * p.quarter,
                investment_income_aftertax_ytd_million=500 * p.quarter,
                equivalent_b_shares=2e9,
            )
        )
    stamp = NOW.isoformat()
    days = sessions(model.HISTORY_START, "2026-10-23", "US")
    return dict(
        kind="controlled",
        symbol="BRK-B",
        market="US",
        currency="USD",
        collected_at=stamp,
        prices=[dict(date=d, open=400.0, close=400.0, adj_open=400.0, adj_close=400.0) for d in days],
        series=dict(
            financials=dict(
                object="BRK-B_original_issuer_operating",
                unit="USD_million_current_B_shares",
                collected_at=stamp,
                reports=reports,
                verification=dict(
                    status="passed",
                    checked_at=stamp,
                    latest_report_date=reports[-1]["report_date"],
                    latest_accession=reports[-1]["accession"],
                ),
            ),
            cash=dict(
                object="DFF", unit="percent", collected_at=stamp, observations=[dict(date=d, value=4.0) for d in days]
            ),
        ),
    )


def test_fixed_scalar_annualization_and_explanation_match():
    s = snapshot()
    model.validate_snapshot(s, "2026-10-23", NOW)
    e = additive_explanation({}, model.calculate(s, "2026-10-23"))
    # Last twelve quarters: 2023Q3..2026Q2; individual annual operating run rate.
    quarters = list(pd.period_range("2023Q3", "2026Q2", freq="Q"))
    annual = sum(1000 + p.year - 500 for p in quarters) * 1e6 / 3
    expected = 5 + 5 * math.tanh((annual / (400 * 2e9) - 0.02) / 0.02)
    assert e["score"] == pytest.approx(expected, abs=1e-12)
    assert len(e["factors"]) == 1 and e["factors"][0]["inputs"][0]["unit"] == "USD/股"


def test_filing_equity_transport_script_only_normalization():
    a = b'<html>profit 123<script type="text/javascript" src="/random1"></script></html>'
    b = a.replace(b"random1", b"random2")
    assert canonical_filing_sha(a) == canonical_filing_sha(b)
    assert canonical_filing_sha(a) != canonical_filing_sha(a.replace(b"123", b"124"))
    assert canonical_filing_sha(a) != canonical_filing_sha(a.replace(b"></script>", b">important</script>"))


def test_original_release_current_ytd_and_negative_numbers():
    text = "FOR IMMEDIATE RELEASE August 8, 2026\nEarnings are stated on an after-tax basis. Dollar amounts are in millions.\nSecond Quarter 2026\nOperating earnings 10 9 20 18\nAn analysis of Berkshire’s operating earnings follows\nInsurance-investment income (1) 3 (2) 6\nOperating earnings 10 9 20 18"
    p = parse_release(text, 2026, 2)
    assert p["reported_operating_ytd_million"] == 20 and p["investment_income_aftertax_ytd_million"] == -2
    with pytest.raises(ValueError):
        parse_release(text.replace("20 18", "21 18", 1), 2026, 2)


@pytest.mark.parametrize(
    "fault",
    [
        "identity",
        "currency",
        "gap",
        "nonfinite",
        "quarter_gap",
        "zero_shares",
        "units",
        "receipt",
        "future_receipt",
        "cash_identity",
        "not_closed",
    ],
)
def test_admission_refuses_bad_native_or_financial_inputs(fault):
    s = snapshot()
    day = "2026-10-23"
    now = NOW
    if fault == "identity":
        s["symbol"] = "BRK-A"
    elif fault == "currency":
        s["currency"] = "CNY"
    elif fault == "gap":
        s["prices"].pop(-3)
    elif fault == "nonfinite":
        s["prices"][-1]["close"] = float("nan")
    elif fault == "quarter_gap":
        s["series"]["financials"]["reports"].pop(-3)
    elif fault == "zero_shares":
        s["series"]["financials"]["reports"][-1]["equivalent_b_shares"] = 0
    elif fault == "units":
        s["series"]["financials"]["unit"] = "USD"
    elif fault == "receipt":
        s["series"]["financials"]["verification"]["status"] = "rejected"
    elif fault == "future_receipt":
        s["series"]["financials"]["verification"]["checked_at"] = "2027-01-01T00:00:00+00:00"
    elif fault == "cash_identity":
        s["series"]["cash"]["object"] = "cn_shibor_3m"
    else:
        now = datetime(2026, 10, 23, 18, tzinfo=UTC)
    with pytest.raises(ValueError):
        model.validate_snapshot(s, day, now)


def test_future_financial_does_not_change_prefix_and_quarter_revision_is_not_ignored():
    s = snapshot()
    full = model.frames(s)
    r = copy.deepcopy(s["series"]["financials"]["reports"][-1])
    r.update(
        report_date="2026-09-30", effective_date="2026-11-10", accession="future", reported_operating_ytd_million=999999
    )
    s["series"]["financials"]["reports"].append(r)
    pd.testing.assert_frame_equal(full, model.frames(s))
    x = snapshot()
    old = data_revision(x)
    x["series"]["financials"]["reports"][-1]["reported_operating_ytd_million"] += 1
    assert data_revision(x) != old
    x = snapshot()
    old = data_revision(x)
    x["series"]["financials"]["verification"]["checked_at"] = "2026-10-26T09:00:00+00:00"
    assert data_revision(x) == old


def test_quarterly_financial_usage_does_not_claim_missing_daily_data():
    from investment_assistant.score_presentation import input_timing_note
    from investment_assistant.score_usage import input_usage
    row = {"series_id":"financials","observation_date":"2026-06-30","adopted_session":"2026-10-23","carry_sessions":115}
    score = {"date":"2026-10-23","model_version":"BRK-B-X-v1","explanation":{"factors":[{"label":"X","inputs":[row]}]}}
    assert input_usage(score) == {"carried":[],"unknown":False}
    assert "180个自然日" in input_timing_note(row)
    score["date"] = "2026-12-28"
    assert input_usage(score)["unknown"] is True
