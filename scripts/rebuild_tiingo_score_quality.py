"""Rebuild the deployed US models' frozen v8 quality cohorts using Tiingo EOD.

Generate the candidate from a frozen package. --verify replays its evidence.
--stage-binding ROOT installs a verified candidate under an isolated root so
tracking publication can check it before its new database archive exists.
After publication, --database checks the actual archive read-only. --bind
additionally installs that database-verified pointer under the project root.
"""

import argparse
import gzip
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant import brkb_calibrated_model as brk
from investment_assistant import monthly_sampling, qqqm_calibrated_model as qqqm
from investment_assistant import score_basic_quality, score_distribution, score_meaning_v2
from investment_assistant import score_meaning_v7 as quality
from investment_assistant import score_order, score_phase_coverage, tiingo_prices
from investment_assistant import tiingo_score_distribution as shape_review
from investment_assistant.artifact_store import copy_file, sha, write_json
from investment_assistant.pipeline import digest
from investment_assistant.r006_model import _aligned
from investment_assistant.tiingo_account_history import series

ARTIFACTS = ROOT / "data/local-artifacts"
CLOCKS = {"QQQM": ("native", "rate_extra1"), "BRK-B": ("original_disclosure", "financial_extra10")}
PHASES = ("month_end", "day5", "day10", "day15")
COHORT_DIGEST = {
    "QQQM": "ff32fb8e260e132d2fc5d7e444f21a9a96ee5fb90ff3c265fca3d14287550117",
    "BRK-B": "808121ef509520519552e4c6872b89120e03f4f6ab473a37307a36a4fef401bd",
}
PROFILE = {"QQQM": "QQQ", "BRK-B": "BRK-B"}


def require(condition, error):
    if not condition:
        raise ValueError(error)


