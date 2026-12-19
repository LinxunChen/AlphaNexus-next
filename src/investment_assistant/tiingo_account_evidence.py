"""Recalculate displayed daily research scores and fixed one-year holding outcomes."""

import json

import numpy as np
import pandas as pd

from . import brkb_calibrated_model, qqqm_calibrated_model, score_effects, score_history
from .forecast_opportunity import ORDINAL_TARGET, SIMPLE_TARGET
from .long_horizon_research import holding_labels
from .market_clock import calendar
from .pipeline import digest


def mapped(symbol, bars, nonprice):
    if symbol == "QQQM":
        prices = pd.Series({pd.Timestamp(b["date"]): b["adj_close"] for b in bars}, dtype=float)
        rates = pd.Series({pd.Timestamp(r["date"]): r["value"] for r in nonprice["observations"]}, dtype=float)
        return qqqm_calibrated_model.map_inputs({"adj_close": prices, "DGS2": rates}, prices.index)
    scores = brkb_calibrated_model.raw_scores(
        brkb_calibrated_model.frames({"prices": bars, "series": {"financials": nonprice}})
    )
    return pd.DataFrame({"score": scores, "prediction": scores})


def reconstruct(conn, root_id, meta, grid, bars, restricted_history, factors, nonprice):
    symbol, boundary = meta["symbol"], meta["boundary"]
    original = conn.execute("SELECT id,payload FROM score_effect_archives WHERE tracking_id=?", (root_id,)).fetchone()
    prior = json.loads(original["payload"])
    if digest(prior) != original["id"] or prior["model_definition_id"] != meta["model_definition_id"]:
        raise ValueError("historical evaluation method is not attributable")
    # Preserve the reviewed sample dates, training design and support contract.
    # Every input to performance, ranking and drawdown is independently rebuilt.
    dates = {x["signal_date"]: (x["training_applicable"], x["training_n"]) for x in prior["rows"]}
    starts = np.flatnonzero(np.r_[True, grid.month[1:] != grid.month[:-1]])
    ends = np.r_[starts[1:] - 1, len(grid) - 1]
    cal = calendar("US")
    a = dict(
        dates=grid.strftime("%Y-%m-%d"),
        opens=bars.adj_open.reindex(grid).to_numpy(),
        closes=bars.adj_close.reindex(grid).to_numpy(),
        cash_daily_factor=factors,
        decision_dates=[cal.previous_session(grid[i]).date().isoformat() for i in starts],
        execution_indices=starts,
        month_end_indices=ends,
    )
    rows = []
    for label in holding_labels(a, 12).to_dict("records"):
        day = label["signal_date"]
        if day not in dates:
            continue
        if not label["exit_date"] or label["exit_date"] > boundary:
            raise ValueError("unexpected historical holding horizon")
        score = restricted_history.loc[day]
        rows.append(
            dict(
                score_effects.clean(label),
                score=float(score.score),
                prediction=float(score.prediction),
                training_n=dates[day][1],
                training_applicable=dates[day][0],
            )
        )
    if {r["signal_date"] for r in rows} != set(dates):
        raise ValueError("mature historical cohort is incomplete")
    # Use the historical non-price vintage until the original boundary. Beyond
    # it, use the latest captured financial / FRED series explicitly as research.
    history = restricted_history.score.dropna()
    key = "DGS2" if symbol == "QQQM" else "financials"
    recent = conn.execute(
        """SELECT json_extract(payload, ?) FROM score_snapshots
        WHERE json_extract(payload,'$.symbol')=? AND json_extract(payload,'$.requested_target')<=?
        AND json_type(payload,?)='object' ORDER BY json_extract(payload,'$.requested_target') DESC,rowid DESC LIMIT 1""",
        ("$.series." + key, symbol, str(grid[-1].date()), "$.series." + key),
    ).fetchone()
    if recent is None:
        raise ValueError("latest post-release non-price inputs missing")
    late_nonprice = json.loads(recent[0])
    normalized = bars.reset_index().copy()
    normalized["date"] = normalized["date"].dt.strftime("%Y-%m-%d")
    latest = mapped(symbol, normalized.to_dict("records"), late_nonprice).score
    # Keep missing daily values as gaps. Never represent synthetic values as
    # originally issued observations, even when their two decimals agree.
    usable_start = brkb_calibrated_model.SCORE_HISTORY_START if symbol == "BRK-B" else str(history.index[0].date())
    daily = pd.concat(
        [restricted_history.score.loc[slice(usable_start, boundary)], latest.loc[latest.index > pd.Timestamp(boundary)]]
    )
    points = [
        {
            "date": str(d.date()),
            "score": None if pd.isna(v) else float(v),
            "raw_score": None if pd.isna(v) else float(v),
            "record_kind": "historical_rebuild",
        }
        for d, v in daily.items()
    ]
    nonprice["post_release_model"] = {key: late_nonprice}
    return dict(points=points, rows=rows, standard=prior["standard"], support=prior["support"])


def install(conn, plan, metadata, timestamp):
    info = plan["evidence"]
    rows = info["rows"]
    target = ORDINAL_TARGET
    if plan["symbol"] == "QQQM":
        definition = qqqm_calibrated_model.algorithm_definition()
        target = definition["mapping"]["prediction"]["target"]
        if (metadata["model_version"] != qqqm_calibrated_model.VERSION
                or metadata["model_definition_id"] != digest(definition) or target != SIMPLE_TARGET):
            raise ValueError("return forecast does not match the reviewed QQQM model")
        rows = [dict(row, return_prediction=row["prediction"]) for row in rows]
    source = dict(
        price_source="tiingo",
        prices_sha256=plan["snapshot"]["price_receipt"]["prices"]["raw_sha256"],
        market_input_id=metadata["history_snapshot_id"],
        nonprice_input_id=metadata["nonprice_inputs_id"],
        historical_pit="unverified",
        independent_evidence="unverified",
    )
    archive = dict(
        symbol=plan["symbol"],
        model_version=metadata["model_version"],
        seed_identity=metadata["seed_identity"],
        source_snapshot_id=source["market_input_id"],
        source=source,
        continuous_mapping=True,
        points=info["points"],
        historical_pit="unverified",
        created_at=timestamp.isoformat(),
    )
    conn.execute(score_history.SCHEMA)
    conn.execute(
        "INSERT INTO score_history_archives VALUES (?,?,?)",
        (digest(archive), timestamp.isoformat(), json.dumps(archive, ensure_ascii=False, allow_nan=False)),
    )
    score_effects.install_archive(
        conn, plan["version"], rows, info["standard"], info["support"], timestamp,
        dict(source, prediction_target=target),
    )
