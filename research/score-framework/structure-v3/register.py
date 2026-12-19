# ruff: noqa: E402
import json
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[3] / "src")]
import models
import run

from investment_assistant.quality import protection
from investment_assistant.storage import connection

B = run.OUT
R = run.ROOT
assert not (B / "preregistration.json").exists()
files = (
    list((R / "research/score-framework/structure-v3").glob("*.py"))
    + list((R / "research/score-framework/smoothing-v2").glob("*.py"))
    + list((R / "research/score-framework/common").glob("*.py"))
    + list((R / "src/investment_assistant").rglob("*"))
    + [R / "research/contracts/score-evaluation-v1.json", R / "research/contracts/score-quality-v2.json"]
)
files = {str(p.relative_to(R)): run.sha(p) for p in files if p.is_file() and "__pycache__" not in str(p)}
source = {str(p.relative_to(R)): run.sha(p) for p in run.SOURCE.rglob("*") if p.is_file()}
reg = {
    "date": "2026-10-18",
    "models": models.pool(),
    "files": files,
    "inputs": source,
    "economic": "asset-score-evaluation-v1",
    "quality": "asset-score-quality-v2-research",
    "monthly_budget": {"models": len(models.pool()), "cases": 3, "scenarios": len(models.pool()) * 18},
    "selection": "X0599 SQ060 SQ050 controls; among new models passing quality in all three and no known economic failure in all six scenes, select highest main CAGR, highest strict lag1 cost.001 CAGR, shallowest strict DD; ties ID. <=6 reviews. Same shared ranking after full review.",
    "parent_success": "all3 cases all6 scenes: CAGR>=X0599 and drawdown>=X0599 and turnover<=X0599 tolerance1e-10; separately require main and strict CAGR/DD better than SQ060 and strict lag1 cost.001 CAGR>=X0599. Quality unchanged.",
    "ablations": "each seven leaves; technical and fast groups separately and together; new structure and output separately and jointly plus SQ060 and X0599 controls; all three cases six scenes, no selection from deletions",
    "neighborhood": "original 92-expression legal weight transfers 5% plus transform numeric params +-20%; full transformed path recomputed, >=80% dual economic improvement, unknown in denominator",
    "weekly": "only selected fixed monthly structures, no weekly optimization/promotion. Last native week session next actual open. Same original entry. Cost0/.0005/.001; no lag, calendar-month lag, additional diagnostic7calendar-day lag. Before experiment signal start neutral5 as explicit warm-start control. Preserve calendar month guards, all paths no future inputs.",
    "proxy": "unchanged frozen v13; <=18months including original and all new smoothing warmup; no extra history",
    "trade_metrics": "annual one-way turnover ex entry, executed trades, max order, normalized opposite notional FIFO matched within20sessions / total turnover; descriptive only. No ex post hard cutoffs. Daily changes and weekly changes remain distinct.",
    "limits": "same repeatedly searched sample; no independent test/PIT certification; native33m no36m, strict21m no24/36m; weekly scheme not adopted common contract; online unchanged",
}
reg["experiment_id"] = __import__("hashlib").sha256(json.dumps(reg, sort_keys=True).encode()).hexdigest()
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
print(reg["experiment_id"], len(models.pool()))
