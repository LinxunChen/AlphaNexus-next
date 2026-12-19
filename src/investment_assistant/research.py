"""Independent frozen reproduction and bounded evaluation, without a Web runtime."""

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from .frozen_inputs import load_inputs
from .frozen_mapping import frozen_atoms
from .replay import (
    batch_monthly_replay,
    consecutive_year_guard,
    replay_daily,
    rolling_and_stage_guard,
    worst_rolling_excess,
)
from .score_evaluation import metrics, neighbors, score_path


def verify_bundle(root: Path, *, files=None) -> None:
    manifest = json.loads((root / "manifest.json").read_text())
    for name in manifest if files is None else files:
        expected = manifest[name]
        path = root / "frozen" / name
        if path.parent != root / "frozen" or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(f"frozen research fingerprint mismatch: {name}")


def reproduce(root: Path) -> dict:
    verify_bundle(root)
    frozen = root / "frozen"
    inputs = load_inputs(frozen / "inputs.npz")
    profile = json.loads((Path(__file__).resolve().parents[2] / "research/contracts/legacy-qqq-v1.json").read_text())
    inputs.stages = tuple(tuple(stage) for stage in profile["stages"])
    reference = json.loads((frozen / "reference-candidate.json").read_text())
    protocol = json.loads((frozen / "neighbor-protocol.json").read_text())
    names = json.loads((frozen / "atom-names.json").read_text())
    with np.load(frozen / "atoms.npz", allow_pickle=False) as saved:
        atoms = {key: saved["a" + str(index)].copy() for index, key in enumerate(names)}
    coefficients = reference["coefficients"]
    path = score_path(coefficients, atoms)
    daily = pd.read_csv(frozen / "daily-atoms.csv.gz", index_col="date", float_precision="round_trip")
    independent_monthly = score_path(
        coefficients, {key: daily.loc[inputs.decision_dates[:-1], key].to_numpy() for key in coefficients}
    )
    score_error = float(np.max(np.abs(path - independent_monthly)))
    strategy = replay_daily(inputs, path)
    baseline = replay_daily(inputs, np.full(len(inputs.execution_indices), 5.0))
    values = metrics(inputs, strategy)
    values["worst_rolling_excess"] = worst_rolling_excess(strategy, baseline)
    guard = rolling_and_stage_guard(inputs, strategy, baseline)
    values["worst_extra_drawdown_pp"] = 100 * float(guard["worst_extra_drawdown"])
    values["drawdown_margin_pp"] = 2 - values["worst_extra_drawdown_pp"]
    aliases = dict(protocol["atom_aliases"])
    aliases.update({key: key for key in atoms if key not in aliases})
    configurations = neighbors(coefficients, protocol["neighbor_universe"], aliases)
    valid, unknown = [], 0
    for config in configurations:
        try:
            scores = score_path(config, atoms)
            if not np.isfinite(scores).all():
                raise ValueError("unknown neighbor input")
            valid.append(scores)
        except (KeyError, ValueError):
            unknown += 1
    passed = 0
    if valid:
        bulk = batch_monthly_replay(inputs, np.stack(valid), daily_drawdown=True)
        passed = int(((bulk["cagr"] > baseline.cagr) & (bulk["daily_drawdown"] > baseline.max_drawdown)).sum())
    count = len(configurations)
    fraction = passed / count if count else 0.0
    costs = []
    for friction in (0.0, 0.0005, 0.001):
        replay = replay_daily(inputs, path, friction=friction)
        bench = replay_daily(inputs, np.full(len(inputs.execution_indices), 5.0), friction=friction)
        costs.append(
            {
                "friction": friction,
                "strategy": metrics(inputs, replay),
                "fixed75": metrics(inputs, bench),
                "return_advantage": replay.cagr > bench.cagr,
                "drawdown_advantage": replay.max_drawdown > bench.max_drawdown,
            }
        )
    values["cost_cagr"] = costs[1]["strategy"]["cagr"]
    values["cost_drag_pp"] = 100 * (strategy.cagr - values["cost_cagr"])
    error = max(abs(value - reference[key]) for key, value in values.items() if value is not None)
    with np.load(frozen / "reference-nav.npz", allow_pickle=False) as saved:
        dates = saved["dates"][: len(inputs.dates)]
        if not np.array_equal(dates, inputs.dates):
            raise ValueError("reference NAV date identity mismatch")
        nav = saved["R006__monthly"][: len(inputs.dates)]
    nav_error = float(np.max(np.abs(strategy.daily_nav / nav - 1)))
    annual = []
    calendar = pd.DatetimeIndex(inputs.dates)
    for year in range(2017, 2026):
        end = np.flatnonzero(calendar.year == year)[-1]
        start = np.flatnonzero(calendar.year == year - 1)[-1]
        annual.append(
            {
                "year": year,
                "strategy": float(strategy.daily_nav[end] / strategy.daily_nav[start] - 1),
                "fixed75": float(baseline.daily_nav[end] / baseline.daily_nav[start] - 1),
            }
        )
    reproduction = {
        "score_max_abs_error": score_error,
        "nav_max_relative_error": nav_error,
        "metric_max_abs_error": error,
        "score_reference": "frozen monthly atoms versus independently saved daily mapping at same124 decisions",
        "nav_reference": "archived R006 monthly NAV, same2598 dates",
        "metrics_reference": "original R006 ledger",
    }
    rebuilt = frozen_atoms(frozen)
    raw_score = score_path(coefficients, {key: rebuilt[key] for key in coefficients})
    saved_score = score_path(coefficients, {key: daily[key] for key in coefficients})
    comparison = raw_score.reindex(saved_score.index)
    valid = saved_score.notna()
    if not comparison.loc[valid].notna().all() or comparison.notna().sum() != valid.sum():
        raise ValueError("raw mapping missing-date identity differs from frozen daily export")
    raw_error = float((comparison - saved_score).abs().max())
    factor_errors = {}
    for key in coefficients:
        ref = daily[key]
        actual = rebuilt[key].reindex(ref.index)
        if not actual.notna().equals(ref.notna()):
            raise ValueError(f"raw factor missing-date identity differs: {key}")
        factor_errors[key] = float((actual - ref).abs().max())
    reproduction["raw_factor_max_abs_errors"] = factor_errors
    reproduction["raw_mapping_max_abs_error"] = raw_error
    reproduction["missing_daily_dates"] = [
        str(day) for day in daily.index[daily.index >= "2016-04-29"] if not valid.loc[day]
    ]
    reproduction["passed"] = (
        score_error <= 1e-10
        and raw_error <= 1e-10
        and max(factor_errors.values()) <= 1e-10
        and nav_error <= 1e-9
        and error <= 1e-8
    )
    checks = {
        "return": strategy.cagr > baseline.cagr,
        "full_drawdown": strategy.max_drawdown > baseline.max_drawdown,
        "rolling_stage": bool(guard["passes"]),
        "consecutive_years": consecutive_year_guard(inputs, strategy, baseline),
        "neighbors": count > 0 and fraction >= 0.8,
    }
    return {
        "symbol": "QQQ",
        "model": "R006",
        "evaluation_version": reference["standard_id"],
        "qualification_contract": "first-release-v1.2; strict drawdown; cost disclosed separately",
        "market_revision": json.loads((frozen / "input-contract.json").read_text())["input_metadata"][
            "market_data_revision_id"
        ],
        "period": {
            "start": str(inputs.dates[0]),
            "end": str(inputs.dates[-1]),
            "sessions": len(inputs.dates),
            "decisions": len(inputs.execution_indices),
        },
        "reproduction": reproduction,
        "economic": {
            "checks": checks,
            "strategy": values,
            "fixed75": metrics(inputs, baseline),
            "window_guard": guard,
            "annual": annual,
            "neighbors": {"passed": passed, "count": count, "unknown": unknown, "fraction": fraction},
        },
        "cost_pressure": costs,
        "historical_pit": "unverified",
        "independent_evidence": "unverified",
        "formal_promotion": False,
    }


