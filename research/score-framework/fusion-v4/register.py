# ruff: noqa: E402
import hashlib
import json
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[3] / "src")]
import models
import run

from investment_assistant.quality import protection
from investment_assistant.storage import connection

R, B = run.ROOT, run.OUT
assert not (B / "preregistration.json").exists()
files = []
for directory in ("fusion-v4", "structure-v3", "smoothing-v2", "common"):
    files += list((R / "research/score-framework" / directory).glob("*.py"))
files += [p for p in (R / "src").rglob("*") if p.is_file() and "__pycache__" not in str(p)]
files += [R / "research/contracts/score-evaluation-v1.json", R / "research/contracts/score-quality-v2.json"]
reg = {
    "date": "2026-10-18",
    "models": models.pool(),
    "files": {str(p.relative_to(R)): run.sha(p) for p in files},
    "inputs": {str(p.relative_to(R)): run.sha(p) for p in run.SOURCE.rglob("*") if p.is_file()},
    "frameworks": ["asset-score-evaluation-v1", "asset-score-quality-v2-research"],
    "schedule": "monthly unchanged; native39/33/21months; proxy at most18months including warmup; no new history or source",
    "budget": {"models": len(models.pool()), "cases": 3, "scenarios": len(models.pool()) * 18},
    "selection": "5 controls X0599 SQ060 SR008 SR024 T0619; among HY passing quality all3 and no known economic scene failures choose highest main CAGR, highest strict lag1 cost.001 CAGR, shallowest strict DD (ties ID); mapping MP best main CAGR if quality and known economics pass else fewest full/annual quality failures then highest main CAGR then ID for diagnostic. <=9 complete reviews. No expanding pool.",
    "goal": "quality all3; main and strict original CAGR >=SR008, DD>=SR024, strict lag1 cost.001 CAGR>=X0599; all tolerance1e-10. Additional universal preservation compares all3 all6 scenes return/DD>=X and turnover<=X; diagnostic, not replace baseline rules.",
    "ablations": "each original leaf, technical and fast separately and jointly; hybrid remove A and B individually via same-role parent substitution, remove both to old SQ060; relevant output removal; parentA/parentB; totalmap removal returns original clipping. No renormalization, all3 all6 scenes plus quality. Removing both is defined common reference, not additive attribution.",
    "neighborhood": "all legal 5% transfer neighbors from frozen92expressions using model own weights(4 for T0619,7 others), full path re-evaluation plus numeric transform params+-20%; >=80% economic dual improvement; failed/unknown retained",
    "rank_mapping": "fixed analytic strictly increasing maps on raw and clipped totals separately; verify no rank inversion and exact ties. Never fit a full-sample percentile mapping. Test 2-jump overlapping interval necessary bound for any strictly increasing clipped-score mapping under dailymax2 vs fullrange4; diagnostic theorem only, not a fitted strategy.",
    "execution_metrics": "annual one-way turnover excluding entry; fees include entry; trade count; maxorder; same FIFO20session normalized opposite-notional matched fraction and annual amount asv19; no new threshold",
    "validation": "every finite six-scene batch/reference, ablation batch/reference, parent metrics/Nav, missing factor handling, causal prefix, current431day plots only score diagnostics; independent/PIT/native long windows remain unverified; no live writes",
}
reg["experiment_id"] = hashlib.sha256(json.dumps(reg, sort_keys=True).encode()).hexdigest()
run.dump(B / "preregistration.json", reg)
run.dump(B / "models.json", models.pool())
proof = {
    "src": {
        str(p.relative_to(R)): run.sha(p) for p in (R / "src").rglob("*") if p.is_file() and "__pycache__" not in str(p)
    },
    "reports": {
        str(p.relative_to(R)): run.sha(p) for p in (R / "research/score-framework/reports").glob("*") if p.is_file()
    },
    "business": {},
}
for name in ("runtime.sqlite", "563020-observation.sqlite"):
    with connection(R / "data" / name, readonly=True) as c:
        proof["business"][name] = protection(c)
run.dump(B / "online-before.json", proof)
print(reg["experiment_id"], reg["budget"])
