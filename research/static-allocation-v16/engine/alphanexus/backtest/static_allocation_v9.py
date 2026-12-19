"""V9 research orchestration: exhaustive declared rules, resumable immutable chunks."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import TYPE_CHECKING

import numpy as np

from alphanexus.backtest.static_allocation_batch import BatchInputs, batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import (
    allocation_from_cells,
    fingerprint,
    has_whole_percentage_parameters,
    neighbours,
    usd_asset_weight,
)
from alphanexus.backtest.static_allocation_research import (
    REBALANCE_POLICY_GRID,
    _actual_start_for_logical_symbol,
    _run_static_replay,
)
from alphanexus.backtest.static_allocation_v9_protocol import PROTOCOL
from alphanexus.backtest.strategy_evaluation import (
    carry_window_metrics,
    no_consecutive_bad_years,
    paired_block_bootstrap,
    selection_decay,
)

POLICIES = {p.policy_id: p for p in REBALANCE_POLICY_GRID}
BASE_POLICY = POLICIES["quarterly_or_drift_1pct"]

if TYPE_CHECKING:
    from pathlib import Path


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def macro_replay_fingerprint(macro, end_date: str) -> str:
    """Fingerprint macro observations that could affect a completed replay."""
    columns = [
        "market",
        "series_key",
        "observation_date",
        "release_date",
        "observation_value",
    ]
    effective = macro.loc[
        macro["release_date"] <= end_date,
        columns,
    ].sort_values(columns, ignore_index=True)
    return effective.to_json(
        orient="table",
        date_format="iso",
        double_precision=10,
    )


def write_json(path: Path, value) -> None:
    """Atomic artifact replacement; never writes portfolio configuration or a database."""
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")), encoding="utf-8"
    )
    temporary.replace(path)


def window_specs(inputs: BatchInputs) -> list[dict]:
    start, end = inputs.dates[0], inputs.dates[-1]
    result = []
    for first, last in PROTOCOL["structural_windows"]:
        if date(first, 1, 1) <= end and date(last, 12, 31) >= start:
            result.append(
                {
                    "id": f"stage_{first}_{last}",
                    "start": max(start, date(first, 1, 1)),
                    "end": min(end, date(last, 12, 31)),
                    "kind": "stage",
                }
            )
    for year in range(start.year, end.year + 1):
        if start <= date(year, 1, 1) and end >= date(year, 12, 31):
            result.append({"id": str(year), "start": date(year, 1, 1), "end": date(year, 12, 31), "kind": "year"})
    real_start = max(_actual_start_for_logical_symbol(inputs.prepared, symbol) for symbol in inputs.logical)
    if real_start <= end:
        result.append({"id": "real_etf_common", "start": real_start, "end": end, "kind": "real"})
    return result


def array_window_metrics(inputs: BatchInputs, navs, windows) -> dict:
    result = {}
    for window in windows:
        indices = [i for i, d in enumerate(inputs.dates) if window["start"] <= d <= window["end"]]
        first, last = max(0, indices[0] - 1), indices[-1]
        sub = navs[:, first : last + 1]
        result[window["id"]] = {
            "cumulative_return": sub[:, -1] / sub[:, 0] - 1,
            "max_drawdown": np.min(sub / np.maximum.accumulate(sub, axis=1) - 1, axis=1),
        }
    return result


def risk_checks(summary, windows, baseline, baseline_windows, specs) -> dict:
    allowance = PROTOCOL["drawdown_allowance"]
    checks = {"full_drawdown": summary["max_drawdown"] >= baseline["max_drawdown"] - allowance - 1e-10}
    stages = [w["id"] for w in specs if w["kind"] == "stage"]
    checks["stage_drawdowns"] = all(
        windows[k]["max_drawdown"] >= baseline_windows[k]["max_drawdown"] - allowance - 1e-10 for k in stages
    )
    years = [w["id"] for w in specs if w["kind"] == "year"]
    annual = no_consecutive_bad_years({k: windows[k] for k in years}, {k: baseline_windows[k] for k in years})
    checks["no_consecutive_bad_years"] = annual["passed"]
    return {"passed": all(checks.values()), "checks": checks, "bad_years": annual["bad_years"]}


def record_for(inputs, cells, policy, result, index=0) -> dict:
    summary = batch_summaries(inputs, result)[index]
    windows = array_window_metrics(inputs, result["navs"][index : index + 1], window_specs(inputs))
    return {
        "candidate_id": fingerprint({"parameters": cells, "policy": policy.as_dict()}),
        "parameters": cells,
        "allocation": allocation_from_cells(cells),
        "policy": policy.as_dict(),
        "summary": summary,
        "windows": {k: {m: float(a[0]) for m, a in v.items()} for k, v in windows.items()},
    }


def replay_record(inputs, cells, policy, **kwargs):
    result = replay_batch(inputs, [allocation_from_cells(cells)], policy, **kwargs)
    return record_for(inputs, cells, policy, result), result


def pareto_frontier(rows: list[dict]) -> list[dict]:
    """Return/risk/turnover/cost frontier; no scalar composite score."""
    ordered = sorted(
        rows, key=lambda r: (-r["summary"]["annualized_return"], -r["summary"]["max_drawdown"], r["candidate_id"])
    )
    kept = []
    points = []
    for row in ordered:
        s = row["summary"]
        point = np.array([s["max_drawdown"], -s["turnover_subsequent"], -s["total_transaction_cost"]])
        if points:
            prior = np.asarray(points)
            if np.any(np.all(prior >= point - 1e-10, axis=1)):
                continue
        points.append(point)
        kept.append(row)
    return kept


def select_representatives(rows, baseline) -> list[dict]:
    b = baseline["summary"]
    alternatives = [
        r
        for r in rows
        if r["candidate_id"] != baseline["candidate_id"]
        and has_whole_percentage_parameters(r["parameters"])
        and usd_asset_weight(r["parameters"]) <= PROTOCOL["usd_asset_max_weight"] + 1e-10
        and r["risk_review"]["passed"]
        and (
            r["summary"]["annualized_return"] > b["annualized_return"] + 1e-10
            or r["summary"]["max_drawdown"] > b["max_drawdown"] + 1e-10
            or r["summary"]["turnover_subsequent"] < b["turnover_subsequent"] - 1e-10
        )
    ]
    if not alternatives:
        return []
    frontier = pareto_frontier([baseline, *alternatives])
    frontier = [r for r in frontier if r["candidate_id"] != baseline["candidate_id"]]
    if not frontier:
        return []

    def distance(r):
        return sum(abs(v - baseline["allocation"][k]) for k, v in r["allocation"].items())

    def ties(r):
        return (-r["summary"]["max_drawdown"], distance(r), r["candidate_id"])

    choices = [
        ("少改动", min(frontier, key=lambda r: (distance(r), *ties(r)))),
        (
            "少操作",
            min(
                frontier,
                key=lambda r: (r["summary"]["strategy_rebalance_count"], r["summary"]["turnover_subsequent"], *ties(r)),
            ),
        ),
    ]
    enhanced = [
        r
        for r in frontier
        if r["summary"]["annualized_return"] >= b["annualized_return"] + PROTOCOL["minimum_return_improvement"] - 1e-10
    ]
    if enhanced:
        choices.append(("收益增效", min(enhanced, key=lambda r: (-r["summary"]["annualized_return"], *ties(r)))))
    selected = {}
    for name, row in choices:
        if not has_whole_percentage_parameters(row["parameters"]):
            raise ValueError("推荐候选包含非整数百分点参数")
        if row["candidate_id"] not in selected:
            selected[row["candidate_id"]] = {**row, "styles": []}
        selected[row["candidate_id"]]["styles"].append(name)
    return list(selected.values())


def scalar_parity(inputs, allocations, *, policies=None) -> dict:
    """Run before freezing results, including proxies and every declared policy."""
    worst = 0.0
    for policy in policies or REBALANCE_POLICY_GRID:
        batch = replay_batch(inputs, allocations, policy)
        summaries = batch_summaries(inputs, batch)
        for i, allocation in enumerate(allocations):
            ref = _run_static_replay(
                prepared=inputs.prepared,
                allocation=allocation,
                policy=policy,
                start=inputs.dates[0],
                end=inputs.dates[-1],
                initial_capital=1e6,
                initial_build_at_start=True,
                decision_nav_budget=True,
            )
            error = np.max(np.abs(batch["navs"][i] - [r["nav"] for r in ref["equity_curve"]]))
            if error > 1e-5:
                raise ValueError(f"批量与参考引擎不一致：{policy.policy_id}, error={error}")
            worst = max(worst, float(error))
            for key in (
                "annualized_return",
                "max_drawdown",
                "total_transaction_cost",
                "turnover_subsequent",
                "trade_count_subsequent",
            ):
                if abs(summaries[i][key] - ref["summary"][key]) > 1e-6:
                    raise ValueError(f"批量指标与参考引擎不一致：{key}")
    return {
        "passed": True,
        "allocations": len(allocations),
        "policies": len(policies or REBALANCE_POLICY_GRID),
        "maximum_nav_error_cny": worst,
    }


def run_search(
    inputs: BatchInputs, manifest: dict, directory: Path, *, contract_hash: str, progress=print, batch_size=512
) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / "search-manifest.json"
    frozen = {**manifest, "contract_hash": contract_hash}
    if lock_path.exists():
        if json.loads(lock_path.read_text()) != frozen:
            raise ValueError("恢复运行的协议、清单或输入不一致；请使用新研究目录")
    else:
        write_json(lock_path, frozen)
    specs = window_specs(inputs)
    baseline_cells = next(r["parameters"] for r in manifest["allocations"] if "baseline" in r["families"])
    baseline, baseline_result = replay_record(inputs, baseline_cells, BASE_POLICY)
    baseline["risk_review"] = {"passed": True, "checks": {}, "bad_years": []}
    rows, artifacts, block_rows = [], [], []
    block_counts = None
    allocations = manifest["allocations"]
    if not all(has_whole_percentage_parameters(row["parameters"]) for row in allocations):
        raise ValueError("冻结搜索空间包含非整数百分点参数")
    if any(usd_asset_weight(row["parameters"]) > PROTOCOL["usd_asset_max_weight"] + 1e-10 for row in allocations):
        raise ValueError("冻结搜索空间包含超过美元资产上限的参数")
    total = manifest["expected_replays"]
    completed = 0
    for policy in REBALANCE_POLICY_GRID:
        for offset in range(0, len(allocations), batch_size):
            chosen = allocations[offset : offset + batch_size]
            stem = f"{policy.policy_id}-{offset:05d}"
            checkpoint = directory / f"{stem}.json"
            curves = directory / f"{stem}.npz"
            if checkpoint.exists():
                stored = json.loads(checkpoint.read_text())
                if stored["contract_hash"] != contract_hash or stored["curves_sha256"] != file_sha256(curves):
                    raise ValueError("恢复分片的输入或曲线校验失败")
            else:
                result = replay_batch(inputs, [allocation_from_cells(r["parameters"]) for r in chosen], policy)
                summaries = batch_summaries(inputs, result)
                windows = array_window_metrics(inputs, result["navs"], specs)
                pieces = np.array_split(np.diff(np.log(result["navs"]), axis=1), PROTOCOL["pbo_blocks"], axis=1)
                block_sums = np.stack([part.sum(axis=1) for part in pieces], axis=1)
                counts = [part.shape[1] for part in pieces]
                chunk_rows = []
                for i, row in enumerate(chosen):
                    record = {
                        "candidate_id": fingerprint({"parameters": row["parameters"], "policy": policy.as_dict()}),
                        "parameters": row["parameters"],
                        "allocation": allocation_from_cells(row["parameters"]),
                        "allocation_id": row["allocation_id"],
                        "families": row["families"],
                        "policy": policy.as_dict(),
                        "summary": summaries[i],
                        "windows": {k: {m: float(a[i]) for m, a in v.items()} for k, v in windows.items()},
                        "curve_artifact": curves.name,
                        "curve_row": i,
                    }
                    record["risk_review"] = risk_checks(
                        record["summary"], record["windows"], baseline["summary"], baseline["windows"], specs
                    )
                    record["increment_qualified"] = (
                        summaries[i]["annualized_return"]
                        >= baseline["summary"]["annualized_return"] + PROTOCOL["minimum_return_improvement"] - 1e-10
                    )
                    chunk_rows.append(record)
                temp_curves = curves.with_suffix(".npz.tmp")
                with temp_curves.open("wb") as handle:
                    np.savez(handle, **result)
                temp_curves.replace(curves)
                stored = {
                    "contract_hash": contract_hash,
                    "curves_sha256": file_sha256(curves),
                    "rows": chunk_rows,
                    "block_sums": block_sums.tolist(),
                    "block_counts": counts,
                }
                write_json(checkpoint, stored)
            if len(stored["rows"]) != len(chosen):
                raise ValueError("分片记录数量不一致")
            rows.extend(stored["rows"])
            block_rows.extend(stored["block_sums"])
            block_counts = stored["block_counts"]
            artifacts.append(
                {
                    "path": str(checkpoint),
                    "sha256": file_sha256(checkpoint),
                    "curve_path": str(curves),
                    "curves_sha256": stored["curves_sha256"],
                }
            )
            completed += len(chosen)
            progress(f"V9 完整搜索 {completed}/{total}；{policy.label}")
    if len(rows) != total or len({r["candidate_id"] for r in rows}) != total:
        raise ValueError("搜索未完整完成或存在重复参数规则")
    return {
        "rows": rows,
        "baseline": baseline,
        "baseline_result": baseline_result,
        "artifacts": artifacts,
        "block_sums": np.array(block_rows),
        "block_counts": np.array(block_counts),
        "completed": completed,
        "specs": specs,
    }


def curve_dict(inputs, nav):
    return [{"trade_date": d.isoformat(), "nav": float(value)} for d, value in zip(inputs.dates, nav, strict=True)]


def review_representative(
    inputs,
    row,
    baseline_cells,
    *,
    bootstrap_draws=5000,
    include_policy_comparison=True,
    policy_override=None,
    baseline_policy=None,
) -> dict:
    cells, policy = row["parameters"], policy_override or POLICIES[row["policy"]["policy_id"]]
    baseline_policy = baseline_policy or BASE_POLICY
    baseline, base_result = replay_record(inputs, baseline_cells, baseline_policy)
    candidate, result = replay_record(inputs, cells, policy)
    curve, base_curve = curve_dict(inputs, result["navs"][0]), curve_dict(inputs, base_result["navs"][0])
    specs = window_specs(inputs)
    stress = []
    for pressure, cut in [(1, ()), (2, ()), (0, ("CNY",)), (0, ("USD",)), (0, ("CNY", "USD"))]:
        changed, _ = replay_record(inputs, cells, policy, pressure=pressure, rate_cut=cut)
        base, _ = replay_record(inputs, baseline_cells, baseline_policy, pressure=pressure, rate_cut=cut)
        checks = risk_checks(changed["summary"], changed["windows"], base["summary"], base["windows"], specs)
        not_both_worse = not (
            changed["summary"]["annualized_return"] < base["summary"]["annualized_return"] - 1e-10
            and changed["summary"]["max_drawdown"] < base["summary"]["max_drawdown"] - 1e-10
        )
        stress.append(
            {
                "pressure": pressure,
                "rate_cut": list(cut),
                "candidate": changed["summary"],
                "baseline": base["summary"],
                "checks": checks,
                "not_both_worse": not_both_worse,
                "passed": checks["passed"] and not_both_worse,
            }
        )
    real = candidate["windows"].get("real_etf_common")
    real_base = baseline["windows"].get("real_etf_common")
    real_pass = bool(real and real_base) and not (
        real["cumulative_return"] < real_base["cumulative_return"] - 1e-10
        and real["max_drawdown"] < real_base["max_drawdown"] - 1e-10
    )
    neighbouring = []
    for step in (0.01, 0.02):
        for nearby in neighbours(cells, baseline_cells, step):
            if nearby["B52"] > 0.55 or nearby["B54"] > 0.30:
                continue
            record, _ = replay_record(inputs, nearby, policy)
            record["risk_review"] = risk_checks(
                record["summary"], record["windows"], baseline["summary"], baseline["windows"], specs
            )
            neighbouring.append(record)
    policies = []
    if include_policy_comparison:
        for alternative in REBALANCE_POLICY_GRID:
            record, _ = replay_record(inputs, cells, alternative)
            record["risk_review"] = risk_checks(
                record["summary"], record["windows"], baseline["summary"], baseline["windows"], specs
            )
            record["sensitivity"] = []
            for pressure, cut in [(1, ()), (2, ()), (0, ("CNY",)), (0, ("USD",)), (0, ("CNY", "USD"))]:
                changed, _ = replay_record(inputs, cells, alternative, pressure=pressure, rate_cut=cut)
                base, _ = replay_record(inputs, baseline_cells, baseline_policy, pressure=pressure, rate_cut=cut)
                record["sensitivity"].append(
                    {
                        "pressure": pressure,
                        "rate_cut": list(cut),
                        "summary": changed["summary"],
                        "baseline": base["summary"],
                        "risk_review": risk_checks(
                            changed["summary"], changed["windows"], base["summary"], base["windows"], specs
                        ),
                    }
                )
            policies.append(record)
    four_way = [
        baseline,
        replay_record(inputs, cells, baseline_policy)[0],
        replay_record(inputs, baseline_cells, policy)[0],
        candidate,
    ]
    rolling = []
    month_ends = {}
    for d in inputs.dates:
        month_ends[d.year, d.month] = d
    for months in PROTOCOL["rolling_months"]:
        for end in month_ends.values():
            ordinal = end.year * 12 + end.month - 1 - months
            first = date(ordinal // 12, ordinal % 12 + 1, 1)
            if first < inputs.dates[0]:
                continue
            # Month-end endpoint with a first-of-next-month start gives exactly
            # the requested number of calendar months, not an extra month.
            ordinal += 1
            first = date(ordinal // 12, ordinal % 12 + 1, 1)
            a = carry_window_metrics(curve, first, end)
            b = carry_window_metrics(base_curve, first, end)
            rolling.append(
                {
                    "months": months,
                    "start": first.isoformat(),
                    "end": end.isoformat(),
                    "candidate": a,
                    "baseline": b,
                    "return_delta": a["cumulative_return"] - b["cumulative_return"],
                }
            )
    new_build = []
    for window in specs:
        if window["kind"] != "stage":
            continue
        pair = []
        for parameters, rule in ((cells, policy), (baseline_cells, baseline_policy)):
            replay = _run_static_replay(
                prepared=inputs.prepared,
                allocation=allocation_from_cells(parameters),
                policy=rule,
                start=window["start"],
                end=window["end"],
                initial_capital=1e6,
                initial_build_at_start=True,
                decision_nav_budget=True,
            )
            pair.append(replay["summary"])
        new_build.append({"window": window["id"], "candidate": pair[0], "baseline": pair[1]})
    checks = risk_checks(candidate["summary"], candidate["windows"], baseline["summary"], baseline["windows"], specs)
    return {
        **row,
        "evidence_level": "retrospective_observation",
        "review": {
            "passed": checks["passed"] and real_pass and all(r["passed"] for r in stress),
            "risk": checks,
            "real_common_passed": real_pass,
            "stress": stress,
            "neighbours": neighbouring,
            "neighbour_risk_pass_count": sum(r["risk_review"]["passed"] for r in neighbouring),
            "bootstrap": (
                [
                    paired_block_bootstrap(curve, base_curve, block_length=b, draws=bootstrap_draws)
                    for b in PROTOCOL["bootstrap_blocks"]
                ]
                if bootstrap_draws > 0
                else []
            ),
            "rolling": rolling,
            "new_build_sensitivity": new_build,
        },
        "four_way": four_way,
        "policy_comparison": policies,
        "curve": curve,
    }


def finalize_search(inputs, manifest, search, progress=print, bootstrap_draws=5000):
    baseline = search["baseline"]
    eligible = [r for r in search["rows"] if r["policy"]["policy_id"] != "daily_calendar_control"]
    chosen = select_representatives(eligible, baseline)
    representatives = []
    for row in chosen:
        progress("完整复核：" + "／".join(row["styles"]))
        representatives.append(
            review_representative(inputs, row, baseline["parameters"], bootstrap_draws=bootstrap_draws)
        )
    progress("检查完整候选集合的选择偏差")
    decay = selection_decay(
        search["block_sums"], search["block_counts"], complete=search["completed"] == manifest["expected_replays"]
    )
    single_groups = {}
    for row in search["rows"]:
        for family in row["families"]:
            if family in ("baseline", "core_exhaustive", "joint_sample"):
                continue
            group = single_groups.setdefault(family, {"evaluated": 0, "risk_passed": 0, "best": None})
            group["evaluated"] += 1
            group["risk_passed"] += row["risk_review"]["passed"]
            if (
                row["risk_review"]["passed"]
                and row["policy"]["policy_id"] == BASE_POLICY.policy_id
                and (
                    group["best"] is None
                    or row["summary"]["annualized_return"] > group["best"]["summary"]["annualized_return"]
                )
            ):
                group["best"] = row
    return {
        "research_version": "V9",
        "decision": "observe_tradeoffs" if any(r["review"]["passed"] for r in representatives) else "keep_baseline",
        "research_baseline": baseline,
        "representatives": representatives,
        "single_group_results": single_groups,
        "selection_decay": decay,
        "complete_replays": search["completed"],
        "risk_passed_count": sum(r["risk_review"]["passed"] for r in search["rows"]),
        "increment_qualified_count": sum(
            r["risk_review"]["passed"] and r["increment_qualified"] for r in search["rows"]
        ),
        "protocol": manifest["protocol"],
        "protocol_hash": manifest["protocol_hash"],
        "search_hash": manifest["search_hash"],
        "evidence_level": "retrospective_observation",
        "independent_test_available": False,
        "sample": {
            "start": inputs.dates[0].isoformat(),
            "end": inputs.dates[-1].isoformat(),
            "valuation_days": len(inputs.dates),
        },
        "windows": [{**w, "start": w["start"].isoformat(), "end": w["end"].isoformat()} for w in search["specs"]],
    }
