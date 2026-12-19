"""V13 static allocation search.

The allocation search deliberately uses one fixed, practical rebalancing rule.
It avoids the old Cartesian multiplication of every allocation by every rule:
first find good allocations, then test the small rule sensitivity grid only on
the finalists.  All large intermediate shards stay in local artifacts.
"""

from __future__ import annotations

import gzip
import itertools
import json
import math
import multiprocessing
import random
import resource
import time
from collections.abc import Mapping
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence

from alphanexus.backtest.portfolio_strategy import portfolio_config_hash, prepare_portfolio_market_inputs
from alphanexus.backtest.static_allocation_batch import BatchInputs, batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import (
    GROUPS,
    allocation_from_cells,
    cells_from_formal_core_strategy,
    fingerprint,
    normalize_inactive,
    usd_asset_weight,
)
from alphanexus.backtest.static_allocation_research import (
    RebalancePolicy,
    _run_static_replay,
    static_rebalance_policy_from_strategy,
)
from alphanexus.backtest.static_allocation_v9 import (
    array_window_metrics,
    replay_record,
    risk_checks,
    scalar_parity,
    window_specs,
)
from alphanexus.backtest.static_allocation_v10 import (
    downside_capture_ratio,
    parameter_block_levels,
    severe_drawdown_mean,
    support_pattern,
)
from alphanexus.backtest.static_allocation_v10_research import _atomic_json, _file_sha256, _full_review
from alphanexus.backtest.static_allocation_v12_research import _neighbour_rate, _style_rankings, _zero_cost_prepared
from alphanexus.backtest.static_allocation_v13 import V13_PROTOCOL, candidate_tier, total_gold_weight
from alphanexus.config import PORTFOLIO_STRATEGIES_CONFIG_PATH, load_json_config

# Set immediately before a fork-only worker pool is created.  The market input
# arrays are read-only, so macOS copy-on-write shares them rather than sending
# a multi-year price matrix with every batch.
_WORKER_CONTEXT: dict[str, Any] | None = None
_REVIEW_WORKER_CONTEXT: dict[str, Any] | None = None


ScreenRow = tuple[tuple[int, int, int, int, int], dict[str, float], dict[str, float], str]


