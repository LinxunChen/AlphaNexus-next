"""Native ETF input adapter; all economic evaluation stays in score_evaluation."""

from __future__ import annotations

import gzip
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from .frozen_inputs import ResearchInputs
from .market_clock import sessions
from .replay import batch_monthly_replay, replay_daily
from .score_evaluation import (
    ROOT,
    STANDARD,
    evaluate_candidate,
    fingerprint,
    rank_candidates,
    score_path,
    validate_inputs,
)
from .score_experiments import candidate_pool, code_fingerprint, dividend_atoms, output_directory
from .score_sources import read_capture, write_json

PROFILE = ROOT / "research/contracts/assets/563020-native-v1.json"
BASE_PROFILE = ROOT / "research/contracts/assets/563020.json"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_supplement(directory: Path) -> tuple[dict, dict]:
    manifest = json.loads((directory / "manifest.json").read_text())
    if (manifest["asset"], manifest["index"]) != ("515180", "000922"):
        raise ValueError("supplement subject mismatch")
    data = {}
    for name, digest in manifest["files"].items():
        path = directory / name
        if path.parent.resolve() != directory.resolve() or sha(path) != digest:
            raise ValueError("supplement fingerprint mismatch")
        data[name.removesuffix(".json.gz")] = json.loads(gzip.decompress(path.read_bytes()))
    return manifest, data


def observations(rows: list[dict], date_key: str, value_key: str) -> pd.Series:
    """Sort source chunks, reject conflicting duplicates, retain missing values."""
    values: dict[str, float | None] = {}
    for row in rows:
        day, value = str(row[date_key])[:10], row.get(value_key)
        if day in values and values[day] != value:
            raise ValueError("conflicting source observations")
        values[day] = value
    return pd.Series(values, dtype=float).rename_axis("date").sort_index()


def align_observations(series: pd.Series, calendar: pd.DatetimeIndex, *, lag: int, carry: int) -> pd.DataFrame:
    """Delay on the CN calendar without backfill; lag is an assumption, not PIT proof."""
    if lag < 1 or carry < 0:
        raise ValueError("positive conservative lag required")
    valid = series.dropna().sort_index()
    if not np.isfinite(valid).all():
        raise ValueError("nonfinite observation")
    dates = pd.DatetimeIndex(valid.index)
    positions = calendar.searchsorted(dates, side="right") + lag - 1
    inside = positions < len(calendar)
    effective = pd.DataFrame({"value": valid.to_numpy()[inside], "source_date": dates[inside].strftime("%Y-%m-%d")},
                             index=calendar[positions[inside]])
    effective = effective[~effective.index.duplicated(keep="last")]
    aligned = effective.reindex(calendar).ffill()
    updated = pd.Series(np.arange(len(calendar)), index=calendar).where(calendar.isin(effective.index)).ffill()
    age = pd.Series(np.arange(len(calendar)), index=calendar) - updated
    return aligned.where(age <= carry)


