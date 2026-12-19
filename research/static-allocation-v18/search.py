"""Fresh structured search. Freeze all stages, then rank the unique union once."""

import argparse
import itertools
import multiprocessing
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from design import ADOPTED, FINE, PILOT, ROUNDS, SEED, SPEC, canonical, coarse, decode, encode, expand, panel, sample
from source import HERE, LIB, LOCAL, POLICY, ROOT, ctx, directory, market, read, save, sha  # isort: split

from alphanexus.backtest.static_allocation_parameters import allocation_from_cells, fingerprint
from alphanexus.backtest.static_allocation_v10 import downside_capture_ratio, severe_drawdown_mean
from alphanexus.backtest.static_allocation_v16 import _regret_values
from review import risk_batch, rolling
from screen import entry, real_pass, valid

from investment_assistant.artifact_jobs import job

# Columns of the compact, immutable candidate ledger.
ANNUAL, DD, SHARPE, TURN, SEVERE, CAPTURE, DIST, GENERAL, BALANCED = range(9)


def init(x, b):
    global INPUT, BASE
    INPUT, BASE = x, b


def measure(task):
    name, keys, path = task
    x = INPUT
    codes = [decode(k) for k in keys]
    if not all(valid(c) for c in codes):
        raise ValueError("invalid allocation in generation")
    alloc = [allocation_from_cells(c) for c in [BASE, *codes]]
    s, w, checks, nav = risk_batch(x, alloc)
    severe = severe_drawdown_mean(nav)
    capture = downside_capture_ratio(nav, nav[0], x.dates)
    metrics = np.zeros((len(codes), 15), dtype=float)
    stages = [k for k in w[0] if k.startswith("stage_")]
    for i in range(1, len(s)):
        a = s[i]
        row = metrics[i - 1]
        row[:7] = [
            a["annualized_return"],
            a["max_drawdown"],
            a["sharpe_ratio"],
            a["turnover_subsequent"],
            severe[i],
            capture[i],
            sum(abs(alloc[i][k] - v) for k, v in alloc[0].items()) / 2,
        ]
        row[GENERAL] = bool(
            checks[i]["passed"]
            and real_pass(w[i], w[0])
            and (
                a["annualized_return"] > s[0]["annualized_return"] + 1e-10
                or a["sharpe_ratio"] > s[0]["sharpe_ratio"] + 1e-10
            )
            and min(
                [
                    a["max_drawdown"] - s[0]["max_drawdown"],
                    *[w[i][k]["max_drawdown"] - w[0][k]["max_drawdown"] for k in stages],
                ]
            )
            >= -0.015 - 1e-12
        )
        row[BALANCED] = row[GENERAL] and entry(a, s[0])
    picks = np.flatnonzero(metrics[:, BALANCED])
    if picks.size:
        tail, worst, _ = rolling(x, nav[np.r_[0, picks + 1]])
        metrics[picks, BALANCED] = worst[1:] >= -0.015 - 1e-12
        metrics[picks, 9:15:2] = metrics[picks, :3] - [
            s[0]["annualized_return"],
            s[0]["max_drawdown"],
            s[0]["sharpe_ratio"],
        ]
        metrics[picks, 10:15:2] = tail[1:]
    payload = dict(keys=np.array(keys, dtype=np.uint8), metrics=metrics)
    if name == "pilot":
        payload["blocks"] = np.column_stack(
            [r.mean(axis=1) for r in np.array_split(np.diff(np.log(nav[1:]), axis=1), 12, axis=1)]
        )
    if not np.isfinite(metrics).all():
        raise ValueError("nonfinite ledger")
    tmp = path.with_suffix(".part")
    with tmp.open("wb") as f:
        np.savez(f, **payload)
    tmp.replace(path)
    return dict(
        sha=sha(path), count=len(keys), balanced=int(metrics[:, BALANCED].sum()), general=int(metrics[:, GENERAL].sum())
    )


def ledger(out, manifest):
    kk, mm = [], []
    for name in sorted(manifest):
        p = out / "shards" / name
        if p.parent.resolve() != (out / "shards").resolve() or sha(p) != manifest[name]["sha"]:
            raise ValueError("ledger mismatch")
        with np.load(p, allow_pickle=False) as a:
            kk.append(a["keys"])
            mm.append(a["metrics"])
    return np.concatenate(kk), np.concatenate(mm)


def order(m, indices, *scores):
    return indices[np.lexsort(tuple(s[indices] for s in scores[::-1]))]


def queues(m, b):
    g = np.flatnonzero(m[:, GENERAL])
    growth = g[m[g, ANNUAL] >= b[ANNUAL] + 0.005 - 1e-12]
    defense = g[(m[g, SEVERE] <= b[SEVERE] + 1e-12) & (m[g, CAPTURE] <= 100 + 1e-12)]
    return dict(
        close=order(m, g, m[:, DIST], m[:, TURN], -m[:, ANNUAL]),
        defensive=order(m, defense, m[:, SEVERE], m[:, CAPTURE], -m[:, ANNUAL], m[:, TURN]),
        growth=order(m, growth, -m[:, ANNUAL], -m[:, SHARPE], m[:, TURN]),
    )