def _review_worker(row: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Run one expensive robustness review against fork-shared inputs."""
    context = _REVIEW_WORKER_CONTEXT
    if context is None:
        raise RuntimeError("V13 review worker context missing")
    candidate_id = str(row["candidate_id"])
    if "windows" not in row:
        replayed, _ = replay_record(context["inputs"], row["parameters"], context["policy"])
        row = {
            **row,
            **replayed,
            "allocation": allocation_from_cells(row["parameters"]),
            "severe_drawdown_mean": row["severe_drawdown_mean"],
            "downside_capture_ratio": row["downside_capture_ratio"],
            "distance_from_baseline": row["distance_from_baseline"],
        }
    reviewed = _neighbour_rate(
        _full_review(
            context["inputs"],
            row,
            context["baseline_cells"],
                protocol=context.get("protocol", V13_PROTOCOL),
            include_policy_comparison=False,
            bootstrap_draws=0,
            policy_override=context["policy"],
            # Allocation robustness must compare like with like: both the
            # candidate and the formal weights use the fixed search rule.
            # Formal-rule attribution is generated separately after selection.
            baseline_policy=context["policy"],
        ),
        core_weight=context["core_weight"],
        protocol=context.get("protocol", V13_PROTOCOL),
    )
    enricher = context.get("review_enricher")
    if enricher is not None:
        reviewed = enricher(
            reviewed=reviewed,
            inputs=context["inputs"],
            baseline=context["baseline"],
            baseline_cells=context["baseline_cells"],
            policy=context["policy"],
            protocol=context["protocol"],
        )
    # ``replay_record`` retains an older parameter-based id.  The search and
    # compact shards use allocation + execution semantics, which is the
    # canonical identity for deduplication and cache lookup in V13.1.
    reviewed["candidate_id"] = candidate_id
    return candidate_id, reviewed


def _screen_worker(rows: list[ScreenRow], policy: RebalancePolicy) -> list[dict[str, Any]]:
    context = _WORKER_CONTEXT
    if context is None:
        raise RuntimeError("V13 worker context missing")
    replay = replay_batch(context["inputs"], [row[2] for row in rows], policy)
    records = _records_from_replay(
        rows=rows,
        replay=replay,
        baseline=context["baseline"],
        baseline_nav=context["baseline_nav"],
        inputs=context["inputs"],
        policy=policy,
    )
    enricher = context.get("screening_enricher")
    if enricher is not None:
        records = enricher(
            records=records,
            replay=replay,
            inputs=context["inputs"],
            baseline=context["baseline"],
            baseline_nav=context["baseline_nav"],
            policy=policy,
            protocol=context["protocol"],
        )
    return records


def _validate_v13_contract(spec: Mapping[str, object], *, protocol: Mapping[str, Any] = V13_PROTOCOL) -> None:
    constraints = dict(spec["constraints"])
    expected = {
        "min_cash_weight": protocol["cash_floor"],
        "max_usd_exposure": protocol["usd_asset_max_weight"],
        "max_total_gold_weight": protocol["max_total_gold_weight"],
        "max_drawdown_delta": protocol["drawdown_allowance"],
        "recommendation_drawdown_delta": protocol["recommendation_drawdown_allowance"],
        "min_neighbour_pass_rate": protocol["neighbour_minimum_pass_rate"],
        "recommendation_neighbour_pass_rate": protocol["recommendation_neighbour_pass_rate"],
    }
    for key in ("maximum_subclass_weight", "minimum_active_assets_per_equity_sleeve"):
        if key in protocol:
            expected[key] = protocol[key]
    bad = [
        key for key, value in expected.items() if abs(float(constraints.get(key, float("nan"))) - float(value)) > 1e-12
    ]
    if bad:
        raise ValueError("V13 合同与执行协议不一致：" + "、".join(bad))
    if dict(spec["parameter_grid"]).get("search_strategy") != protocol["search_strategy"]:
        raise ValueError("V13 必须使用分层全局覆盖后局部精炼搜索")
    rule = dict(spec["rule_grid"])
    if rule.get("drift_basis") != "whole_investable_assets" or rule.get("drift_scaling") != "fixed_core_weight":
        raise ValueError("V13 再平衡必须使用 Excel 的全资产偏离口径")
    expected_selection = str(protocol.get("selection_method", "pareto_then_lexicographic"))
    if dict(spec["selection"]).get("method") != expected_selection:
        raise ValueError(f"{protocol['version']} 必须使用 {expected_selection}")
    if protocol.get("concentration_handling") == "report_only":
        removed = {
            "maximum_subclass_weight",
            "minimum_active_assets_per_equity_sleeve",
        } & constraints.keys()
        selection = dict(spec["selection"])
        if "default_candidate_requires_diversification" in selection:
            removed.add("default_candidate_requires_diversification")
        if removed:
            raise ValueError("V15 已删除分散限制接口：" + "、".join(sorted(removed)))
        if selection.get("concentration_handling") != "report_only":
            raise ValueError("V15 必须声明 concentration_handling=report_only")
        if "maximum_usd_cash_share" in protocol:
            configured = float(constraints.get("max_usd_cash_share", float("nan")))
            if abs(configured - float(protocol["maximum_usd_cash_share"])) > 1e-12:
                raise ValueError("V16 合同与美元现金比例上限不一致")


def _run_contract(
    spec: Mapping[str, object],
    inputs: Mapping[str, object],
    directory: Path,
    *,
    protocol: Mapping[str, Any] = V13_PROTOCOL,
    extra_implementation_paths: Sequence[Path] = (),
) -> dict[str, object]:
    files = [
        Path(__file__),
        Path(__file__).with_name("static_allocation_v13.py"),
        Path(__file__).with_name("static_allocation_batch.py"),
        Path(__file__).with_name("static_allocation_research.py"),
        Path(__file__).with_name("static_allocation_v10.py"),
        Path(__file__).with_name("static_allocation_v10_research.py"),
        Path(__file__).with_name("static_allocation_v12_research.py"),
        Path(__file__).with_name("portfolio_strategy.py"),
        *extra_implementation_paths,
    ]
    snapshot = directory / "input-snapshot.json.gz"
    if not snapshot.exists():
        raise ValueError("V13.1 缺少已冻结输入快照；拒绝在未冻结输入上运行")
    contract = {
        "spec_hash": fingerprint(spec),
        "protocol_hash": fingerprint(protocol),
        "market_data_revision_id": inputs["market_data_revision_id"],
        # The immutable snapshot bytes, not a DataFrame round-trip, define a
        # resume contract.  Pandas JSON parsing can otherwise change harmless
        # formatting and falsely invalidate a frozen run.
        "input_snapshot_sha256": _file_sha256(snapshot),
        "implementation_hashes": {
            str(path.relative_to(Path(__file__).parents[3])): _file_sha256(path) for path in files
        },
    }
    path = directory / "run-contract.json"
    if path.exists() and json.loads(path.read_text(encoding="utf-8")) != contract:
        raise ValueError("V13 恢复运行的合同、行情或计算代码已经变化；请使用新的 research_id")
    if not path.exists():
        _atomic_json(path, contract)
    return contract


def _whole_policy(*, frequency: str, absolute: float, relative: float, core_weight: float) -> RebalancePolicy:
    label = f"{ {'daily': '每日', 'monthly': '每月', 'quarterly': '每季度'}[frequency] }检查，绝对 {absolute * 100:.0f}% 或相对 {relative * 100:.0f}% 触发"
    return RebalancePolicy(
        policy_id=f"{frequency}_{int(absolute * 100)}pp_or_{int(relative * 100)}pct",
        label=label,
        schedule="drift",
        drift_check_frequency=frequency,
        trigger_mode="drift",
        absolute_tolerance=absolute,
        relative_tolerance=relative,
        drift_basis="whole_investable_assets",
        drift_scaling="fixed_core_weight",
        fixed_core_weight=core_weight,
    )


def _fixed_policy(core_weight: float) -> RebalancePolicy:
    return _whole_policy(frequency="monthly", absolute=0.04, relative=0.25, core_weight=core_weight)


def _write_research_status(directory: Path, **values: object) -> None:
    """Persist a small, human-readable progress snapshot.

    This is deliberately separate from the large stage manifests: callers and
    the Skill must not scan hundreds of shards merely to answer "where are we?".
    """
    path = directory / "status.json"
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    _atomic_json(
        path,
        {
            **previous,
            **values,
            "updated_at": datetime.now(UTC).isoformat(),
        },
    )


def _profile_budgets(
    grid: Mapping[str, object], *, protocol: Mapping[str, Any] = V13_PROTOCOL,
) -> dict[str, int | str]:
    """Return explicit, comparable budgets for an exploratory or final run."""
    profile = str(grid.get("profile", "thorough"))
    if profile not in {"standard", "thorough"}:
        raise ValueError("研究 profile 只能是 standard 或 thorough")
    if profile == "standard":
        return {
            "profile": profile,
            "global_budget": int(grid.get("standard_fine_accepted_budget", 100_000)),
            "refinement_budget": int(grid.get("standard_refinement_accepted_budget", 100_000)),
            "maximum_rounds": 1,
        }
    return {
        "profile": profile,
        "global_budget": int(grid.get("fine_accepted_budget", protocol["global_stratified_accepted_budget"])),
        "refinement_budget": int(grid.get("refinement_accepted_budget", protocol["refinement_round_accepted_budget"])),
        "maximum_rounds": int(grid.get("maximum_refinement_rounds", protocol["maximum_refinement_rounds"])),
    }


def _sensitivity_policies(core_weight: float) -> tuple[RebalancePolicy, ...]:
    return tuple(
        _whole_policy(frequency=frequency, absolute=absolute, relative=relative, core_weight=core_weight)
        for frequency, absolute, relative in itertools.product(
            ("daily", "monthly", "quarterly"), (0.03, 0.04, 0.05), (0.20, 0.25, 0.30)
        )
    )


def _allocation_identity(allocation: Mapping[str, float]) -> str:
    return fingerprint({key: round(float(value), 12) for key, value in allocation.items()})


def _cells_from_indices(
    baseline: dict[str, float], levels: list[list[dict[str, float]]], indices: tuple[int, int, int, int, int]
) -> dict[str, float]:
    cells = dict(baseline)
    for choices, index in zip(levels, indices, strict=True):
        cells.update(choices[index])
    return normalize_inactive(cells, baseline)


def _valid_cells(
    cells: dict[str, float], *, core_weight: float, fixed_satellite_gold: float, protocol: Mapping[str, Any] = V13_PROTOCOL,
) -> bool:
    usd_cash_share_ok = (
        "maximum_usd_cash_share" not in protocol
        or float(cells["D52"]) <= float(protocol["maximum_usd_cash_share"]) + 1e-12
    )
    return (
        cells["B52"] >= protocol["cash_floor"] - 1e-12
        and usd_cash_share_ok
        and usd_asset_weight(cells) <= protocol["usd_asset_max_weight"] + 1e-12
        and total_gold_weight(cells, core_weight=core_weight, fixed_satellite_gold_weight=fixed_satellite_gold)
        <= protocol["max_total_gold_weight"] + 1e-12
    )


def _coarse_indices(levels: list[list[dict[str, float]]]) -> Iterable[tuple[int, int, int, int, int]]:
    return itertools.product(*(range(len(level)) for level in levels))


def _feasible_parent_indices(
    levels: list[list[dict[str, float]]],
    baseline: dict[str, float],
    *,
    core_weight: float,
    fixed_satellite_gold: float,
    protocol: Mapping[str, Any] = V13_PROTOCOL,
) -> list[tuple[int, int, int]]:
    """Return hard-valid class/region/currency parents before subclass expansion."""
    feasible: list[tuple[int, int, int]] = []
    for indices in itertools.product(*(range(len(levels[index])) for index in range(3))):
        cells = _cells_from_indices(baseline, levels, (*indices, 0, 0))
        if _valid_cells(
            cells,
            core_weight=core_weight,
            fixed_satellite_gold=fixed_satellite_gold,
            protocol=protocol,
        ):
            feasible.append(indices)
    return feasible


def _coarse_valid_indices(
    levels: list[list[dict[str, float]]], parent_indices: Sequence[tuple[int, int, int]]
) -> Iterable[tuple[int, int, int, int, int]]:
    for parent in parent_indices:
        for subclasses in itertools.product(range(len(levels[3])), range(len(levels[4]))):
            yield (*parent, *subclasses)


def _support_indices(level: Sequence[dict[str, float]], addresses: Sequence[str]) -> dict[int, list[int]]:
    grouped: dict[int, list[int]] = {1: [], 2: [], 3: []}
    for index, choice in enumerate(level):
        grouped[sum(float(choice[key]) > 1e-12 for key in addresses)].append(index)
    return grouped


def _stratified_indices(
    levels: list[list[dict[str, float]]],
    *,
    count: int,
    seed: int,
    max_attempts: int | None = None,
    parent_indices: Sequence[tuple[int, int, int]] | None = None,
) -> Iterator[tuple[int, int, int, int, int]]:
    """Yield a deterministic, no-replacement, support-balanced fine sample.

    This is intentionally an infinite-style sampler with a frozen attempt cap:
    validity is determined by the full allocation constraints in the caller,
    not by an approximation hidden in the sampler.  Cycling the nine support
    structures prevents concentrated portfolios from being drowned out by the
    much larger three-asset simplexes.
    """
    rng = random.Random(seed)
    us = _support_indices(levels[3], GROUPS[3][1])
    cn = _support_indices(levels[4], GROUPS[4][1])
    patterns = [(left, right) for left in (1, 2, 3) for right in (1, 2, 3) if us[left] and cn[right]]
    if not patterns:
        return
    attempted: set[tuple[int, int, int, int, int]] = set()
    # A valid configuration is usually found well before this cap.  A finite
    # cap turns a malformed grid into an explicit incomplete stage instead of
    # an endless run.
    limit = max_attempts or count * 40
    for attempt in range(limit):
        left, right = patterns[attempt % len(patterns)]
        parent = (
            rng.choice(parent_indices)
            if parent_indices is not None
            else (
                rng.randrange(len(levels[0])),
                rng.randrange(len(levels[1])),
                rng.randrange(len(levels[2])),
            )
        )
        indices = (*parent, rng.choice(us[left]), rng.choice(cn[right]))
        if indices in attempted:
            continue
        attempted.add(indices)
        yield indices


def _records_from_replay(
    *,
    rows: list[ScreenRow],
    replay: dict[str, Any],
    baseline: dict[str, Any],
    baseline_nav: np.ndarray,
    inputs: BatchInputs,
    policy: RebalancePolicy,
) -> list[dict[str, Any]]:
    """Build all screening rows from one vector replay without repeated scans."""
    summaries = batch_summaries(inputs, replay)
    specs = window_specs(inputs)
    windows = array_window_metrics(inputs, replay["navs"], specs)
    severe = severe_drawdown_mean(replay["navs"])
    capture = downside_capture_ratio(replay["navs"], baseline_nav, inputs.dates)
    result = []
    for local, (_, cells, allocation, _) in enumerate(rows):
        row_windows = {
            key: {metric: float(values[local]) for metric, values in value.items()} for key, value in windows.items()
        }
        summary = summaries[local]
        result.append(
            {
                "candidate_id": fingerprint({"allocation": allocation, "policy": policy.as_dict()}),
                "parameters": cells,
                "allocation": allocation,
                "policy": policy.as_dict(),
                "summary": summary,
                "windows": row_windows,
                "risk_review": risk_checks(summary, row_windows, baseline["summary"], baseline["windows"], specs),
                "severe_drawdown_mean": float(severe[local]),
                "downside_capture_ratio": float(capture[local]),
                "distance_from_baseline": sum(abs(allocation[key] - baseline["allocation"][key]) for key in allocation),
            }
        )
    return result


_FRONTIERS = {
    "return_drawdown": (("summary", "annualized_return", 1), ("summary", "max_drawdown", 1)),
    "return_sharpe": (("summary", "annualized_return", 1), ("summary", "sharpe_ratio", 1)),
    "defensive": (
        ("severe_drawdown_mean", None, -1),
        ("downside_capture_ratio", None, -1),
        ("summary", "annualized_return", 1),
    ),
    "return_turnover": (("summary", "annualized_return", 1), ("summary", "turnover_subsequent", -1)),
    "small_change": (
        ("distance_from_baseline", None, -1),
        ("summary", "annualized_return", 1),
        ("summary", "max_drawdown", 1),
    ),
}
def _value(row: dict[str, Any], item: tuple[str, str | None, int]) -> float:
    parent, key, direction = item
    value = row[parent] if key is None else row[parent][key]
    return float(value if value is not None else -math.inf) * direction


def _dominates(
    left: dict[str, Any], right: dict[str, Any], dimensions: tuple[tuple[str, str | None, int], ...]
) -> bool:
    a, b = [_value(left, item) for item in dimensions], [_value(right, item) for item in dimensions]
    return all(x >= y - 1e-12 for x, y in zip(a, b, strict=True)) and any(
        x > y + 1e-12 for x, y in zip(a, b, strict=True)
    )


def _insert_frontier(
    frontier: list[dict[str, Any]], row: dict[str, Any], dimensions: tuple[tuple[str, str | None, int], ...]
) -> None:
    if any(_dominates(old, row, dimensions) for old in frontier):
        return
    frontier[:] = [old for old in frontier if not _dominates(row, old, dimensions)]
    frontier.append(row)


class _Retention:
    def __init__(
        self,
        frontier_definitions: Mapping[str, tuple[tuple[str, str | None, int], ...]] = _FRONTIERS,
    ) -> None:
        self.frontier_definitions = frontier_definitions
        self.frontiers: dict[tuple[int, int, str], list[dict[str, Any]]] = {}
        self.count = 0

    def add(self, row: dict[str, Any]) -> None:
        self.add_many([row])

    def add_many(self, rows: Sequence[dict[str, Any]]) -> None:
        """Merge one screening shard without repeatedly growing its frontier.

        Dominance is order-independent, but incremental insertion in the raw
        enumeration order temporarily leaves very large frontiers.  Sorting a
        shard by its first Pareto dimension makes the same exact reduction far
        cheaper, which matters when a stopped search resumes from hundreds of
        compressed shards.
        """
        self.count += len(rows)
        by_support: dict[tuple[int, int], list[dict[str, Any]]] = {}
        for row in rows:
            by_support.setdefault(support_pattern(row["parameters"]), []).append(row)
        for support, grouped in by_support.items():
            for name, dimensions in self.frontier_definitions.items():
                key = (*support, name)
                combined = [*self.frontiers.get(key, []), *grouped]
                # A stable candidate id tie-breaker makes resume and fresh
                # runs choose the same representative when metric tuples tie.
                combined.sort(
                    key=lambda row: tuple(-_value(row, item) for item in dimensions) + (str(row["candidate_id"]),)
                )
                frontier: list[dict[str, Any]] = []
                for row in combined:
                    _insert_frontier(frontier, row, dimensions)
                self.frontiers[key] = frontier

    def rows(self) -> list[dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for rows in self.frontiers.values():
            for row in rows:
                out[row["candidate_id"]] = row
        return list(out.values())


def _shard_frontier_rows(
    rows: Sequence[dict[str, Any]],
    frontier_definitions: Mapping[str, tuple[tuple[str, str | None, int], ...]] = _FRONTIERS,
) -> list[dict[str, Any]]:
    """Return the exact union of all local Pareto frontiers in one shard."""
    local = _Retention(frontier_definitions)
    local.add_many(rows)
    return local.rows()


def _frontier_seed_rows(
    rows: Sequence[dict[str, Any]],
    *,
    per_support_metric: int = 32,
    frontier_definitions: Mapping[str, tuple[tuple[str, str | None, int], ...]] = _FRONTIERS,
) -> list[dict[str, Any]]:
    """Bound the in-memory seed queue; compact shards retain every candidate.

    This queue is only for refinement and first-pass review.  It must never
    serve as an exclusion boundary: `_compact_fallback_rankings` owns that
    responsibility.  Keeping fixed public extremes per support and objective
    avoids an accidental quadratic global skyline merge.
    """
    selected: dict[str, dict[str, Any]] = {}
    grouped: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(support_pattern(row["parameters"]), []).append(row)
    for support in sorted(grouped):
        for dimensions in frontier_definitions.values():
            ordered = sorted(
                grouped[support],
                key=lambda row: tuple(-_value(row, item) for item in dimensions) + (str(row["candidate_id"]),),
            )
            for row in ordered[:per_support_metric]:
                selected[row["candidate_id"]] = row
    return list(selected.values())


def _atomic_npz(path: Path, values: Mapping[str, np.ndarray]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("wb") as handle:
        np.savez_compressed(handle, **values)
    temporary.replace(path)


def _load_npz(path: Path) -> dict[str, np.ndarray]:
    try:
        with np.load(path, allow_pickle=False) as payload:
            return {key: payload[key] for key in payload.files}
    except (OSError, ValueError) as exc:
        raise ValueError(f"V13.1 搜索分片损坏：{path}") from exc


def _screen_stage(
    *,
    name: str,
    index_rows: Iterable[tuple[int, int, int, int, int]],
    levels: list[list[dict[str, float]]],
    baseline_cells: dict[str, float],
    inputs: BatchInputs,
    baseline: dict[str, Any],
    baseline_nav: np.ndarray,
    policy: RebalancePolicy,
    core_weight: float,
    fixed_satellite_gold: float,
    directory: Path,
    batch_size: int,
    retention: _Retention,
    seen: set[str],
    progress: Any,
    workers: int,
    accepted_limit: int | None = None,
    support_quota: Mapping[tuple[int, int], int] | None = None,
    protocol: Mapping[str, Any] = V13_PROTOCOL,
    require_prevalidated: bool = False,
    screening_enricher: Callable[..., list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Screen one stage with compact, resumable shards.

    Every shard keeps the integer parameter indices plus a small numeric
    screening matrix.  The local Pareto rows remain human-readable only
    because they are tiny; resume never reparses the full candidate ledger.
    """
    stage_started = time.monotonic()
    shard_dir = directory / f"screening-{name}"
    shard_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = shard_dir / "stage-manifest.json"
    resume_path = shard_dir / "resume-identities.npz"
    resume_frontier_path = shard_dir / "resume-frontier.json.gz"
    manifest: dict[str, Any]
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("levels_hash") != fingerprint(levels):
            raise ValueError(f"V13.1 {name} 分片网格与冻结合同不一致")
        if manifest.get("status") != "complete" and manifest.get("shards") and not manifest.get(
            "shard_numbering"
        ):
            raise ValueError(f"V13.1 {name} 未完成分片使用旧编号规则，请换用新的研究目录重跑")
    else:
        manifest = {
            "stage": name,
            "status": "running",
            "levels_hash": fingerprint(levels),
            "shard_numbering": "submission_sequence_v1",
            "shards": {},
            "started_at": datetime.now(UTC).isoformat(),
        }
        _atomic_json(manifest_path, manifest)

    # A completed stage is already a content-addressed screening cache.  The
    # old resume path rebuilt every parameter row merely to discover that its
    # shard existed, which made recovery slower than the original run.  Verify
    # every compact shard and its local frontier once, then restore only the
    # identities and bounded frontier needed by later stages.
    if manifest.get("status") == "complete":
        resume_entry = manifest.get("resume_summary")
        if isinstance(resume_entry, Mapping):
            if (
                not resume_path.exists()
                or _file_sha256(resume_path) != resume_entry.get("identities_sha256")
                or not resume_frontier_path.exists()
                or _file_sha256(resume_frontier_path) != resume_entry.get("frontier_sha256")
            ):
                raise ValueError(f"V13.1 {name} 恢复摘要缺失或校验失败")
            restored = _load_npz(resume_path)
            identities = [value.decode("ascii") for value in restored["identity"]]
            with gzip.open(resume_frontier_path, "rt", encoding="utf-8") as handle:
                restored_frontiers = json.load(handle)["retained_rows"]
            seen.update(identities)
            retention.add_many(restored_frontiers)
            restored_support = {
                str(key): int(value) for key, value in manifest.get("admitted_by_support", {}).items()
            }
            quota_complete = support_quota is None or all(
                restored_support.get(f"{left}-{right}", 0) >= required
                for (left, right), required in support_quota.items()
            )
            return {
                "raw_parameter_rows": int(manifest.get("raw_parameter_rows", 0)),
                "valid_parameter_rows": int(manifest.get("valid_parameter_rows", 0)),
                "unique_replays": len(identities),
                "duplicates": int(manifest.get("duplicates", 0)),
                "quota_complete": quota_complete,
                "admitted_by_support": restored_support,
                "manifest": str(manifest_path),
                "restored_from_resume_summary": True,
                "restored_from_complete_shards": True,
                "fresh_compute_seconds": float(manifest.get("fresh_compute_seconds", 0.0)),
                "restore_seconds": max(time.monotonic() - stage_started, 0.0),
                "new_unique_replays": 0,
            }
        restored_frontiers: list[dict[str, Any]] = []
        restored_replays = 0
        for _, entry in sorted(manifest.get("shards", {}).items(), key=lambda item: int(item[0])):
            path = shard_dir / str(entry["path"])
            frontier_path = shard_dir / str(entry["frontier"])
            if not path.exists() or _file_sha256(path) != entry.get("sha256"):
                raise ValueError(f"V13.1 {name} 已完成分片缺失或校验失败：{path}")
            if not frontier_path.exists() or _file_sha256(frontier_path) != entry.get("frontier_sha256"):
                raise ValueError(f"V13.1 {name} 已完成前沿分片缺失或校验失败：{frontier_path}")
            stored = _load_npz(path)
            identities = [value.decode("ascii") for value in stored["identity"]]
            if len(identities) != int(entry["rows"]):
                raise ValueError(f"V13.1 {name} 已完成分片行数不一致：{path}")
            seen.update(identities)
            restored_replays += len(identities)
            with gzip.open(frontier_path, "rt", encoding="utf-8") as handle:
                restored_frontiers.extend(json.load(handle)["retained_rows"])
        expected_replays = int(manifest.get("unique_replays", -1))
        if restored_replays != expected_replays:
            raise ValueError(f"V13.1 {name} 已完成分片总行数不一致")
        retention.add_many(
            _frontier_seed_rows(
                restored_frontiers, frontier_definitions=retention.frontier_definitions
            )
        )
        restored_support = {str(key): int(value) for key, value in manifest.get("admitted_by_support", {}).items()}
        quota_complete = support_quota is None or all(
            restored_support.get(f"{left}-{right}", 0) >= required
            for (left, right), required in support_quota.items()
        )
        restore_seconds = max(time.monotonic() - stage_started, 0.0)
        return {
            "raw_parameter_rows": int(manifest.get("raw_parameter_rows", 0)),
            "valid_parameter_rows": int(manifest.get("valid_parameter_rows", 0)),
            "unique_replays": restored_replays,
            "duplicates": int(manifest.get("duplicates", 0)),
            "quota_complete": quota_complete,
            "admitted_by_support": restored_support,
            "manifest": str(manifest_path),
            "restored_from_complete_shards": True,
            "fresh_compute_seconds": float(manifest.get("fresh_compute_seconds", 0.0)),
            "restore_seconds": restore_seconds,
            "new_unique_replays": 0,
        }

    prepared_rows: list[ScreenRow] = []
    # Merging a growing global skyline after every 1,024-row shard made the
    # parent process quadratic in practice.  Keep the tiny local frontiers in
    # memory and merge exactly once at the end of this stage; full compact
    # shards remain the fallback record for candidates outside the frontier.
    stage_frontiers: list[dict[str, Any]] = []
    resume_identity_parts: list[np.ndarray] = []
    raw = valid = replayed = duplicates = 0
    admitted_by_support: dict[tuple[int, int], int] = {key: 0 for key in (support_quota or {})}
    last_progress, started = time.monotonic(), time.monotonic()

    def persist_manifest() -> None:
        manifest["raw_parameter_rows"] = raw
        manifest["valid_parameter_rows"] = valid
        manifest["unique_replays"] = replayed
        manifest["duplicates"] = duplicates
        manifest["admitted_by_support"] = {f"{a}-{b}": count for (a, b), count in admitted_by_support.items()}
        manifest["fresh_compute_seconds"] = max(time.monotonic() - stage_started, 0.0)
        _atomic_json(manifest_path, manifest)

    def load_or_write(number: int, source_rows: list[ScreenRow], rows: list[dict[str, Any]]) -> None:
        nonlocal replayed
        path = shard_dir / f"{number:06d}.npz"
        frontier_path = shard_dir / f"{number:06d}.frontier.json.gz"
        if path.exists():
            stored = _load_npz(path)
            identities = [value.decode("ascii") for value in stored["identity"]]
            resume_identity_parts.append(stored["identity"])
            seen.update(identities)
            replayed += len(identities)
            if frontier_path.exists():
                import gzip

                with gzip.open(frontier_path, "rt", encoding="utf-8") as handle:
                    stage_frontiers.extend(json.load(handle)["retained_rows"])
            return
        frontier_rows = _shard_frontier_rows(rows, retention.frontier_definitions)
        summaries = [row["summary"] for row in rows]
        _atomic_npz(
            path,
            {
                "indices": np.asarray([source[0] for source in source_rows], dtype=np.uint16),
                "identity": np.asarray([source[3].encode("ascii") for source in source_rows], dtype="S64"),
                "annualized_return": np.asarray(
                    [float(item["annualized_return"]) for item in summaries], dtype=np.float32
                ),
                "max_drawdown": np.asarray([float(item["max_drawdown"]) for item in summaries], dtype=np.float32),
                "sharpe_ratio": np.asarray(
                    [float(item["sharpe_ratio"] if item["sharpe_ratio"] is not None else np.nan) for item in summaries],
                    dtype=np.float32,
                ),
                "turnover": np.asarray([float(item["turnover_subsequent"]) for item in summaries], dtype=np.float32),
                "severe_drawdown_mean": np.asarray(
                    [float(row["severe_drawdown_mean"]) for row in rows], dtype=np.float32
                ),
                "downside_capture_ratio": np.asarray(
                    [float(row["downside_capture_ratio"]) for row in rows], dtype=np.float32
                ),
                "distance": np.asarray([float(row["distance_from_baseline"]) for row in rows], dtype=np.float32),
                "support": np.asarray([support_pattern(row["parameters"]) for row in rows], dtype=np.uint8),
                "risk_passed": np.asarray([bool(row["risk_review"]["passed"]) for row in rows], dtype=np.bool_),
                **(
                    {
                        f"robust_{key}": np.asarray(
                            [float(row["robust_selection"][key]) for row in rows], dtype=np.float32
                        )
                        for key in (
                            "full_return_delta",
                            "rolling_return_delta",
                            "full_drawdown_delta",
                            "rolling_drawdown_delta",
                            "full_sharpe_delta",
                            "rolling_sharpe_delta",
                        )
                    }
                    if rows and "robust_selection" in rows[0]
                    else {}
                ),
                **(
                    {
                        "fx_stress_passed": np.asarray(
                            [bool(row["robust_selection"]["fx_stress_passed"]) for row in rows],
                            dtype=np.bool_,
                        )
                    }
                    if rows and "fx_stress_passed" in rows[0].get("robust_selection", {})
                    else {}
                ),
            },
        )
        resume_identity_parts.append(
            np.asarray([source[3].encode("ascii") for source in source_rows], dtype="S64")
        )
        _atomic_json(frontier_path, {"retained_rows": frontier_rows}, compress=True)
        stage_frontiers.extend(frontier_rows)
        replayed += len(rows)
        manifest["shards"][str(number)] = {
            "path": path.name,
            "sha256": _file_sha256(path),
            "rows": len(rows),
            "frontier": frontier_path.name,
            "frontier_sha256": _file_sha256(frontier_path),
        }
        persist_manifest()

    # ``fork`` retains shared, read-only market arrays on macOS.
    global _WORKER_CONTEXT
    _WORKER_CONTEXT = {
        "inputs": inputs,
        "baseline": baseline,
        "baseline_nav": baseline_nav,
        "protocol": protocol,
        "screening_enricher": screening_enricher,
    }
    use_workers = max(1, workers)
    context = multiprocessing.get_context("fork") if "fork" in multiprocessing.get_all_start_methods() else None
    executor = ProcessPoolExecutor(max_workers=use_workers, mp_context=context) if use_workers > 1 else None
    pending: dict[Any, tuple[int, list[ScreenRow]]] = {}
    submitted_shards = 0

    def complete_ready() -> None:
        while len(pending) >= use_workers * 2:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                shard, source = pending.pop(future)
                load_or_write(shard, source, future.result())

    def submit() -> None:
        nonlocal prepared_rows, submitted_shards
        source, prepared_rows = prepared_rows, []
        if not source:
            return
        number = submitted_shards
        submitted_shards += 1
        path = shard_dir / f"{number:06d}.npz"
        if path.exists():
            load_or_write(number, source, [])
        elif executor is None:
            load_or_write(number, source, _screen_worker(source, policy))
        else:
            pending[executor.submit(_screen_worker, source, policy)] = (number, source)
            complete_ready()

    for raw, indices in enumerate(index_rows, start=1):
        cells = _cells_from_indices(baseline_cells, levels, indices)
        valid_cells = _valid_cells(
            cells,
            core_weight=core_weight,
            fixed_satellite_gold=fixed_satellite_gold,
            protocol=protocol,
        )
        if require_prevalidated and not valid_cells:
            raise ValueError(f"{protocol['version']} {name} 生成器产生了违反配置底线的候选")
        if not valid_cells:
            continue
        pattern = support_pattern(cells)
        if support_quota is not None and admitted_by_support.get(pattern, 0) >= support_quota.get(pattern, 0):
            continue
        valid += 1
        allocation = allocation_from_cells(cells)
        identity = _allocation_identity(allocation)
        if identity in seen:
            duplicates += 1
            continue
        seen.add(identity)
        admitted_by_support[pattern] = admitted_by_support.get(pattern, 0) + 1
        prepared_rows.append((indices, cells, allocation, identity))
        if len(prepared_rows) == batch_size:
            submit()
        if accepted_limit is not None and sum(admitted_by_support.values()) >= accepted_limit:
            break
        now = time.monotonic()
        if now - last_progress >= 60:
            elapsed = max(now - started, 1e-9)
            rss_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)
            progress(
                f"V13.1 {name}：检查 {raw:,}，回放 {replayed + len(prepared_rows):,}，"
                f"{(replayed + len(prepared_rows)) / elapsed:.1f} 套/秒，父进程峰值内存 {rss_mib:.1f} MiB"
            )
            last_progress = now
    if prepared_rows:
        submit()
    if executor is not None:
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                shard, source = pending.pop(future)
                load_or_write(shard, source, future.result())
        executor.shutdown()
    retention.add_many(
        _frontier_seed_rows(stage_frontiers, frontier_definitions=retention.frontier_definitions)
    )
    quota_complete = support_quota is None or all(
        admitted_by_support.get(key, 0) >= value for key, value in support_quota.items()
    )
    manifest["status"] = (
        "complete" if quota_complete and (accepted_limit is None or replayed >= accepted_limit) else "incomplete"
    )
    if manifest["status"] == "complete":
        identities = np.concatenate(resume_identity_parts) if resume_identity_parts else np.asarray([], dtype="S64")
        _atomic_npz(resume_path, {"identity": identities})
        _atomic_json(
            resume_frontier_path,
            {
                "retained_rows": _frontier_seed_rows(
                    stage_frontiers, frontier_definitions=retention.frontier_definitions
                )
            },
            compress=True,
        )
        manifest["resume_summary"] = {
            "identities": resume_path.name,
            "identities_sha256": _file_sha256(resume_path),
            "frontier": resume_frontier_path.name,
            "frontier_sha256": _file_sha256(resume_frontier_path),
            "rows": len(identities),
        }
    manifest["completed_at"] = datetime.now(UTC).isoformat()
    persist_manifest()
    fresh_seconds = max(time.monotonic() - stage_started, 0.0)
    return {
        "raw_parameter_rows": raw,
        "valid_parameter_rows": valid,
        "unique_replays": replayed,
        "duplicates": duplicates,
        "quota_complete": quota_complete,
        "admitted_by_support": {f"{a}-{b}": value for (a, b), value in admitted_by_support.items()},
        "manifest": str(manifest_path),
        "restored_from_complete_shards": False,
        "fresh_compute_seconds": fresh_seconds,
        "restore_seconds": 0.0,
        "new_unique_replays": replayed,
    }