def native_frame(dataset: dict, *, asset: str, index: str, as_of: str, profile: dict) -> pd.DataFrame:
    rows = dataset["etf"]["rows"]
    if not rows or any((r["symbol"], r["market"]) != (asset, "CN") for r in rows):
        raise ValueError("ETF native subject mismatch")
    price = pd.DataFrame(rows).set_index("trade_date").sort_index()
    if list(price.index) != sessions(str(price.index[0]), as_of, "CN"):
        raise ValueError("native prices missing, duplicated, or beyond cutoff")
    if not np.isfinite(price[["open", "close", "adj_close"]]).all().all() or (price[["open", "close", "adj_close"]] <= 0).any().any():
        raise ValueError("invalid executable price")
    price.index = pd.DatetimeIndex(price.index)
    frame = price[["adj_close"]].copy()
    frame["adj_open"] = price["open"] * price["adj_close"] / price["close"]
    calendar = pd.DatetimeIndex(sessions("2010-01-04", as_of, "CN"))
    settings = profile["factor_availability"]
    records = dataset["index"]["observations"]
    if any(r["stockCode"] != index for r in records):
        raise ValueError("index fundamental subject mismatch")
    series = {"dividend_yield": observations(records, "date", "dyr.mcw"),
              "dividend_percentile_5y": observations(records, "date", "dyr.y5.mcw.cvpos"),
              "cn10y_ratio": observations(dataset["bond"]["observations"], "date", "tcm_y10")}
    # Early vendor percentile fields do not prove a complete five-year history.
    first = pd.Timestamp(series["dividend_yield"].first_valid_index()) + pd.DateOffset(years=5)
    series["dividend_percentile_5y"].loc[lambda x: pd.DatetimeIndex(x.index) < first] = np.nan
    cash_rows = [{**r, "available_date": max(r["observation_date"], r["release_date"])} for r in dataset["cash"]["rows"]]
    if any((r["market"], r["series_key"]) != ("CN", "cn_shibor_3m") for r in cash_rows):
        raise ValueError("cash subject mismatch")
    series["cash_percent"] = observations(cash_rows, "available_date", "observation_value")
    for name, values in series.items():
        lag = settings["cash_lag_cn_sessions" if name == "cash_percent" else "valuation_and_bond_lag_cn_sessions"]
        aligned = align_observations(values, calendar, lag=lag, carry=settings["maximum_carry_sessions"]).reindex(frame.index)
        frame[name] = aligned["value"]
        frame[name + "_source_date"] = aligned["source_date"]
    if not frame["dividend_yield"].dropna().between(0, 1).all() or not frame["cn10y_ratio"].dropna().between(-0.1, 1).all():
        raise ValueError("ratio units outside declared bounds")
    if not frame["cash_percent"].dropna().between(0, 100).all():
        raise ValueError("cash percent outside declared bounds")
    frame["ma250"] = frame.adj_close.rolling(250, min_periods=250).mean()
    frame["ma250_deviation"] = frame.adj_close / frame.ma250 - 1
    frame["dividend_spread"] = frame.dividend_yield - frame.cn10y_ratio
    return frame


def prepare_case(frame: pd.DataFrame, pool: list[dict], *, as_of: str, full_pool: bool) -> tuple[ResearchInputs, pd.DataFrame, list[dict]]:
    """Determine available complete monthly blocks without consulting returns."""
    atoms = dividend_atoms(frame)
    candidates = pool if full_pool else [c for c in pool if not any(k.startswith("ma250") for k in c["coefficients"])]
    required = sorted({k for c in candidates for k in c["coefficients"]})
    last = pd.Timestamp(as_of).to_period("M")
    full_last = sessions(str(last.start_time.date()), str(last.end_time.date()), "CN")[-1]
    if full_last > as_of:
        last -= 1
    first_month = frame.index[0].to_period("M")
    signals, execution_months = [], []
    started = False
    for month in pd.period_range(first_month, last, freq="M"):
        previous = month - 1
        signal = pd.Timestamp(sessions(str(previous.start_time.date()), str(previous.end_time.date()), "CN")[-1])
        good = signal in atoms.index and np.isfinite(atoms.loc[signal, required].to_numpy(dtype=float)).all()
        if not good:
            if started:
                raise ValueError("factor gap inside experiment; no skip or neutral substitution")
            continue
        started = True
        signals.append(str(signal.date()))
        execution_months.append(month)
    if not signals:
        raise ValueError("no complete monthly experiment")
    first, last = execution_months[0], execution_months[-1]
    days = pd.DatetimeIndex(sessions(str(first.start_time.date()), str(last.end_time.date()), "CN"))
    own = frame.reindex(days)
    if own[["adj_open", "adj_close", "cash_percent"]].isna().any().any():
        raise ValueError("missing executable price or cash input")
    months = days.to_period("M")
    starts = np.flatnonzero(np.r_[True, months[1:] != months[:-1]])
    ends = np.r_[starts[1:] - 1, len(days) - 1]
    gaps = np.diff(np.r_[np.datetime64(signals[0]), days.to_numpy(dtype="datetime64[D]")]).astype("timedelta64[D]").astype(int)
    factors = 1 + own.cash_percent.to_numpy() / 100 * gaps / 365
    factors[0] = 1.0
    stages = tuple((max(str(days[0].date()), f"{year}-01-01"), min(str(days[-1].date()), f"{year}-12-31"))
                   for year in range(days[0].year, days[-1].year + 1))
    inputs = ResearchInputs(days.strftime("%Y-%m-%d").to_numpy(), own.adj_open.to_numpy(), own.adj_close.to_numpy(),
                            factors, np.asarray(signals), starts, ends, np.empty((0,)), np.empty((0,)), "CN", stages)
    validate_inputs(inputs)
    return inputs, atoms, candidates


