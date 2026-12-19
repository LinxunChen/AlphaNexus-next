"""Validate fixed ranking arithmetic independently of return-coefficient fitting."""

from pathlib import Path

import numpy as np
import pandas as pd

from . import score_research_models as models

MODE = "fixed_formula_research"
CONTRACT = Path(__file__).resolve().parents[2] / "research/contracts/fixed-ordinal-research-v1.json"
MIXED_MODE = "mixed_formula_research"
MIXED_CONTRACT = CONTRACT.with_name("mixed-fixed-numeric-research-v1.json")


def validate(plan, bundle, sources):
    from .score_research_workflow import read

    mixed = plan.get("source_mode") == MIXED_MODE
    if (
        plan.get("purpose") != "information_research"
        or plan.get("source_mode") not in (MODE, MIXED_MODE)
        or plan.get("fixed_ordinal_contract") != str(CONTRACT.relative_to(CONTRACT.parents[2]))
        or Path(plan.get("evaluation_standard", "")).name != "score-review-standard-v6.json"
        or (mixed and plan.get("mixed_fixed_numeric_contract") != str(MIXED_CONTRACT.relative_to(CONTRACT.parents[2])))
    ):
        raise ValueError("fixed ordinal research requires its explicit v6 information-research contract")
    if any(plan["budget"].get(k, 0) for k in ("max_new_fits", "max_portfolio_replays", "max_bootstrap_draws")):
        raise ValueError("fixed ranking arithmetic cannot fit or replay portfolios")
    if bundle.get("frozen_signal_sources"):
        raise ValueError("new fixed reconstruction cannot claim original frozen observations")

    def bound(name):
        path = Path(name)
        path = path.resolve() if path.is_absolute() else (sources["bundle"].parent / path).resolve()
        if path not in sources.values() or not path.is_file():
            raise ValueError("freeze fixed models, feature frames and availability evidence")
        return path

    definition = bundle.get("fixed_ordinal", {})
    expressions = read(bound(definition.get("models", "")))
    bound(definition.get("input_availability_evidence", ""))
    all_ids = {c["id"] for c in bundle["candidates"]}
    defaults = bundle.get("forecast_contracts", {})
    overrides = bundle.get("candidate_forecast_contracts", {})

    def specs(cid):
        return [overrides.get(cid, {}).get(h, spec) for h, spec in defaults.items()]

    ids = (
        {
            cid
            for cid in all_ids
            if overrides.get(cid, {}).get("12", defaults.get("12", {})).get("target") == "frozen_ordinal_score"
        }
        if mixed
        else all_ids
    )
    if mixed and (not ids or ids == all_ids):
        raise ValueError("mixed research requires both fixed ordinal and numeric candidates")
    if any(spec.get("target") == "frozen_ordinal_score" for cid in all_ids - ids for spec in specs(cid)):
        raise ValueError("a numeric candidate cannot hide an unbound ordinal horizon")
    clocks = definition.get("feature_frames", {})
    if set(expressions) != ids or set(clocks) != set(plan["clocks"]):
        raise ValueError("bind every fixed expression and clock")
    paths = {}
    for clock, filename in clocks.items():
        frame = pd.read_csv(bound(filename), index_col=0, float_precision="round_trip")
        if not frame.index.is_unique or list(frame.index) != sorted(frame.index):
            raise ValueError("unique ordered prealigned feature dates required")
        for cid, expression in expressions.items():
            canonical = models.canonical(expression)
            if canonical != expression or not canonical["coefficients"]:
                raise ValueError("explicit nonempty canonical fixed expression required")
            names = list(canonical["coefficients"])
            if not set(names) <= set(frame):
                raise ValueError("fixed expression feature missing")
            selected = frame[names]
            values = selected.to_numpy(dtype=float)
            if np.isinf(values).any() or ((values < 0) | (values > 10)).any():
                raise ValueError("prealigned subscore inputs must be finite 0-10 or missing")
            paths[cid, clock] = models.path(frame, canonical)
    rows = read(sources["forecasts"])
    for row in rows:
        if mixed and row.get("candidate_id") not in ids:
            if row.get("candidate_id") not in all_ids:
                raise ValueError("unknown numeric candidate")
            continue
        key = row["candidate_id"], row["clock"]
        if key not in paths or row["signal_date"] not in paths[key].index or row["horizon_months"] != 12:
            raise ValueError("unknown fixed ranking identity or horizon")
        expected = paths[key].loc[row["signal_date"]]
        prediction = row.get("prediction")
        if (
            row.get("training_signal_dates")
            or row.get("baseline_prediction") is not None
            or row.get("predicted_at") != row["signal_date"]
        ):
            raise ValueError("fixed ordinal research cannot fabricate training, baseline or timing")
        if pd.isna(expected):
            if prediction is not None:
                raise ValueError("missing fixed feature cannot produce a ranking")
        elif (
            type(prediction) not in (int, float)
            or not np.isfinite(prediction)
            or not np.isclose(prediction, expected, rtol=0, atol=1e-12)
        ):
            raise ValueError("fixed ranking differs from bound arithmetic")
    for cid in ids:
        for spec in specs(cid):
            if (
                spec.get("target") != "frozen_ordinal_score"
                or spec.get("training_requirement") != "not_applicable_fixed_formula"
            ):
                raise ValueError("fixed arithmetic must retain ordinal units and non-applicable training")
    return [CONTRACT, MIXED_CONTRACT] if mixed else [CONTRACT]