def _refinement_indices(
    rows: list[dict[str, Any]], levels: list[list[dict[str, float]]], baseline: dict[str, float], *, limit: int
) -> Iterable[tuple[int, int, int, int, int]]:
    """Joint one/two-block substitutions around distributed Pareto representatives."""
    by_pattern: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for row in rows:
        by_pattern.setdefault(support_pattern(row["parameters"]), []).append(row)
    seeds: list[dict[str, Any]] = []
    for key in sorted(by_pattern):
        seeds.extend(
            sorted(
                by_pattern[key],
                key=lambda item: (
                    float(item.get("robust_selection", {}).get("maximum_regret", math.inf)),
                    float(item.get("robust_selection", {}).get("mean_regret", math.inf)),
                    -item["summary"]["annualized_return"],
                    -item["summary"]["max_drawdown"],
                    item["candidate_id"],
                ),
            )[:8]
        )
    level_keys = [{tuple(sorted(choice.items())): i for i, choice in enumerate(level)} for level in levels]
    emitted, seen = 0, set()
    for row in seeds:
        cells = row["parameters"]
        base = tuple(
            level_keys[index].get(tuple(sorted({key: cells[key] for key in GROUPS[index][1]}.items())), 0)
            for index in range(5)
        )
        for left in range(5):
            for li in range(len(levels[left])):
                proposal = list(base)
                proposal[left] = li
                key = tuple(proposal)
                if key not in seen:
                    seen.add(key)
                    yield key
                    emitted += 1
                    if emitted >= limit:
                        return
            for right in range(left + 1, 5):
                for li, ri in itertools.product(range(len(levels[left])), range(len(levels[right]))):
                    proposal = list(base)
                    proposal[left], proposal[right] = li, ri
                    key = tuple(proposal)
                    if key not in seen:
                        seen.add(key)
                        yield key
                        emitted += 1
                        if emitted >= limit:
                            return


