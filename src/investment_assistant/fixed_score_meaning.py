"""Fixed ordinal extension of common meaning/v3 rules; admitted numeric review stays frozen."""

import json

import numpy as np
import pandas as pd

from .forecast_opportunity import risk_compare, risk_metrics
from .market_clock import sessions
from .score_evaluation import ROOT
from .score_research_diagnostics import quality_auditor

QUALITY_ID = "asset-score-quality-v3"
MEANING_ID = "score-meaning-v1"


def review(definition, rows):
    if definition.get("prediction_use") != "ranking_only":
        raise ValueError("fixed score display requires an explicit ranking-only definition")
    required = json.loads((ROOT / "research/contracts/score-meaning-v1.json").read_text())["required_definition"]
    if any(key not in definition for key in required):
        raise ValueError("score meaning definition incomplete")
    if definition["return_definition"] != "annualized_simple_cash_excess_return" or definition["horizon_months"] != 12:
        raise ValueError("this return-opportunity implementation requires one-year same-unit outcomes")
    ordinal = definition.get("prediction_use") == "ranking_only"
    claims = ["relative_historical_ranking_opportunity"] if ordinal else ["relative_expected_return_opportunity"]
    if not definition["limitations"] or definition["claims"] != claims:
        raise ValueError("unsupported probability, risk-neutrality or pointwise return claims")
    ref = definition["reference"]
    if ordinal:
        if (
            ref.get("kind") != "fixed_formula_midpoint"
            or ref.get("unit") != "score"
            or ref.get("value") != 5
            or definition["mapping"].get("kind") != "fixed_formula"
            or not definition["mapping"].get("model_definition_id")
        ):
            raise ValueError("fixed ordinal meaning requires its actual formula and arithmetic midpoint")
    elif ref["latest_exit"] > ref["cutoff"] or not np.isfinite(ref["value"]) or ref["n"] < 1:
        raise ValueError("noncausal or invalid reference")
    frame = pd.DataFrame(rows).copy()
    fields = ["score", "prediction", "simple_excess", "log_return", "drawdown"]
    if (
        not len(frame)
        or frame.signal_date.duplicated().any()
        or not np.isfinite(frame[fields]).all().all()
        or not frame.score.between(0, 10).all()
    ):
        raise ValueError("complete unique score-band outcomes required")
    if frame.exit_date.isna().any() or (frame.exit_date > definition["evaluation_cutoff"]).any():
        raise ValueError("future or unmatured score-band labels")
    if ordinal:
        if not np.array_equal(frame.prediction.to_numpy(), frame.score.to_numpy()):
            raise ValueError("fixed ordinal review must retain original scores, not invent a return forecast")
    elif (frame.signal_date < ref["cutoff"]).any():
        raise ValueError("calibration reference was unavailable at score time")
    ordered = frame.sort_values("prediction", kind="stable").score.to_numpy()
    if (np.diff(ordered) < 0).any():
        raise ValueError("return-opportunity mapping reverses forecast ordering")
    frame["horizon"] = 12
    rules = json.loads((ROOT / "research/contracts/score-review-standard-v6.json").read_text())["opportunity_review"]
    all_risk = risk_metrics(frame)
    all_mean = float(frame.simple_excess.mean())
    bands = []
    support = definition["support"]
    for band in definition["bands"]:
        part = frame.loc[frame.score.between(*band["bounds"])]
        enough = len(part) >= support["minimum_n"] and part.entry_date.str[:4].nunique() >= support["minimum_years"]
        actual = float(part.simple_excess.mean()) if len(part) else None
        risk = risk_compare(risk_metrics(part), all_risk, rules)
        bands.append(
            dict(
                **band,
                n=len(part),
                entry_years=int(part.entry_date.str[:4].nunique()),
                sufficient=bool(enough),
                actual_mean=actual,
                advantage_vs_all=None if actual is None else actual - all_mean,
                risk=risk_metrics(part),
                risk_comparison=risk,
            )
        )
    neutral = next((b for b in definition["bands"] if b.get("point") == 5), None)
    if neutral is None:
        raise ValueError("declare the midpoint meaning and review band")
    fixed_band = frame.score.between(*neutral["bounds"])
    year_tests = []
    removals = [("entry_year:" + y, frame.entry_date.str[:4] == y) for y in sorted(frame.entry_date.str[:4].unique())]
    removals += [
        ("holding_year:" + str(y), (frame.entry_date <= f"{y}-12-31") & (frame.exit_date >= f"{y}-01-01"))
        for y in range(int(frame.entry_date.min()[:4]), int(frame.exit_date.max()[:4]) + 1)
    ]
    for name, removed in removals:
        part = frame.loc[~removed]
        middle = frame.loc[~removed & fixed_band]
        year_tests.append(
            dict(
                test=name,
                remaining_band_n=len(middle),
                supported=len(middle) >= support["minimum_remaining_n"],
                advantage_vs_all=float(middle.simple_excess.mean() - part.simple_excess.mean())
                if len(middle) and len(part)
                else None,
            )
        )
    result = dict(
        standard_id=MEANING_ID,
        status="completed_limited",
        asset=definition["asset"],
        horizon_months=12,
        definition=definition,
        n=len(frame),
        all_mean=all_mean,
        all_risk=all_risk,
        bands=bands,
        year_sensitivity=year_tests,
        verified_scope="fixed relative-return interpretation plus historical score-band audit",
        unsupported_claims=[
            "risk_neutrality",
            "pointwise_future_return_calibration",
            "win_probability",
            "independent_future_evidence",
        ],
        independent_evidence="unverified",
        requires_risk_disclosure=True,
    )
    if ordinal:
        result.update(
            kind="fixed_ordinal", verified_scope="unchanged fixed ordinal formula and historical score-band audit"
        )
        result["unsupported_claims"] += ["calibrated_expected_return", "midpoint_as_normal_return"]
    return result


