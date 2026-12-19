"""Retrospective checks on a fixed sample generated before looking at prices."""

import argparse
import itertools
from datetime import date

import numpy as np
from design import PILOT, decode
from source import POLICY, ROOT, directory, read, save, sha, verify  # isort: split

from alphanexus.backtest.portfolio_research_audit import _pbo_from_block_scores
from alphanexus.backtest.static_allocation_parameters import allocation_from_cells
from alphanexus.backtest.static_allocation_research import _run_static_replay
from alphanexus.backtest.static_allocation_v9 import replay_record
from review import evaluate, rank
from screen import early, identity
from walk import prefix

from investment_assistant.artifact_jobs import job


def forward(out):
    x, b, _ = verify(out)
    ledger = read(out / "progress.json")
    keys, blocks = [], []
    for name, h in sorted(ledger.items()):
        if not name.startswith("pilot-"):
            continue
        path = out / "shards" / name
        if sha(path) != h["sha"]:
            raise ValueError("pilot fingerprint")
        with np.load(path, allow_pickle=False) as v:
            keys.extend(map(decode, v["keys"]))
            blocks.append(v["blocks"])
    if len(keys) != PILOT:
        raise ValueError("incomplete pilot")
    result = dict(plan=sha(out / "plan.json"), pbo=_pbo_from_block_scores(np.concatenate(blocks)), folds=[])
    dates = [date(2025, 6, 30), date(2025, 12, 31), date(2026, 6, 30), x.dates[-1]]
    for start, end in itertools.pairwise(dates):
        if end <= start:
            raise ValueError("invalid test interval")
        train = prefix(x, start)
        benchmark, raw = replay_record(train, b, POLICY)
        pool = {}
        for batch in itertools.batched(keys, 2048):
            survivors, _, _ = early(train, batch, benchmark, raw["navs"][0])
            pool.update({identity(c): c for c in survivors})
        tested = evaluate(train, b, pool, 2)[0] if pool else {}
        selected = rank(tested, pool)
        row = dict(cut=str(start), until=str(end), passed=selected["eligible"], screened=len(pool))
        if selected["central"]:
            winner = selected["central"][0]
            row.update(chosen=winner, parameters=pool[winner])
            for label, c in [("base", b), ("chosen_path", pool[winner])]:
                ref = _run_static_replay(
                    prepared=x.prepared,
                    allocation=allocation_from_cells(c),
                    policy=POLICY,
                    start=start,
                    end=end,
                    initial_capital=1e6,
                    initial_build_at_start=True,
                    decision_nav_budget=True,
                )
                v = ref["equity_curve"]
                if v[0]["trade_date"] != str(start) or v[-1]["trade_date"] != str(end):
                    raise ValueError("date leak")
                nav = np.array([z["nav"] for z in v])
                row[label] = dict(
                    net=float(nav[-1] / nav[0] - 1),
                    dd=float((nav / np.maximum.accumulate(nav) - 1).min()),
                    n=len(nav) - 1,
                )
        result["folds"].append(row)
        print(row, flush=True)
    save(out / "holdout.json", result)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    folder = directory(ap.parse_args().name)
    if (folder / "holdout.json").exists():
        raise ValueError("already tested")
    with job(ROOT / "data/artifact-store", "core-history", 64 * 1024**2):
        forward(folder)
