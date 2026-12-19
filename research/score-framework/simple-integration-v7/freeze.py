# ruff: noqa: E402
"""Bind finite pool, shared contracts, inputs and preservation baseline before evaluation."""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data/local-artifacts/score-research/563020/simple-integration-v23"
sys.path.insert(0, str(ROOT / "src"))
import sg_models

from investment_assistant.native_score_research import sha
from investment_assistant.quality import protection
from investment_assistant.storage import connection

assert not (OUT / "preregistration.json").exists()
pool = sg_models.pool()
(OUT / "candidate-pool.json").write_text(json.dumps(pool, ensure_ascii=False, indent=2) + "\n")
files = list((ROOT / "src").rglob("*.py"))
files += list(Path(__file__).parent.glob("*.py"))
files += list((ROOT / "research/contracts").rglob("*.json"))
files += list((ROOT / "research/score-framework/common").glob("*.py"))
files += [
    ROOT / "research/score-framework/structure-v3/run.py",
    ROOT / "research/score-framework/smoothing-v2/run.py",
    OUT / "candidate-pool.json",
]
source = OUT.parent / "independent-information-v17-inputs"
registration = {
    "date": "2026-10-18",
    "purpose": "Integrate SF013 return, SF036 defense/stress and SF008 simplicity. <=3 explicitly counted base expressions, economicsv1+qualityv2 unchanged; monthly, research only.",
    "hypotheses": "Curve-change substitution for equity-bond spread, one interaction inside three existing inputs, smooth asymmetric price gain, price-expression replacement and four yield-change controls. Never blend four inputs into one factor; no new data, no fitted future thresholds, no extra time state.",
    "selection": "All62 fixed formulas:5controls+57candidate paths; record historical exact aliases. All3 frozen39/33/21month cases and6 scenarios, full/complete-yearquality. Same common guard,96-expression5%transfer>=80% neighbor and +/-20%mapping-neighbor checks. No known failed scene/check eligible; main all6checks mustTrue. Goals: strictCAGR>=SF013, DD>=SF036, lag1cost.001CAGR>=max(SF013,SF036), prefer also mainCAGR>=SF013. These are research targets, not relaxed/new common hard checks. Select3parents SF008/SF013/SF036 plus up to4new: shared-ranked best feasible goal (fallback common-eligible), maxstrictCAGR, maxstrictstress, bestDD with strictCAGR/stress>=SF008. Dedup then fill by shared ranking.",
    "limits": "<=18monthproxy including warmup; no69month supplement. Economy ends2026Sep30, current curve toOct16 independent. Strict24/36months/native36months, PIT and independent evidence remain unverified. No live changes or promotion.",
    "ablations": "All selected: every single/pair/full deletion neutralizes centered contribution; interactions vanish when their input deleted; remove extra mapping/interaction too. Strict incremental claim requires full vs matched deletion all3(strictCAGR,DD,stress) nonnegative at1e-12, at leastonepositive; separately disclose main return. Shared diagnostics complete, failed ablations kept. No refitting after deletion.",
    "files": {str(p.relative_to(ROOT)): sha(p) for p in files},
    "input_files": {str(p.relative_to(ROOT)): sha(p) for p in source.rglob("*") if p.is_file()},
}
registration["experiment_id"] = hashlib.sha256(json.dumps(registration, sort_keys=True).encode()).hexdigest()
(OUT / "preregistration.json").write_text(json.dumps(registration, ensure_ascii=False, indent=2) + "\n")
proof = {
    "src": {str(p.relative_to(ROOT)): sha(p) for p in (ROOT / "src").rglob("*.py")},
    "reports": {
        str(p.relative_to(ROOT)): sha(p) for p in (ROOT / "research/score-framework/reports").glob("*") if p.is_file()
    },
    "business": {},
}
for database in ("runtime.sqlite", "563020-observation.sqlite"):
    with connection(ROOT / "data" / database, readonly=True) as conn:
        proof["business"][database] = protection(conn)
(OUT / "online-before.json").write_text(json.dumps(proof, ensure_ascii=False, indent=2) + "\n")
print("frozen", len(pool), registration["experiment_id"])
