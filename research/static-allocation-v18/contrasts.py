"""Matched comparisons in a single preregistered factorial. Each setting has equal weight."""

import argparse
from collections import defaultdict

import numpy as np
from design import ACTIVE, ADOPTED, BROAD, LOW, US, decode, panel
from source import ROOT, directory, save, sha, verify  # isort: split

from alphanexus.backtest.portfolio_research_reassessment import paired_uncertainty
from alphanexus.backtest.static_allocation_parameters import allocation_from_cells
from alphanexus.backtest.static_allocation_v9 import window_specs
from review import risk_batch, rolling
from screen import identity

from investment_assistant.artifact_jobs import job

AXES = {"us": (2, US, ACTIVE[2]), "low": (3, LOW, ACTIVE[3]), "broad": (4, BROAD, ACTIVE[4])}
MEASURES = [
    "annual",
    "dd",
    "sharpe",
    "native_net",
    "native_dd",
    "worst_relative_dd",
    "turnover",
    "tail_return",
    "tail_dd",
    "tail_sharpe",
]


def groups():
    result = defaultdict(list)
    for setting, k in panel():
        result[setting].append(decode(k))
    return result


def pairs(matrix, axis, treatment):
    col, _, ref = AXES[axis]
    delta = []
    for k, v in matrix.items():
        if k[col] != ref:
            continue
        other = list(k)
        other[col] = treatment
        delta.append(matrix[tuple(other)] - v)
    return np.asarray(delta)


def contrast(out):
    x, b, _ = verify(out)
    grouped = groups()
    keys = [identity(c) for choices in grouped.values() for c in choices]
    allocations = [allocation_from_cells(b)] + [
        allocation_from_cells(c) for choices in grouped.values() for c in choices
    ]
    if len(set(keys)) != len(keys) or identity(decode(ADOPTED)) not in keys:
        raise ValueError("panel identity mismatch")
    s, w, _, navs = risk_batch(x, allocations)
    tails, worst, _ = rolling(x, navs)
    values = {}
    for i, key in enumerate(keys, 1):
        real = w[i]["real_etf_common"]
        values[key] = np.array(
            [
                s[i]["annualized_return"],
                s[i]["max_drawdown"],
                s[i]["sharpe_ratio"],
                real["cumulative_return"],
                real["max_drawdown"],
                worst[i],
                s[i]["annualized_turnover_subsequent"],
                *tails[i],
            ]
        )
    matrix = {k: np.mean([values[identity(c)] for c in choices], axis=0) for k, choices in grouped.items()}
    result = {}
    direct = {identity(decode(ADOPTED)): decode(ADOPTED)}
    for axis, (col, settings, reference) in AXES.items():
        table = {}
        for target in settings:
            step = pairs(matrix, axis, target)
            key = list(ACTIVE)
            key[col] = target
            rows = grouped[tuple(key)]
            direct.update({identity(c): c for c in rows})
            table[target] = dict(
                n=len(step),
                delta=np.median(step, axis=0).tolist(),
                positive=(step > 1e-12).mean(axis=0).tolist(),
                both=float(np.mean((step[:, 0] > 1e-12) & (step[:, 1] > 1e-12))),
                p10=np.quantile(step, 0.1, axis=0).tolist(),
                p90=np.quantile(step, 0.9, axis=0).tolist(),
                anchor=matrix[tuple(key)].tolist(),
                ids=[identity(c) for c in rows],
            )
        result[axis] = dict(reference=reference, table=table)
    order = list(direct)
    subset = navs[[keys.index(k) + 1 for k in order]]
    bootstrap = paired_uncertainty(subset, draws=5000, elapsed_days=(x.dates[-1] - x.dates[0]).days)
    native = next(z for z in window_specs(x) if z["kind"] == "real")
    save(
        out / "contrasts.json",
        dict(
            plan=sha(out / "plan.json"),
            settings=len(grouped),
            actual=len(keys),
            native=str(native["start"]),
            native_days=sum(d >= native["start"] for d in x.dates),
            fields=MEASURES,
            axes=result,
            values={k: v.tolist() for k, v in values.items()},
            targets=direct,
            paired=bootstrap,
            paired_order=order,
        ),
    )
    print(len(grouped), len(keys), len(order), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    folder = directory(parser.parse_args().name)
    if (folder / "contrasts.json").exists():
        raise ValueError("already tested")
    with job(ROOT / "data/artifact-store", "core-questions", 64 * 1024**2):
        contrast(folder)
