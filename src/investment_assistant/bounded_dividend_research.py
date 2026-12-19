"""Bounded proxy history and richer features; reuse the common score evaluator."""

from __future__ import annotations

import bisect
import gzip
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from .frozen_inputs import ResearchInputs
from .market_clock import sessions
from .native_score_research import align_observations, native_frame, observations, parity, read_supplement, sha
from .replay import replay_daily
from .score_evaluation import (
    ROOT,
    STANDARD,
    evaluate_candidate,
    fingerprint,
    metrics,
    rank_candidates,
    score_path,
    validate_inputs,
)
from .score_experiments import code_fingerprint, output_directory
from .score_sources import read_capture, write_json

PROFILE = ROOT / "research/contracts/assets/563020-extension-v2.json"


def calendar_statistics(series: pd.Series, years: int) -> tuple[pd.Series, pd.Series]:
    """Exact calendar-year trailing ranks and z-scores, with complete input only."""
    values = series.to_numpy(dtype=float)
    dates = pd.DatetimeIndex(series.index)
    ordered: list[float] = []
    first, missing, total, squares = 0, 0, 0.0, 0.0
    ranks, zs = np.full(len(values), np.nan), np.full(len(values), np.nan)
    for i, (date, value) in enumerate(zip(dates, values, strict=True)):
        boundary = date - pd.DateOffset(years=years)
        if np.isfinite(value):
            bisect.insort(ordered, value)
            total += value
            squares += value * value
        else:
            missing += 1
        while first <= i and dates[first] <= boundary:
            old = values[first]
            if np.isfinite(old):
                ordered.pop(bisect.bisect_left(ordered, old))
                total -= old
                squares -= old * old
            else:
                missing -= 1
            first += 1
        n = len(ordered)
        if boundary < dates[0] or missing or not np.isfinite(value) or n < 2:
            continue
        ranks[i] = (bisect.bisect_left(ordered, value) + 1 + bisect.bisect_right(ordered, value)) / (2 * n)
        variance = max(0.0, (squares - total * total / n) / (n - 1))
        zs[i] = (value - total / n) / np.sqrt(variance) if variance > 1e-20 else 0.0
    return pd.Series(ranks, index=series.index), pd.Series(zs, index=series.index)


def tanh(values, center=0.0, scale=1.0):
    return 5 + 5 * np.tanh((values - center) / scale)


def fundamental_features(data: dict, rates: pd.DataFrame, calendar: pd.DatetimeIndex) -> pd.DataFrame:
    raw = observations(data["index"]["observations"], "date", "dyr.mcw")
    raw.index = pd.DatetimeIndex(raw.index)
    own_calendar = pd.DatetimeIndex(sessions(str(raw.index[0].date()), str(calendar[-1].date()), "CN"))
    dy = raw.reindex(own_calendar)
    spread = dy - rates["tcm_y10"].reindex(own_calendar)
    result = {}
    for stem, series, center in [("dy", dy, 0.05), ("spread", spread, 0.02)]:
        result[stem + "_absolute"] = tanh(series, center, 0.02)
        for years in (3, 5, 10):
            rank, z = calendar_statistics(series, years)
            result[f"{stem}_percentile_{years}y"] = rank * 10
            if years == 5:
                result[stem + "_zscore_5y"] = tanh(z, 0, 2)
        for days in ([20, 60, 120] if stem == "dy" else [20, 60]):
            result[f"{stem}_change_{days}d"] = tanh(series.diff(days), 0, 0.005)
    mapped = {}
    for key, series in result.items():
        mapped[key] = align_observations(series, calendar, lag=2, carry=5)["value"]
    return pd.DataFrame(mapped, index=calendar)


def macro_features(rates: pd.DataFrame, calendar: pd.DatetimeIndex) -> pd.DataFrame:
    own = rates.reindex(calendar)
    spread = own.tcm_y10 - own.tcm_y1
    raw = {"cn10y_level": tanh(own.tcm_y10, 0.03, 0.02),
           "cn10y_change_20d": tanh(own.tcm_y10.diff(20), 0, 0.005),
           "cn10y_change_60d": tanh(own.tcm_y10.diff(60), 0, 0.005),
           "cn1y_level": tanh(own.tcm_y1, 0.02, 0.015),
           "term_spread_10y_1y": tanh(spread, 0.01, 0.01),
           "term_spread_change_60d": tanh(spread.diff(60), 0, 0.005)}
    return pd.DataFrame({k: align_observations(v, calendar, lag=2, carry=5)["value"] for k, v in raw.items()}, index=calendar)


