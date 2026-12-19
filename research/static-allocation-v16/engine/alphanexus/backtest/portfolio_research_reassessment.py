"""Independent, frozen V16 reassessment; never overwrites the original study."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import numpy as np

from alphanexus.backtest.portfolio_research import (
    _load_input_snapshot,
    _write_input_snapshot,
    load_canonical_portfolio_inputs,
)
from alphanexus.backtest.portfolio_research_audit import (
    _pbo_from_block_scores,
    _review_payload,
    semantic_input_hash,
)
from alphanexus.backtest.portfolio_strategy import prepare_portfolio_market_inputs
from alphanexus.backtest.static_allocation_batch import BatchInputs, batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import allocation_from_cells, fingerprint
from alphanexus.backtest.static_allocation_research import RebalancePolicy
from alphanexus.backtest.static_allocation_v9 import replay_record, scalar_parity
from alphanexus.backtest.static_allocation_v14 import monthly_3_30_policy
from alphanexus.backtest.static_allocation_v16 import V16_PROTOCOL, candidate_tier_v16, enrich_review_v16
from alphanexus.config import PORTFOLIO_STRATEGIES_CONFIG_PATH, load_json_config


def write_json(path, payload):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str, allow_nan=False) + "\n")
    temporary.replace(path)


def reassessment_context(config):
    """Bind resumes to the actual configuration and numerical implementation."""
    root = Path(__file__).parent
    paths = sorted(set(root.glob("static_allocation*.py")) | {
        root / "portfolio_strategy.py", root / "portfolio_research.py",
        root / "portfolio_research_audit.py", root / "portfolio_research_reassessment.py",
        root / "portfolio_research_temporal.py",
    })
    return {
        "config_sha256": fingerprint(config),
        "protocol_sha256": fingerprint(V16_PROTOCOL),
        "implementation_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
    }


def prepared_batch(raw, config, start, end):
    strategy = config["strategies"]["core_cny_multi_asset"]
    # The existing preparer requires every physical ETF to exist, including
    # later proxy handovers. Prepare the timeline, then remove all numeric
    # observations after the cutoff before constructing the replay arrays.
    prepared = prepare_portfolio_market_inputs(
        strategy=strategy,
        config=config,
        bars=raw["bars"],
        calendars=raw["calendars"],
        macro_frame=raw["macro"],
        use_historical_proxies=True,
    )
    prepared["valuation_dates"] = [
        d for d in prepared["valuation_dates"] if date.fromisoformat(start) <= d <= date.fromisoformat(end)
    ]
    for key in ("close_prices", "open_prices", "rate_curves"):
        prepared[key] = {
            symbol: {d: value for d, value in curve.items() if d <= date.fromisoformat(end)}
            for symbol, curve in prepared[key].items()
        }
    prepared["fx_curve"] = {d: v for d, v in prepared["fx_curve"].items() if d <= date.fromisoformat(end)}
    if len(prepared["valuation_dates"]) < 2:
        raise ValueError("复审窗口没有足够估值日")
    return BatchInputs(prepared)


def controlled_variants(primary):
    variants = []
    dividend = primary["O8"] + primary["O9"]
    us_remaining = primary["O4"] + primary["O6"]
    if dividend <= 0 or us_remaining <= 0:
        raise ValueError("受控变体缺少可保留的原组内比例")
    for a500 in (0.0, 0.1, 0.2, 0.3, 0.4):
        cells = dict(primary)
        cells.update(O8=(1 - a500) * primary["O8"] / dividend,
                     O9=(1 - a500) * primary["O9"] / dividend, O10=a500)
        variants.append((f"A500_{a500:.0%}", cells))
    # Change only VOO; preserve the original QQQ/BRK ratio.
    for voo in (0.2, 0.4, 0.6, 0.8):
        cells = dict(primary)
        cells.update(O2=voo, O4=(1 - voo) * primary["O4"] / us_remaining,
                     O6=(1 - voo) * primary["O6"] / us_remaining)
        variants.append((f"VOO_{voo:.0%}", cells))
    return variants


def paired_uncertainty(navs, *, draws=2000, seed=20261003, elapsed_days):
    """Same time blocks for every portfolio; conditional on selected weights."""
    logs = np.diff(np.log(navs), axis=1)
    n = logs.shape[1]
    out = {}
    for length in (20, 60, 120):
        rng = np.random.default_rng(seed)
        samples = np.empty((draws, len(navs), 2))
        for i in range(draws):
            ix = ((rng.integers(0, n, size=(n + length - 1) // length)[:, None] + np.arange(length)) % n).ravel()[:n]
            path = np.column_stack([np.zeros(len(navs)), np.cumsum(logs[:, ix], axis=1)])
            annual = np.expm1(path[:, -1] * 365 / elapsed_days)
            dd = np.expm1(path - np.maximum.accumulate(path, axis=1)).min(axis=1)
            samples[i, :, 0] = annual - annual[0]
            samples[i, :, 1] = dd - dd[0]
        out[str(length)] = {
            "annual_return_delta_interval_95": np.quantile(samples[:, :, 0], [0.025, 0.975], axis=0).T.tolist(),
            "max_drawdown_delta_interval_95": np.quantile(samples[:, :, 1], [0.025, 0.975], axis=0).T.tolist(),
        }
    return {"draws": draws, "seed": seed, "selection_adjusted": False, "future_probability": False, "blocks": out}


def run_reassessment(source: Path, output: Path, db_path: Path):
    output.mkdir(parents=True, exist_ok=True)
    config = load_json_config(PORTFOLIO_STRATEGIES_CONFIG_PATH)
    result = json.loads((source / "result.json").read_text())
    primary = next(r for r in result["representatives"] if r["style"] == "全局均衡型")
    variants = controlled_variants(primary["parameters"])
    if variants[0][1] != primary["parameters"]:
        raise ValueError("A500零比例档必须精确复现原首选")
    candidates = (
        [("正式基准", result["baseline"]["parameters"])]
        + [(r["style"], r["parameters"]) for r in result["representatives"]]
        + variants[1:]
    )
    contract = {
        "schema": "static-allocation-reassessment-v2",
        "context": reassessment_context(config),
        "source_input_sha256": hashlib.sha256((source / "input-snapshot.json.gz").read_bytes()).hexdigest(),
        "source_sha256": hashlib.sha256((source / "result.json").read_bytes()).hexdigest(),
        "start": "2019-12-20",
        "cutoff": "2026-09-04",
        "extension_end": "2026-09-30",
        "candidates": candidates,
        "policy": monthly_3_30_policy(0.8).as_dict(),
        "bootstrap": {"draws": 2000, "seed": 20261003, "blocks": [20, 60, 120]},
        "new_recommendation_permitted": False,
        "purpose": "reproduce_and_diagnose_not_replace_thorough_search",
    }
    contract_path = output / "contract.json"
    if contract_path.exists() and json.loads(contract_path.read_text()) != json.loads(json.dumps(contract)):
        raise ValueError("复审合同变化，必须新建输出目录")
    write_json(contract_path, contract)
    current_path = output / "current-input.json.gz"
    if current_path.exists():
        current = _load_input_snapshot(current_path, expected_spec_hash=fingerprint(contract))
    else:
        current = load_canonical_portfolio_inputs(
            db_path=db_path, config=config, strategy=config["strategies"]["core_cny_multi_asset"], require_scores=False
        )
        _write_input_snapshot(current_path, spec_hash=fingerprint(contract), inputs=current)
    frozen = _load_input_snapshot(source / "input-snapshot.json.gz", expected_spec_hash=None)
    evidence = {
        "contract_sha256": fingerprint(contract),
        "source_result_sha256": contract["source_sha256"],
        "current_revision": current["market_data_revision_id"],
        "semantic_equal": semantic_input_hash(current, end_date=contract["cutoff"])
        == semantic_input_hash(frozen, end_date=contract["cutoff"]),
        "candidates": [{"label": n, "parameters": c, "allocation": allocation_from_cells(c)} for n, c in candidates],
        "runs": {},
    }
    scores = np.load(source / "audit-pbo-block-scores.npz")["scores"]
    evidence["corrected_pilot_pbo"] = _pbo_from_block_scores(scores)
    policy = monthly_3_30_policy(0.8)
    allocations = [allocation_from_cells(c) for _, c in candidates]
    for name, raw in [("frozen", frozen), ("current", current)]:
        print(f"{name}: replay and scalar parity", flush=True)
        batch = prepared_batch(raw, config, contract["start"], contract["cutoff"])
        replay = replay_batch(batch, allocations, policy)
        summaries = batch_summaries(batch, replay)
        np.savez_compressed(
            output / f"{name}-curves.npz", dates=np.array([str(d) for d in batch.dates]), navs=replay["navs"]
        )
        run = {
            "start": str(batch.dates[0]),
            "end": str(batch.dates[-1]),
            "days": len(batch.dates),
            "summaries": summaries,
            "scalar_parity": scalar_parity(batch, allocations, policies=[policy]),
            "full_reviews": [],
        }
        evidence["runs"][name] = run
        if name == "current":
            run["uncertainty"] = paired_uncertainty(
                replay["navs"], elapsed_days=(batch.dates[-1] - batch.dates[0]).days
            )
            run["buy_and_hold"] = batch_summaries(
                batch, replay_batch(batch, allocations, RebalancePolicy("buy_and_hold", "不主动再平衡", "buy_and_hold"))
            )
            base = replay_record(batch, candidates[0][1], policy)[0]
            for label, cells in candidates[1:]:
                cache = output / ("review-" + fingerprint(cells)[:16] + ".json")
                cache_context = fingerprint({"contract": contract, "parameters": cells,
                    "input": semantic_input_hash(current, end_date=contract["cutoff"])})
                if cache.exists():
                    payload = json.loads(cache.read_text())
                    if payload.get("context_sha256") != cache_context:
                        raise ValueError("复核缓存与合同或冻结输入不一致")
                    review = payload["review"]
                else:
                    print(f"full review: {label}", flush=True)
                    review = _review_payload(
                        batch,
                        cells,
                        base,
                        candidates[0][1],
                        policy=policy,
                        core_weight=0.8,
                        fixed_satellite_gold_weight=0,
                        protocol=V16_PROTOCOL,
                        classifier=candidate_tier_v16,
                        review_enricher=enrich_review_v16,
                    )
                    write_json(cache, {"context_sha256": cache_context, "review": review})
                run["full_reviews"].append({"label": label, **review})
                write_json(output / "evidence.json", evidence)
        write_json(output / "evidence.json", evidence)
    # A continuous replay preserves holdings at the frozen cutoff; do not reset
    # the portfolio at the first new observation and call it a forward test.
    print("post-freeze observation", flush=True)
    batch = prepared_batch(current, config, contract["start"], contract["extension_end"])
    navs = replay_batch(batch, allocations, policy)["navs"]
    cut = max(i for i, d in enumerate(batch.dates) if str(d) <= contract["cutoff"])
    segment = navs[:, cut:]
    evidence["post_freeze"] = {
        "start": str(batch.dates[cut]),
        "end": str(batch.dates[-1]),
        "days": len(batch.dates) - cut - 1,
        "cumulative_returns": (segment[:, -1] / segment[:, 0] - 1).tolist(),
        "max_drawdowns": (segment / np.maximum.accumulate(segment, axis=1) - 1).min(axis=1).tolist(),
        "independent_prospective_proof": False,
        "reason": "当前修订行情重放；短期观察，非当时持仓原始留痕",
    }
    evidence["status"] = "diagnostics_complete_no_new_recommendation"
    write_json(output / "evidence.json", evidence)
    return {"evidence": str(output / "evidence.json"), "status": evidence["status"]}
