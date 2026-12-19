"""Post-selection robustness checks. Never feed the diagnostics back into selection."""

import argparse
import itertools
from datetime import date

import numpy as np
from design import BROAD, DIAGNOSTICS, decode
from source import ROOT, P, directory, read, save, sha, verify  # isort: split

from paths import scalar, summary
from review import evaluate
from screen import identity, nearby, valid, variants

from investment_assistant.artifact_jobs import job

# Standalone diagnostics use local checks. The quarterly engine supplies its own tracks.
CHECKS = DIAGNOSTICS


def check(folder):
    x, b, plan = verify(folder)
    audit = read(folder / "audit.json")
    if any(sha(folder / f) != v for f, v in audit["hashes"].items()):
        raise ValueError("audit mismatch")
    s = read(folder / "result.json")
    q = s["selection"]
    pre = read(folder / "representatives.json")
    original = plan["adopted"]
    choice = pre[s["names"]["balanced"]]["parameters"]
    targets = {}
    groups = {}

    def add(label, rows):
        groups[label] = []
        for c in rows:
            if not valid(c):
                raise ValueError(c)
            key = identity(c)
            targets[key] = c
            groups[label].append(key)

    add("anchors", [b, original, choice])
    add("specified_parameters", map(decode, CHECKS))
    for pct in BROAD:
        add(f"broad_{pct}", variants(choice, pct))
    for name, c in (("adopted", original), ("balanced", choice)):
        add(f"near_{name}", nearby(c, b))
    rows, _ = evaluate(x, b, targets, 2)
    start = date.fromisoformat(read(folder / "contrasts.json")["native"])
    fresh = {k: summary(scalar(x, targets[k], start)) for k in groups["anchors"]}
    ideal = np.array(list(q["ideal"].values()))
    ref = rows[identity(original)]["metrics"]
    for k, r in rows.items():
        if k in pre:
            np.testing.assert_allclose(pre[k]["metrics"], r["metrics"], atol=1e-10, rtol=0)
        delta = np.subtract(r["metrics"], ref)
        r["dominates_adopted"] = bool(r["eligible"] and (delta >= -1e-12).all() and (delta > 1e-12).any())
        r["metrics_delta"] = delta.tolist()
        r["in_frontier"] = k in q["central"]
    manual = list(
        dict.fromkeys([identity(choice), *(k for n, v in groups.items() if n.startswith("broad_") for k in v)])
    )
    scenarios = []
    for values in itertools.product(*P["regret_scale_sensitivity"].values()):
        scales = dict(zip(P["regret_scale_sensitivity"], values, strict=True))
        units = np.repeat([scales[n] for n in ("return", "drawdown", "sharpe")], 2)
        order = {}
        for k, r in rows.items():
            gaps = (ideal - r["metrics"]) / units
            parts = gaps.reshape(3, 2).max(axis=1)
            m, avg = float(parts.max()), float(gaps.mean())
            if scales == P["regret_scales"]:
                r["distance"] = dict(parts=parts.tolist(), maximum=m, mean=avg)
                if k in q["maximum_regret"]:
                    np.testing.assert_allclose(q["maximum_regret"][k], m, atol=1e-10, rtol=0)
            if k in manual and r["eligible"]:
                order[k] = (m, avg, r["summary"]["turnover_subsequent"], r["parameters"]["D52"], k)
        scenarios.append(dict(scales=scales, manual_order=sorted(order, key=order.get)))
    for group, ids in groups.items():
        print(
            group,
            len(ids),
            sum(rows[k]["eligible"] for k in ids),
            sum(rows[k]["dominates_adopted"] for k in ids),
            min((rows[k]["distance"]["maximum"] for k in ids if rows[k]["eligible"]), default=None),
        )
    print(fresh)
    save(
        folder / "sensitivity.json",
        dict(
            audit=sha(folder / "audit.json"),
            purpose="after selection only; scales use the frozen ideal; ranks are within broad-market variants only",
            rows=rows,
            groups=groups,
            fresh=fresh,
            scenarios=scenarios,
        ),
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    out = directory(ap.parse_args().name)
    if (out / "sensitivity.json").exists():
        raise ValueError("already tested")
    with job(ROOT / "data/artifact-store", "core-diagnostics", 128 * 1024**2):
        check(out)
