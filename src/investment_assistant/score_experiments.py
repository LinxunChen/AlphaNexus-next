"""Bounded experiments and QQQ regression through the common score evaluator."""

from __future__ import annotations

import hashlib
import itertools
import json
from pathlib import Path

import numpy as np
import pandas as pd

from .frozen_inputs import ResearchInputs, load_inputs
from .market_clock import sessions
from .r006_model import _aligned, map_r006_inputs
from .research import reproduce, shared_inputs, verify_bundle
from .score_evaluation import ROOT, STANDARD, evaluate_candidate, fingerprint, rank_candidates, score_path
from .score_sources import audit_dividend, write_json


def code_fingerprint() -> dict:
    return {name: hashlib.sha256((ROOT / "src/investment_assistant" / name).read_bytes()).hexdigest()
            for name in ["replay.py", "score_evaluation.py", "score_experiments.py", "score_sources.py", "frozen_inputs.py",
                         "research.py", "r006_model.py", "market_clock.py", "dashboard_sources.py", "static_data_sources.py"]}


def reproduce_qqq_review(directory: Path) -> dict:
    directory = output_directory(directory)
    bundle = ROOT / "research/qqq-r006-v1"
    verify_bundle(bundle)
    profile = json.loads((ROOT / "research/contracts/assets/QQQ.json").read_text())
    frozen = bundle / "frozen"
    reference = json.loads((frozen / "reference-candidate.json").read_text())
    protocol = json.loads((frozen / "neighbor-protocol.json").read_text())
    names = json.loads((frozen / "atom-names.json").read_text())
    inputs = load_inputs(frozen / "inputs.npz")
    inputs.stages = tuple(tuple(stage) for stage in profile["stages"])
    with np.load(frozen / "atoms.npz", allow_pickle=False) as saved:
        atoms = {key: saved["a" + str(i)].copy() for i, key in enumerate(names)}
    daily = pd.read_csv(frozen / "daily-atoms.csv.gz", index_col="date", float_precision="round_trip")
    daily_path = score_path(reference["coefficients"], {key: daily[key] for key in reference["coefficients"]})
    daily_path = daily_path.loc[daily_path.index >= str(inputs.decision_dates[0])]
    registration = {"standard_sha256": hashlib.sha256(STANDARD.read_bytes()).hexdigest(), "profile": profile,
                    "input_manifest_sha256": hashlib.sha256((bundle / "manifest.json").read_bytes()).hexdigest(),
                    "reference_candidate_sha256": hashlib.sha256((frozen / "reference-candidate.json").read_bytes()).hexdigest(),
                    "code": code_fingerprint(), "search_budget": 0, "re_evaluation_only": True}
    experiment_id = fingerprint(registration)
    write_json(directory / "preregistration.json", {"experiment_id": experiment_id, **registration})
    result = evaluate_candidate(inputs, reference["coefficients"], atoms, universe=protocol["neighbor_universe"],
                                aliases=protocol["atom_aliases"], identity={"asset": "QQQ", "product_asset": "QQQM",
                                "candidate_id": "R006", "experiment_id": experiment_id}, daily_scores=daily_path,
                                continuous_mapping=True)
    legacy = reproduce(bundle)
    result.update(historical_pit="unverified", legacy_reproduction=legacy["reproduction"],
                  qualification="economic_only_pending_smoothness_PIT_and_independent_evidence",
                  rank_under_economic_standard=[r["candidate_id"] for r in rank_candidates([result])],
                  input_identity=registration,
                  product_observations_rewritten=False)
    write_json(directory / "QQQ-R006.json", result)
    return result


def qqq_review(directory: Path) -> dict:
    return _native_review(directory, "QQQ")


def qqqm_review(directory: Path) -> dict:
    return _native_review(directory, "QQQM")