def ref(path):
    return dict(path=path.relative_to(ROOT).as_posix(), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def encode(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def save(path, payload, verify):
    data = payload if isinstance(payload, bytes) else encode(payload)
    if path.exists() or verify:
        require(path.read_bytes() == data, f"frozen content differs: {path}")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as out:
            out.write(data)
    return ref(path)


def frozen_design(symbol, path, verify):
    if path.exists() or verify:
        require(ref(path)["sha256"] == COHORT_DIGEST[symbol], "registered sampling contract differs")
        return json.loads(path.read_bytes())
    # Read ONLY the originally registered dates, roles, clocks, support and
    # mapping definitions. Historical prices, scores and verdicts are excluded.
    plan = json.loads((ARTIFACTS / "score-check-completion-20261028/plan.json").read_bytes())
    cases = []
    for item in plan["cases"][symbol]:
        source = ROOT / item["path"]
        require(ref(source) == item, "unverified frozen cohort plan")
        d = json.loads(source.read_bytes())["definition"]
        cases.append(dict(definition=d, original_plan_sha256=item["sha256"]))
    design = dict(asset=symbol, primary_clock=CLOCKS[symbol][0], cases=cases)
    require(hashlib.sha256(encode(design)).hexdigest() == COHORT_DIGEST[symbol], "original cohort design changed")
    save(path, design, False)
    return design


def score_path(symbol, clock, bars, nonprice):
    dates = pd.DatetimeIndex([r["date"] for r in bars])
    if symbol == "QQQM":
        rate = series(nonprice["DGS2"])
        if clock == "rate_extra1":
            # The original stress clock postpones publication by one US
            # session. The production model still applies its usual lag/carry.
            indices = dates.searchsorted(rate.index, side="right")
            inside = indices + 1 < len(dates)
            rate = pd.Series(rate.to_numpy()[inside], index=dates[indices[inside]])
            rate = rate[~rate.index.duplicated(keep="last")]
        inputs = dict(adj_close=pd.Series([r["adj_close"] for r in bars], index=dates), DGS2=rate)
        before = qqqm.base.map_inputs(inputs, dates).score
        after = qqqm.map_inputs(inputs, dates).score
    else:
        financials = nonprice["financials"]
        if clock == "financial_extra10":
            reports = []
            for report in financials["reports"]:
                i = dates.searchsorted(pd.Timestamp(report["effective_date"])) + 10
                if i < len(dates):
                    reports.append(dict(report, effective_date=dates[i].date().isoformat()))
            financials = dict(financials, reports=reports)
        snapshot = dict(prices=bars, series=dict(financials=financials))
        raw = brk.aligned_financials(snapshot).yield_value
        # FIXED is the registered predecessor: mean/IQR tanh fitted before
        # 2013-05. Its fixed center and scale are shared by the deployed blend.
        raw.index = dates
        before = pd.Series(np.nan, index=dates)
        valid = raw.notna()
        before.loc[valid] = score_meaning_v2.map_scores(raw[valid], brk.calibration()["parameters"])
        after = brk.raw_scores(brk.frames(snapshot))
    return pd.DataFrame(dict(score=after, value=before), index=dates)


def checked_shape(symbol, role, daily, inputs, shape, evidence, folder, verify):
    curve = daily.set_index("date").score
    facts = shape_review.diagnostic_facts(symbol, curve, inputs, shape)
    fact_ref = save(folder / "distribution-drivers.json", facts, verify)
    investigation = shape_review.investigate(symbol, role, facts, shape, [evidence, fact_ref])
    require(all(f["status"] == "explained" for f in investigation["findings"].values()),
            f"distribution anomaly requires an input-bound review: {symbol}/{role}")
    return investigation, fact_ref


def labels(bars, nonprice, definition, phase, dates):
    grid = pd.DatetimeIndex([r["date"] for r in bars])
    cash = _aligned(series(nonprice["historical_cash"]), grid)
    elapsed = np.r_[0, np.diff(grid.values.astype("datetime64[D]")).astype(int)]
    factors = 1 + cash.to_numpy() / 100 * elapsed / 365
    plan = dict(market="US", monthly_sampling=dict(
        kind="trading_day_ordinal", ordinal="last" if phase == "month_end" else int(phase[3:]),
        signal_months=[dates[0][:7], dates[-1][:7]], contract=str(monthly_sampling.CALENDAR_CONTRACT)))
    arrays = dict(dates=grid.strftime("%Y-%m-%d").to_numpy(), opens=np.array([r["adj_open"] for r in bars]),
                  closes=np.array([r["adj_close"] for r in bars]), cash_daily_factor=factors)
    frame = monthly_sampling.holding_labels(arrays, 12, plan)
    frame["simple_excess"] = np.expm1(frame.log_return) - np.expm1(frame.log_return - frame.log_excess)
    require(frame.signal_date.tolist() == dates, "original mature native cohort differs")
    score_phase_coverage.validate(definition, frame, phase)
    return frame[["signal_date", "entry_date", "exit_date", "horizon", "log_return", "log_excess",
                  "simple_excess", "drawdown"]]


def archive_rows_match(archive, plan):
    original = plan["evidence"]["rows"]
    if archive["rows"] == original:
        return True
    if plan["symbol"] != "QQQM":
        return False
    params = qqqm.algorithm_definition()
    expected = params["mapping"]["prediction"]["target"]
    return (plan["meta"]["model_version"] == qqqm.VERSION
            and plan["meta"]["model_definition_id"] == digest(params)
            and archive["source"].get("prediction_target") == expected
            and archive["rows"] == [dict(row, return_prediction=row["prediction"]) for row in original])


def validate_database(database, symbol, plan, provenance):
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        conn.execute("BEGIN")
        version_id, raw = conn.execute(
            "SELECT id,payload FROM tracking_versions WHERE json_extract(payload,'$.symbol')=? "
            "ORDER BY rowid DESC LIMIT 1", (symbol,)).fetchone()
        metadata = json.loads(raw)
        require(version_id == plan["version"] and metadata["rebuild_proof"] == digest(plan),
                "active tracking version differs from frozen package")
        row = conn.execute("SELECT id,payload FROM score_effect_archives WHERE tracking_id=?", (version_id,)).fetchone()
        archive = json.loads(row[1])
        require(row[0] == digest(archive) and all(archive["source"][k] == v for k, v in provenance.items())
                and archive_rows_match(archive, plan), "live effects differ from frozen input")
        history = conn.execute("SELECT id,payload FROM score_history_archives WHERE json_extract(payload,'$.seed_identity')=?",
                               (metadata["seed_identity"],)).fetchone()
        points = json.loads(history[1])
        require(history[0] == digest(points) and points["points"] == plan["evidence"]["points"],
                "live history differs from frozen daily input")


def install_binding(project, binding, report):
    """Copy immutable read-side evidence first, then publish one atomic pointer."""
    project = project.resolve()
    if project != ROOT:
        items = [binding["report"], report["cohort_contract"], report["current_daily"],
                 report["current_distribution"], report["current_distribution_drivers"]]
        for case in report["cases"]:
            items.extend([case["report"], *case["source"].values()])
        for path, fingerprint in {(item["path"], item["sha256"]) for item in items}:
            destination = project / path
            require(destination.resolve().is_relative_to(project), "staged evidence escapes target root")
            if not destination.exists():
                copy_file(ROOT / path, destination)
            require(sha(destination) == fingerprint, "staged evidence differs from bound content")
    from investment_assistant.score_check_display import _verify_evidence
    _verify_evidence(report, project)
    pointer = project / "research/assets" / PROFILE[binding["asset"]] / "score-check-display-tiingo.json"
    require(pointer.resolve().is_relative_to(project), "staged binding escapes target root")
    write_json(pointer, binding)


def run(symbol, verify, bind, database, *, package=None, output_root=None, stage_binding=None):
    package = (package or ARTIFACTS / "tiingo-full-20261127/accounts" / (symbol + ".json.gz")).resolve()
    folder = ((output_root or ARTIFACTS / "tiingo-score-quality-v8-20261127-r3") / symbol).resolve()
    require(package.is_relative_to(ROOT) and folder.is_relative_to(ROOT),
            "portable evidence and its inputs must be inside the project")
    if stage_binding:
        require(verify and not bind and stage_binding.resolve() != ROOT, "isolated staged verification required")
    plan = json.loads(gzip.decompress(package.read_bytes()))
    snapshot, nonprice, meta = plan["snapshot"], plan["nonprice"], plan["meta"]
    source = dict(price_source=snapshot["source"], prices_sha256=tiingo_prices.verify(snapshot),
                  market_input_id=digest(snapshot), nonprice_input_id=digest(nonprice))
    require(plan["symbol"] == symbol and source["price_source"] == "tiingo", "incorrect price identity")
    model = qqqm.algorithm_definition() if symbol == "QQQM" else brk.definition()
    require(meta["model_definition_id"] == digest(model), "deployed mapping differs from archived version")
    if database:
        validate_database(database, symbol, plan, source)
    contract = folder / "cohort-contract.json"
    design = frozen_design(symbol, contract, verify)
    defs = {(d["clock"], d.get("sampling_phase", "month_end")): d for d in [c["definition"] for c in design["cases"]]}
    require(len(design["cases"]) == 8 and set(defs) == {(c,p) for c in CLOCKS[symbol] for p in PHASES}
            and design["primary_clock"] == CLOCKS[symbol][0], "incomplete declared clocks or phases")
    reports, package_ref = [], ref(package)
    points = pd.DataFrame(plan["evidence"]["points"]).set_index("date").score
    material = {"QQQM": ["qqqm_rd_model", "qqqm_calibrated_model", "fixed_score_warp"],
                "BRK-B": ["brkb_x_model", "brkb_calibrated_model", "fixed_score_shape"]}[symbol]
    code = {name: ref(ROOT / "src/investment_assistant" / (name + ".py")) for name in
            [*material, "monthly_sampling", "long_horizon_research", "r006_model", "tiingo_prices", "score_phase_coverage", "tiingo_score_distribution"]}
    code["reviewed_shapes"] = ref(shape_review.REVIEWED)
    code["generator"] = ref(Path(__file__).resolve())
    if symbol == "BRK-B":
        code["pre_evaluation_model_parameters"] = ref(brk.BUNDLE / "calibration.json")
    for clock in CLOCKS[symbol]:
        d0 = defs[clock, "month_end"]
        cutoff = d0["evaluation_cutoff"]
        require(cutoff <= meta["boundary"], "mature cohort exceeds the original history vintage")
        bars = [r for r in snapshot["rows"] if r["date"] <= cutoff]
        path = score_path(symbol, clock, bars, nonprice["historical_model"])
        path.index = path.index.strftime("%Y-%m-%d")
        path = path.loc[d0["daily_start"]:d0["daily_end"]]
        require(np.isfinite(path.to_numpy()).all(), "missing full-period original scores")
        daily = path.score.rename_axis("date").reset_index()
        reference = path.value.rename_axis("date").reset_index()
        # Recalculate the prefix without any later quotes or releases.
        prefix = path.index[len(path)//2]
        truncated = score_path(symbol, clock, [r for r in bars if r["date"] <= prefix],
                               nonprice["historical_model"]).loc[:prefix]
        np.testing.assert_array_equal(truncated.iloc[-len(path.loc[:prefix]):].values, path.loc[:prefix].values)
        if clock == design["primary_clock"]:
            np.testing.assert_array_equal(path.score.to_numpy(), points.loc[path.index].to_numpy())
        daily_ref = save(folder / clock / "daily.csv", daily.to_csv(index=False).encode(), verify)
        rank_ref = save(folder / clock / "rank-reference.csv", reference.to_csv(index=False).encode(), verify)
        dist = score_distribution.review(daily, market="US", start=d0["daily_start"], end=d0["daily_end"],
                                         rules=score_distribution.active_policy())
        factors = shape_review.drivers(symbol, clock, bars, nonprice["historical_model"])
        shape_investigation, driver_ref = checked_shape(symbol, clock, daily, factors, dist, daily_ref, folder/clock, verify)
        for phase in PHASES:
            d = quality.adopt(defs[clock, phase])
            require(d["model_definition_id"] == meta["model_definition_id"] and d["evaluation_cutoff"] == cutoff
                    and d["daily_start"] == d0["daily_start"] and d["daily_end"] == d0["daily_end"]
                    and d["reference"]["cutoff"] < d["daily_start"], "wrong model or evidence dates")
            rows = labels(bars, nonprice, d, phase, d["evaluation_signal_dates"])
            rows["score"] = path.score.loc[rows.signal_date].to_numpy()
            if (clock, phase) == (design["primary_clock"], "month_end"):
                archived = pd.DataFrame(plan["evidence"]["rows"]).set_index("signal_date")
                require(archived.index.tolist() == rows.signal_date.tolist(), "active monthly cohort mismatch")
                for key in ["score", "log_return", "log_excess", "drawdown"]:
                    np.testing.assert_allclose(rows[key], archived[key], atol=2e-14, rtol=0)
            proof = score_order.review(reference, daily, rows, numeric_policy=quality.policy()["numeric_order"])
            require(proof["status"] == "passed", "strict full-period mapping order/return groups differ")
            d["distribution_investigation"] = shape_investigation
            result = quality.review_observations(d, rows, daily, reference)
            result.update(order_review=proof, fixed_model_sha256=digest(model), prefix_checked_through=prefix)
            row_ref = save(folder / clock / (phase + "-outcomes.csv"), rows.to_csv(index=False).encode(), verify)
            report_ref = save(folder / clock / (phase + "-review.json"), result, verify)
            reports.append(dict(clock=clock, phase=phase, quality_checks=result["quality_checks"], report=report_ref,
                                source=dict(daily=daily_ref, outcomes=row_ref, rank_reference=rank_ref,
                                            tiingo_package=package_ref, distribution_drivers=driver_ref,
                                            shape_attestation=code["reviewed_shapes"]),
                                analysis_model_definition_id=d["model_definition_id"]))
            print(symbol, clock, phase, {k:v["status"] for k,v in result["quality_checks"].items()}, flush=True)
    current = points.reset_index()
    dist = score_distribution.review(current, market="US", start=points.index[0], end=points.index[-1],
                                     rules=score_distribution.active_policy())
    current_ref = save(folder / "current-daily.csv", current.to_csv(index=False).encode(), verify)
    main_clock = design["primary_clock"]
    history = shape_review.drivers(symbol, main_clock, snapshot["rows"], nonprice["historical_model"])
    recent = shape_review.drivers(symbol, main_clock, snapshot["rows"], nonprice["post_release_model"])
    factors = pd.concat([history.loc[:meta["boundary"]], recent.loc[recent.index > meta["boundary"]]])
    dist["investigation"], current_drivers = checked_shape(
        symbol, "current", current, factors, dist, current_ref, folder, verify)
    dist_ref = save(folder / "current-distribution.json", dist, verify)
    checks = score_basic_quality.aggregate(reports, primary_clock=design["primary_clock"])
    report = dict(standard_id=quality.QUALITY, acceptance_revision=quality.policy()["revision"], asset=symbol,
                  model_version=meta["model_version"], model_definition_id=meta["model_definition_id"],
                  price_provenance=source, cohort_contract=ref(contract), frozen_model_and_code=code,
                  quality_checks=checks, primary_clock=design["primary_clock"], cases=reports,
                  check_completion="complete", current_distribution=dist_ref, current_daily=current_ref,
                  current_distribution_drivers=current_drivers,
                  independent_evidence="unverified", historical_pit="unverified", new_fits=0,
                  scope="Tiingo 自身行情重算。沿用原登记的两个时钟、四种取样日和当时已冻结的模型参数。历史可见性与独立前瞻成绩待验证。",
                  implementation=quality.implementation_bindings())
    report_ref = save(folder / "quality-review.json", report, verify)
    binding = {k:report[k] for k in ("asset", "model_version", "model_definition_id")}
    save(folder / "score-check-display-tiingo.json", dict(binding, report=report_ref), verify)
    if bind or stage_binding:
        install_binding(stage_binding or ROOT, dict(binding, report=report_ref), report)
    print(symbol, report_ref, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", choices=CLOCKS, required=True)
    parser.add_argument("--database", type=Path, help="Read-only comparison with the actual active archive")
    parser.add_argument("--package", type=Path, help="Prepared Tiingo tracking package inside the project")
    parser.add_argument("--output-root", type=Path, help="Versioned directory for the frozen report and input artifacts")
    parser.add_argument("--stage-binding", type=Path, help="Root of the isolated project for a pre-publication binding")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--bind", action="store_true")
    args = parser.parse_args()
    if args.bind and (not args.verify or not args.database):
        parser.error("binding requires --verify and --database")
    if args.stage_binding and (not args.verify or args.bind):
        parser.error("--stage-binding requires --verify and an isolated root")
    run(args.symbol, args.verify, args.bind, args.database, package=args.package,
        output_root=args.output_root, stage_binding=args.stage_binding)
