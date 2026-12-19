# ruff: noqa: E402
"""Bind finite pool, shared contracts, inputs and preservation baseline before evaluation."""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data/local-artifacts/score-research/563020/final-simple-v24"
sys.path.insert(0, str(ROOT / "src"))
import final_models

from investment_assistant.native_score_research import sha
from investment_assistant.quality import protection
from investment_assistant.storage import connection

assert not (OUT / "preregistration.json").exists()
pool = final_models.pool()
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
    "purpose": "Final round: integrate SG010 defense/stress, SG041 two-input simplicity, approach SF013 return. All candidates<=3independent expressions and only1extra smooth map, no blind coefficient fine-grid, no newdata/time-state. Shared economicsv1/qualityv2 unchanged, monthly only.",
    "hypotheses": "75 fixed paths:5controls plus36one-output softmaps(tanh/atan/rational),18matched-local-curvature asymmetric price maps(root/rational/atan),6symmetricasinh price maps,4bounded curve contributions,6smooth price-income disagreement penalties. Existing anchors a1/1.25, d.75, t0/.25/.5; no outcome-driven extension. Root/rational/atan gains matched to old asymmetry's neutral quadratic gain, rather than fitted curvature. No mapping stacks.",
    "selection": "All3 frozen39/33/21month cases and6scenarios, full+complete-yearquality. Same96-expression5%transfer>=80%neighbor and +/-20%mapping parameter perturbation; missing kept, commonchecksnotrelaxed. No known failed case/scene/check eligible; main all6checksTrue. Goals strictCAGR>=SF013, DD>=SG010, lag1cost.001CAGR>=SG010; prefer additionally mainCAGR>=SG041. Research targetsneverreplacecommonranking. Select4controls SG010/SG041/SF013/SG043 plus<=6new: shared-ranked best goal/fallback, maxstrictCAGR, maxstrictstress, bestDD with strictCAGR/stress>=SG041, highestsharedranktwofactor, highestsharedrankjointimproveSG010. Dedup and fillbysharedrankingto6. Alltwofactorrulesfrozenbeforedata, no posthoc supplement.",
    "stop_rule": "This is user-authorized final exploration. After evaluation do not add formulas, data or parameter search. Deliver final tradeoffs and <=3 recommended new-or-existing candidates. If no fullupgrade, explicitly conclude no fullupgrade in this finite study and stop same-history search; no unsupported impossibility claim or automatic promotion.",
    "limits": "Proxyincludingallwarmup<=18months; no69monthsupplement. Economyends2026Sep30/currentcurvetoOct16only. Native36month/strict24or36month/PIT/independentsample gapsremain. No production/model/observation/account changes.",
    "ablations": "Selected: every single/pair/full neutral5contribution deletion, remove extra mapping. Interactions/disagreement remain same formula with deleted contribution0; do not secretly drop penalty or renormalize. Every mappedparent matched linear counterpart. No refit. Incrementalclaimrequiresfull-minusdeletionstrictCAGR/DD/stressallnonnegativeat1e-12andonepositive, maintradeoffseparate. Qualityfailuredeletionskept.",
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
