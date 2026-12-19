"""Full V17 balanced gates, using the versioned simulator and the same gate for every contender."""

import argparse
import itertools
import multiprocessing
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from availability import windows
from context import LOCAL, POLICY, ROOT, P, read, save, sha  # isort: split

from alphanexus.backtest.static_allocation_batch import batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import allocation_from_cells, fingerprint
from alphanexus.backtest.static_allocation_v9 import array_window_metrics, risk_checks, window_specs
from alphanexus.backtest.static_allocation_v16 import (
    ROBUST_KEYS,
    _fx_stressed_inputs,
    _pareto_indices,
    _regret_values,
    _tail_mean,
    _window_metrics,
    candidate_tier_v16,
)
from screen import contract, entry, identity, nearby, per_row, real_pass, variants

from investment_assistant.artifact_jobs import job

STRESSES = [(1, ()), (2, ()), (0, ("CNY",)), (0, ("USD",)), (0, ("CNY", "USD"))]


def rolling(x, navs):
    tails = []
    deltas = []
    starts = []
    for h in P["rolling_months"]:
        series = []
        for a, b in windows(x.dates, h):
            values = np.column_stack(_window_metrics(x, navs, a, b))
            series.append(values - values[0])
            deltas.append(series[-1][:, 1])
            starts.append([h, str(x.dates[a + 1]), str(x.dates[b])])
        tails.append(
            np.column_stack(
                [_tail_mean(np.column_stack([v[:, i] for v in series]), P["rolling_tail_share"]) for i in range(3)]
            )
        )
    matrix = np.column_stack(deltas)
    if not np.isfinite(tails).all():
        raise ValueError("nonfinite rolling metric")
    return np.minimum.reduce(tails), matrix.min(axis=1), [starts[i] for i in matrix.argmin(axis=1)]


def risk_batch(x, allocations, pressure=0, cuts=()):
    r = replay_batch(x, allocations, POLICY, pressure=pressure, rate_cut=cuts)
    summaries = batch_summaries(x, r)
    specs = window_specs(x)
    vals = array_window_metrics(x, r["navs"], specs)
    w = [per_row(vals, i) for i in range(len(allocations))]
    checks = [risk_checks(s, v, summaries[0], w[0], specs) for s, v in zip(summaries, w, strict=True)]
    return summaries, w, checks, r["navs"]


def stress(x, allocations):
    cases = [{} for _ in allocations]
    for pressure, cuts in STRESSES:
        s, _, checks, _ = risk_batch(x, allocations, pressure, cuts)
        label = f"cost{pressure}" if pressure else "+".join(cuts)
        for d, item, check in zip(cases, s, checks, strict=True):
            d[label] = bool(
                check["passed"] and not all(item[k] < s[0][k] - 1e-10 for k in ("annualized_return", "max_drawdown"))
            )
    fx = [{} for _ in allocations]
    for rate in P["fx_appreciation_hard"]:
        stressed = _fx_stressed_inputs(x, rate)
        s = batch_summaries(stressed, replay_batch(stressed, allocations, POLICY))
        for d, item in zip(fx, s, strict=True):
            d[str(rate)] = all(
                item[k] is not None and item[k] >= s[0][k] - 1e-12 for k in ("annualized_return", "sharpe_ratio")
            )
    return cases, fx


def worker_init(x, base):
    global INPUT, BASE
    INPUT, BASE = x, base


def review_batch(cells):
    x = INPUT
    allocations = [allocation_from_cells(c) for c in [BASE, *cells]]
    summaries, w, checks, navs = risk_batch(x, allocations)
    tails, worst, period = rolling(x, navs)
    scenarios, fx = stress(x, allocations)
    base = {"summary": summaries[0], "windows": w[0]}
    result = {}
    for i, c in enumerate(cells, 1):
        real = real_pass(w[i], w[0])
        s = summaries[i]
        full = [s[k] - summaries[0][k] for k in ("annualized_return", "max_drawdown", "sharpe_ratio")]
        metrics = np.column_stack((full, tails[i])).ravel().tolist()
        result[identity(c)] = dict(
            parameters=c,
            summary=s,
            windows=w[i],
            metrics=metrics,
            entry=entry(s, summaries[0]),
            risk=checks[i],
            real=real,
            stress=scenarios[i],
            fx=fx[i],
            worst=float(worst[i]),
            period=period[i],
        )
    return base, result