def parity(inputs: ResearchInputs, matrix: np.ndarray) -> dict:
    errors = {}
    for cost in (0.0, 0.0005, 0.001):
        bulk = batch_monthly_replay(inputs, matrix, friction=cost, daily_drawdown=True)
        largest = 0.0
        for i, scores in enumerate(matrix):
            reference = replay_daily(inputs, scores, friction=cost)
            pairs = [(bulk["month_nav"][i], reference.month_nav), (bulk["cagr"][i], reference.cagr),
                     (bulk["daily_drawdown"][i], reference.max_drawdown), (bulk["turnover"][i], reference.turnover)]
            for a, b in pairs:
                actual, expected = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
                largest = max(largest, float(np.max(np.abs(actual - expected))))
                np.testing.assert_allclose(actual, expected, rtol=5e-13, atol=5e-13)
        errors[str(cost)] = largest
    return {"status": "passed", "costs": errors, "candidates_including_baseline": len(matrix), "absolute_and_relative_tolerance": 5e-13}


def evaluate_case(inputs: ResearchInputs, daily_atoms: pd.DataFrame, pool: list[dict], *, case_id: str,
                  asset: str, experiment_id: str, directory: Path) -> dict:
    directory.mkdir()
    signal_atoms = daily_atoms.reindex(pd.DatetimeIndex(inputs.decision_dates))
    atoms = {key: signal_atoms[key].to_numpy() for key in daily_atoms}
    baseline = replay_daily(inputs, np.full(len(inputs.execution_indices), 5.0))
    daily_nav = pd.DataFrame({"date": inputs.dates, "fixed75": baseline.daily_nav})
    monthly = pd.DataFrame({"signal_date": inputs.decision_dates, "execution_date": inputs.dates[inputs.execution_indices]})
    results, matrix = [], [np.full(len(inputs.execution_indices), 5.0)]
    for candidate in pool:
        key, coefficients = candidate["candidate_id"], candidate["coefficients"]
        scores = np.asarray(score_path(coefficients, atoms), dtype=float)
        score_daily = pd.Series(score_path(coefficients, {k: daily_atoms[k] for k in coefficients}), index=daily_atoms.index)
        score_daily = score_daily.loc[(score_daily.index >= pd.Timestamp(str(inputs.decision_dates[0])))
                                      & (score_daily.index <= pd.Timestamp(str(inputs.dates[-1])))].copy()
        score_daily.index = score_daily.index.strftime("%Y-%m-%d")
        result = evaluate_candidate(inputs, coefficients, atoms, universe=list(daily_atoms), aliases={},
                                    identity={"asset": asset, "candidate_id": key, "case_id": case_id, "experiment_id": experiment_id},
                                    daily_scores=score_daily, continuous_mapping=True)
        replay = replay_daily(inputs, scores)
        result["total_return"] = float(replay.daily_nav[-1] - 1)
        result["baseline_total_return"] = float(baseline.daily_nav[-1] - 1)
        results.append(result)
        daily_nav[key] = replay.daily_nav
        monthly[key] = scores
        matrix.append(scores)
    check = parity(inputs, np.stack(matrix))
    daily_nav.to_csv(directory / "daily-nav.csv.gz", index=False)
    monthly.to_csv(directory / "monthly-scores.csv", index=False)
    signal_atoms.to_csv(directory / "signal-atoms.csv", index_label="signal_date")
    fields = {k: getattr(inputs, k) for k in ["dates", "opens", "closes", "cash_daily_factor", "decision_dates",
                                            "execution_indices", "month_end_indices", "factors", "current_scores"]}
    np.savez_compressed(directory / "inputs.npz", **fields)
    summary = {"case_id": case_id, "asset": asset, "start": str(inputs.dates[0]), "end": str(inputs.dates[-1]),
               "native_days": len(inputs.dates), "months": len(inputs.execution_indices), "stages": inputs.stages,
               "candidate_count": len(results), "common_qualifying_ranking": [r["candidate_id"] for r in rank_candidates(results)],
               "observed_return_and_drawdown_improvements": [r["candidate_id"] for r in results if r["checks"]["return"] and r["checks"]["full_drawdown"]],
               "all_available_checks_true": [r["candidate_id"] for r in results if not any(v is False for v in r["checks"].values())],
               "batch_reference_parity": check,
               "monthly_factor_correlation": signal_atoms.corr().where(lambda x: x.notna(), None).to_dict(),
               "historical_pit": "unverified", "independent_evidence": "unverified", "formal_promotion": False,
               "results": results}
    write_json(directory / "report.json", summary)
    return summary


