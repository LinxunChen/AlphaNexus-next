"""Independent static-allocation research from immutable local inputs.

The seven migrated calculation modules are byte-for-byte legacy sources,
isolated from the legacy application, database, configuration and scheduler.
Only this research entry imports them; product processes never do.
"""

import gzip
import hashlib
import importlib
import io
import json
import math
import platform
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

COUNT_METRICS = {"decision_count", "strategy_rebalance_count", "proxy_switch_count", "trade_count_subsequent", "pending_orders"}
NAV_TOLERANCE = 1e-5
METRIC_TOLERANCE = 1e-6


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fingerprint(value: object) -> str:
    return _sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def _read(path: Path):
    raw = path.read_bytes()
    return json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)


def _within(root: Path, name: str) -> Path:
    target = (root / name).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError(f"bundle path escapes research directory: {name}")
    return target


def validate_static(root: Path) -> dict:
    """Validate all portable material before importing or computing anything."""
    manifest = _read(root / "manifest.json")
    if manifest["schema"] != "static-allocation-migration-v1" or manifest["missing"]:
        raise ValueError("incomplete static research migration")
    if set(manifest["experiments"]) != {"V14", "V16"}:
        raise ValueError("both frozen V14/V16 experiments are required")
    for name, expected in manifest["files"].items():
        data = _within(root, name).read_bytes()
        if len(data) != expected["bytes"] or _sha(data) != expected["sha256"]:
            raise ValueError(f"static research fingerprint mismatch: {name}")
    config = _read(root / "portfolio_strategies.json")
    for entry in manifest["experiments"].values():
        directory = _within(root, entry["directory"])
        spec, contract = _read(directory / "spec.json"), _read(directory / "run-contract.json")
        snapshot = _read(directory / "input-snapshot.json.gz")
        result = _read(directory / "result.json.gz")
        identities = [
            _fingerprint(spec) == contract["spec_hash"] == snapshot["spec_hash"],
            _sha((directory / "input-snapshot.json.gz").read_bytes()) == contract["input_snapshot_sha256"],
            snapshot["market_data_revision_id"] == contract["market_data_revision_id"],
            result["research_id"] == spec["research_id"] == entry["research_id"],
            result["config_hash"] == spec["baseline"]["config_hash"] == _fingerprint(config)[:16],
            result["run_contract"] == contract,
            _fingerprint(result["protocol"]) == result["protocol_hash"],
        ]
        if not all(identities):
            raise ValueError(f"frozen experiment identity mismatch: {entry['research_id']}")
    return manifest


def _engine(root: Path, manifest: dict):
    location = _within(root, "engine")
    sys.path.insert(0, str(location))
    try:
        batch = importlib.import_module("alphanexus.backtest.static_allocation_batch")
        scalar = importlib.import_module("alphanexus.backtest.static_allocation_research")
        portfolio = importlib.import_module("alphanexus.backtest.portfolio_strategy")
        for name, module in list(sys.modules.items()):
            if name.startswith("alphanexus") and getattr(module, "__file__", None):
                relative = "engine/" + name.replace(".", "/")
                relative += "/__init__.py" if hasattr(module, "__path__") else ".py"
                expected = manifest["files"].get(relative)
                if not expected or _sha(Path(str(module.__file__)).read_bytes()) != expected["sha256"]:
                    raise ValueError(f"unexpected legacy runtime module: {name}")
        return batch, scalar, portfolio
    finally:
        sys.path.remove(str(location))


def _prepare(root: Path, directory: Path, portfolio, snapshot_path: Path | None = None):
    config, spec = _read(root / "portfolio_strategies.json"), _read(directory / "spec.json")
    snapshot = _read(snapshot_path or directory / "input-snapshot.json.gz")
    # Same pandas table decoder as the legacy frozen-snapshot loader.
    bars = pd.read_json(io.StringIO(snapshot["frames"]["bars"]), orient="table")
    macro = pd.read_json(io.StringIO(snapshot["frames"]["macro"]), orient="table")
    calendars = {k: pd.read_json(io.StringIO(v), orient="table") for k, v in snapshot["calendars"].items()}
    prepared = portfolio.prepare_portfolio_market_inputs(
        strategy=config["strategies"][spec["baseline"]["strategy_id"]], config=config,
        bars=bars, calendars=calendars, macro_frame=macro,
        use_historical_proxies=spec["universe"]["use_historical_proxies"],
    )
    coverage = {
        "bars": {str(symbol): {"rows": len(frame), "start": str(frame.trade_date.min()), "end": str(frame.trade_date.max()), "sources": sorted(frame.source_name.unique().tolist())} for symbol, frame in bars.groupby("symbol")},
        "macro": {str(key): {"rows": len(frame), "start": str(frame.release_date.min()), "end": str(frame.release_date.max())} for key, frame in macro.groupby("series_key")},
        "calendars": {k: {"rows": len(v), "start": str(v.trade_date.min()), "end": str(v.trade_date.max())} for k, v in calendars.items()},
    }
    return prepared, config, coverage


