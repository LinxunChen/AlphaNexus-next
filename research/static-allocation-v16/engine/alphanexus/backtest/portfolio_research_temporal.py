"""Predeclared coarse-grid temporal falsification, not a new thorough winner."""

from __future__ import annotations

import hashlib
import itertools
import json
from typing import TYPE_CHECKING

from alphanexus.backtest.portfolio_research import _load_input_snapshot
from alphanexus.backtest.portfolio_research_audit import _review_payload
from alphanexus.backtest.portfolio_research_reassessment import prepared_batch, reassessment_context, write_json
from alphanexus.backtest.static_allocation_batch import batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import allocation_from_cells, fingerprint
from alphanexus.backtest.static_allocation_v9 import array_window_metrics, replay_record, risk_checks, window_specs
from alphanexus.backtest.static_allocation_v14 import monthly_3_30_policy
from alphanexus.backtest.static_allocation_v16 import (
    V16_PROTOCOL,
    _balanced_eligible,
    candidate_tier_v16,
    enrich_review_v16,
    enrich_screening_v16,
    prepare_refinement_v16,
)
from alphanexus.config import PORTFOLIO_STRATEGIES_CONFIG_PATH, load_json_config

if TYPE_CHECKING:
    from pathlib import Path


def temporal_grid():
    mixes = [
        (1, 0, 0),
        (0, 1, 0),
        (0, 0, 1),
        (0.5, 0.5, 0),
        (0.5, 0, 0.5),
        (0, 0.5, 0.5),
        (0.5, 0.25, 0.25),
        (0.25, 0.5, 0.25),
        (0.25, 0.25, 0.5),
    ]
    rows = {}
    for eq, gold, us, usd, um, cm in itertools.product(
        (0.3, 0.4, 0.5), (0, 0.06, 0.12), (0.4, 0.6, 0.8), (0, 0.15, 0.3), mixes, mixes
    ):
        cash = round(1 - eq - gold, 2)
        if cash < 0.3 or eq * us + cash * usd > 0.6 + 1e-12:
            continue
        cells = dict(
            B50=eq,
            B52=cash,
            B54=gold,
            C50=us,
            D50=1 - us,
            C52=1 - usd,
            D52=usd,
            O2=um[0],
            O4=um[1],
            O6=um[2],
            O8=cm[0],
            O9=cm[1],
            O10=cm[2],
        )
        rows[fingerprint(allocation_from_cells(cells))] = cells
    return list(rows.values())


def run_temporal(source: Path, review: Path):
    output = review / "temporal"
    output.mkdir(exist_ok=True)
    cells = temporal_grid()
    config = load_json_config(PORTFOLIO_STRATEGIES_CONFIG_PATH)
    contract = {
        "schema": "coarse-temporal-falsification-v2",
        "context": reassessment_context(config),
        "source_result_sha256": hashlib.sha256((source / "result.json").read_bytes()).hexdigest(),
        "input_sha256": hashlib.sha256((review / "current-input.json.gz").read_bytes()).hexdigest(),
        "train_end_years": [2022, 2023, 2024],
        "test_next_calendar_year": True,
        "grid": cells,
        "full_review_limit": 12,
        "no_passing_candidate": "retain_formal_baseline",
        "independent_oos": False,
        "full_v16_search_reproduced": False,
        "selection": "V16 training-only six-metric and complete checks",
    }
    target = output / "contract.json"
    if target.exists() and json.loads(target.read_text()) != contract:
        raise ValueError("时序合同已变化")
    write_json(target, contract)
    raw = _load_input_snapshot(review / "current-input.json.gz", expected_spec_hash=None)
    old = json.loads((source / "result.json").read_text())
    baseline_cells = old["baseline"]["parameters"]
    policy = monthly_3_30_policy(0.8)
    evidence = {
        "contract_sha256": fingerprint(contract),
        "grid_count": len(cells),
        "folds": [],
        "diagnostic_only": True,
    }
    for year in contract["train_end_years"]:
        print(f"temporal training through {year}: {len(cells)}", flush=True)
        batch = prepared_batch(raw, config, "2019-12-20", f"{year}-12-31")
        baseline, br = replay_record(batch, baseline_cells, policy)
        specs = window_specs(batch)
        all_rows = []
        for first in range(0, len(cells), 512):
            selected = cells[first : first + 512]
            replay = replay_batch(batch, [allocation_from_cells(c) for c in selected], policy)
            summaries = batch_summaries(batch, replay)
            windows = array_window_metrics(batch, replay["navs"], specs)
            rows = []
            for i, c in enumerate(selected):
                w = {k: {m: float(a[i]) for m, a in v.items()} for k, v in windows.items()}
                rows.append(
                    {
                        "candidate_id": fingerprint(c),
                        "parameters": c,
                        "allocation": allocation_from_cells(c),
                        "summary": summaries[i],
                        "risk_review": risk_checks(summaries[i], w, baseline["summary"], baseline["windows"], specs),
                    }
                )
            enrich_screening_v16(
                records=rows,
                replay=replay,
                inputs=batch,
                baseline=baseline,
                baseline_nav=br["navs"][0],
                policy=policy,
                protocol=V16_PROTOCOL,
            )
            all_rows.extend(r for r in rows if _balanced_eligible(r, protocol=V16_PROTOCOL))
        ranked = prepare_refinement_v16(all_rows, baseline=baseline, protocol=V16_PROTOCOL)
        ranked.sort(
            key=lambda r: (
                r["robust_selection"]["maximum_regret"],
                r["robust_selection"]["mean_regret"],
                r["summary"]["turnover_subsequent"],
                r["parameters"]["D52"],
                r["candidate_id"],
            )
        )
        choice = baseline_cells
        checked = []
        for row in ranked[:12]:
            item = _review_payload(
                batch,
                row["parameters"],
                baseline,
                baseline_cells,
                policy=policy,
                core_weight=0.8,
                fixed_satellite_gold_weight=0,
                protocol=V16_PROTOCOL,
                classifier=candidate_tier_v16,
                review_enricher=enrich_review_v16,
            )
            checked.append({"parameters": row["parameters"], "review": item})
            if item["strong_recommendation_passed"]:
                choice = row["parameters"]
                break
        # Selection is complete before creating or reading the test batch.
        selected_path = output / f"selected-{year}.json"
        write_json(selected_path, {"selected": choice, "checked": checked, "eligible": len(all_rows)})
        test = prepared_batch(raw, config, f"{year + 1}-01-01", f"{year + 1}-12-31")
        replay = replay_batch(test, [allocation_from_cells(baseline_cells), allocation_from_cells(choice)], policy)
        metrics = batch_summaries(test, replay)
        fold = {
            "train_end": str(batch.dates[-1]),
            "train_days": len(batch.dates),
            "test_start": str(test.dates[0]),
            "test_end": str(test.dates[-1]),
            "eligible": len(all_rows),
            "frontier": len(ranked),
            "selected": choice,
            "fallback_to_baseline": choice == baseline_cells,
            "test_metrics": metrics,
            "return_delta": metrics[1]["cumulative_return"] - metrics[0]["cumulative_return"],
            "drawdown_delta": metrics[1]["max_drawdown"] - metrics[0]["max_drawdown"],
        }
        evidence["folds"].append(fold)
        write_json(output / "evidence.json", evidence)
        print(fold, flush=True)
    return evidence
