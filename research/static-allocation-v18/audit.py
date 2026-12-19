"""Validate a single search. No candidate, ranking or performance imported from a previous study."""

import argparse
import time
from pathlib import Path

import numpy as np
from design import decode, encode
from source import POLICY, ROOT, ctx, directory, market, read, save, sha, verify  # isort: split

from alphanexus.backtest.portfolio_research_reassessment import paired_uncertainty
from alphanexus.backtest.static_allocation_batch import batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import allocation_from_cells
from alphanexus.backtest.static_allocation_v10 import downside_capture_ratio, severe_drawdown_mean
from alphanexus.backtest.static_allocation_v12_research import _zero_cost_prepared
from alphanexus.backtest.static_allocation_v16 import _fx_stressed_inputs
from paths import scalar
from review import evaluate
from screen import identity, variants
from select_portfolio import load_field
from validate import independent_rolling, segment

from investment_assistant.artifact_jobs import job


def check_paths(x, b, records, names, all_ids):
    selected = [records[k] for k in all_ids]
    alloc = [allocation_from_cells(t["parameters"]) for t in selected]
    raw = replay_batch(x, alloc, POLICY)
    stats = batch_summaries(x, raw)
    navs = raw["navs"]
    counts, tail, worst = independent_rolling(x, navs)
    severity = severe_drawdown_mean(navs)
    capture = downside_capture_ratio(navs, navs[0], x.dates)
    stress = {}
    for label, y, pressure, cut in (
        ("zero_cost", ctx.BatchInputs(_zero_cost_prepared(x.prepared)), 0, ()),
        ("double_cost", x, 2, ()),
        ("appreciate_6", _fx_stressed_inputs(x, 0.06), 0, ()),
        ("depreciate_4", _fx_stressed_inputs(x, -0.04), 0, ()),
        ("joint", _fx_stressed_inputs(x, 0.04), 2, ("USD", "CNY")),
    ):
        stress[label] = batch_summaries(y, replay_batch(y, alloc, POLICY, pressure=pressure, rate_cut=cut))
    adopted = alloc[all_ids.index(names["adopted"])]
    checks = {}
    for i, key in enumerate(all_ids):
        record = records[key]
        if identity(record["parameters"]) != key or abs(sum(alloc[i].values()) - 1) > 1e-10:
            raise ValueError("invalid allocation")
        ref = scalar(x, record["parameters"])["equity_curve"]
        if [r["trade_date"] for r in ref] != list(map(str, x.dates)):
            raise ValueError("calendar mismatch")
        diff = float(np.max(abs(navs[i] - np.array([r["nav"] for r in ref]))))
        if diff > 1e-5:
            raise ValueError("batch and scalar disagree")
        np.testing.assert_allclose(
            [*tail[i], worst[i]], [*record["metrics"][1::2], record["worst"]], atol=1e-10, rtol=0
        )
        for m in ("annualized_return", "max_drawdown", "sharpe_ratio", "annualized_turnover_subsequent"):
            np.testing.assert_allclose(stats[i][m], record["summary"][m], atol=1e-10, rtol=0)
        checks[key] = dict(
            allocation=alloc[i],
            max_error=diff,
            shift=sum(abs(v - adopted[k]) for k, v in alloc[i].items()) / 2,
            severe=float(severity[i]),
            capture=float(capture[i]),
            stress={n: rows[i] for n, rows in stress.items()},
            recent=segment(x, navs[i], "2026-10-05"),
        )
    order = list(dict.fromkeys([names["adopted"], *names.values()]))
    paired = paired_uncertainty(
        navs[[all_ids.index(k) for k in order]], draws=5000, elapsed_days=(x.dates[-1] - x.dates[0]).days
    )
    return dict(counts=counts, checks=checks, paired=paired, paired_order=order), dict(
        dates=list(map(str, x.dates)), nav={k: navs[i].tolist() for i, k in enumerate(all_ids)}
    )


