"""Recheck named parameter controls on the same inputs and frozen comparison scale."""

import argparse
from datetime import date

import numpy as np
from source import ROOT, directory, read, save, sha, verify  # isort: split

from audit import check_paths
from paths import scalar, summary
from review import rank
from screen import identity

from investment_assistant.artifact_jobs import job


def validate(folder):
    x, b, _ = verify(folder)
    extra = read(folder / "sensitivity.json")
    if extra["audit"] != sha(folder / "audit.json"):
        raise ValueError("study changed")
    rows = extra["rows"]
    groups = extra["groups"]
    ids = list(dict.fromkeys(k for group, ks in groups.items() if not group.startswith("near_") for k in ks))
    names = dict(zip(["base", "adopted", "balanced"], groups["anchors"], strict=True))
    if identity(b) != ids[0]:
        raise ValueError("wrong benchmark")
    names.update({str(i): k for i, k in enumerate(ids[3:])})
    checks, _ = check_paths(x, b, rows, names, ids)
    start = date.fromisoformat(read(folder / "contrasts.json")["native"])
    fresh = {k: summary(scalar(x, rows[k]["parameters"], start)) for k in ids}
    for k, v in extra["fresh"].items():
        if v != fresh[k]:
            raise ValueError("path changed")
    result = read(folder / "result.json")
    original = read(folder / "reviews.json.gz")
    if sha(folder / "reviews.json.gz") != result["reviews"]:
        raise ValueError("wrong review")
    passed = {k: v for k, v in original.items() if v["eligible"]}
    if len(passed) != result["selection"]["eligible"]:
        raise ValueError("wrong selection")
    combined = passed.copy()
    for k, v in rows.items():
        if k in original:
            np.testing.assert_allclose(v["metrics"], original[k]["metrics"], atol=1e-10, rtol=0)
            if v["eligible"] != original[k]["eligible"]:
                raise ValueError("eligibility differs")
        if v["eligible"]:
            combined.setdefault(k, v)
    comparison = rank(combined, combined)
    original_rank = result["selection"]
    change = dict(
        extra_eligible=len(combined) - len(passed),
        same_ideal=original_rank["ideal"] == comparison["ideal"],
        same_central=original_rank["central"][0] == comparison["central"][0],
        same_top3_all_scales=original_rank["scenarios"] == comparison["scenarios"],
    )
    print(change)
    for k in groups["specified_parameters"]:
        if rows[k]["dominates_adopted"]:
            print(fresh[k], checks["checks"][k]["shift"], checks["checks"][k]["recent"])
            print(
                {
                    n: [r[checks["paired_order"].index(k)] for r in p.values()]
                    for n, p in checks["paired"]["blocks"].items()
                }
            )
    save(
        folder / "control-checks.json",
        dict(sensitivity=sha(folder / "sensitivity.json"), impact=change, fresh=fresh, **checks),
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    out = directory(ap.parse_args().name)
    if (out / "control-checks.json").exists():
        raise ValueError("already tested")
    with job(ROOT / "data/artifact-store", "core-control-validation", 384 * 1024**2):
        validate(out)