def _native_review(directory: Path, symbol: str) -> dict:
    """Use verified Tiingo bars over the frozen evaluation dates for each listing."""
    from .r006_neighbor_prices import native_neighbor_atoms, tiingo_features
    from .r006_neighbor_shared import shared_neighbor_atoms
    from .research_captures import DEFAULT_CAPTURES, FRED_SERIES, read_price, valuation_paths

    bundle = ROOT / "research/qqq-r006-v1"
    definitions = ("valuations.csv", "valuation-prefix.json", "valuation-gap.json",
                   "reference-candidate.json", "neighbor-protocol.json")
    verify_bundle(bundle, files=definitions)
    profile = json.loads((ROOT / f"research/contracts/assets/{symbol}.json").read_bytes())
    profile = {key: value for key, value in profile.items()
               if key not in {"source_bundle", "legacy_data_exception", "native_price_source"}}
    profile["native_price_source"] = "tiingo"
    capture_dir = ROOT / DEFAULT_CAPTURES
    payload = read_price(capture_dir, symbol)
    common = shared_inputs(bundle, capture_dir)
    cash = common.pop("DFF")
    capture_files = [capture_dir / (s + ".receipt.json") for s in FRED_SERIES] + valuation_paths(capture_dir)
    capture_files += sorted((capture_dir / "r006-neighbor-inputs").glob("*"))
    hashes = {str(f.relative_to(capture_dir)): hashlib.sha256(f.read_bytes()).hexdigest() for f in capture_files if f.is_file()}
    code = code_fingerprint()
    for name in ("research_captures.py", "tiingo_prices.py", "r006_neighbor_prices.py", "r006_neighbor_shared.py"):
        code[name] = hashlib.sha256((ROOT / "src/investment_assistant" / name).read_bytes()).hexdigest()
    registration = {"standard_sha256": hashlib.sha256(STANDARD.read_bytes()).hexdigest(), "profile": profile,
                    "prices_sha256": payload["source_receipt"]["prices"]["raw_sha256"],
                    "nonprice_captures_sha256": hashes, "code": code,
                    "search_budget": 0, "re_evaluation_only": True}
    experiment_id = fingerprint(registration)
    directory = output_directory(directory)
    write_json(directory / "preregistration.json", {"experiment_id": experiment_id, **registration})
    bars = pd.DataFrame(payload["rows"]).set_index("date")
    bars.index = pd.DatetimeIndex(bars.index)
    calendar = pd.DatetimeIndex(sessions("2006-05-04", str(bars.index[-1].date())))
    if bars.index.strftime("%Y-%m-%d").tolist() != sessions(str(bars.index[0].date()), str(bars.index[-1].date())):
        raise ValueError(f"{symbol} native session gap")
    mapped = map_r006_inputs({**common, "adj_close": bars.adj_close}, calendar)
    days = pd.DatetimeIndex(sessions(profile["stages"][0][0], profile["stages"][-1][1]))
    months = days.to_period("M")
    starts = np.flatnonzero(np.r_[True, months[1:] != months[:-1]])
    endings = np.r_[starts[1:] - 1, len(days) - 1]
    signals = []
    for start in starts:
        previous = months[start] - 1
        signals.append(sessions(str(previous.start_time.date()), str(previous.end_time.date()))[-1])
    aligned = _aligned(cash, calendar).reindex(days)
    gaps = np.diff(np.r_[np.datetime64(signals[0]), days.to_numpy(dtype="datetime64[D]")]).astype("timedelta64[D]").astype(int)
    cash_factors = 1 + aligned.to_numpy() / 100 * gaps / 365
    cash_factors[0] = 1.0
    own = bars.loc[days]
    inputs = ResearchInputs(np.asarray(days.strftime("%Y-%m-%d"), dtype=object), own.adj_open.to_numpy(),
                            own.adj_close.to_numpy(), cash_factors, np.asarray(signals, dtype=object), starts, endings,
                            np.empty((0,)), np.empty((0,)), "US", tuple(tuple(s) for s in profile["stages"]))
    reference = json.loads((bundle / "frozen/reference-candidate.json").read_text())
    protocol = json.loads((bundle / "frozen/neighbor-protocol.json").read_text())
    native = tiingo_features(payload, calendar)
    shared_atoms = shared_neighbor_atoms(bundle / "frozen", calendar, common, native, captures=capture_dir)
    series = dict(shared_atoms.items())
    series.update(native_neighbor_atoms(native).items())
    series.update({key: mapped[key] for key in reference["coefficients"]})
    decision_days = pd.DatetimeIndex(signals)
    unknown_inputs = {}
    atoms = {}
    for key in dict.fromkeys([*protocol["neighbor_universe"], *reference["coefficients"]]):
        source = protocol["atom_aliases"].get(key, key)
        if source not in series:
            raise ValueError(f"missing declared R006 neighbor definition: {source}")
        values = series[source].reindex(decision_days)
        atoms[key] = values.to_numpy(dtype=float)
        if values.isna().any():
            first = series[source].first_valid_index()
            unknown_inputs[key] = {
                "unavailable_decisions": values.index[values.isna()].strftime("%Y-%m-%d").tolist(),
                "first_available": str(first.date()) if first is not None else None,
            }
    daily = mapped.loc[(mapped.index >= pd.Timestamp(signals[0])) & (mapped.index <= pd.Timestamp(profile["stages"][-1][1])), "score"].copy()
    daily.index = daily.index.strftime("%Y-%m-%d")
    result = evaluate_candidate(inputs, reference["coefficients"], atoms, universe=protocol["neighbor_universe"],
                                aliases=protocol["atom_aliases"], identity={"asset": symbol, "candidate_id": "R006",
                                "experiment_id": experiment_id}, daily_scores=daily, continuous_mapping=True)
    result.update(qualification="unverified_native_qualification", historical_pit="unverified",
                  input_identity=registration, native_months=len(starts), product_observations_rewritten=False,
                  unavailable_neighbor_inputs=unknown_inputs)
    write_json(directory / f"{symbol}-R006.json", result)
    return result


def output_directory(directory: Path) -> Path:
    directory = directory.resolve()
    if not directory.is_relative_to(ROOT / "data/local-artifacts") or directory.exists():
        raise ValueError("experiment needs a fresh directory under data/local-artifacts")
    directory.mkdir(parents=True)
    return directory