def technical_features(price: pd.Series) -> pd.DataFrame:
    deviation = price / price.rolling(250, min_periods=250).mean() - 1
    changes = price.pct_change(fill_method=None)
    rank = deviation.rolling(250, min_periods=250).rank(pct=True)
    return pd.DataFrame({
        "ma60_deviation": tanh(price / price.rolling(60, min_periods=60).mean() - 1, 0, 0.10),
        "ma250_deviation": tanh(deviation, 0, 0.15),
        "ma250_deviation_percentile_250d": rank * 10,
        "drawdown_250d": tanh(price / price.rolling(250, min_periods=250).max() - 1, -0.10, 0.10),
        "volatility_60d": tanh(changes.rolling(60, min_periods=60).std() * np.sqrt(252), 0.20, 0.10),
        "momentum_120d": tanh(price / price.shift(120) - 1, 0, 0.15)}, index=price.index)


def stitch_prices(native: pd.DataFrame, proxy: pd.DataFrame, profile: dict) -> pd.DataFrame:
    p = profile["proxy"]
    switch, cap = pd.Timestamp(p["native_first_open"]), pd.Timestamp(p["first_allowed_price"])
    if str((switch - pd.DateOffset(months=p["maximum_months_including_price_warmup"])).date()) != p["first_allowed_price"]:
        raise ValueError("proxy price cap mismatch")
    before = proxy.loc[(proxy.index >= cap) & (proxy.index < switch), ["adj_open", "adj_close", "cash_percent"]].copy()
    after = native.loc[native.index >= switch, ["adj_open", "adj_close", "cash_percent"]].copy()
    # Actual sell/buy opens make units comparable; no invented price-level gap.
    scale = float(proxy.loc[switch, "adj_open"] / native.loc[switch, "adj_open"])
    gross = pd.concat([before, after.assign(adj_open=after.adj_open * scale, adj_close=after.adj_close * scale)])
    gross["feature_close"] = gross.adj_close
    fee = p["switch_cost_per_leg"]
    conversion = (1 - fee) / (1 + fee)
    gross.loc[gross.index >= switch, ["adj_open", "adj_close"]] *= conversion
    gross["price_subject"] = np.where(gross.index < switch, p["asset"], "563020")
    expected = sessions(str(gross.index[0].date()), str(gross.index[-1].date()), "CN")
    if gross.index.strftime("%Y-%m-%d").tolist() != expected:
        raise ValueError("stitched session gap")
    return gross


def make_inputs(frame: pd.DataFrame, start: str, end: str) -> ResearchInputs:
    days = pd.DatetimeIndex(sessions(start, end, "CN"))
    own = frame.reindex(days)
    if own[["adj_open", "adj_close", "cash_percent"]].isna().any().any():
        raise ValueError("missing executable prices or cash")
    months = days.to_period("M")
    starts = np.flatnonzero(np.r_[True, months[1:] != months[:-1]])
    ends = np.r_[starts[1:] - 1, len(days) - 1]
    signals = []
    for i in starts:
        previous = months[i] - 1
        signals.append(sessions(str(previous.start_time.date()), str(previous.end_time.date()), "CN")[-1])
    gaps = np.diff(np.r_[np.datetime64(signals[0]), days.to_numpy(dtype="datetime64[D]")]).astype("timedelta64[D]").astype(int)
    factors = 1 + own.cash_percent.to_numpy() / 100 * gaps / 365
    factors[0] = 1
    stages = tuple((max(str(days[0].date()), f"{y}-01-01"), min(str(days[-1].date()), f"{y}-12-31")) for y in range(days[0].year, days[-1].year + 1))
    inputs = ResearchInputs(days.strftime("%Y-%m-%d").to_numpy(), own.adj_open.to_numpy(), own.adj_close.to_numpy(), factors,
                            np.asarray(signals), starts, ends, np.empty((0,)), np.empty((0,)), "CN", stages)
    validate_inputs(inputs)
    return inputs