def shared_inputs(root: Path, captures: Path, *, include_cash: bool = True) -> dict:
    """Current-vintage common valuation/macros; historical visibility stays unverified."""
    from .research_captures import valuation_paths

    frozen = root / "frozen"
    captures_by_time = sorted((json.loads(path.read_bytes()) for path in valuation_paths(captures)),
                              key=lambda item: item.get("collected_at", ""))
    frame = pd.read_csv(frozen / "valuations.csv", float_precision="round_trip")
    prefix = pd.DataFrame(
        json.loads((frozen / "valuation-prefix.json").read_text())["payload"]["data"]
        + json.loads((frozen / "valuation-gap.json").read_text())["payload"]["data"]
    )
    result = {}
    for name, metric in [
        ("pe_ratio", "pe_ttm.mcw"),
        ("pb_ratio", "pb.mcw"),
        ("pe_percentile_5y", "pe_ttm.y5.mcw.cvpos"),
    ]:
        rows = frame.loc[frame.field_name == name]
        values = pd.Series(rows.field_value.to_numpy(), index=pd.DatetimeIndex(rows.trade_date)).sort_index()
        added = pd.Series(prefix[metric].to_numpy(), index=pd.DatetimeIndex(prefix.date.str[:10])).sort_index()
        values = pd.concat([values, added.loc[~added.index.isin(values.index)]]).sort_index()
        for current in captures_by_time:
            if current["symbol"] != ".NDX" or current["source"] != "lixinger":
                raise ValueError("shared valuation identity mismatch")
            new = pd.Series({row["date"]: row[name] for row in current["rows"]})
            new.index = pd.DatetimeIndex(new.index)
            values = pd.concat([values.loc[~values.index.isin(new.index)], new]).sort_index()
        result[name] = values
    for name in ["DGS1MO", "DGS2", "DGS5", "T10YIE"] + (["DFF"] if include_cash else []):
        from .source_inputs import validate_source_capture

        receipt = json.loads((captures / (name + ".receipt.json")).read_text())
        validate_source_capture(
            (captures / (name + ".csv")).read_bytes(), receipt, expected_sha=receipt["receipt_sha256"]
        )
        if receipt["series_id"] != name or receipt["unit"] != "percent":
            raise ValueError("macro input identity mismatch")
        result[name] = pd.Series({row["observation_date"]: row["value"] for row in receipt["observations"]})
        result[name].index = pd.DatetimeIndex(result[name].index)
    return result