def neighbour_batch(rows):
    cells = [BASE, *rows]
    _, _, checks, _ = risk_batch(INPUT, [allocation_from_cells(c) for c in cells])
    return [bool(check["passed"]) for check in checks[1:]]


def classify(row, base, passes):
    rate = sum(passes) / len(passes) if passes else None
    review = dict(
        passed=row["risk"]["passed"] and row["real"] and all(row["stress"].values()),
        neighbour_pass_rate=rate,
        rolling_summary={"worst_drawdown_delta": row["worst"]},
    )
    payload = dict(**row, review=review, robust_selection={"fx_stress_passed": all(row["fx"].values())})
    tier = candidate_tier_v16(payload, base, core_weight=0.8, protocol=P)
    row.update(
        **tier,
        neighbours=len(passes),
        neighbour_rate=rate,
        eligible=bool(row["entry"] and tier["strong_recommendation_passed"]),
    )


def evaluate(x, base, domain, workers):
    records = {}
    refs = {}
    unique = {}
    with ProcessPoolExecutor(
        max_workers=workers,
        initializer=worker_init,
        initargs=(x, base),
        mp_context=multiprocessing.get_context("spawn"),
    ) as pool:
        baseline = None
        for b, chunk in pool.map(review_batch, itertools.batched(domain.values(), 1024)):
            if baseline is not None and baseline != b:
                raise ValueError("inconsistent batch baseline")
            baseline = b
            records.update(chunk)
        if records.keys() != domain.keys():
            raise ValueError("missing reviews")
        print("stress reviewed", len(records), flush=True)
        for key, c in domain.items():
            refs[key] = []
            for v in nearby(c, base):
                index = tuple(v[k] for k in sorted(v))
                refs[key].append(unique.setdefault(index, len(unique)))
        keys = sorted(base)
        cells = (dict(zip(keys, v, strict=True)) for v in unique)
        print("valid neighbour visits", sum(map(len, refs.values())), "unique", len(unique), flush=True)
        passes = list(itertools.chain.from_iterable(pool.map(neighbour_batch, itertools.batched(cells, 2048))))
        for key, row in records.items():
            classify(row, baseline, [passes[i] for i in refs[key]])
    return records, dict(visited=sum(map(len, refs.values())), unique=len(unique))


def rank(records, keys):
    keys = sorted(set(keys))
    accepted = [k for k in keys if records[k]["eligible"]]
    if not accepted:
        return dict(reviewed=len(keys), eligible=0, central=[], scenarios=[])
    m = np.array([records[k]["metrics"] for k in accepted], dtype=np.float64)
    if not np.isfinite(m).all():
        raise ValueError("nonfinite metric")
    keep = _pareto_indices(m)
    ids = np.array(accepted)[keep]
    u = np.array([records[k]["parameters"]["D52"] for k in ids])
    t = np.array([records[k]["summary"]["turnover_subsequent"] for k in ids])
    groups = P["regret_scale_sensitivity"]
    scenarios = []
    counts = Counter()
    wins = Counter()
    for values in itertools.product(*groups.values()):
        scales = dict(zip(groups, values, strict=True))
        ideal, gaps, _, _, _, maximum = _regret_values(m, scales)
        avg = gaps.mean(axis=1)
        order = np.lexsort((ids, u, t, avg[keep], maximum[keep]))
        top = ids[order][:3].tolist()
        scenarios.append(dict(scales=scales, top3=top))
        counts.update(top)
        wins.update(top[:1])
        if scales == P["regret_scales"]:
            central = ids[order].tolist()
            regrets = dict(zip(central, maximum[keep][order].tolist(), strict=True))
    stable = [
        k
        for k in central
        if wins[k] >= P["unique_default_minimum_wins"] and counts[k] == P["unique_default_total_scenarios"]
    ]
    return dict(
        reviewed=len(keys),
        eligible=len(accepted),
        frontier=len(keep),
        central=central,
        maximum_regret=regrets,
        ideal=dict(zip(ROBUST_KEYS, ideal.tolist(), strict=True)),
        wins=dict(wins),
        top3=dict(counts),
        scenarios=scenarios,
        stable=stable,
    )


