"""Replay a fixed V16 field without reusing its scores, filters, or finalists as seeds."""

import argparse
import hashlib
import multiprocessing
import platform
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from context import ENGINE, FROZEN, HERE, LOCAL, POLICY, ROOT, P, prepare, read, save, sha  # isort: split

from alphanexus.backtest.static_allocation_batch import batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import (
    allocation_from_cells,
    fingerprint,
    has_whole_percentage_parameters,
    neighbours,
)
from alphanexus.backtest.static_allocation_v9 import array_window_metrics, replay_record, risk_checks, window_specs
from alphanexus.backtest.static_allocation_v13_research import (
    _allocation_identity,
    _cells_from_indices,
    _valid_cells,
    parameter_block_levels,
)
from availability import windows

from investment_assistant.artifact_jobs import job


def valid(c):
    return has_whole_percentage_parameters(c) and _valid_cells(c, core_weight=0.8, fixed_satellite_gold=0, protocol=P)


def identity(c):
    return _allocation_identity(allocation_from_cells(c))


def nearby(c, base, steps=(1, 2)):
    return [v for step in steps for v in neighbours(c, base, step / 100) if valid(v)]


def variants(c, share=10):
    """Keep both integer solutions in a tie. Never force acceptance of a variant."""
    total = round(100 * (c["O8"] + c["O9"]))
    if total == 0:
        return []
    x = (100 - share) * round(c["O8"] * 100)
    closest = [i for i in range(101 - share) if 2 * abs(i * total - x) <= total]
    return [dict(c, O8=i / 100, O9=(100 - share - i) / 100, O10=share / 100) for i in closest]


def local_domain(controls):
    # Neighbourhood is deliberately separate from the fixed million-row field.
    base = controls["base"]
    pool = {}
    for name, c in controls.items():
        if name == "base":
            continue
        for v in [c, *variants(c), *nearby(c, base, (1, 2, 5))]:
            pool[identity(v)] = v
            for w in nearby(v, base, (1, 2, 5)):
                pool[identity(w)] = w
    return list(pool.values())


def per_row(values, i):
    return {k: {m: float(a[i]) for m, a in row.items()} for k, row in values.items()}


def safety_deltas(x, paths, base):
    worst = np.full(len(paths), np.inf)
    for h in P["rolling_months"]:
        for first, last in windows(x.dates, h):

            def drawdown(navs, first=first, last=last):
                v = navs[:, first : last + 1]
                return (v / np.maximum.accumulate(v, axis=1) - 1).min(axis=1)

            worst = np.minimum(worst, drawdown(paths) - drawdown(base[None, :])[0])
    return worst


def entry(row, base):
    return all(
        row[k] is not None and row[k] - base[k] >= P["minimum_balanced_" + m + "_improvement"] - 1e-12
        for k, m in (("annualized_return", "return"), ("max_drawdown", "drawdown"), ("sharpe_ratio", "sharpe"))
    )


def real_pass(row, base):
    a, b = row["real_etf_common"], base["real_etf_common"]
    return not all(a[k] < b[k] - 1e-10 for k in ("cumulative_return", "max_drawdown"))


def early(x, cells, baseline, base_nav, *, keep_all=False):
    """Only eliminate on necessary conditions. No ideal point or Pareto reduction here."""
    if not cells:
        return [], [], []
    result = replay_batch(x, [allocation_from_cells(c) for c in cells], POLICY)
    summaries = batch_summaries(x, result)
    specs = window_specs(x)
    vals = array_window_metrics(x, result["navs"], specs)
    reasons = []
    indices = []
    rows = []
    for i, s in enumerate(summaries):
        w = per_row(vals, i)
        b = baseline["windows"]
        reason = "review"
        if not entry(s, baseline["summary"]):
            reason = "entry"
        elif not risk_checks(s, w, baseline["summary"], b, specs)["passed"]:
            reason = "risk"
        elif not real_pass(w, b):
            reason = "real"
        elif (
            min(w[k]["max_drawdown"] - b[k]["max_drawdown"] for k in b if k.startswith("stage_"))
            < -P["recommendation_drawdown_allowance"] - 1e-12
        ):
            reason = "stage"
        reasons.append(reason)
        if keep_all or reason == "review":
            indices.append(i)
    if indices:
        worst = safety_deltas(x, result["navs"][indices], base_nav)
        for i, value in zip(indices, worst, strict=True):
            if reasons[i] == "review" and value < -P["recommendation_drawdown_allowance"] - 1e-12:
                reasons[i] = "rolling"
            if keep_all or reasons[i] == "review":
                rows.append(cells[i])
    return rows, reasons, summaries