def _support_quota(total: int) -> dict[tuple[int, int], int]:
    patterns = [(left, right) for left in (1, 2, 3) for right in (1, 2, 3)]
    base, extra = divmod(total, len(patterns))
    return {pattern: base + (index < extra) for index, pattern in enumerate(patterns)}


class _CompactQueue:
    """Sized, repeatable queue without materializing every candidate dictionary."""

    def __init__(self, indices: np.ndarray, materialize: Callable[[int], dict[str, Any]]):
        self.indices = indices
        self.materialize = materialize

    def __len__(self) -> int:
        return len(self.indices)

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return (self.materialize(int(index)) for index in self.indices)


def _compact_fallback_rankings(
    *,
    directory: Path,
    stages: Sequence[tuple[str, list[list[dict[str, float]]]]],
    baseline_cells: dict[str, float],
    baseline: dict[str, Any],
    policy: RebalancePolicy,
    styles: set[str],
    protocol: Mapping[str, Any] = V13_PROTOCOL,
    require_diversification: bool = True,
) -> dict[str, Iterable[dict[str, Any]]]:
    """Provide a complete public order from compact screening shards.

    V13–V15 use this as a fallback after their retained frontier. V16 uses it
    as the default for every non-balanced style: finding a passing row in a
    smaller pool cannot establish the best row under that style's objective.
    Only known screening constraints apply; later full-review failures advance
    to the next row without a first-N cutoff.
    """
    shards: list[tuple[Path, list[list[dict[str, float]]], int]] = []
    total = 0
    for stage, levels in stages:
        for path in sorted((directory / f"screening-{stage}").glob("[0-9]*.npz")):
            payload = _load_npz(path)
            count = len(payload["identity"])
            if count:
                shards.append((path, levels, total))
                total += count
    if not total:
        return {style: iter(()) for style in styles}

    annual, drawdown, sharpe, turnover, severe, capture, distance = ([] for _ in range(7))
    supports, risks, identities = [], [], []
    for path, _, _ in shards:
        payload = _load_npz(path)
        annual.append(payload["annualized_return"])
        drawdown.append(payload["max_drawdown"])
        sharpe.append(payload["sharpe_ratio"])
        turnover.append(payload["turnover"])
        severe.append(payload["severe_drawdown_mean"])
        capture.append(payload["downside_capture_ratio"])
        distance.append(payload["distance"])
        supports.append(payload["support"])
        risk = payload["risk_passed"]
        if protocol.get("version") == "static-v16":
            risk = risk & payload["fx_stress_passed"]
        risks.append(risk)
        identities.append(payload["identity"])
    values = {
        "annual": np.concatenate(annual),
        "drawdown": np.concatenate(drawdown),
        "sharpe": np.nan_to_num(np.concatenate(sharpe), nan=-999.0),
        "turnover": np.concatenate(turnover),
        "severe": np.concatenate(severe),
        "capture": np.concatenate(capture),
        "distance": np.concatenate(distance),
        "support": np.concatenate(supports),
        "risk": np.concatenate(risks),
        "identity": np.concatenate(identities),
    }
    baseline_summary = baseline["summary"]
    eligible = values["risk"] & (
        (values["annual"] > float(baseline_summary["annualized_return"]) + 1e-10)
        | (values["sharpe"] > float(baseline_summary["sharpe_ratio"] or -999.0) + 1e-10)
    )
    allowed = (
        (values["support"][:, 0] >= 2) & (values["support"][:, 1] >= 2)
        if require_diversification
        else np.ones(total, dtype=np.bool_)
    )
    defensive = eligible & allowed & (
        values["severe"] <= float(baseline["severe_drawdown_mean"]) + 1e-12
    ) & (values["capture"] <= 100.0 + 1e-12)
    defensive_order = values["severe"]
    balanced = eligible & allowed & (
        values["annual"] >= float(baseline_summary["annualized_return"])
        + float(protocol["minimum_balanced_return_improvement"])
        - 1e-12
    ) & (values["sharpe"] >= float(baseline_summary["sharpe_ratio"] or -999.0) - 1e-12)
    growth = eligible & allowed & (
        values["annual"] >= float(baseline_summary["annualized_return"])
        + float(protocol["minimum_balanced_return_improvement"])
        - 1e-12
    )
    masks = {
        "少改动型": eligible & allowed,
        "稳健防守型": defensive,
        "全局均衡型": balanced,
        "收益增强型": growth,
        "结构精简型": eligible & allowed,
    }
    if require_diversification:
        masks["集中对照"] = eligible & ~allowed
    order_keys = {
        "少改动型": (values["distance"], values["turnover"], -values["annual"]),
        "稳健防守型": (defensive_order, values["capture"], -values["annual"], values["turnover"]),
        "全局均衡型": (-values["drawdown"], -values["sharpe"], -values["annual"], values["turnover"]),
        "收益增强型": (-values["annual"], -values["sharpe"], values["turnover"]),
        "结构精简型": (values["support"].sum(axis=1), -values["annual"], -values["sharpe"], values["turnover"]),
        "集中对照": (-values["annual"], -values["sharpe"]),
    }
    boundaries = np.asarray([item[2] for item in shards] + [total])
    shard_cache: dict[int, dict[str, np.ndarray]] = {}

    def materialize(index: int) -> dict[str, Any]:
        shard = int(np.searchsorted(boundaries, index, side="right") - 1)
        path, levels, offset = shards[shard]
        if shard not in shard_cache:
            shard_cache[shard] = _load_npz(path)
        payload = shard_cache[shard]
        local = index - offset
        indices = tuple(int(value) for value in payload["indices"][local])
        cells = _cells_from_indices(baseline_cells, levels, indices)
        allocation = allocation_from_cells(cells)
        return {
            "candidate_id": fingerprint({"allocation": allocation, "policy": policy.as_dict()}),
            "parameters": cells,
            "allocation": allocation,
            "policy": policy.as_dict(),
            "summary": {
                "annualized_return": float(values["annual"][index]),
                "max_drawdown": float(values["drawdown"][index]),
                "sharpe_ratio": float(values["sharpe"][index]),
                "turnover_subsequent": float(values["turnover"][index]),
            },
            "risk_review": {"passed": bool(values["risk"][index])},
            "severe_drawdown_mean": float(values["severe"][index]),
            "downside_capture_ratio": float(values["capture"][index]),
            "distance_from_baseline": float(values["distance"][index]),
        }

    output: dict[str, Iterable[dict[str, Any]]] = {}
    for style in styles:
        indices = np.flatnonzero(masks[style])
        keys = (*order_keys[style], values["identity"])
        ordered = indices[np.lexsort(tuple(key[indices] for key in reversed(keys)))]
        output[style] = _CompactQueue(ordered, materialize)
    return output