def research_status(registry: Path | None = None) -> dict:
    """A previous pass is not current after a common-standard/code change."""
    registry = registry or ROOT / "research/score-framework/registry.json"
    saved = json.loads(registry.read_text())
    current = hashlib.sha256(STANDARD.read_bytes()).hexdigest()
    changed = saved["standard_sha256"] != current or saved["code"] != code_fingerprint()
    assets = []
    for asset in saved["assets"]:
        row = dict(asset)
        stale = changed
        if row.get("profile"):
            profile = (ROOT / row["profile"]).resolve()
            if not profile.is_relative_to(ROOT) or not profile.exists() or hashlib.sha256(profile.read_bytes()).hexdigest() != row["profile_sha256"]:
                stale = True
        if row.get("report"):
            path = (ROOT / row["report"]).resolve()
            if not path.is_relative_to(ROOT) or not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != row["report_sha256"]:
                stale = True
        if stale:
            row.update(status="pending_re_evaluation", previous_status=asset["status"])
        assets.append(row)
    return {"standard_id": json.loads(STANDARD.read_text())["standard_id"], "standard_sha256": current,
            "status": "pending_re_evaluation" if any(a["status"] == "pending_re_evaluation" for a in assets) else "current_registry",
            "assets": assets, "writes_database": False}


def dividend_atoms(frame: pd.DataFrame) -> pd.DataFrame:
    """Continuous finite maps of admitted inputs, with no future calibration."""
    expected = ["adj_close", "dividend_yield", "dividend_percentile_5y", "cn10y_ratio"]
    if set(expected) - set(frame):
        raise ValueError("missing declared dividend inputs")
    for key in expected:
        values = frame[key].dropna()
        if not np.isfinite(values).all():
            raise ValueError("invalid factor input")
    if not frame["dividend_percentile_5y"].dropna().between(0, 1).all():
        raise ValueError("percentile must be an unscaled ratio")
    if (frame["adj_close"].dropna() <= 0).any():
        raise ValueError("nonpositive adjusted price")
    deviation = frame["adj_close"] / frame["adj_close"].rolling(250, min_periods=250).mean() - 1
    spread = frame["dividend_yield"] - frame["cn10y_ratio"]
    maps = json.loads((ROOT / "research/contracts/assets/563020.json").read_text())["factor_maps"]
    values = {
        "dividend_yield::high": frame["dividend_percentile_5y"] * 10,
        "dividend_spread::high": 5 + 5 * np.tanh((spread - maps["dividend_spread"]["center"]) / maps["dividend_spread"]["scale"]),
        "ma250_deviation::high": 5 + 5 * np.tanh(deviation / maps["ma250_deviation"]["scale"]),
    }
    values["ma250_deviation::low"] = 10 - values["ma250_deviation::high"]
    return pd.DataFrame(values, index=frame.index)


def candidate_pool(profile: dict) -> list[dict]:
    search = profile["search"]
    keys = [name + "::" + direction for name, directions in search["directions"].items() for direction in directions]
    pool: list[dict] = []
    for weights in itertools.product(search["coefficient_levels"], repeat=len(keys)):
        coefficients = {key: weight for key, weight in zip(keys, weights, strict=True) if weight > 0}
        if not coefficients or len(coefficients) > search["maximum_active_expressions"]:
            continue
        if "ma250_deviation::high" in coefficients and "ma250_deviation::low" in coefficients:
            continue
        pool.append({"candidate_id": "D" + str(len(pool) + 1).zfill(3), "coefficients": coefficients})
    if len(pool) > search["maximum_configurations"]:
        raise ValueError("preregistered search budget exceeded")
    return pool


def dividend_experiment(snapshot: Path, directory: Path) -> dict:
    """Admission precedes any feature computation, search, or candidate ranking."""
    directory = output_directory(directory)
    profile = json.loads((ROOT / "research/contracts/assets/563020.json").read_text())
    audit = audit_dividend(snapshot)
    registration = {"standard_sha256": hashlib.sha256(STANDARD.read_bytes()).hexdigest(), "profile": profile,
                    "snapshot_manifest_sha256": hashlib.sha256((snapshot / "manifest.json").read_bytes()).hexdigest(),
                    "code": code_fingerprint(), "candidate_pool": candidate_pool(profile),
                    "stopping_rule": "no experiment unless every required input and executable-price contract is admitted"}
    write_json(directory / "preregistration.json", {"experiment_id": fingerprint(registration), **registration})
    # Current source adapters have no historical-vintage proof interface. This is
    # an explicit data capability gap, not an exception inherited from QQQ.
    if audit["status"] != "ready":
        result = {**audit, "experiment_id": fingerprint(registration), "preregistered_candidates": len(registration["candidate_pool"]),
                  "status": "blocked", "candidate_results": [], "ranked_candidates": [], "formal_promotion": False}
        write_json(directory / "report.json", result)
        return result
    raise ValueError("new source admission requires a versioned executable-price/visibility adapter before search")
