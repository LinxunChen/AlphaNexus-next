"""Expanding-window process diagnostic on the original score-independent pilot only."""

import argparse
import itertools
from datetime import date
from pathlib import Path

import numpy as np
from context import LOCAL, POLICY, ROOT, BatchInputs, read, save, sha  # isort: split

from alphanexus.backtest.static_allocation_parameters import allocation_from_cells
from alphanexus.backtest.static_allocation_research import _run_static_replay
from alphanexus.backtest.static_allocation_v9 import replay_record
from alphanexus.backtest.static_allocation_v13_research import _cells_from_indices, parameter_block_levels
from review import evaluate, load_run, rank
from screen import early, identity, tasks

from investment_assistant.artifact_jobs import job


def prefix(x, end):
    def trim(values):
        return {k: v for k, v in values.items() if k <= end}

    p = x.prepared.copy()
    p["valuation_dates"] = [d for d in x.dates if d <= end]
    p["calendars_by_market"] = {k: [d for d in v if d <= end] for k, v in p["calendars_by_market"].items()}
    p["fx_curve"] = trim(p["fx_curve"])
    for label in ("rate_curves", "open_prices", "close_prices"):
        p[label] = {k: trim(v) for k, v in p[label].items()}
    train = BatchInputs(p)
    if train.dates[-1] != end:
        raise ValueError("training date does not close the fold")
    return train


def pilot(out, base):
    q, _ = tasks(ROOT / read(out / "plan.json")["prior"], out / "cache")
    levels = parameter_block_levels(base, cash_min=30, cash_max=55, gold_min=0, gold_max=12, internal_step_pp=5)
    for name, (source, signature, _, _) in q.items():
        if not name.startswith("pilot-"):
            continue
        if sha(source) != signature:
            raise ValueError("pilot source changed")
        with np.load(source, allow_pickle=False) as f:
            for index, key in zip(f["indices"], f["identity"], strict=True):
                c = _cells_from_indices(base, levels, index)
                if identity(c).encode() != key:
                    raise ValueError("pilot identity changed")
                yield c


def walk(out):
    x, _, controls, _ = load_run(out)
    base = controls["base"]
    domain = list(pilot(out, base))
    dates = [date(2025, 6, 30), date(2025, 12, 31), date(2026, 6, 30), x.dates[-1]]
    if dates[-1] <= dates[-2]:
        raise ValueError("sample too short")
    destination = out / "walk"
    destination.mkdir()
    save(
        destination / "plan.json",
        dict(
            method="retrospective expanding training, pilot only, fresh next-open build for both legs, no selection when no survivor",
            n=len(domain),
            dates=dates,
            script=sha(Path(__file__)),
            screen=sha(out / "screen.json"),
            review=sha(Path(__file__).with_name("review.py")),
        ),
    )
    results = []
    for start, end in itertools.pairwise(dates):
        train = prefix(x, start)
        baseline, r = replay_record(train, base, POLICY)
        passed = {}
        for batch in itertools.batched(domain, 2048):
            survivors, _, _ = early(train, batch, baseline, r["navs"][0])
            passed.update({identity(c): c for c in survivors})
        rows = evaluate(train, base, passed, 2)[0] if passed else {}
        ranking = rank(rows, passed)
        info = dict(training_through=str(start), test_end=str(end), eligible=ranking["eligible"], reviewed=len(rows))
        if ranking["central"]:
            choice = rows[ranking["central"][0]]
            info["choice"] = choice
            for label, c in (("baseline", base), ("selected", choice["parameters"])):
                replay = _run_static_replay(
                    prepared=x.prepared,
                    allocation=allocation_from_cells(c),
                    policy=POLICY,
                    start=start,
                    end=end,
                    initial_capital=1e6,
                    initial_build_at_start=True,
                    decision_nav_budget=True,
                )
                curve = replay["equity_curve"]
                if curve[0]["trade_date"] != str(start) or curve[-1]["trade_date"] != str(end):
                    raise ValueError("unexpected test interval")
                nav = np.array([v["nav"] for v in curve])
                info[label] = dict(
                    n=len(nav) - 1,
                    net=float(nav[-1] / nav[0] - 1),
                    dd=float((nav / np.maximum.accumulate(nav) - 1).min()),
                )
        print(start, end, ranking["eligible"], info.get("selected"), info.get("baseline"), flush=True)
        results.append(info)
        save(destination / "folds.json", results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    path = parser.parse_args().directory.resolve()
    if path.parent != LOCAL / "static-allocation-full" or not path.name.startswith("v17-"):
        raise ValueError("V17 research directory required")
    with job(ROOT / "data/artifact-store", "static-v17-walk", 64 * 1024**2):
        walk(path)