def _history_rows(spec: Mapping[str, object], policy: RebalancePolicy) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in spec.get("compatibility_inputs", []):
        path = Path(str(item["path"]))
        expected = str(item["sha256"])
        if _file_sha256(path) != expected:
            raise ValueError(f"历史候选 SHA-256 不一致：{path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        version = str(item["version"])
        sources = payload if version == "V9.3" else payload.get("representatives", [])
        for source in sources:
            reviewed = source.get("reviewed", source)
            if "parameters" in reviewed:
                rows.append(
                    {
                        "label": f"{version} {source.get('style', source.get('label', '候选'))}",
                        "parameters": reviewed["parameters"],
                        "policy": policy.as_dict(),
                    }
                )
    return rows


def _review_rows(
    rankings: Mapping[str, Iterable[dict[str, Any]]],
    *,
    inputs: BatchInputs,
    baseline: dict[str, Any],
    baseline_cells: dict[str, float],
    core_weight: float,
    formal_policy: RebalancePolicy,
    policy: RebalancePolicy,
    progress: Any,
    cache: dict[str, dict[str, Any]] | None = None,
    cache_directory: Path | None = None,
    cache_context_hash: str | None = None,
    workers: int = 1,
    protocol: Mapping[str, Any] = V13_PROTOCOL,
    classifier: Callable[..., dict[str, Any]] = candidate_tier,
    required_tier: str | None = None,
    review_enricher: Callable[..., dict[str, Any]] | None = None,
    style_target_counts: Mapping[str, int] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    cache = {} if cache is None else cache
    if cache_directory is not None:
        cache_directory.mkdir(parents=True, exist_ok=True)

    def cache_path(candidate_id: str) -> Path | None:
        return cache_directory / f"{candidate_id}.json.gz" if cache_directory is not None else None

    def load_cached(candidate_id: str) -> dict[str, Any] | None:
        if candidate_id in cache:
            return cache[candidate_id]
        path = cache_path(candidate_id)
        if path is None or not path.exists():
            return None
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict) or payload.get("cache_context_hash") != cache_context_hash:
            return None
        reviewed = payload.get("reviewed")
        if not isinstance(reviewed, dict):
            return None
        cache[candidate_id] = reviewed
        return reviewed

    def save_cached(candidate_id: str, reviewed: dict[str, Any]) -> None:
        cache[candidate_id] = reviewed
        path = cache_path(candidate_id)
        if path is not None:
            _atomic_json(
                path,
                {"cache_context_hash": cache_context_hash, "reviewed": reviewed},
                compress=True,
            )

    global _REVIEW_WORKER_CONTEXT
    _REVIEW_WORKER_CONTEXT = {
        "inputs": inputs,
        "baseline": baseline,
        "baseline_cells": baseline_cells,
        "core_weight": core_weight,
        "formal_policy": formal_policy,
        "policy": policy,
        "protocol": protocol,
        "review_enricher": review_enricher,
    }
    use_workers = max(1, min(int(workers), 4))
    context = multiprocessing.get_context("fork") if "fork" in multiprocessing.get_all_start_methods() else None
    executor = ProcessPoolExecutor(max_workers=use_workers, mp_context=context) if use_workers > 1 else None
    selected: list[dict[str, Any]] = []
    try:
        for style, rows in rankings.items():
            required = required_tier or ("集中对照" if style == "集中对照" else "默认推荐")
            target_count = max(1, int((style_target_counts or {}).get(style, 1)))
            selected_for_style = 0
            iterator = iter(rows)
            reviewed_count = 0
            while True:  # intentionally no arbitrary first-N truncation
                batch: list[dict[str, Any]] = []
                try:
                    for _ in range(use_workers * 2):
                        batch.append(next(iterator))
                except StopIteration:
                    pass
                if not batch:
                    break

                missing = [row for row in batch if load_cached(str(row["candidate_id"])) is None]
                if cache_directory is not None:
                    _write_research_status(
                        cache_directory.parent, state="running", phase="candidate_review",
                        review_progress={
                            "style": style, "completed_in_style": reviewed_count,
                            "batch_size": len(batch), "uncached_in_batch": len(missing),
                            "selected_in_style": selected_for_style,
                            "completed_cached_candidates": len(cache),
                        },
                        message=f"正在复核{style}第{reviewed_count + 1}至{reviewed_count + len(batch)}套。",
                    )
                if missing:
                    progress(
                        f"V13 完整稳健性复核：{style}，第 {reviewed_count + 1}–{reviewed_count + len(batch)} 套"
                    )
                    if executor is None:
                        outcomes = [_review_worker(row) for row in missing]
                    else:
                        outcomes = list(executor.map(_review_worker, missing))
                    for candidate_id, reviewed in outcomes:
                        save_cached(candidate_id, reviewed)

                for row in batch:
                    cid = str(row["candidate_id"])
                    reviewed = load_cached(cid)
                    if reviewed is None:  # pragma: no cover - guarded by the batch review above
                        raise RuntimeError(f"V13 candidate review cache missing: {cid}")
                    tier = classifier(reviewed, baseline, core_weight=core_weight, protocol=protocol)
                    if tier["tier"] != required:
                        continue
                    existing = next(
                        (item for item in selected if item["candidate_id"] == cid
                         and style not in (style_target_counts or {})
                         and item["style"] not in (style_target_counts or {})), None
                    )
                    if existing is None:
                        selected.append({**reviewed, "style": style, "classification": tier})
                    else:
                        existing["style"] = f"{existing['style']}／{style}"
                    selected_for_style += 1
                    if selected_for_style >= target_count:
                        break
                reviewed_count += len(batch)
                if selected_for_style >= target_count:
                    break
    finally:
        if executor is not None:
            executor.shutdown()
    for index, item in enumerate(selected):
        if cache_directory is not None:
            _write_research_status(
                cache_directory.parent, state="running", phase="candidate_review_bootstrap",
                review_progress={"style": item["style"], "selected_index": index + 1, "selected_count": len(selected)},
                message=f"对已选出的{item['style']}完成配对重抽样复核。",
            )
        progress(f"V13 配对重抽样复核：{item['style']}")
        replayed = _neighbour_rate(
            _full_review(
                inputs,
                item,
                baseline_cells,
                protocol=protocol,
                include_policy_comparison=False,
                bootstrap_draws=protocol["bootstrap_draws"],
                policy_override=policy,
                baseline_policy=policy,
            ),
            core_weight=core_weight,
            protocol=protocol,
        )
        if review_enricher is not None:
            replayed = review_enricher(
                reviewed=replayed,
                inputs=inputs,
                baseline=baseline,
                baseline_cells=baseline_cells,
                policy=policy,
                protocol=protocol,
            )
        four_way = [
            replay_record(inputs, parameters, rule)[0]
            for parameters, rule in (
                (baseline_cells, formal_policy),
                (item["parameters"], formal_policy),
                (baseline_cells, policy),
                (item["parameters"], policy),
            )
        ]
        selected[index] = {
            **replayed,
            "four_way": four_way,
            "style": item["style"],
            "classification": classifier(replayed, baseline, core_weight=core_weight, protocol=protocol),
        }
    return selected, cache


def _historical_audit(
    rows: list[dict[str, Any]],
    *,
    inputs: BatchInputs,
    baseline: dict[str, Any],
    baseline_nav: np.ndarray,
    baseline_cells: dict[str, float],
    policy: RebalancePolicy,
    formal_policy: RebalancePolicy,
    core_weight: float,
    protocol: Mapping[str, Any] = V13_PROTOCOL,
    classifier: Callable[..., dict[str, Any]] = candidate_tier,
    review_enricher: Callable[..., dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    audited = []
    for item in rows:
        record, replay = replay_record(inputs, item["parameters"], policy)
        record["allocation"] = allocation_from_cells(item["parameters"])
        record["severe_drawdown_mean"] = float(severe_drawdown_mean(replay["navs"])[0])
        record["downside_capture_ratio"] = float(downside_capture_ratio(replay["navs"], baseline_nav, inputs.dates)[0])
        reviewed = _neighbour_rate(
            _full_review(
                inputs,
                record,
                baseline_cells,
                protocol=protocol,
                include_policy_comparison=False,
                bootstrap_draws=0,
                policy_override=policy,
                baseline_policy=policy,
            ),
            core_weight=core_weight,
            protocol=protocol,
        )
        if review_enricher is not None:
            reviewed = review_enricher(
                reviewed=reviewed,
                inputs=inputs,
                baseline=baseline,
                baseline_cells=baseline_cells,
                policy=policy,
                protocol=protocol,
            )
        audited.append(
            {
                "label": item["label"],
                "parameters": item["parameters"],
                "summary": reviewed["summary"],
                "review": reviewed["review"],
                **(
                    {"robust_selection": reviewed["robust_selection"]}
                    if "robust_selection" in reviewed
                    else {}
                ),
                "severe_drawdown_mean": reviewed["severe_drawdown_mean"],
                "downside_capture_ratio": reviewed["downside_capture_ratio"],
                "classification": classifier(reviewed, baseline, core_weight=core_weight, protocol=protocol),
            }
        )
    return audited


def run_static_allocation_v13(
    spec: dict[str, Any],
    *,
    inputs: Mapping[str, object],
    config: Mapping[str, object],
    artifact_root: Path,
    batch_size: int = 1024,
    workers: int = 6,
    progress: Any = print,
    fixed_policy_override: RebalancePolicy | None = None,
    include_rebalancing_sensitivity: bool = True,
    run_contract_protocol: Mapping[str, Any] = V13_PROTOCOL,
    extra_implementation_paths: Sequence[Path] = (),
    research_version: str = "V13.1",
    rankings_factory: Callable[..., dict[str, list[dict[str, Any]]]] = _style_rankings,
    classifier: Callable[..., dict[str, Any]] = candidate_tier,
    required_tier: str | None = None,
    prefilter_hard_constraints: bool = False,
    historical_candidates_compete: bool = False,
    screening_enricher: Callable[..., list[dict[str, Any]]] | None = None,
    refinement_preparer: Callable[..., list[dict[str, Any]]] | None = None,
    compact_rankings_factory: Callable[..., dict[str, list[dict[str, Any]]]] | None = None,
    review_enricher: Callable[..., dict[str, Any]] | None = None,
    style_target_counts: Mapping[str, int] | None = None,
    representative_finalizer: Callable[..., list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    _validate_v13_contract(spec, protocol=run_contract_protocol)
    directory = artifact_root / str(spec["research_id"])
    directory.mkdir(parents=True, exist_ok=True)
    grid = dict(spec["parameter_grid"])
    budgets = _profile_budgets(grid, protocol=run_contract_protocol)
    _write_research_status(
        directory,
        research_id=spec["research_id"],
        state="running",
        phase="freeze_and_parity",
        profile=budgets["profile"],
        completed_stages=[],
        message="已冻结输入，正在检查批量与参考引擎一致性。",
    )
    contract = _run_contract(
        spec,
        inputs,
        directory,
        protocol=run_contract_protocol,
        extra_implementation_paths=extra_implementation_paths,
    )
    current = load_json_config(PORTFOLIO_STRATEGIES_CONFIG_PATH)
    if portfolio_config_hash(current) != portfolio_config_hash(config):
        raise ValueError("正式配置在读取行情后已变化；请重新开始研究")
    strategy = config["strategies"]["core_cny_multi_asset"]
    core_weight = float(config["portfolio_layer"]["core_weight"])
    fixed_satellite_gold = float(spec["constraints"].get("fixed_satellite_gold_weight", 0.0))
    prepared = prepare_portfolio_market_inputs(
        strategy=strategy,
        config=config,
        bars=inputs["bars"],
        calendars=inputs["calendars"],
        macro_frame=inputs["macro"],
        use_historical_proxies=True,
    )
    batch = BatchInputs(prepared)
    baseline_cells = cells_from_formal_core_strategy(strategy)
    policy = fixed_policy_override or _fixed_policy(core_weight)
    review_cache_context = fingerprint(
        {
            "run_contract": contract,
            "baseline_parameters": baseline_cells,
            "policy": policy.as_dict(),
            "core_weight": core_weight,
            "protocol": run_contract_protocol,
        }
    )
    formal_policy = replace(static_rebalance_policy_from_strategy(strategy), fixed_core_weight=core_weight)
    baseline, baseline_replay = replay_record(batch, baseline_cells, policy)
    baseline["allocation"] = allocation_from_cells(baseline_cells)
    baseline_nav = baseline_replay["navs"][0]
    baseline["severe_drawdown_mean"] = float(severe_drawdown_mean(baseline_nav)[0])
    baseline["downside_capture_ratio"] = 100.0
    parity_cache = directory / "engine-parity-cache.json"
    parity_key = fingerprint(
        {
            "snapshot": contract["input_snapshot_sha256"],
            "implementation": contract["implementation_hashes"],
            "policy": policy.as_dict(),
        }
    )
    if parity_cache.exists():
        cached = json.loads(parity_cache.read_text(encoding="utf-8"))
        if cached.get("key") != parity_key or not cached.get("passed"):
            raise ValueError("V13.1 一致性缓存与冻结合同不一致；请使用新的 research_id")
        parity = cached["result"]
    else:
        parity = scalar_parity(
            batch,
            [baseline["allocation"]],
            policies=[policy, _whole_policy(frequency="daily", absolute=0.03, relative=0.20, core_weight=core_weight)],
        )
        _atomic_json(parity_cache, {"key": parity_key, "passed": True, "result": parity})
    _write_research_status(directory, phase="pilot", message="正在执行或恢复代表性性能试跑。")
    gold_max = math.floor(
        (run_contract_protocol["max_total_gold_weight"] - fixed_satellite_gold) / core_weight * 100 + 1e-12
    )
    coarse_levels = parameter_block_levels(
        baseline_cells,
        cash_min=30,
        cash_max=55,
        gold_min=0,
        gold_max=gold_max,
        internal_step_pp=run_contract_protocol["coarse_internal_step_pp"],
    )
    fine_levels = parameter_block_levels(
        baseline_cells,
        cash_min=30,
        cash_max=55,
        gold_min=0,
        gold_max=gold_max,
        internal_step_pp=run_contract_protocol["fine_internal_step_pp"],
    )
    coarse_total = math.prod(len(level) for level in coarse_levels)
    coarse_parents = _feasible_parent_indices(
        coarse_levels,
        baseline_cells,
        core_weight=core_weight,
        fixed_satellite_gold=fixed_satellite_gold,
        protocol=run_contract_protocol,
    )
    fine_parents = _feasible_parent_indices(
        fine_levels,
        baseline_cells,
        core_weight=core_weight,
        fixed_satellite_gold=fixed_satellite_gold,
        protocol=run_contract_protocol,
    )
    coarse_generated_total = len(coarse_parents) * len(coarse_levels[3]) * len(coarse_levels[4])
    retention, seen = _Retention(), set()
    pilot = _screen_stage(
        name="pilot",
        index_rows=_stratified_indices(
            fine_levels,
            count=run_contract_protocol["pilot_accepted_budget"],
            seed=20260906,
            parent_indices=fine_parents if prefilter_hard_constraints else None,
        ),
        levels=fine_levels,
        baseline_cells=baseline_cells,
        inputs=batch,
        baseline=baseline,
        baseline_nav=baseline_nav,
        policy=policy,
        core_weight=core_weight,
        fixed_satellite_gold=fixed_satellite_gold,
        directory=directory,
        batch_size=batch_size,
        retention=retention,
        seen=seen,
        progress=progress,
        workers=workers,
        accepted_limit=run_contract_protocol["pilot_accepted_budget"],
        support_quota=_support_quota(run_contract_protocol["pilot_accepted_budget"]),
        protocol=run_contract_protocol,
        require_prevalidated=prefilter_hard_constraints,
        screening_enricher=screening_enricher,
    )
    pilot_fresh_seconds = float(pilot.get("fresh_compute_seconds", 0.0))
    # A resumed pilot measured only disk reads in older V13.1 runs.  It must
    # never be used as a synthetic replay throughput.  A recorded fresh run is
    # valid; otherwise leave the estimate unavailable rather than misleading.
    pilot_rate = (
        float(pilot["unique_replays"]) / pilot_fresh_seconds
        if pilot_fresh_seconds > 0.0
        else None
    )
    projected_minutes = (
        (
            (coarse_generated_total if prefilter_hard_constraints else coarse_total)
            + int(budgets["global_budget"])
            + int(budgets["maximum_rounds"]) * int(budgets["refinement_budget"])
        )
        / max(float(pilot_rate or 1e-9), 1e-9)
        / 60
        if pilot_rate is not None
        else None
    )
    if projected_minutes is not None and projected_minutes > run_contract_protocol["maximum_projected_minutes"]:
        raise ValueError(
            f"{research_version} 性能门槛未通过：预计 {projected_minutes:.1f} 分钟，"
            f"超过 {run_contract_protocol['maximum_projected_minutes']} 分钟"
        )
    _write_research_status(
        directory,
        phase="coarse",
        completed_stages=["pilot"],
        pilot={
            "fresh_compute_seconds": pilot_fresh_seconds,
            "restore_seconds": float(pilot.get("restore_seconds", 0.0)),
            "projected_minutes": projected_minutes,
        },
        message="性能试跑完成，正在搜索完整粗网格。",
    )
    stats = {
        "pilot": {**pilot, "projected_minutes_upper_bound": projected_minutes},
        "coarse_factorial": _screen_stage(
            name="coarse",
            index_rows=(
                _coarse_valid_indices(coarse_levels, coarse_parents)
                if prefilter_hard_constraints
                else _coarse_indices(coarse_levels)
            ),
            levels=coarse_levels,
            baseline_cells=baseline_cells,
            inputs=batch,
            baseline=baseline,
            baseline_nav=baseline_nav,
            policy=policy,
            core_weight=core_weight,
            fixed_satellite_gold=fixed_satellite_gold,
            directory=directory,
            batch_size=batch_size,
            retention=retention,
            seen=seen,
            progress=progress,
            workers=workers,
            protocol=run_contract_protocol,
            require_prevalidated=prefilter_hard_constraints,
            screening_enricher=screening_enricher,
        ),
    }
    _write_research_status(
        directory,
        phase="global_stratified",
        completed_stages=["pilot", "coarse"],
        stage_statistics=stats,
        message="粗网格完成，正在执行5个百分点分层细搜索。",
    )
    stats["global_stratified"] = _screen_stage(
        name="global",
        index_rows=_stratified_indices(
            fine_levels,
            count=int(budgets["global_budget"]),
            seed=20260907,
            parent_indices=fine_parents if prefilter_hard_constraints else None,
        ),
        levels=fine_levels,
        baseline_cells=baseline_cells,
        inputs=batch,
        baseline=baseline,
        baseline_nav=baseline_nav,
        policy=policy,
        core_weight=core_weight,
        fixed_satellite_gold=fixed_satellite_gold,
        directory=directory,
        batch_size=batch_size,
        retention=retention,
        seen=seen,
        progress=progress,
        workers=workers,
        accepted_limit=int(budgets["global_budget"]),
        support_quota=_support_quota(int(budgets["global_budget"])),
        protocol=run_contract_protocol,
        require_prevalidated=prefilter_hard_constraints,
        screening_enricher=screening_enricher,
    )
    if not stats["global_stratified"]["quota_complete"]:
        raise ValueError("V13.1 细网格九种持仓结构配额未完成，不能进入候选选择")
    last = retention.rows()
    if refinement_preparer is not None:
        last = refinement_preparer(last, baseline=baseline, protocol=run_contract_protocol)
    refinement_stats = []
    for round_number in range(int(budgets["maximum_rounds"])):
        indices_source = _refinement_indices(
            last, fine_levels, baseline_cells, limit=int(budgets["refinement_budget"])
        )
        indices = [
            value
            for value in indices_source
            if not prefilter_hard_constraints
            or _valid_cells(
                _cells_from_indices(baseline_cells, fine_levels, value),
                core_weight=core_weight,
                fixed_satellite_gold=fixed_satellite_gold,
                protocol=run_contract_protocol,
            )
        ]
        if not indices:
            refinement_stats.append(
                {"status": "exhausted", "unique_replays": 0, "reason": "当前Pareto邻域不再产生新的参数索引"}
            )
            break
        _write_research_status(
            directory,
            phase=f"refinement_{round_number + 1}",
            completed_stages=["pilot", "coarse", "global"],
            stage_statistics=stats,
            refinement_statistics=refinement_stats,
            message=f"正在执行第 {round_number + 1} 轮上下文精炼。",
        )
        stage = _screen_stage(
            name=f"refine-{round_number + 1}",
            index_rows=indices,
            levels=fine_levels,
            baseline_cells=baseline_cells,
            inputs=batch,
            baseline=baseline,
            baseline_nav=baseline_nav,
            policy=policy,
            core_weight=core_weight,
            fixed_satellite_gold=fixed_satellite_gold,
            directory=directory,
            batch_size=batch_size,
            retention=retention,
            seen=seen,
            progress=progress,
            workers=workers,
            protocol=run_contract_protocol,
            require_prevalidated=prefilter_hard_constraints,
            screening_enricher=screening_enricher,
        )
        refinement_stats.append(stage)
        if int(stage.get("new_unique_replays", stage["unique_replays"])) == 0:
            stage["status"] = "exhausted"
            stage["reason"] = "该轮全部候选已在前序阶段回放，未启动后续空转精炼"
            break
        current_rows = retention.rows()
        if refinement_preparer is not None:
            current_rows = refinement_preparer(
                current_rows,
                baseline=baseline,
                protocol=run_contract_protocol,
            )
        if {_allocation_identity(row["allocation"]) for row in current_rows} == {
            _allocation_identity(row["allocation"]) for row in last
        }:
            break
        last = current_rows
    candidates = retention.rows()
    _write_research_status(
        directory,
        phase="candidate_review",
        completed_stages=["pilot", "coarse", "global", *[f"refine-{index + 1}" for index in range(len(refinement_stats))]],
        stage_statistics=stats,
        refinement_statistics=refinement_stats,
        message="搜索完成，正在进行候选稳健性复核。",
    )
    # The baseline is always present, even if a syntactically duplicate cell
    # representation was normalised away during the global search.
    if not any(
        _allocation_identity(row["allocation"]) == _allocation_identity(baseline["allocation"]) for row in candidates
    ):
        candidates.append(
            {
                **baseline,
                "risk_review": {"passed": True, "checks": {}, "bad_years": []},
                "policy": policy.as_dict(),
                "distance_from_baseline": 0.0,
            }
        )
    history = _history_rows(spec, policy)
    if historical_candidates_compete:
        known = {_allocation_identity(row["allocation"]) for row in candidates}
        specs = window_specs(batch)
        for anchor in history:
            record, replay = replay_record(batch, anchor["parameters"], policy)
            identity = _allocation_identity(record["allocation"])
            if identity in known:
                continue
            record["severe_drawdown_mean"] = float(severe_drawdown_mean(replay["navs"])[0])
            record["downside_capture_ratio"] = float(
                downside_capture_ratio(replay["navs"], baseline_nav, batch.dates)[0]
            )
            record["distance_from_baseline"] = sum(
                abs(record["allocation"][key] - baseline["allocation"][key]) for key in record["allocation"]
            )
            record["risk_review"] = risk_checks(
                record["summary"], record["windows"], baseline["summary"], baseline["windows"], specs
            )
            record["historical_source"] = anchor["label"]
            candidates.append(record)
            known.add(identity)
    rankings = rankings_factory(
        candidates,
        baseline,
        core_weight=core_weight,
        protocol=run_contract_protocol,
    )
    if compact_rankings_factory is not None:
        rankings.update(
            compact_rankings_factory(
                directory=directory,
                stages=[
                    ("pilot", fine_levels),
                    ("coarse", coarse_levels),
                    ("global", fine_levels),
                    *[(f"refine-{index + 1}", fine_levels) for index in range(len(refinement_stats))],
                ],
                baseline_cells=baseline_cells,
                baseline=baseline,
                policy=policy,
                protocol=run_contract_protocol,
            )
        )
    if budgets["profile"] == "standard":
        result = {
            "research_version": research_version,
            "research_id": spec["research_id"],
            "generated_at": datetime.now(UTC).isoformat(),
            "protocol": run_contract_protocol,
            "protocol_hash": fingerprint(run_contract_protocol),
            "run_contract": contract,
            "source_snapshot": {
                "market_data_revision_id": inputs["market_data_revision_id"],
                "input_content_hash": contract["input_snapshot_sha256"],
                "frozen": True,
            },
            "config_hash": portfolio_config_hash(config),
            "sample": {"start": batch.dates[0].isoformat(), "end": batch.dates[-1].isoformat(), "valuation_days": len(batch.dates)},
            "baseline": baseline,
            "search": {
                "strategy": run_contract_protocol["search_strategy"],
                "profile": "standard",
                "coarse_factorial_rows": coarse_total,
                "coarse_hard_prefiltered_rows": coarse_total - coarse_generated_total,
                "coarse_generated_valid_rows": coarse_generated_total,
                "coarse_levels": [len(level) for level in coarse_levels],
                "fine_levels": [len(level) for level in fine_levels],
                "stage_statistics": stats,
                "refinement_statistics": refinement_stats,
                "total_unique_allocations": len(seen),
                "retained_pareto_candidates": len(candidates),
                "fixed_allocation_rule": policy.as_dict(),
                "search_complete": True,
                "review_complete": False,
                "next_required_action": "使用 thorough 档完成候选复核、历史审计和再平衡敏感性后，才可形成正式建议。",
            },
            "style_candidate_counts": {style: len(rows) for style, rows in rankings.items()},
            "representatives": [],
            "historical_compatibility": {"complete": False, "reason": "standard 档不执行历史防漏审计"},
            "engine_parity": parity,
            "writes_database": False,
            "writes_configuration": False,
            "writes_external_system": False,
        }
        _atomic_json(directory / "result.json", result)
        _write_research_status(
            directory,
            state="complete",
            phase="standard_complete",
            completed_stages=["pilot", "coarse", "global", "search_diagnosis"],
            stage_statistics=stats,
            refinement_statistics=refinement_stats,
            result_path=str(directory / "result.json"),
            message="标准档完成；未执行候选完整复核，因此不能发布正式建议。",
        )
        return result
    representatives, review_cache = _review_rows(
        rankings,
        inputs=batch,
        baseline=baseline,
        baseline_cells=baseline_cells,
        core_weight=core_weight,
        formal_policy=formal_policy,
        policy=policy,
        progress=progress,
        cache_directory=directory / "candidate-review-cache",
        cache_context_hash=review_cache_context,
        workers=workers,
        protocol=run_contract_protocol,
        classifier=classifier,
        required_tier=required_tier,
        review_enricher=review_enricher,
        style_target_counts=style_target_counts,
    )
    represented_styles = {
        style for item in representatives for style in str(item["style"]).split("／")
    }
    missing_styles = set(rankings) - represented_styles
    if missing_styles:
        # A compact shard is the complete screening record, whereas the
        # in-memory Pareto union is only the fast first queue.  Keep scanning
        # the former if a style has no fully robust representative.
        compact_rankings = _compact_fallback_rankings(
            directory=directory,
            stages=[
                ("pilot", fine_levels),
                ("coarse", coarse_levels),
                ("global", fine_levels),
                *[(f"refine-{index + 1}", fine_levels) for index in range(len(refinement_stats))],
            ],
            baseline_cells=baseline_cells,
            baseline=baseline,
            policy=policy,
            styles=missing_styles,
            protocol=run_contract_protocol,
            require_diversification=not prefilter_hard_constraints,
        )
        fallback_representatives, review_cache = _review_rows(
            compact_rankings,
            inputs=batch,
            baseline=baseline,
            baseline_cells=baseline_cells,
            core_weight=core_weight,
            formal_policy=formal_policy,
            policy=policy,
            progress=progress,
            cache=review_cache,
            cache_directory=directory / "candidate-review-cache",
            cache_context_hash=review_cache_context,
            workers=workers,
            protocol=run_contract_protocol,
            classifier=classifier,
            required_tier=required_tier,
            review_enricher=review_enricher,
            style_target_counts=style_target_counts,
        )
        representatives.extend(fallback_representatives)
    if representative_finalizer is not None:
        representatives = representative_finalizer(
            representatives,
            baseline=baseline,
            protocol=run_contract_protocol,
        )
    zero_cost_prepared = _zero_cost_prepared(prepared)
    for item in [baseline, *representatives]:
        no_cost = _run_static_replay(
            prepared=zero_cost_prepared,
            allocation=item["allocation"],
            policy=policy,
            start=batch.dates[0],
            end=batch.dates[-1],
            initial_capital=1_000_000.0,
            initial_build_at_start=True,
            decision_nav_budget=True,
        )
        item["annualized_cost_drag"] = max(
            0.0,
            float(no_cost["summary"]["annualized_return"]) - float(item["summary"]["annualized_return"]),
        )
    # Rule sensitivity is intentionally final-only, not part of allocation selection.
    sensitivity = []
    if include_rebalancing_sensitivity:
        for item in [baseline, *representatives]:
            for rule in _sensitivity_policies(core_weight):
                record, _ = replay_record(batch, item["parameters"], rule)
                sensitivity.append(
                    {"style": item.get("style", "正式基准"), "policy": rule.as_dict(), "summary": record["summary"]}
                )
    history_audit = _historical_audit(
        history,
        inputs=batch,
        baseline=baseline,
        baseline_nav=baseline_nav,
        baseline_cells=baseline_cells,
        policy=policy,
        formal_policy=formal_policy,
        core_weight=core_weight,
        protocol=run_contract_protocol,
        classifier=classifier,
        review_enricher=review_enricher,
    )
    search_complete = bool(stats["global_stratified"]["quota_complete"]) and all(
        item.get("status") != "incomplete" for item in refinement_stats
    )
    final_represented_styles = {
        style for item in representatives for style in str(item["style"]).split("／")
    }
    unrepresented_styles = sorted(set(rankings) - final_represented_styles)
    review_complete = bool(representatives) and bool(history_audit) and not unrepresented_styles
    result = {
        "research_version": research_version,
        "research_id": spec["research_id"],
        "generated_at": datetime.now(UTC).isoformat(),
        "protocol": run_contract_protocol,
        "protocol_hash": fingerprint(run_contract_protocol),
        "run_contract": contract,
        "source_snapshot": {
            "market_data_revision_id": inputs["market_data_revision_id"],
            "input_content_hash": contract["input_snapshot_sha256"],
            "frozen": True,
        },
        "config_hash": portfolio_config_hash(config),
        "sample": {
            "start": batch.dates[0].isoformat(),
            "end": batch.dates[-1].isoformat(),
            "valuation_days": len(batch.dates),
        },
        "baseline": baseline,
        "baseline_curve": [
            {"trade_date": day.isoformat(), "nav": float(nav)}
            for day, nav in zip(batch.dates, baseline_nav, strict=True)
        ],
        "search": {
            "strategy": run_contract_protocol["search_strategy"],
            "coarse_factorial_rows": coarse_total,
            "coarse_hard_prefiltered_rows": coarse_total - coarse_generated_total,
            "coarse_generated_valid_rows": coarse_generated_total,
            "coarse_levels": [len(level) for level in coarse_levels],
            "fine_levels": [len(level) for level in fine_levels],
            "stage_statistics": stats,
            "refinement_statistics": refinement_stats,
            "total_unique_allocations": len(seen),
            "retained_pareto_candidates": len(candidates),
            "compact_fallback_styles": sorted(missing_styles),
            "unrepresented_styles": unrepresented_styles,
            "fixed_allocation_rule": policy.as_dict(),
            "profile": budgets["profile"],
            "search_complete": search_complete,
            "review_complete": review_complete,
        },
        "representatives": representatives,
        "review_cache": {
            "completed_candidate_count": len(review_cache),
            "directory": str(directory / "candidate-review-cache"),
            "context_hash": review_cache_context,
        },
        "style_candidate_counts": {style: len(rows) for style, rows in rankings.items()},
        "rebalancing_sensitivity": sensitivity,
        "historical_compatibility": {"complete": True, "anchors": history_audit, "fresh_search_only": True},
        "engine_parity": parity,
        "proxy_identifiability": {
            "early_proxy_limitation": "563020 与 159209 在部分早期历史共用 515180；该段只能判断红利合计方向，不能识别两只产品的精确内部比例。",
            "all_real_common_start": next(
                item["start"].isoformat() for item in window_specs(batch) if item["id"] == "real_etf_common"
            ),
        },
        "writes_database": False,
        "writes_configuration": False,
        "writes_external_system": False,
    }
    _atomic_json(directory / "result.json", result)
    _write_research_status(
        directory,
        state="complete" if search_complete and review_complete else "incomplete",
        phase="complete" if search_complete and review_complete else "review_incomplete",
        completed_stages=["pilot", "coarse", "global", "candidate_review", "historical_audit"],
        stage_statistics=stats,
        refinement_statistics=refinement_stats,
        result_path=str(directory / "result.json"),
        message="研究计算结束；请运行 review 进行发布前审计。",
    )
    return result
