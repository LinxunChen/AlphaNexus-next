# ruff: noqa: E402
"""Bind finite pool, shared contracts, inputs and preservation baseline before evaluation."""

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data/local-artifacts/score-research/563020/simple-frontier-v22"
sys.path.insert(0, str(ROOT / "src"))
import candidate_models

from investment_assistant.native_score_research import sha
from investment_assistant.quality import protection
from investment_assistant.storage import connection

assert not (OUT / "preregistration.json").exists()
pool = candidate_models.pool()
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
    "purpose": "F055/F067 simple structures, <=3 base expressions, monthly shared economicsv1 plus scorequalityv2 unchanged, research only",
    "hypotheses": "Price signal replacement/blending, one bounded contribution, price-value interaction, value agreement, one total soft map. Eight small single-extra information controls. No new data or fitted future quantiles.",
    "selection": "All68 fixed models, all3 frozen39/33/21month cases and6 scenarios. Full+complete-year quality first; common economics guards and >=80%96-expression(+mapping parameter) neighbor pass next; missing kept. No known failed scene/check allowed. Select F055/F067 plus up to4 new: shared-ranked best among joint strict CAGR/DD/lag1cost.001 improvements vsF067, preferring also DD>=F055; maximum strictCAGR; maximum strictstressCAGR; best strictDD with CAGR/stress>=F055. Dedup then fill by shared ranking to4. Do not redefine common economic ranking around native gains.",
    "limits": "Proxy including all warmup<=18months; native-v1 69month supplement excluded. 2026Oct data used for current curve only, economics frozen throughSep30. Strict24/36months, native36months, PIT and independent validation remain unknown. No automatic promotion.",
    "ablations": "Selected models: every single, pair, and full joint deletion by neutral5 contribution; remove mapping/interaction separately. New information earns incremental claim only if full-minus-deletion strict CAGR/DD/stress all nonnegative at1e-12 and at least one positive; otherwise disclose tradeoff. Ablation quality is diagnostic, not required to pass. Missing removed inputs not required, retained missing input never filled.",
    "diagnostics": "Trade amount, 20-session reverse FIFO, last5 target sensitivity, allreentries, sameavgweight, 3/30, zero cash, score meaning. All selected and ablation6scenarios batched/reference parity; parents metrics+fullNAV reproduce. Runtime source/reports/business old rows preserved.",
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
