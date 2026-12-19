"""Leave one common month-end out of a diagnostic, keeping the main rule unchanged."""

import argparse
from datetime import date

import numpy as np
from source import POLICY, ROOT, ctx, directory, read, save, sha, verify  # isort: split

from alphanexus.backtest.static_allocation_batch import batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import allocation_from_cells
from alphanexus.backtest.static_allocation_v9 import array_window_metrics, window_specs
from paths import scalar

from investment_assistant.artifact_jobs import job


def omit(out, when):
    x, _, plan = verify(out)
    p = read(out / "contrasts.json")
    keys = p["paired_order"]
    vals = [p["targets"][k] for k in keys]
    allocations = list(map(allocation_from_cells, vals))
    if when not in x.ends["monthly"] or p["plan"] != sha(out / "plan.json"):
        raise ValueError("not a check date")
    alt = ctx.BatchInputs(x.prepared)
    alt.ends["monthly"] = x.ends["monthly"] - {when}
    original = replay_batch(x, allocations, POLICY)
    test = replay_batch(alt, allocations, POLICY)
    ix = x.dates.index(when)
    np.testing.assert_array_equal(original["navs"][:, : ix + 1], test["navs"][:, : ix + 1])
    m = batch_summaries(alt, test)
    native = array_window_metrics(alt, test["navs"], window_specs(x))["real_etf_common"]
    result = {}
    for i, key in enumerate(keys):
        ref = scalar(x, vals[i])
        weights = ref["equity_curve"][ix]["weights"]
        gaps = {k: abs(weights.get(k, 0) - w) for k, w in allocations[i].items()}
        trigger = max(gaps, key=gaps.get)
        rel = max(gaps[k] / v for k, v in allocations[i].items() if v > 0)
        action = any(d["decision_date"] == str(when) for d in ref["decisions"])
        if action != (gaps[trigger] * plan["core"] >= 0.03 or rel >= 0.30):
            raise ValueError("decision mismatch")
        if not action:
            np.testing.assert_array_equal(original["navs"][i], test["navs"][i])
        result[key] = dict(
            trigger=trigger,
            absolute=gaps[trigger] * plan["core"],
            relative=rel,
            action=action,
            no_check=m[i],
            native=float(native["cumulative_return"][i]),
            effect=p["values"][key][0] - m[i]["annualized_return"],
        )
    save(
        out / "timing.json",
        dict(when=str(when), rows=result, purpose="post-hoc diagnostic only", panel=sha(out / "contrasts.json")),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    parser.add_argument("when", type=date.fromisoformat)
    args = parser.parse_args()
    folder = directory(args.name)
    if (folder / "timing.json").exists():
        raise ValueError("already tested")
    with job(ROOT / "data/artifact-store", "core-timing", 64 * 1024**2):
        omit(folder, args.when)