def load_run(out):
    plan = read(out / "plan.json")
    x, orig, c, a, new = contract(ROOT / plan["home"], ROOT / plan["prior"], plan["mode"])
    data = read(out / "screen.json")
    if (
        fingerprint(plan) != fingerprint(new)
        or data["plan_sha256"] != sha(out / "plan.json")
        or data["availability_sha256"] != sha(out / "availability.json.gz")
        or a != read(out / "availability.json.gz")
    ):
        raise ValueError("experiment identity changed")
    if "field" in data:
        cache = out / "progress.json"
        if sha(cache) != data["field"]["cache_sha256"] or any(
            sha(out / "cache" / k) != v["hash"] for k, v in read(cache).items()
        ):
            raise ValueError("incomplete field evidence")
    return x, orig, c, data


def review(out, workers):
    start = time.monotonic()
    x, _, controls, data = load_run(out)
    dest = out / "review"
    dest.mkdir()
    sets = {k: {identity(c): c for c in data[k]["passed"]} for k in ("local", "field") if k in data}
    names = {k: identity(c) for k, c in controls.items()}
    domain = {identity(c): c for c in controls.values()}
    for pool in sets.values():
        domain.update(pool)
    save(
        dest / "inputs.json",
        dict(
            screen=sha(out / "screen.json"),
            code=sha(Path(__file__)),
            universe=fingerprint(sorted(domain)),
            workers=workers,
        ),
    )
    rows, stats = evaluate(x, controls["base"], domain, workers)
    gate_time = time.monotonic() - start
    ranks = {k: rank(rows, v) for k, v in sets.items()}
    if "field" in sets:
        # The adopted portfolio and all controls are supplemental only.
        ext = set(sets["field"]) | set(names.values())
        ranks["supplement"] = rank(rows, ext)
        ranks["a500_10"] = rank(rows, [k for k in ext if abs(rows[k]["parameters"]["O10"] - 0.1) < 1e-12])
    extra = {}
    for name in ("local", "field"):
        if name in ranks and ranks[name]["central"]:
            first = ranks[name]["central"][0]
            names[name] = first
            for i, c in enumerate(variants(rows[first]["parameters"])):
                names[f"{name}_variant_{i}"] = identity(c)
                if identity(c) not in rows:
                    extra[identity(c)] = c
    if extra:
        new, _ = evaluate(x, controls["base"], extra, 1)
        rows.update(new)
    save(dest / "reviews.json.gz", rows)
    result = dict(
        ranks=ranks,
        names=names,
        neighbour_cache=stats,
        gate_seconds=gate_time,
        input_sha256=sha(dest / "inputs.json"),
        reviews_sha256=sha(dest / "reviews.json.gz"),
        status="retrospective_only",
        certified=False,
        elapsed=time.monotonic() - start,
    )
    save(dest / "selection.json", result)
    print("selection", [(k, v["eligible"], v["central"][:1]) for k, v in ranks.items()], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=6)
    args = parser.parse_args()
    path = args.directory.resolve()
    if path.parent != LOCAL / "static-allocation-full" or not path.name.startswith("v17-"):
        raise ValueError("V17 research directory required")
    with job(ROOT / "data/artifact-store", "static-v17-review", 512 * 1024**2):
        review(path, args.workers)