def initialize(x, base):
    global STATE
    b, r = replay_record(x, base, POLICY)
    levels = {
        s: parameter_block_levels(base, cash_min=30, cash_max=55, gold_min=0, gold_max=12, internal_step_pp=s)
        for s in (25, 5)
    }
    STATE = x, b, r["navs"][0], levels


def shard(task):
    source, signature, step, out = task
    x, b, nav, levels = STATE
    if sha(source) != signature:
        raise ValueError(f"source shard changed {source}")
    with np.load(source, allow_pickle=False) as z:
        ids = z["identity"]
        rows = [_cells_from_indices(b["parameters"], levels[step], i) for i in z["indices"]]
    if len(ids) != len(rows) or any(
        identity(c).encode() != key or not valid(c) for key, c in zip(ids, rows, strict=True)
    ):
        raise ValueError(f"identity or constraint mismatch {source}")
    passed, reasons, summaries = early(x, rows, b, nav)
    tmp = out.with_suffix(".part")
    with tmp.open("wb") as f:
        np.savez(
            f,
            identity=ids,
            reason=np.asarray(reasons, dtype="S8"),
            metrics=np.array(
                [[s[k] for k in ("annualized_return", "max_drawdown", "sharpe_ratio")] for s in summaries], dtype=float
            ),
        )
    tmp.replace(out)
    return dict(hash=sha(out), n=len(ids), passed=passed, counts=dict(Counter(reasons)))


def tasks(prior, out):
    search = read(prior / "result.json")["search"]
    stages = ["pilot", "coarse", "global", *[f"refine-{i + 1}" for i in range(len(search["refinement_statistics"]))]]
    queue = {}
    for stage in stages:
        d = prior / ("screening-" + stage)
        manifest = read(d / "stage-manifest.json")
        if (
            manifest["status"] != "complete"
            or sum(e["rows"] for e in manifest["shards"].values()) != manifest["unique_replays"]
        ):
            raise ValueError(f"incomplete stage {stage}")
        for e in sorted(manifest["shards"].values(), key=lambda r: r["path"]):
            path = Path(e["path"])
            if len(path.parts) != 1 or path.suffix != ".npz":
                raise ValueError("unsafe shard path")
            name = stage + "-" + str(path)
            queue[name] = (d / path, e["sha256"], 25 if stage == "coarse" else 5, out / name)
    return queue, search["total_unique_allocations"]


def contract(home, prior, mode):
    x, original, controls, audit, snapshot, revision = prepare(home, prior)
    files = [HERE / n for n in ("availability.py", "context.py", "screen.py", "h10.json")]
    files += [ENGINE / n for n in ("run.py", "provenance.json", "portfolio_strategies.json")]
    files += [FROZEN / n for n in ("spec.json", "result.json.gz", "human-correction-audit.json")]
    files += [
        snapshot / "manifest.json",
        prior / "result.json",
        prior / "spec.json",
        ROOT / "src/investment_assistant/static_snapshot.py",
    ]
    if mode == "field":
        files.extend(sorted(prior.glob("screening-*/stage-manifest.json")))
    plan = dict(
        mode=mode,
        version="V17",
        prior=str(prior.relative_to(ROOT)),
        home=str(home.relative_to(ROOT)),
        inputs={str(p.relative_to(ROOT)): sha(p) for p in files},
        revision=revision,
        frozen_input_reuse=dict(
            path=str((snapshot / "input-snapshot.json.gz").relative_to(ROOT)),
            sha256=sha(snapshot / "input-snapshot.json.gz"),
            source_research_id=snapshot.parent.name,
        ),
        sample=[str(x.dates[0]), str(x.dates[-1]), len(x.dates)],
        controls=controls,
        policy=POLICY.as_dict(),
        inherited=P,
        availability="Latest H10 listing, next SOFR session proxy, Shibor on date. Effective strictly after.",
        overrides=[
            "Same complete 24/36 month windows for ranking and safety",
            "Whole-point feasible neighbours only",
            "V16 balanced entry AND strong gates before global ideal, dominance and 27 scales. Float64.",
            "Local two moves of 1/2/5pp and closest integer A500 10% variants. Separate field and controls.",
            "Fixed-field comparison only. No promotion, uniqueness claim, or independent future evaluation.",
        ],
        runtime=[np.__version__, platform.python_version()],
    )
    return x, original, controls, audit, plan


