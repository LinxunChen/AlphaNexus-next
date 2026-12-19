"""Secondary comparisons. Never mutate the primary universe, its ideal or its order."""

import argparse
from pathlib import Path

from context import LOCAL, POLICY, ROOT, BatchInputs, P, read, save, sha  # isort: split

from alphanexus.backtest.portfolio_research_audit import _review_payload
from alphanexus.backtest.static_allocation_batch import batch_summaries, replay_batch
from alphanexus.backtest.static_allocation_parameters import allocation_from_cells
from alphanexus.backtest.static_allocation_v9 import replay_record
from alphanexus.backtest.static_allocation_v10 import downside_capture_ratio, severe_drawdown_mean
from alphanexus.backtest.static_allocation_v12_research import _zero_cost_prepared
from alphanexus.backtest.static_allocation_v16 import candidate_tier_v16, enrich_review_v16
from review import load_run, rank
from screen import identity
from validate import selector_check

from investment_assistant.artifact_jobs import job


def diagnostics(out):
    x, o, c, data = load_run(out)
    dest = out / "review"
    s = read(dest / "selection.json")
    audit = read(dest / "validation.json")
    rows = read(dest / "reviews.json.gz")
    if audit["selection"] != sha(dest / "selection.json") or s["reviews_sha256"] != sha(dest / "reviews.json.gz"):
        raise ValueError("review changed after validation")
    diag = {}
    names = dict(s["names"])
    if "field" in data:
        keys = {identity(t) for group in ("field", "local") for t in data[group]["passed"]}
        combined = rank(rows, keys)
        selector_check(rows, keys, combined)
        if combined["central"]:
            names["combined"] = combined["central"][0]
        diag["combined"] = combined
        fixed = s["ranks"]["a500_10"]
        if fixed["central"]:
            names["a500_10"] = fixed["central"][0]
    a = [allocation_from_cells(rows[k]["parameters"]) for k in names.values()]
    paths = replay_batch(x, a, POLICY)["navs"]
    capture = downside_capture_ratio(paths, paths[0], x.dates)
    severe = severe_drawdown_mean(paths)
    zero = BatchInputs(_zero_cost_prepared(x.prepared))
    fx_only = BatchInputs(dict(o.prepared, fx_curve=x.prepared["fx_curve"]))
    scenarios = {
        tag: batch_summaries(view, replay_batch(view, a, POLICY, pressure=factor))
        for tag, view, factor in (
            ("zero", zero, 0),
            ("old", o, 0),
            ("fx_only", fx_only, 0),
            ("normal", x, 0),
            ("double", x, 2),
        )
    }
    baseline, _ = replay_record(x, c["base"], POLICY)
    comparisons = {}
    for i, (name, key) in enumerate(names.items()):
        row = rows[key]
        values = {tag: v[i] for tag, v in scenarios.items()}
        for k in ("annualized_return", "max_drawdown", "sharpe_ratio"):
            if abs(values["normal"][k] - row["summary"][k]) > 1e-10:
                raise ValueError("inconsistent candidate replay")
        if name in ("adopted", "old", "latest", "field", "local", "combined"):
            # Keep the old path only as an independent check on unchanged gates.
            ref = _review_payload(
                x,
                row["parameters"],
                baseline,
                c["base"],
                policy=POLICY,
                core_weight=0.8,
                fixed_satellite_gold_weight=0.0,
                protocol=P,
                classifier=candidate_tier_v16,
                review_enricher=enrich_review_v16,
            )
            if (
                list(row["stress"].values()) != [v["passed"] for v in ref["stress_checks"]]
                or all(row["fx"].values()) != ref["fx_stress_passed"]
                or row["real"] != ref["real_common_passed"]
                or row["risk"]["checks"] != ref["risk_checks"]
                or row["configuration_checks"] != ref["configuration_checks"]
            ):
                raise ValueError("independent reference gate mismatch")
            values["frozen_gate_comparison"] = True
        comparisons[name] = dict(
            id=key,
            summary=values,
            capture=float(capture[i]),
            severe=float(severe[i]),
            allocation=a[i],
            shift=sum(abs(a[i][k] - a[1][k]) for k in a[i]) / 2,
        )
    diag["comparisons"] = comparisons
    diag["source"] = sha(dest / "validation.json")
    diag["code"] = sha(Path(__file__))
    save(dest / "diagnostics.json", diag)
    print([(n, k[:7]) for n, k in names.items()])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    path = parser.parse_args().directory.resolve()
    if (
        path.parent != LOCAL / "static-allocation-full"
        or not path.name.startswith("v17-")
        or (path / "review/diagnostics.json").exists()
    ):
        raise ValueError("pending V17 directory required")
    with job(ROOT / "data/artifact-store", "static-v17-diagnostics", 64 * 1024**2):
        diagnostics(path)