def _deltas(actual: dict, expected: dict) -> tuple[dict, list]:
    differences: dict[str, float | None] = {}
    failures = []
    for name, reference in expected.items():
        value = actual[name]
        if reference is None or value is None:
            differences[name] = None
            if reference is not value:
                failures.append(name)
        else:
            difference = float(value) - float(reference)
            differences[name] = difference
            tolerance = 0 if name in COUNT_METRICS else METRIC_TOLERANCE
            if not math.isfinite(difference) or abs(difference) > tolerance:
                failures.append(name)
    return differences, failures


def _base_report(root: Path, manifest: dict, mode: str) -> dict:
    return {
        "mode": mode, "executed_at": datetime.now(UTC).isoformat(),
        "bundle_manifest_sha256": _sha((root / "manifest.json").read_bytes()),
        "runtime": {"python": platform.python_version(), "numpy": np.__version__, "pandas": pd.__version__},
        "engine_hashes": {k: v["sha256"] for k, v in manifest["files"].items() if k.startswith("engine/")},
        "tolerances": {"daily_nav_absolute_cny": NAV_TOLERANCE, "metric_absolute": METRIC_TOLERANCE, "integer_counts": 0},
        "writes_database": False, "formal_promotion": False,
        "limitations": ["Frozen historical replay, not current-vintage certification or historical PIT proof.", "No search, new candidate selection, new robustness certification or production publication."],
    }


def _output_directory(root: Path, output: Path) -> None:
    if output.resolve().is_relative_to(root.resolve()):
        raise ValueError("research output must be separate from the immutable bundle")
    output.mkdir(parents=True, exist_ok=True)


def reproduce_static(root: Path, output: Path) -> dict:
    """Recompute every frozen representative in both engines, without caches."""
    manifest = validate_static(root)
    batch, scalar, portfolio = _engine(root, manifest)
    _output_directory(root, output)
    report = _base_report(root, manifest, "static-reproduce")
    report["experiments"] = {}
    for version, entry in manifest["experiments"].items():
        directory = _within(root, entry["directory"])
        reference = _read(directory / "result.json.gz")
        prepared, config, coverage = _prepare(root, directory, portfolio)
        inputs = batch.BatchInputs(prepared)
        rows = [{**reference["baseline"], "style": "formal_baseline", "curve": reference["baseline_curve"]}, *reference["representatives"]]
        policy = scalar.RebalancePolicy(**rows[0]["policy"])
        if any(row["policy"] != rows[0]["policy"] for row in rows):
            raise ValueError("frozen representatives use different policies")
        calculated = batch.replay_batch(inputs, [row["allocation"] for row in rows], policy)
        summaries = batch.batch_summaries(inputs, calculated)
        comparisons, daily = [], []
        for index, row in enumerate(rows):
            ref = scalar._run_static_replay(
                prepared=prepared, allocation=row["allocation"], policy=policy,
                start=inputs.dates[0], end=inputs.dates[-1], initial_capital=1e6,
                initial_build_at_start=True, decision_nav_budget=True,
            )
            dates = [day.isoformat() for day in inputs.dates]
            if dates != [r["trade_date"] for r in row["curve"]] or dates != [r["trade_date"] for r in ref["equity_curve"]]:
                raise ValueError(f"frozen/scalar/batch date coverage differs: {version}")
            batch_nav = calculated["navs"][index]
            scalar_nav = np.asarray([r["nav"] for r in ref["equity_curve"]])
            frozen_nav = np.asarray([r["nav"] for r in row["curve"]])
            errors = {"batch_vs_scalar": float(np.max(np.abs(batch_nav - scalar_nav))), "batch_vs_frozen": float(np.max(np.abs(batch_nav - frozen_nav))), "scalar_vs_frozen": float(np.max(np.abs(scalar_nav - frozen_nav)))}
            metric_deltas, metric_failures = _deltas(summaries[index], row["summary"])
            scalar_summary = {
                **ref["summary"], "decision_count": len(ref["decisions"]),
                "minimum_cash_weight": min(r["weights"]["cash_cny"] + r["weights"]["cash_usd"] for r in ref["equity_curve"]),
            }
            # The scalar engine exposes fills/decisions but not these three
            # batch counters. All three are checked exactly against frozen output.
            unavailable = ["pending_orders", "strategy_rebalance_count", "proxy_switch_count"]
            parity_deltas, parity_failures = _deltas(scalar_summary, {k: v for k, v in summaries[index].items() if k not in unavailable})
            passed = all(math.isfinite(v) and v <= NAV_TOLERANCE for v in errors.values()) and not metric_failures and not parity_failures
            comparisons.append({"candidate_id": row["candidate_id"], "style": row["style"], "allocation": row["allocation"], "passed": passed, "nav_max_errors_cny": errors, "frozen_summary": row["summary"], "batch_summary": summaries[index], "scalar_summary": scalar_summary, "frozen_metric_deltas": metric_deltas, "scalar_batch_metric_deltas": parity_deltas, "scalar_unavailable_metrics": unavailable, "metric_failures": metric_failures, "parity_failures": parity_failures})
            daily.append({"candidate_id": row["candidate_id"], "rows": [{"date": day, "frozen": float(f), "batch": float(b), "scalar": float(s), "batch_minus_frozen": float(b-f), "scalar_minus_frozen": float(s-f), "batch_minus_scalar": float(b-s)} for day, f, b, s in zip(dates, frozen_nav, batch_nav, scalar_nav, strict=True)]})
        data = gzip.compress(json.dumps(daily, allow_nan=False).encode(), mtime=0)
        curve_path = output / f"{version}-daily-comparison.json.gz"
        curve_path.write_bytes(data)
        report["experiments"][version] = {
            "research_id": entry["research_id"], "sample": reference["sample"],
            "input_sha256": _sha((directory / "input-snapshot.json.gz").read_bytes()),
            "run_contract": _read(directory / "run-contract.json"),
            "logical_symbols": inputs.logical, "physical_symbols": inputs.symbols,
            "instrument_timeline": prepared["instrument_timeline"], "data_inputs": config["data_inputs"],
            "cost_model": config["cost_model"], "policy": policy.as_dict(), "coverage": coverage,
            "daily_comparison_file": str(curve_path.resolve()), "daily_comparison_sha256": _sha(data),
            "comparisons": comparisons,
        }
    report["status"] = "passed" if all(c["passed"] for e in report["experiments"].values() for c in e["comparisons"]) else "failed"
    # Date-valued engine metadata is serialized explicitly, never used as new inputs.
    return json.loads(json.dumps(report, default=str, allow_nan=False))


