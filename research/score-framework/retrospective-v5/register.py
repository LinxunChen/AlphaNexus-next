"""Freeze a retrospective inventory of existing formulas; no new formula or weight search."""

import gzip
import hashlib
import json
import re
from pathlib import Path

R = Path(__file__).resolve().parents[3]
B = R / "data/local-artifacts/score-research/563020"
O = B / "retrospective-v21"
h = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
registry = {}
sources = {}
skipped = []


def add(row, p, kind):
    c = row.get("coefficients")
    if not c:
        return
    c = {k: float(v) for k, v in sorted(c.items()) if abs(v) > 1e-12}
    key = hashlib.sha256(json.dumps(c, sort_keys=True).encode()).hexdigest()[:16]
    if kind == "D":
        key = "D-" + key
    name = re.sub(r"^(REF-)+", "", row["candidate_id"])
    if key not in registry:
        registry[key] = {
            "key": key,
            "id": name,
            "coefficients": c,
            "kind": kind,
            "aliases": [],
            "references": [],
            "old_rows": [],
        }
    if name not in registry[key]["aliases"]:
        registry[key]["aliases"].append(name)
    ref = str(p.relative_to(R))
    if ref not in registry[key]["references"]:
        registry[key]["references"].append(ref)
    if "metrics" in row:
        registry[key]["old_rows"].append(
            {k: row.get(k) for k in ("case_id", "candidate_id", "metrics", "checks", "neighbors", "smoothness")}
        )
    sources[ref] = h(p)


p = B / "extension-v2-verified/preregistration.json"
for row in json.load(p.open())["candidate_pool"]:
    add(row, p, "F")
for case in ("capped_proxy_39m", "native_returns_33m", "strict_native_21m"):
    p = B / "extension-v2-verified" / case / "report.json"
    for row in json.load(p.open())["results"]:
        add(row, p, "F")
for stage in ("coarse", "fine", "additional"):
    for case in ("capped_proxy_39m", "native_returns_33m", "strict_native_21m"):
        p = B / f"combination-v3/{stage}-{case}.json.gz"
        for row in json.load(gzip.open(p, "rt")):
            add(row, p, "O")
# All stored full linear reviews; formula hash collapses copied REF chains and repeated rounds.
for p in sorted(B.glob("*/*-review.json")):
    if any(x in str(p.parent.name) for x in ("smoothing-v18", "structure-v19", "fusion-v20")):
        continue
    obj = json.load(p.open())
    if not isinstance(obj, dict):
        continue
    for row in obj.values():
        if isinstance(row, dict):
            add(row, p, "reviewed")
p = B / "native-v1/563020-native-common/report.json"
for row in json.load(p.open())["results"]:
    add(row, p, "D")
# Preserve original vendor-percentile D-family semantics and audit only native history.
for p in (B / "native-v1").glob("563020-aligned-inputs.csv.gz"):
    sources[str(p.relative_to(R))] = h(p)
reg = {
    "date": "2026-10-18",
    "scope": "Retrospective only: all69 F fixed candidates, all1065 O historical candidates, all stored full linear reviews deduplicated, and44 D vendor-native originals. No new formulas/weights or selection optimization. Modern non-linear evidence compared from immutable v18-v20 separately.",
    "models": list(registry.values()),
    "sources": sources,
    "selection": "9 fixed history examples F034 F038 F058 F061 F067 F069 O0987 T0619 X0599; additionally highest main CAGR and highest strict lagcost CAGR among <=3leaf newquality-all3 and known six-scenario return/DD-baseline improvements; plus best early F quality-qualified if not already covered. <=12 full reviews. D017/D042 fixed native-only illustrations. Unknowns remain.",
    "quality": "asset-score-quality-v2-research unchanged; full and complete-year audit, missing kept; source stocks proxy<=18m, no native-v1 69m proxy reuse.",
    "economics": "shared monthly75% baseline and replay, six scenarios; matrix screen and day reference for selected; original metric reproduction every finite historical row. Retrospective source variants never overwrite old evidence.",
    "complexity": "leaf count, sum absolute centered coefficients, endpoint/time-variation; associations descriptive selected-history not causal; original operators complexity kept separate.",
    "activation": "no business code, model, accounts or observations changes",
}
assert not (O / "inventory.json").exists()
(O / "inventory.json").write_text(json.dumps(reg, ensure_ascii=False, indent=2) + "\n")
print("unique", len(registry), "D", sum(x["kind"] == "D" for x in registry.values()), "refs", len(sources))
