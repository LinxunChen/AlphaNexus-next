"""Read back frozen results and check the decisive claims by separate calculations."""

import argparse
import math
import time
from pathlib import Path

import numpy as np
from context import HERE, LOCAL, POLICY, ROOT, P, prepare, read, runner, save, sha  # isort: split

from alphanexus.backtest.portfolio_research_audit import semantic_input_hash
from alphanexus.backtest.portfolio_research_reassessment import paired_uncertainty
from alphanexus.backtest.static_allocation_batch import batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import allocation_from_cells
from alphanexus.backtest.static_allocation_research import _run_static_replay
from alphanexus.backtest.static_allocation_v16 import _fx_stressed_inputs
from review import load_run
from screen import identity

from investment_assistant.artifact_jobs import job


def sample_check(x, plan, other):
    second, _, _, logs, path, _ = prepare(other, ROOT / plan["prior"])
    first = ROOT / plan["frozen_input_reuse"]["path"]
    if first.parent.resolve() == path.resolve() or first.parent.parent.name == path.parent.name:
        raise ValueError("different acquisition required")
    hashes = [semantic_input_hash(runner["context"](p)[2], end_date=str(x.dates[-1])) for p in (first.parent, path)]
    if (
        hashes[0] != hashes[1]
        or x.dates != second.dates
        or not np.array_equal(x.fx, second.fx)
        or not np.array_equal(x.rates, second.rates)
    ):
        raise ValueError("snapshot comparison failed")
    return dict(
        second=str(path.relative_to(ROOT)),
        second_sha256=sha(path / "input-snapshot.json.gz"),
        semantic=hashes[0],
        macro_dates={k: v[-1] for k, v in logs.items()},
        lag_exceptions=[r for r in logs["FX"] if r[-1] > 5],
    )


def selector_check(rows, allowed, rank):
    # Independent scalar sort. Any dominated point loses to a dominator in minimax/mean.
    passed = [k for k in allowed if rows[k]["eligible"]]
    if len(passed) != rank["eligible"]:
        raise ValueError("membership mismatch")
    if not passed:
        return
    m = {k: rows[k]["metrics"] for k in passed}
    ideal = [max(t) for t in zip(*m.values(), strict=True)]
    np.testing.assert_allclose(ideal, list(rank["ideal"].values()), atol=1e-12, rtol=0)
    for case in rank["scenarios"]:
        u = [case["scales"][key] for key in ("return", "drawdown", "sharpe") for _ in range(2)]

        def order(k, units=u):
            values = [(a - b) / c for a, b, c in zip(ideal, m[k], units, strict=True)]
            return (
                max(values),
                sum(values) / 6,
                rows[k]["summary"]["turnover_subsequent"],
                rows[k]["parameters"]["D52"],
                k,
            )

        first = min(passed, key=order)
        if first != case["top3"][0] or sorted(rank["central"], key=order)[:3] != case["top3"]:
            raise ValueError("independent ranking mismatch")


def independent_rolling(x, navs):
    # Rebuild calendar-month endpoints from the series, separately from the fast path.
    months = np.array([d.year * 12 + d.month for d in x.dates])
    ends = [i for i in range(len(months) - 1) if months[i] != months[i + 1]]
    import calendar

    d = x.dates[-1]
    if calendar.monthrange(d.year, d.month)[1] == d.day:
        ends.append(len(months) - 1)
    tails = []
    worst = []
    counts = {}
    for length in (24, 36):
        deltas = []
        for i, j in zip(ends, ends[length:], strict=False):
            r = navs[:, i : j + 1]
            rf = x.rates[i + 1 : j + 1, 0] * x.elapsed[i + 1 : j + 1] / 36500
            ex = np.diff(r, axis=1) / r[:, :-1] - rf
            v = np.column_stack(
                (
                    (r[:, -1] / r[:, 0]) ** (365 / (x.dates[j] - x.dates[i]).days) - 1,
                    (r / np.maximum.accumulate(r, axis=1)).min(axis=1) - 1,
                    ex.mean(axis=1) * math.sqrt(252) / ex.std(axis=1, ddof=1),
                )
            )
            deltas.append(v - v[0])
        counts[length] = len(deltas)
        ordered = np.sort(deltas, axis=0)
        worst.append(ordered[0, :, 1])
        tails.append(ordered[: math.ceil(len(ordered) / 4)].mean(axis=0))
    return counts, np.minimum(*tails), np.minimum(*worst)


def segment(x, nav, cut):
    start = next((i for i in range(len(x.dates) - 1, -1, -1) if str(x.dates[i]) <= cut), None)
    if start is None or start == len(x.dates) - 1:
        return None
    part = nav[start:]
    return dict(
        n=len(part) - 1,
        net=float(part[-1] / part[0] - 1),
        drawdown=float(np.min(part / np.maximum.accumulate(part) - 1)),
    )