def audit(out, comparison):
    start = time.monotonic()
    x, b, plan = verify(out)
    y, other, calendar, snapshot = market(comparison)
    if (
        snapshot["run"] == plan["source"]["run"]
        or snapshot["economic"] != plan["source"]["economic"]
        or snapshot["revision"] != plan["source"]["revision"]
        or b != other
        or x.dates != y.dates
        or calendar != read(out / "calendar.json.gz")
    ):
        raise ValueError("independent input comparison failed")
    result = read(out / "result.json")
    contrasts = read(out / "contrasts.json")
    holdout = read(out / "holdout.json")
    if (
        result["reviews"] != sha(out / "reviews.json.gz")
        or result["search"] != sha(out / "search.json")
        or contrasts["plan"] != sha(out / "plan.json")
        or holdout["plan"] != contrasts["plan"]
        or any(read(out / name)["panel"] != sha(out / "contrasts.json") for name in ("paths.json", "timing.json"))
    ):
        raise ValueError("mismatched sources")
    rows = read(out / "reviews.json.gz")
    for key, v in contrasts["values"].items():
        z = rows[key]
        r = z["windows"]["real_etf_common"]
        np.testing.assert_allclose(
            v,
            [
                *[z["summary"][m] for m in ("annualized_return", "max_drawdown", "sharpe_ratio")],
                r["cumulative_return"],
                r["max_drawdown"],
                z["worst"],
                z["summary"]["annualized_turnover_subsequent"],
                *z["metrics"][1::2],
            ],
            atol=1e-10,
            rtol=0,
        )
    names = dict(result["names"])
    keys, metrics, queues = load_field(out)
    for label, q in queues.items():
        n = result["checked"][label]
        checked = [identity(decode(keys[i])) for i in q[:n]]
        if checked != result["queues"][label][:n] or any(rows[k]["strong_recommendation_passed"] for k in checked[:-1]):
            raise ValueError("unverified alternative queue")
        if label in names and (checked[-1] != names[label] or not rows[names[label]]["strong_recommendation_passed"]):
            raise ValueError("unqualified alternative")
    if not result["selection"]["central"] or names["balanced"] != result["selection"]["central"][0]:
        raise ValueError("no verified central choice")
    primary = rows[names["balanced"]]["parameters"]
    a, t = encode(b), encode(primary)
    controls = {"classes_only": decode(t[:2] + a[2:]), "internal_only": decode(a[:2] + t[2:])}
    controls.update({f"broad10_{j}": c for j, c in enumerate(variants(primary))})
    supplemental = {}
    for label, c in controls.items():
        key = identity(c)
        names[label] = key
        if key not in rows:
            supplemental[key] = c
    if supplemental:
        extra, _ = evaluate(x, b, supplemental, 1)
        rows.update(extra)
    # These are diagnostics only and cannot affect the set of eligible candidates.
    ids = list(dict.fromkeys([*names.values(), *result["selection"]["top3"], *contrasts["targets"]]))
    print("verifying", len(ids), "paths", flush=True)
    tests, curves = check_paths(x, b, rows, names, ids)
    save(out / "curves.json.gz", curves)
    save(out / "representatives.json", {k: rows[k] for k in ids})
    anchors = read(out / "calendar.json.gz")
    checks = dict(
        **tests,
        names=names,
        comparison=snapshot,
        macro_latest={k: v[-1] for k, v in anchors.items()},
        delayed=[r for r in anchors["FX"] if r[-1] > 5],
        seconds=time.monotonic() - start,
        hashes={
            k: sha(out / k)
            for k in (
                "result.json",
                "holdout.json",
                "contrasts.json",
                "timing.json",
                "paths.json",
                "curves.json.gz",
                "representatives.json",
                "plan.json",
                "search.json",
            )
        },
        status="computation_checked",
        independent_future_validation=False,
        certified=False,
    )
    save(out / "audit.json", checks)
    print("audited", len(ids), counts_string(tests["counts"]), max(v["max_error"] for v in tests["checks"].values()))


def counts_string(counts):
    return ", ".join(f"{k}m={n}" for k, n in counts.items())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    parser.add_argument("--comparison", required=True, type=Path)
    args = parser.parse_args()
    folder = directory(args.name)
    if (folder / "audit.json").exists():
        raise ValueError("already checked")
    with job(ROOT / "data/artifact-store", "core-audit", 128 * 1024**2):
        audit(folder, args.comparison)
