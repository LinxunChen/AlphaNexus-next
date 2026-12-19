"""Recheck and preserve the pre-automation decision before changing the skill."""

# ruff: noqa: E402
import shutil
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / "research/static-allocation-v18"))
from source import LOCAL, ROOT, read, save, sha, verify  # isort: split

from audit import check_paths
from design import decode
from review import evaluate, rank
from screen import identity
from select_portfolio import BALANCED, load_field
from validate import selector_check

from investment_assistant.artifact_jobs import job

SOURCE = LOCAL / "static-allocation-full/core-20261213"
HOME = LOCAL / "static-allocation-quarterly"
INITIAL = HOME / "initial"
ZONE = ZoneInfo("Asia/Shanghai")


def verify_sources():
    manifest = read(SOURCE / "checksums.json")
    if len(manifest) != 36:
        raise ValueError("unexpected original evidence count")
    for name, digest in manifest.items():
        f = ROOT / name
        if not f.is_relative_to(ROOT) or ".." in f.parts:
            raise ValueError(name)
        preserved = INITIAL / "source" / name
        if name.startswith(("research/", "tests/", ".agents/")):
            if not preserved.exists():
                if sha(f) != digest:
                    raise ValueError(name)
                preserved.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(f, preserved)
            f = preserved
        if sha(f) != digest:
            raise ValueError(name)
    return manifest


def reproduce():
    INITIAL.mkdir(parents=True, exist_ok=True)
    manifest = verify_sources()
    if (INITIAL / "verified.json").exists():
        if read(INITIAL / "verified.json")["fingerprints"] != manifest:
            raise ValueError("original changed")
        return
    x, b, plan = verify(SOURCE)
    result = read(SOURCE / "result.json")
    audit = read(SOURCE / "audit.json")
    keys, m, _ = load_field(SOURCE)
    field = {identity(decode(k)): decode(k) for k in keys[m[:, BALANCED].astype(bool)]}
    sample = read(SOURCE / "representatives.json")
    requests = {**field, **{k: r["parameters"] for k, r in sample.items()}}
    rows, _ = evaluate(x, b, requests, 6)
    q = rank(rows, field)
    selector_check(rows, field, q)
    assert q["central"] == result["selection"]["central"] and q["scenarios"] == result["selection"]["scenarios"]
    for k, r in sample.items():
        np.testing.assert_allclose(r["metrics"], rows[k]["metrics"], atol=1e-10, rtol=0)
    checked, curves = check_paths(x, b, rows, audit["names"], list(sample))
    original = read(SOURCE / "curves.json.gz")
    for k, v in curves["nav"].items():
        np.testing.assert_allclose(v, original["nav"][k], atol=1e-5, rtol=0)
    save(
        INITIAL / "verified.json",
        dict(
            fingerprints=manifest,
            source=sha(SOURCE / "checksums.json"),
            snapshot=plan["source"],
            verified_at=datetime.now(ZONE).isoformat(),
            total=len(keys),
            screened=len(field),
            eligible=q["eligible"],
            checks=len(checked["checks"]),
            order=len(q["central"]),
            scales=len(q["scenarios"]),
            first=q["central"][0],
            max_error=max(v["max_error"] for v in checked["checks"].values()),
        ),
    )
    print("Verified", len(keys), len(field), q["eligible"], q["frontier"], flush=True)


if __name__ == "__main__":
    with job(ROOT / "data/artifact-store", "quarter-initial-recheck", 850 * 1024**2):
        reproduce()