def validate_review(value):
    if value.get("kind") != "fixed_ordinal":
        raise ValueError("fixed ordinal meaning review required")
    if (
        value.get("standard_id") != MEANING_ID
        or value.get("status") != "completed_limited"
        or not value.get("bands")
        or not value.get("requires_risk_disclosure")
        or value.get("independent_evidence") != "unverified"
    ):
        raise ValueError("missing or inconsistent score-meaning evidence")
    definition = value["definition"]
    ordinal = value.get("kind") == "fixed_ordinal"
    claims = ["relative_historical_ranking_opportunity"] if ordinal else ["relative_expected_return_opportunity"]
    if definition.get("claims") != claims or not definition.get("limitations"):
        raise ValueError("claims exceed reviewed economic meaning")
    if ordinal and (
        definition.get("prediction_use") != "ranking_only"
        or definition["reference"].get("kind") != "fixed_formula_midpoint"
        or definition["reference"].get("unit") != "score"
        or definition["reference"].get("value") != 5
        or definition["mapping"].get("kind") != "fixed_formula"
        or not definition["mapping"].get("model_definition_id")
    ):
        raise ValueError("inconsistent fixed ordinal meaning")
    return value


def audit(daily, market, continuous, meaning):
    validate_review(meaning)
    old = quality_auditor()(daily, market, continuous=continuous)
    values = daily.reindex(sessions(str(daily.index[0]), str(daily.index[-1]), market))
    finite = values.dropna()
    checks = dict(
        complete_native_sessions=bool(len(values) and values.notna().all()),
        finite_0_10_values=bool(len(finite) and np.isfinite(finite).all() and finite.between(0, 10).all()),
        continuous_declared_mapping=continuous is True,
        meaning_audit_completed=True,
        claims_match_evidence=True,
    )
    return dict(
        standard_id=QUALITY_ID,
        status="passed" if all(checks.values()) else "failed",
        checks=checks,
        meaning=meaning,
        shape_diagnostics=old,
        interpretation="Necessary meaning review completed with explicitly limited claims; shape diagnostics are not a return or risk certificate",
    )