def screen(args):
    out = LOCAL / "static-allocation-full" / args.name
    if not args.name.startswith("v17-") or Path(args.name).name != args.name or out.is_symlink():
        raise ValueError("new v17-... experiment name required")
    if args.mode == "field" and not args.authorize_full_search:
        raise ValueError("full field requires explicit authorization")
    start = time.monotonic()
    prior = args.prior.resolve()
    x, original, controls, audit, plan = contract(args.home.absolute(), prior, args.mode)
    if args.resume:
        if fingerprint(plan) != fingerprint(read(out / "plan.json")) or (out / "screen.json").exists():
            raise ValueError("identity changed or screen complete")
    else:
        out.mkdir(parents=True, exist_ok=False)
        save(out / "plan.json", plan)
        save(out / "availability.json.gz", audit)
    b, r = replay_record(x, controls["base"], POLICY)
    rows = list(controls.values())
    original_stats = batch_summaries(original, replay_batch(original, [allocation_from_cells(c) for c in rows], POLICY))
    _, reasons, stats = early(x, rows, b, r["navs"][0], keep_all=True)
    data = {
        "controls": {
            k: dict(original=a, corrected=v, first_gate=g)
            for k, a, v, g in zip(controls, original_stats, stats, reasons, strict=True)
        }
    }
    save(out / "controls.json", data["controls"])
    print(
        "controls",
        [(k, round(d["corrected"]["annualized_return"], 6), d["first_gate"]) for k, d in data["controls"].items()],
        flush=True,
    )
    if args.mode != "stability":
        rows = local_domain(controls)
        passed, reasons, _ = early(x, rows, b, r["navs"][0])
        data["local"] = dict(n=len(rows), counts=dict(Counter(reasons)), passed=passed)
        print("local", len(rows), Counter(reasons), flush=True)
    if args.mode == "field":
        d = out / "cache"
        d.mkdir(exist_ok=args.resume)
        queue, total = tasks(prior, d)
        manifest = out / "progress.json"
        completed = read(manifest) if args.resume and manifest.exists() else {}
        if any(
            name not in queue or sha(d / name) != info["hash"] or sha(queue[name][0]) != queue[name][1]
            for name, info in completed.items()
        ):
            raise ValueError("cache or input mismatch")
        todo = [k for k in queue if k not in completed]
        with ProcessPoolExecutor(
            max_workers=args.workers,
            initializer=initialize,
            initargs=(x, controls["base"]),
            mp_context=multiprocessing.get_context("spawn"),
        ) as pool:
            for key, info in zip(todo, pool.map(shard, [queue[k] for k in todo]), strict=True):
                completed[key] = info
                if len(completed) % 10 == 0 or len(completed) == len(queue):
                    save(manifest, completed)
                    print(
                        datetime.now(UTC),
                        "shards",
                        len(completed),
                        len(queue),
                        "seconds",
                        round(time.monotonic() - start, 1),
                        flush=True,
                    )
        ids = []
        passed = []
        counts = Counter()
        for name, info in completed.items():
            with np.load(d / name, allow_pickle=False) as z:
                ids.append(z["identity"])
            passed.extend(info["passed"])
            counts.update(info["counts"])
        all_ids = np.concatenate(ids)
        if len(all_ids) != total or len(np.unique(all_ids)) != total or sum(counts.values()) != total:
            raise ValueError("missing or duplicate field rows")
        data["field"] = dict(
            n=total,
            counts=dict(counts),
            passed=passed,
            cache_sha256=sha(manifest),
            universe_sha256=hashlib.sha256(np.sort(all_ids).tobytes()).hexdigest(),
            matched={k: bool(np.any(all_ids == identity(c).encode())) for k, c in controls.items()},
        )
    save(
        out / "screen.json",
        dict(
            **data,
            elapsed=time.monotonic() - start,
            plan_sha256=sha(out / "plan.json"),
            availability_sha256=sha(out / "availability.json.gz"),
            resumed=args.resume,
        ),
    )
    print("finished", out, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--mode", choices=["stability", "local", "field"], required=True)
    parser.add_argument("--prior", type=Path, required=True)
    parser.add_argument("--home", type=Path, default=LOCAL / "static-data")
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=6)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--authorize-full-search", action="store_true")
    args = parser.parse_args()
    with job(ROOT / "data/artifact-store", "static-v17-screen", 512 * 1024**2):
        screen(args)
