"""Necessary G/order/risk screen before spending effort on a pure display map."""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import forecast_opportunity

ROOT = Path(__file__).resolve().parents[2]


def review(outcomes, reference):
    rows = pd.DataFrame(outcomes).copy()
    ref = pd.DataFrame(reference).set_index("date").value
    rows["prediction"] = ref.reindex(rows.signal_date).to_numpy()
    if "log_excess" not in rows:
        cash_return = np.expm1(rows.log_return) - rows.simple_excess
        if (cash_return <= -1).any():
            raise ValueError("inconsistent per-origin ordinary/cash return fields")
        rows["log_excess"] = rows.log_return - np.log1p(cash_return)
    rows["training_applicable"] = False
    rows["training_n"] = 0
    meaning = json.loads((ROOT / "research/contracts/score-meaning-v4.json").read_text())
    standard = json.loads((ROOT / "research/contracts/score-review-standard-v6.json").read_text())
    s = meaning["support"]
    support = dict(
        minimum_mature_training_origins=s["minimum_n"],
        minimum_common_evaluation_origins=3 * s["minimum_n"],
        minimum_origins_per_group=s["minimum_n"],
        minimum_entry_year_coverage=s["minimum_years"],
        minimum_remaining_support_after_each_deletion=s["minimum_remaining_n"],
    )
    checked, _ = forecast_opportunity.screen(
        rows, support, standard, prediction_target=forecast_opportunity.ORDINAL_TARGET
    )
    return dict(
        status=checked["status"],
        G=checked["G"],
        delta=checked["delta"],
        order_status=checked["order_status"],
        risk_status=checked["risk_status"],
        failures=checked["failures"],
        missing_requirements=checked["missing_requirements"],
        scope="necessary source-rank screen; no fit; original full economic/deletion evidence remains separate",
    )