def seeds(out, manifest, b):
    keys, m = ledger(out, manifest)
    q = queues(m, b)
    idx = np.flatnonzero(m[:, BALANCED])
    if not idx.size:
        raise ValueError("no viable starting points")
    _, g, *_, maxima = _regret_values(m[idx, 9:], SPEC["protocol"]["regret_scales"])
    ranked = idx[np.lexsort((g.mean(axis=1), maxima))]
    # Interleave objectives. They are proposals only, with no authority to set the final ideal.
    lists = [ranked, ranked[1::2], q["defensive"], q["growth"], q["close"]]
    seen = set()
    for group in itertools.zip_longest(*[a[:4096] for a in lists]):
        for i in group:
            if i is not None and i not in seen:
                seen.add(i)
                yield tuple(map(int, keys[i]))


def plan_for(home, info, b):
    files = [
        *HERE.glob("*.py"),
        *LIB.glob("*.py"),
        LIB / "h10.json",
        ctx.ENGINE / "provenance.json",
        ctx.ENGINE / "run.py",
        ctx.ENGINE / "portfolio_strategies.json",
        ROOT / "src/investment_assistant/static_snapshot.py",
    ]
    return dict(
        protocol=SPEC,
        baseline=b,
        adopted=decode(ADOPTED),
        source=info,
        home=str(home.relative_to(ROOT)),
        files={
            str(p.relative_to(ROOT)): sha(p)
            for p in sorted(files)
            if p.name in ("source.py", "design.py", "search.py") or p.parent != HERE
        },
        policy=POLICY.as_dict(),
        report_currency="CNY",
        core=0.8,
    )


def generate(out, home, resume, workers):
    start = time.monotonic()
    x, b, calendar, info = market(home)
    print("validated", info, flush=True)
    plan = plan_for(home, info, b)
    if resume:
        if fingerprint(read(out / "plan.json")) != fingerprint(plan) or (out / "search.json").exists():
            raise ValueError("identity changed or already complete")
    else:
        out.mkdir(parents=True, exist_ok=False)
        (out / "shards").mkdir()
        save(out / "plan.json", plan)
        save(out / "calendar.json.gz", calendar)
    init(x, b)
    base_path = out / "shards" / "baseline.npz"
    ref = (
        measure(("base", [encode(b)], base_path)) if not resume or not base_path.exists() else dict(sha=sha(base_path))
    )
    with np.load(base_path, allow_pickle=False) as z:
        baseline = z["metrics"][0]
    progress = out / "progress.json"
    prev = read(progress) if resume and progress.exists() else {}
    manifest = {}
    seen = set()
    stages = {}
    with ProcessPoolExecutor(
        max_workers=workers, initializer=init, initargs=(x, b), mp_context=multiprocessing.get_context("spawn")
    ) as pool:

        def run(name, stream):
            initial = len(seen)
            attempted = 0
            todo = []
            part = []
            for k in stream:
                attempted += 1
                if k != canonical(k):
                    raise ValueError("noncanonical key")
                if k in seen:
                    continue
                seen.add(k)
                part.append(k)
                if len(part) == 2048:
                    todo.append(part)
                    part = []
            if part:
                todo.append(part)
            jobs = []
            for i, part in enumerate(todo):
                path = out / "shards" / f"{name}-{i:04}.npz"
                if path.name in prev:
                    if sha(path) != prev[path.name]["sha"]:
                        raise ValueError("cache changed")
                    with np.load(path, allow_pickle=False) as z:
                        if not np.array_equal(z["keys"], part):
                            raise ValueError("wrong batch")
                    manifest[path.name] = prev[path.name]
                else:
                    jobs.append((name, part, path))
            for task, result in zip(jobs, pool.map(measure, jobs), strict=True):
                manifest[task[2].name] = result
                if len(manifest) % 10 == 0:
                    save(progress, manifest)
                    print(
                        datetime.now(UTC),
                        name,
                        len(manifest),
                        sum(z["count"] for z in manifest.values()),
                        round(time.monotonic() - start, 1),
                        flush=True,
                    )
            save(progress, manifest)
            stages[name] = dict(
                generated=attempted, unique=len(seen) - initial, elapsed_to_here=time.monotonic() - start
            )
            print(name, stages[name], flush=True)

        run("pilot", sample(PILOT, SEED, seen))
        run("coarse", coarse())
        run("fine", sample(FINE, SEED + 1, seen))
        run("questions", itertools.chain([ADOPTED], (k for _, k in panel())))
        for j in range(len(ROUNDS)):
            run(f"refine{j + 1}", expand(seeds(out, manifest, baseline), b, seen, j))
    if sum(z["count"] for z in manifest.values()) != len(seen):
        raise ValueError("incomplete field")
    save(
        out / "search.json",
        dict(
            stages=stages,
            unique=len(seen),
            elapsed=time.monotonic() - start,
            progress=sha(progress),
            baseline=baseline.tolist(),
            reference=ref,
            plan=sha(out / "plan.json"),
            stop="declared budgets",
            resumed=resume,
        ),
    )
    print("completed", len(seen), flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("--home", type=Path, default=LOCAL / "static-data")
    ap.add_argument("--workers", type=int, choices=range(1, 7), default=6)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--authorize-full-search", action="store_true", required=True)
    args = ap.parse_args()
    with job(ROOT / "data/artifact-store", "core-fresh-search", 1024**3):
        generate(directory(args.name), args.home.absolute(), args.resume, args.workers)