def validate(out, comparison):
    start = time.monotonic()
    x, legacy, c, data = load_run(out)
    p = out / "review"
    plan = read(out / "plan.json")
    result = read(p / "selection.json")
    inputs = read(p / "inputs.json")
    if (
        sha(out / "screen.json") != inputs["screen"]
        or sha(HERE / "review.py") != inputs["code"]
        or sha(p / "reviews.json.gz") != result["reviews_sha256"]
        or sha(p / "inputs.json") != result["input_sha256"]
    ):
        raise ValueError("review identity changed")
    source = sample_check(x, plan, comparison)
    rows = read(p / "reviews.json.gz")
    for name in ("field", "local"):
        if name in data:
            keys = {identity(v) for v in data[name]["passed"]}
            if len(keys) != data[name]["counts"].get("review", 0):
                raise ValueError("screen membership mismatch")
            selector_check(rows, keys, result["ranks"][name])
    names = result["names"]
    selected = [rows[k] for k in names.values()]
    allocations = [allocation_from_cells(r["parameters"]) for r in selected]
    navs = replay_batch(x, allocations, POLICY)["navs"]
    counts, tails, worst = independent_rolling(x, navs)
    legacy_stats = batch_summaries(legacy, replay_batch(legacy, allocations, POLICY))
    stress = {}
    for rate in (-0.04, 0.06):
        y = _fx_stressed_inputs(x, rate)
        stress[rate] = batch_summaries(y, replay_batch(y, allocations, POLICY))
    output = {}
    curves = {}
    for i, (name, key) in enumerate(names.items()):
        record = rows[key]
        a = allocations[i]
        ref = _run_static_replay(
            prepared=x.prepared,
            allocation=a,
            policy=POLICY,
            start=x.dates[0],
            end=x.dates[-1],
            initial_capital=1e6,
            initial_build_at_start=True,
            decision_nav_budget=True,
        )
        curve = ref["equity_curve"]
        diff = max(abs(r["nav"] - v) for r, v in zip(curve, navs[i], strict=True))
        if [r["trade_date"] for r in curve] != list(map(str, x.dates)) or diff > 1e-5:
            raise ValueError(f"scalar mismatch: {name}")
        if name in data["controls"]:
            for metric in ("annualized_return", "max_drawdown", "sharpe_ratio"):
                np.testing.assert_allclose(
                    record["summary"][metric], data["controls"][name]["corrected"][metric], atol=1e-12, rtol=0
                )
        np.testing.assert_allclose(
            [*tails[i], worst[i]], [*record["metrics"][1::2], record["worst"]], atol=1e-10, rtol=0
        )
        shifted = sum(abs(a[k] - allocation_from_cells(c["adopted"])[k]) for k in a) / 2
        output[name] = dict(
            id=key,
            allocation=a,
            summary=record["summary"],
            legacy=legacy_stats[i],
            maximum_scalar_error=diff,
            reallocated=shifted,
            segments={cut: segment(x, navs[i], cut) for cut in ("2025-03-24", "2026-09-04", "2026-10-05")},
            stress={str(rate): s[i] for rate, s in stress.items()},
        )
        curves[name] = [float(n) for n in navs[i]]
    order = ["adopted", *[k for k in names if k != "adopted"]]
    uncertainty = paired_uncertainty(
        np.array([curves[k] for k in order]), draws=P["bootstrap_draws"], elapsed_days=(x.dates[-1] - x.dates[0]).days
    )
    save(p / "curves.json.gz", dict(dates=list(map(str, x.dates)), nav=curves))
    audit = dict(
        scope="research checks only",
        certified=False,
        source=source,
        window_counts=counts,
        rows=output,
        paired_order=order,
        paired=uncertainty,
        elapsed=time.monotonic() - start,
        validator=sha(Path(__file__)),
        selection=sha(p / "selection.json"),
        curves=sha(p / "curves.json.gz"),
    )
    save(p / "validation.json", audit)
    print("checked", counts, "max NAV error", max(v["maximum_scalar_error"] for v in output.values()), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--comparison-home", type=Path, required=True)
    args = parser.parse_args()
    path = args.directory.resolve()
    if (
        path.parent != LOCAL / "static-allocation-full"
        or not path.name.startswith("v17-")
        or (path / "review/validation.json").exists()
    ):
        raise ValueError("pending V17 directory required")
    with job(ROOT / "data/artifact-store", "static-v17-check", 64 * 1024**2):
        validate(path, args.comparison_home)