def run_native_research(snapshot: Path, directory: Path, *, supplement: Path | None = None) -> dict:
    """Freeze the entire finite experiment before the first return evaluation."""
    directory = output_directory(directory)
    profile, base = json.loads(PROFILE.read_text()), json.loads(BASE_PROFILE.read_text())
    manifest, data = read_capture(snapshot)
    pool = candidate_pool(base)
    sources = [{"directory": str(snapshot.relative_to(ROOT)), "manifest_sha256": sha(snapshot / "manifest.json"), "manifest": manifest}]
    frame = native_frame(data, asset="563020", index="H30269", as_of=manifest["as_of"], profile=profile)
    prepared = []
    for case_id, full_pool in [("563020-native-common", True), ("563020-native-valuation", False)]:
        inputs, atoms, candidates = prepare_case(frame, pool, as_of=manifest["as_of"], full_pool=full_pool)
        prepared.append((case_id, "563020", inputs, atoms, candidates))
    frames = {"563020": frame}
    if supplement is not None:
        other_manifest, other_data = read_supplement(supplement)
        sources.append({"directory": str(supplement.relative_to(ROOT)), "manifest_sha256": sha(supplement / "manifest.json"), "manifest": other_manifest})
        other = native_frame(other_data, asset="515180", index="000922", as_of=other_manifest["as_of"], profile=profile)
        inputs, atoms, candidates = prepare_case(other, pool, as_of=other_manifest["as_of"], full_pool=True)
        prepared.append(("515180-supplement", "515180", inputs, atoms, candidates))
        frames["515180"] = other
    total = sum(len(candidates) for _, _, _, _, candidates in prepared)
    if len(pool) != profile["budget"]["unique_configurations"] or total > profile["budget"]["maximum_case_evaluations"]:
        raise ValueError("frozen finite budget exceeded")
    registration = {"registered_at": datetime.now(UTC).isoformat(), "profile": profile,
                    "profile_sha256": sha(PROFILE), "base_profile_sha256": sha(BASE_PROFILE),
                    "standard_sha256": sha(STANDARD), "common_code": code_fingerprint(), "adapter_sha256": sha(Path(__file__)),
                    "sources": sources, "candidate_pool": pool, "case_evaluations": total,
                    "cases": [{"case_id": cid, "asset": asset, "start": str(i.dates[0]), "end": str(i.dates[-1]),
                               "first_signal": str(i.decision_dates[0]), "months": len(i.execution_indices), "stages": i.stages,
                               "candidates": [c["candidate_id"] for c in candidates], "neighbor_universe": list(atoms)}
                              for cid, asset, i, atoms, candidates in prepared],
                    "evaluation_started": False, "historical_pit": "unverified", "formal_promotion": False}
    experiment_id = fingerprint(registration)
    write_json(directory / "preregistration.json", {"experiment_id": experiment_id, **registration})
    for asset, values in frames.items():
        values.to_csv(directory / f"{asset}-aligned-inputs.csv.gz", index_label="date")
    cases = [evaluate_case(i, atoms, candidates, case_id=cid, asset=asset, experiment_id=experiment_id, directory=directory / cid)
             for cid, asset, i, atoms, candidates in prepared]
    result = {"asset": "563020", "experiment_id": experiment_id, "status": "conditional_research_completed",
              "standard_id": base["standard_id"], "unique_configurations": len(pool), "case_evaluations": total,
              "historical_pit": "unverified", "formal_promotion": False, "writes_database": False,
              "supplement_can_qualify_563020": False,
              "cases": [{k: v for k, v in c.items() if k not in {"results", "monthly_factor_correlation"}} for c in cases]}
    write_json(directory / "report.json", result)
    files = {str(p.relative_to(directory)): sha(p) for p in sorted(directory.rglob("*")) if p.is_file()}
    write_json(directory / "evidence-manifest.json", {"experiment_id": experiment_id, "files": files})
    return result
