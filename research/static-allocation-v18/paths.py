"""Isolate native-history returns and test sensitivity to the portfolio's start date."""

import argparse
from datetime import date

import numpy as np
from source import POLICY, ROOT, directory, read, save, sha, verify  # isort: split

from alphanexus.backtest.static_allocation_parameters import allocation_from_cells
from alphanexus.backtest.static_allocation_research import _run_static_replay
from screen import identity

from investment_assistant.artifact_jobs import job


def scalar(x, c, start=None, pressure=0):
    return _run_static_replay(
        prepared=x.prepared,
        allocation=allocation_from_cells(c),
        policy=POLICY,
        start=start or x.dates[0],
        end=x.dates[-1],
        initial_capital=1e6,
        initial_build_at_start=True,
        decision_nav_budget=True,
        cost_pressure=bool(pressure),
        pressure_multiplier=float(pressure or 1),
    )


def summary(ref):
    curve = ref["equity_curve"]
    nav = np.array([i["nav"] for i in curve])
    return dict(
        start=curve[0]["trade_date"],
        n=len(nav) - 1,
        net=float(nav[-1] / nav[0] - 1),
        dd=float((nav / np.maximum.accumulate(nav) - 1).min()),
        decisions=[r["decision_date"] for r in ref["decisions"] if not r["initial_build"] and r["reason"] == "drift"],
    )


def validate(out):
    x, _, defs = verify(out)
    panel = read(out / "contrasts.json")
    if panel["plan"] != sha(out / "plan.json"):
        raise ValueError("study identity mismatch")
    evidence = {}
    for key, params in panel["targets"].items():
        if identity(params) != key:
            raise ValueError("wrong parameters")
        full = scalar(x, params)
        row = summary(full)
        annual = (1 + row["net"]) ** (365 / (x.dates[-1] - x.dates[0]).days) - 1
        np.testing.assert_allclose([annual, row["dd"]], panel["values"][key][:2], atol=1e-10, rtol=0)
        fresh = summary(scalar(x, params, date.fromisoformat(panel["native"])))
        changes = [d for d in full["decisions"] if not d["initial_build"]]
        evidence[key] = dict(full=row, native_restart=fresh, changes=changes)
    if identity(defs["adopted"]) != panel["paired_order"][0]:
        raise ValueError("wrong comparator")
    save(out / "paths.json", dict(panel=sha(out / "contrasts.json"), rows=evidence))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    folder = directory(parser.parse_args().name)
    if (folder / "paths.json").exists():
        raise ValueError("already tested")
    with job(ROOT / "data/artifact-store", "core-native-restart", 64 * 1024**2):
        validate(folder)