def continue_static(root: Path, output: Path, experiment: Path | None = None) -> dict:
    """Execute a preregistered, bounded cost study on frozen allocations."""
    from .static_data import current_snapshot

    manifest = validate_static(root)
    project = Path(__file__).resolve().parents[2]
    experiment = experiment or project / "config/static-tiingo-cost-check.json"
    plan = _read(experiment)
    multipliers = plan["pressure_multipliers"]
    styles = plan["candidate_styles"]
    if (plan["search"] is not False or plan["formal_promotion"] is not False
            or not 1 <= len(multipliers) <= 3 or len(set(multipliers)) != len(multipliers)
            or any(not isinstance(m, (int, float)) or not math.isfinite(m) or not 0 <= m <= 2 for m in multipliers)
            or not 1 <= len(styles) <= 8 or len(set(styles)) != len(styles)
            or plan["maximum_replays_per_engine"] != len(styles) * len(multipliers)):
        raise ValueError("bounded research budget/contract invalid; no search allowed")
    batch, scalar, portfolio = _engine(root, manifest)
    directory = _within(root, manifest["experiments"][plan["source_version"]]["directory"])
    reference = _read(directory / "result.json.gz")
    rows = [{**reference["baseline"], "style": "formal_baseline", "curve": reference["baseline_curve"]}, *reference["representatives"]]
    selected = [r for r in rows if r["style"] in styles]
    if len(selected) != len(styles):
        raise ValueError("every requested style must identify one frozen allocation")
    if plan.get("market_inputs") == "current_static_warehouse":
        snapshot_path = current_snapshot((project / "data/local-artifacts/static-data").resolve()) / "input-snapshot.json.gz"
    else:
        snapshot_path = directory / "input-snapshot.json.gz"
    prepared, config, coverage = _prepare(root, directory, portfolio, snapshot_path)
    inputs = batch.BatchInputs(prepared)
    policy = scalar.RebalancePolicy(**reference["baseline"]["policy"])
    if any(row["policy"] != policy.as_dict() for row in selected):
        raise ValueError("continuation must preserve the frozen policy")
    _output_directory(root, output)
    # Save the hypothesis/budget/input identities before the first calculation.
    preregistration = {
        "registered_at": datetime.now(UTC).isoformat(), "plan": plan,
        "plan_sha256": _sha(experiment.read_bytes()),
        "bundle_manifest_sha256": _sha((root / "manifest.json").read_bytes()),
        "input_sha256": _sha(snapshot_path.read_bytes()),
        "zero_pressure_reference": ("scalar_replay_on_same_snapshot"
                                    if plan.get("market_inputs") == "current_static_warehouse"
                                    else "frozen_experiment_summary"),
        "config_sha256": _sha((root / "portfolio_strategies.json").read_bytes()),
        "allocations": [{"candidate_id": r["candidate_id"], "style": r["style"], "allocation": r["allocation"]} for r in selected],
        "policy": policy.as_dict(),
    }
    (output / "preregistration.json").write_text(json.dumps(preregistration, ensure_ascii=False, indent=2) + "\n")
    report = _base_report(root, manifest, "static-continue")
    report.update({"preregistration": preregistration, "coverage": coverage, "cost_model": config["cost_model"], "search_performed": False, "new_batch_replays": len(selected) * len(multipliers), "new_scalar_replays": len(selected) * len(multipliers), "scenarios": []})
    for pressure in multipliers:
        calculated = batch.replay_batch(inputs, [r["allocation"] for r in selected], policy, pressure=pressure)
        summaries = batch.batch_summaries(inputs, calculated)
        comparisons, outputs = [], []
        for i, row in enumerate(selected):
            ref = scalar._run_static_replay(
                prepared=prepared, allocation=row["allocation"], policy=policy,
                start=inputs.dates[0], end=inputs.dates[-1], initial_capital=1e6,
                initial_build_at_start=True, decision_nav_budget=True,
                cost_pressure=pressure > 0, pressure_multiplier=pressure,
            )
            scalar_dates = [r["trade_date"] for r in ref["equity_curve"]]
            if scalar_dates != [d.isoformat() for d in inputs.dates]:
                raise ValueError("cost study scalar and batch dates differ")
            nav_error = float(np.max(np.abs(calculated["navs"][i] - [r["nav"] for r in ref["equity_curve"]])))
            delta, failures = _deltas(ref["summary"], {k: v for k, v in summaries[i].items() if k in ref["summary"]})
            zero_reference = row["summary"]
            if preregistration["zero_pressure_reference"] == "scalar_replay_on_same_snapshot":
                zero_reference = {k: v for k, v in ref["summary"].items() if k in summaries[i]}
            zero_failures = _deltas(summaries[i], zero_reference)[1] if pressure == 0 else []
            comparisons.append({"style": row["style"], "candidate_id": row["candidate_id"], "allocation": row["allocation"], "nav_max_error_cny": nav_error, "metric_deltas": delta, "metric_failures": failures, "zero_pressure_reference_failures": zero_failures, "batch_summary": summaries[i], "scalar_summary": ref["summary"], "passed": math.isfinite(nav_error) and nav_error <= NAV_TOLERANCE and not failures and not zero_failures})
            outputs.append({"candidate_id": row["candidate_id"], "batch_nav": calculated["navs"][i].tolist(), "scalar": ref})
        raw = gzip.compress(json.dumps(outputs, allow_nan=False).encode(), mtime=0)
        path = output / f"pressure-{pressure}-outputs.json.gz"
        path.write_bytes(raw)
        report["scenarios"].append({"pressure_multiplier": pressure, "comparisons": comparisons, "output_file": str(path.resolve()), "output_sha256": _sha(raw)})
    report["status"] = "passed" if all(row["passed"] for scenario in report["scenarios"] for row in scenario["comparisons"]) else "failed"
    zero = next((s for s in report["scenarios"] if s["pressure_multiplier"] == 0), None)
    report["cost_effects"] = []
    for scenario in report["scenarios"]:
        base = next((r for r in scenario["comparisons"] if r["style"] == "formal_baseline"), None)
        scenario["relative_to_formal_baseline"] = [{"style": r["style"], "annualized_return_delta": r["batch_summary"]["annualized_return"] - base["batch_summary"]["annualized_return"], "max_drawdown_delta": r["batch_summary"]["max_drawdown"] - base["batch_summary"]["max_drawdown"]} for r in scenario["comparisons"]] if base else []
        if zero and scenario["pressure_multiplier"] != 0:
            for reference_row, row in zip(zero["comparisons"], scenario["comparisons"], strict=True):
                report["cost_effects"].append({"style": row["style"], "pressure_multiplier": scenario["pressure_multiplier"], "transaction_cost_change_cny": row["batch_summary"]["total_transaction_cost"] - reference_row["batch_summary"]["total_transaction_cost"], "annualized_return_change": row["batch_summary"]["annualized_return"] - reference_row["batch_summary"]["annualized_return"]})
    report["conclusion"] = "Fresh fixed-allocation cost scenarios completed; engine consistency is assessed separately from investment merit. No allocation selection or promotion."
    return report