def adapt(root: Path, captures: Path, preregistration: Path) -> dict:
    """Same formula/shared inputs; native price prewarm; one predeclared comparison."""
    import exchange_calendars as xcals

    from .r006_model import COEFFICIENTS, _aligned, map_r006_inputs
    from .research_captures import read_price

    verify_bundle(root, files=("valuations.csv", "valuation-prefix.json", "valuation-gap.json"))
    prereg = json.loads(preregistration.read_text())
    contract = prereg["adaptation"]
    common_inputs = shared_inputs(root, captures)
    cash_rate = common_inputs.pop("DFF")
    bars, mapped, warmup = {}, {}, {}
    prices = {symbol: read_price(captures, symbol) for symbol in ("QQQ", "QQQM")}
    endpoints = {payload["rows"][-1]["date"] for payload in prices.values()}
    if len(endpoints) != 1:
        raise ValueError("QQQ and QQQM captures need a common valuation date")
    end = endpoints.pop()
    calendar = xcals.get_calendar("XNYS", start="2006-05-04", end=end).sessions_in_range("2006-05-04", end)
    for symbol, payload in prices.items():
        frame = pd.DataFrame(payload["rows"])
        frame.index = pd.DatetimeIndex(frame.date)
        frame = frame.loc[calendar[0]:calendar[-1]]
        if frame.index.has_duplicates or not frame.index.is_monotonic_increasing:
            raise ValueError("invalid native price dates")
        for field in ["close", "adj_close", "adj_open"]:
            if not np.isfinite(frame[field]).all() or not (frame[field] > 0).all():
                raise ValueError("native positive finite prices required")
        expected = calendar[calendar >= frame.index[0]]
        if not frame.index.equals(expected):
            raise ValueError(f"{symbol} native price history has gaps")
        bars[symbol] = frame
        mapped[symbol] = map_r006_inputs({**common_inputs, "adj_close": frame.adj_close}, calendar)
        good = mapped[symbol].dropna().index
        warmup[symbol] = {
            "price_source": payload["source"],
            "prices_sha256": payload["source_receipt"]["prices"]["raw_sha256"],
            "price_start": str(frame.index[0].date()),
            "price_sessions": len(frame),
            "theoretical_macd_bars": 1293,
            "first_valid_score": str(good[0].date()) if len(good) else None,
        }
    common = mapped["QQQ"].dropna().index.intersection(mapped["QQQM"].dropna().index)
    if not len(common):
        return {"status": "unverified", "reason": "no common valid dates", "warmup": warmup, "common_sessions": 0}
    difference = (mapped["QQQ"].loc[common, "score"] - mapped["QQQM"].loc[common, "score"]).abs()
    diagnostics = {}
    for key in COEFFICIENTS:
        delta = (mapped["QQQ"].loc[common, key] - mapped["QQQM"].loc[common, key]).abs()
        diagnostics[key] = {
            "mean_abs_difference": float(delta.mean()),
            "maximum_abs_difference": float(delta.max()),
            "shared_input": key not in {"macd_histogram_pct_12_26_9::low", "pchip_drawdown_v1::high"},
        }
    shared_equal = all(row["maximum_abs_difference"] == 0 for row in diagnostics.values() if row["shared_input"])
    if len(common) < contract["minimum_common_valid_sessions"]:
        return {
            "status": "unverified",
            "reason": "insufficient common valid sessions",
            "warmup": warmup,
            "common_start": str(common[0].date()),
            "common_end": str(common[-1].date()),
            "common_sessions": len(common),
            "mean_abs_score_difference": float(difference.mean()),
            "fraction_difference_le1": float((difference <= 1).mean()),
            "checks": {"samples": False},
            "cost_pressure": "unverified: interval below preregistered126-session minimum",
            "historical_pit": "unverified",
            "preregistration_sha256": hashlib.sha256(preregistration.read_bytes()).hexdigest(),
        }
    # Keep every native session, and pair each signal with its own next open.
    full_interval = calendar[(calendar >= common[0]) & (calendar <= common[-1])]
    interval = full_interval[1:]
    initial = full_interval[0]
    month_ends = [
        day
        for i, day in enumerate(full_interval)
        if i == len(full_interval) - 1 or full_interval[i + 1].month != day.month
    ]
    pairs = [(initial, 0)] + [
        (day, int(full_interval.get_loc(day))) for day in month_ends if initial < day < full_interval[-1]
    ]
    decisions = [day for day, _ in pairs]
    executions = [index for _, index in pairs]
    ending = [i for i, day in enumerate(interval) if i == len(interval) - 1 or interval[i + 1].month != day.month]
    if len(ending) != len(executions):
        raise ValueError("common monthly signal/execution pairing invalid")
    dff = _aligned(cash_rate, calendar).reindex(interval)
    previous = calendar[calendar.get_loc(interval[0]) - 1]
    gaps = (
        np.diff(np.r_[np.datetime64(previous.date()), interval.to_numpy(dtype="datetime64[D]")])
        .astype("timedelta64[D]")
        .astype(int)
    )
    cash = 1 + dff.to_numpy() / 100 * gaps / 365
    cash[0] = 1
    if not np.isfinite(cash).all():
        raise ValueError("common DFF cash input unavailable")
    costs = []
    from .frozen_inputs import ResearchInputs

    for friction in contract["frictions"]:
        outcome = {}
        for symbol in ["QQQ", "QQQM"]:
            scores = mapped[symbol].loc[decisions, "score"].to_numpy()
            if not np.isfinite(scores).all():
                raise ValueError("missing common decision score")
            own = bars[symbol].loc[interval]
            data = ResearchInputs(
                dates=np.asarray(interval.strftime("%Y-%m-%d"), dtype=object),
                opens=own.adj_open.to_numpy(),
                closes=own.adj_close.to_numpy(),
                cash_daily_factor=cash,
                decision_dates=np.asarray(decisions),
                execution_indices=np.asarray(executions),
                month_end_indices=np.asarray(ending),
                factors=np.empty((0, 0, 0)),
                current_scores=scores,
            )
            replay = replay_daily(data, scores, friction=friction)
            outcome[symbol] = {
                "total_return": float(replay.daily_nav[-1] - 1),
                "max_drawdown_magnitude": -replay.max_drawdown,
                "cagr": replay.cagr,
                "trade_count": replay.trade_count,
            }
        costs.append(
            {
                "friction": friction,
                "results": outcome,
                "return_abs_difference": abs(outcome["QQQ"]["total_return"] - outcome["QQQM"]["total_return"]),
                "drawdown_abs_difference": abs(
                    outcome["QQQ"]["max_drawdown_magnitude"] - outcome["QQQM"]["max_drawdown_magnitude"]
                ),
            }
        )
    checks = {
        "samples": len(common) >= contract["minimum_common_valid_sessions"],
        "score_mean": float(difference.mean()) <= contract["score_mean_abs_difference"],
        "score_95pct": float((difference <= 1).mean()) >= contract["fraction_difference_le_1"],
        "same_shared_inputs": shared_equal,
        "return": costs[0]["return_abs_difference"] <= contract["total_return_abs_difference"],
        "drawdown": costs[0]["drawdown_abs_difference"] <= contract["drawdown_magnitude_abs_difference"],
    }
    return {
        "status": "unverified"
        if len(common) < contract["minimum_common_valid_sessions"]
        else "passed"
        if all(checks.values())
        else "failed",
        "checks": checks,
        "warmup": warmup,
        "common_start": str(common[0].date()),
        "common_end": str(common[-1].date()),
        "common_sessions": len(common),
        "mean_abs_score_difference": float(difference.mean()),
        "fraction_difference_le1": float((difference <= 1).mean()),
        "factor_diagnostics": diagnostics,
        "execution_pairs": [
            {"signal_date": str(day.date()), "execution_date": str(interval[index].date())} for day, index in pairs
        ],
        "price_correlation": float(bars["QQQ"].loc[common, "adj_close"].corr(bars["QQQM"].loc[common, "adj_close"])),
        "cost_pressure": costs,
        "preregistration_sha256": hashlib.sha256(preregistration.read_bytes()).hexdigest(),
        "evaluation_period": "own complete prewarm then common interval; first next open, same DFF and fees",
        "long_term_economic_gates": "unverified: native QQQM effective period shorter than24/36months",
        "historical_pit": "unverified",
        "model_optimization": False,
    }


def tracking_seed(root: Path, captures: Path, boundary: str) -> dict:
    """Independent research entry for checked native account initialization."""
    from .tracking_research import tracking_seed as build

    return build(root, captures, boundary)