def expressions(base: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame({key + "::" + direction: (series if direction == "high" else 10 - series)
                         for key, series in base.items() for direction in ("high", "low")}, index=base.index)


def candidates(columns: list[str]) -> list[dict]:
    pool: list[dict] = [{"coefficients": {key: 1.0}} for key in columns]
    anchor = "ma250_deviation::low"
    extras = ["dy_absolute::high", "dy_percentile_3y::high", "dy_percentile_5y::high", "dy_percentile_10y::high", "dy_zscore_5y::high",
              "spread_absolute::high", "spread_percentile_5y::high", "spread_percentile_10y::high",
              "cn10y_level::low", "cn10y_change_60d::low", "term_spread_10y_1y::high", "volatility_60d::low"]
    pool.extend({"coefficients": {anchor: 1.0, key: 0.5}} for key in extras)
    for key in ("dy_absolute::high", "dy_percentile_5y::high", "dy_percentile_10y::high"):
        pool.append({"coefficients": {anchor: 1.0, key: 0.5, "spread_absolute::high": 0.5}})
    for i, row in enumerate(pool):
        row["candidate_id"] = f"F{i + 1:03}"
    return pool


def segment_metrics(inputs: ResearchInputs, replay, start: str, end: str) -> dict:
    mask = np.flatnonzero((inputs.dates >= start) & (inputs.dates <= end))
    if not len(mask):
        return {"status": "outside_case"}
    first, last = int(mask[0]), int(mask[-1])
    initial = replay.daily_nav[first - 1] if first else 1.0
    path = np.r_[initial, replay.daily_nav[first:last + 1]]
    return {"start": str(inputs.dates[first]), "end": str(inputs.dates[last]), "days": len(mask),
            "total_return": float(path[-1] / initial - 1),
            "max_drawdown": float(np.min(path / np.maximum.accumulate(path) - 1)), "inherited_positions": True}


def run_case(directory: Path, inputs: ResearchInputs, daily: pd.DataFrame, pool: list[dict], identity: dict) -> dict:
    directory.mkdir()
    atoms = {k: daily.reindex(pd.DatetimeIndex(inputs.decision_dates))[k].to_numpy() for k in daily}
    results, unavailable, matrix = [], [], [np.full(len(inputs.execution_indices), 5.0)]
    baseline = replay_daily(inputs, matrix[0])
    nav = {"date": inputs.dates, "fixed75": baseline.daily_nav}
    monthly = {"signal_date": inputs.decision_dates, "execution_date": inputs.dates[inputs.execution_indices]}
    for row in pool:
        coefficients, key = row["coefficients"], row["candidate_id"]
        missing = {k: [str(d) for d, v in zip(inputs.decision_dates, atoms[k], strict=True) if not np.isfinite(v)] for k in coefficients}
        missing = {k: v for k, v in missing.items() if v}
        if missing:
            unavailable.append({**row, "status": "unverified_missing_features", "missing_signal_dates": missing})
            continue
        score = np.asarray(score_path(coefficients, atoms), dtype=float)
        daily_score = pd.Series(score_path(coefficients, {k: daily[k] for k in coefficients}), index=daily.index)
        daily_score = daily_score.loc[(daily_score.index >= pd.Timestamp(str(inputs.decision_dates[0]))) & (daily_score.index <= pd.Timestamp(str(inputs.dates[-1])))]
        daily_score.index = daily_score.index.strftime("%Y-%m-%d")
        result = evaluate_candidate(inputs, coefficients, atoms, universe=list(daily), aliases={}, identity={**identity, "candidate_id": key},
                                    daily_scores=daily_score, continuous_mapping=True)
        replay = replay_daily(inputs, score)
        result.update(total_return=float(replay.daily_nav[-1] - 1), baseline_total_return=float(baseline.daily_nav[-1] - 1),
                      segments={label: {"candidate": segment_metrics(inputs, replay, a, b), "baseline": segment_metrics(inputs, baseline, a, b)}
                                for label, a, b in [("proxy", "2022-06-14", "2023-12-13"), ("conversion_day", "2023-12-14", "2023-12-14"),
                                                    ("native", "2023-12-15", "2026-09-30")]},
                      historical_pit="unverified", qualification="conditional_proxy_or_native_research_only")
        results.append(result)
        matrix.append(score)
        nav[key] = replay.daily_nav
        monthly[key] = score
    pd.DataFrame(nav).to_csv(directory / "daily-nav.csv.gz", index=False)
    pd.DataFrame(monthly).to_csv(directory / "monthly-scores.csv", index=False)
    daily.to_csv(directory / "daily-atoms.csv.gz", index_label="date")
    np.savez_compressed(directory / "inputs.npz", **{k: getattr(inputs, k) for k in ["dates", "opens", "closes", "cash_daily_factor", "decision_dates", "execution_indices", "month_end_indices", "factors", "current_scores"]})
    correlation = pd.DataFrame(atoms).corr().astype(object)
    result = {**identity, "start": str(inputs.dates[0]), "end": str(inputs.dates[-1]), "months": len(inputs.execution_indices),
              "stages": inputs.stages, "planned": len(pool), "computed": len(results), "unavailable": unavailable,
              "baseline": metrics(inputs, baseline), "baseline_total_return": float(baseline.daily_nav[-1] - 1),
              "ranking": [r["candidate_id"] for r in rank_candidates(results)],
              "factor_correlations": correlation.where(pd.notna(correlation), None).to_dict(),
              "parity": parity(inputs, np.stack(matrix)), "results": results, "formal_promotion": False}
    write_json(directory / "report.json", result)
    return result


def run_extension(snapshot: Path, supplement: Path, macro: Path, directory: Path) -> dict:
    directory = output_directory(directory)
    profile = json.loads(PROFILE.read_text())
    own_manifest, own_data = read_capture(snapshot)
    proxy_manifest, proxy_data = read_supplement(supplement)
    macro_manifest = json.loads((macro / "manifest.json").read_text())
    payloads = {}
    for name, digest in macro_manifest["files"].items():
        path = macro / name
        if path.parent.resolve() != macro.resolve() or sha(path) != digest:
            raise ValueError("macro capture mismatch")
        payloads[name] = json.loads(gzip.decompress(path.read_bytes()))
    records = payloads["rates.json.gz"]["observations"]
    if any(r["areaCode"] != "cn" for r in records):
        raise ValueError("macro region mismatch")
    calendar = pd.DatetimeIndex(sessions("2010-01-04", own_manifest["as_of"], "CN"))
    rates = pd.DataFrame({key: observations(records, "date", key) for key in ("tcm_m3", "tcm_y1", "tcm_y10")})
    rates.index = pd.DatetimeIndex(rates.index)
    helper_profile = json.loads((ROOT / "research/contracts/assets/563020-native-v1.json").read_text())
    native = native_frame(own_data, asset="563020", index="H30269", as_of=own_manifest["as_of"], profile=helper_profile)
    proxy = native_frame(proxy_data, asset="515180", index="000922", as_of=proxy_manifest["as_of"], profile=helper_profile)
    stitched = stitch_prices(native, proxy, profile)
    own_factors = fundamental_features(own_data, rates, calendar)
    proxy_factors = fundamental_features(proxy_data, rates, calendar)
    switch = pd.Timestamp(profile["proxy"]["native_first_open"])
    fundamental = pd.concat([proxy_factors.loc[proxy_factors.index < switch], own_factors.loc[own_factors.index >= switch]])
    macro_factors = macro_features(rates, calendar)
    technical = technical_features(stitched.feature_close)
    hybrid = expressions(pd.concat([fundamental, technical, macro_factors], axis=1).reindex(stitched.index))
    strict = expressions(pd.concat([own_factors, technical_features(native.adj_close), macro_factors], axis=1).reindex(native.index))
    pool = candidates(list(hybrid))
    if len(pool) != profile["maximum_unique_candidates"]:
        raise ValueError("finite candidate pool mismatch")
    cases = [("capped_proxy_39m", make_inputs(stitched, "2023-07-01", "2026-09-30"), hybrid),
             ("native_returns_33m", make_inputs(native, "2024-01-01", "2026-09-30"), hybrid),
             ("strict_native_21m", make_inputs(native, "2025-01-01", "2026-09-30"), strict)]
    registration = {"registered_at": datetime.now(UTC).isoformat(), "profile": profile, "profile_sha256": sha(PROFILE),
                    "standard_sha256": sha(STANDARD), "common_code": code_fingerprint(), "adapter_sha256": sha(Path(__file__)),
                    "native_helper_sha256": sha(ROOT / "src/investment_assistant/native_score_research.py"),
                    "sources": [{"directory": str(p.relative_to(ROOT)), "manifest_sha256": sha(p / "manifest.json"), "manifest": m}
                                for p, m in [(snapshot, own_manifest), (supplement, proxy_manifest), (macro, macro_manifest)]],
                    "candidate_pool": pool, "feature_columns": list(hybrid),
                    "cases": [{"case_id": key, "start": str(i.dates[0]), "end": str(i.dates[-1]), "months": len(i.execution_indices), "stages": i.stages}
                              for key, i, _ in cases], "evaluation_started": False, "formal_promotion": False,
                    "limitation": "single historical sample already inspected in v1; not independent evidence; proxy-augmented pass cannot qualify native history"}
    experiment_id = fingerprint(registration)
    write_json(directory / "preregistration.json", {"experiment_id": experiment_id, **registration})
    stitched.to_csv(directory / "stitched-prices.csv.gz", index_label="date")
    outputs = []
    for key, inputs, atoms in cases:
        report = run_case(directory / key, inputs, atoms, pool, {"asset": "563020", "case_id": key, "experiment_id": experiment_id})
        outputs.append({k: v for k, v in report.items() if k not in {"results", "factor_correlations"}})
    result = {"asset": "563020", "experiment_id": experiment_id, "status": "conditional_research_completed", "cases": outputs,
              "unique_candidates": len(pool), "feature_count": len(hybrid.columns) // 2, "formal_promotion": False, "writes_database": False}
    write_json(directory / "report.json", result)
    write_json(directory / "evidence-manifest.json", {"experiment_id": experiment_id, "files": {str(p.relative_to(directory)): sha(p) for p in sorted(directory.rglob("*")) if p.is_file()}})
    return result
