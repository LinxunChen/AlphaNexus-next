"""Check whether apparent six-dimensional improvements survive revaluation and paired resampling."""

import argparse
from pathlib import Path

import numpy as np
from context import LOCAL, POLICY, ROOT, P, read, save, sha  # isort: split

from alphanexus.backtest.portfolio_research_reassessment import paired_uncertainty
from alphanexus.backtest.static_allocation_batch import batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import allocation_from_cells
from alphanexus.backtest.static_allocation_research import _run_static_replay
from review import load_run, rolling
from screen import identity
from validate import independent_rolling, segment

from investment_assistant.artifact_jobs import job


def dominates(a, b):
    d = np.subtract(a, b)
    return bool((d >= -1e-12).all() and (d > 1e-12).any())


def revalue(x, allocations):
    replay = replay_batch(x, allocations, POLICY)
    stats = batch_summaries(x, replay)
    tails, _, _ = rolling(x, replay["navs"])
    full = np.array([[r[k] for k in ("annualized_return", "max_drawdown", "sharpe_ratio")] for r in stats])
    metrics = np.stack((full - full[0], tails), axis=-1).reshape(len(full), 6)
    return replay["navs"], metrics


def check(out):
    x, legacy, _, screen = load_run(out)
    p = out / "review"
    selection = read(p / "selection.json")
    diag = read(p / "diagnostics.json")
    if sha(p / "reviews.json.gz") != selection["reviews_sha256"] or diag["source"] != sha(p / "validation.json"):
        raise ValueError("source changed")
    rows = read(p / "reviews.json.gz")
    names = selection["names"]
    adopted = rows[names["adopted"]]
    a = allocation_from_cells(adopted["parameters"])

    def shift(key):
        b = allocation_from_cells(rows[key]["parameters"])
        return sum(abs(a[k] - b[k]) for k in a) / 2

    domains = {name: {identity(c) for c in screen[name]["passed"]} for name in ("local", "field")}
    better = sorted(
        (
            k
            for k in set.union(*domains.values())
            if rows[k]["eligible"] and dominates(rows[k]["metrics"], adopted["metrics"])
        ),
        key=lambda k: (shift(k), k),
    )
    keys = list(dict.fromkeys([names["base"], names["adopted"], *better, diag["combined"]["central"][0]]))
    allocations = [allocation_from_cells(rows[k]["parameters"]) for k in keys]
    nav, m = revalue(x, allocations)
    _, old = revalue(legacy, allocations)
    _, manual, _ = independent_rolling(x, nav)
    np.testing.assert_allclose(manual, m[:, 1::2], atol=1e-10, rtol=0)
    np.testing.assert_allclose(m, [rows[k]["metrics"] for k in keys], atol=1e-10, rtol=0)
    details = {}
    for i, k in enumerate(keys):
        ref = _run_static_replay(
            prepared=x.prepared,
            allocation=allocations[i],
            policy=POLICY,
            start=x.dates[0],
            end=x.dates[-1],
            initial_capital=1e6,
            initial_build_at_start=True,
            decision_nav_budget=True,
        )
        np.testing.assert_allclose(nav[i], [r["nav"] for r in ref["equity_curve"]], atol=1e-5, rtol=0)
        details[k] = dict(
            shift=shift(k),
            sources=[n for n, d in domains.items() if k in d],
            changes=(m[i] - m[1]).tolist(),
            legacy_changes=(old[i] - old[1]).tolist(),
            dominates_with_old_dates=dominates(old[i], old[1]),
            recent=segment(x, nav[i], "2026-10-05"),
        )
    paired = paired_uncertainty(nav[1:], draws=P["bootstrap_draws"], elapsed_days=(x.dates[-1] - x.dates[0]).days)
    save(
        p / "frontier.json",
        dict(
            better=better,
            details=details,
            paired_order=keys[1:],
            paired=paired,
            source=sha(p / "diagnostics.json"),
            code=sha(Path(__file__)),
        ),
    )
    print("additional paths checked", len(keys), "dominators", len(better))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    path = parser.parse_args().directory.resolve()
    if (
        path.parent != LOCAL / "static-allocation-full"
        or not path.name.startswith("v17-")
        or (path / "review/frontier.json").exists()
    ):
        raise ValueError("pending V17 directory required")
    with job(ROOT / "data/artifact-store", "static-v17-frontier", 64 * 1024**2):
        check(path)
