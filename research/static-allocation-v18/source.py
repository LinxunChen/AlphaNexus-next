"""An independent, price-only study. Import the verified execution code, never old returns."""

# ruff: noqa: E402
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIB = HERE.parent / "static-allocation-v17"
sys.path.insert(0, str(LIB))
import context as ctx
from alphanexus.backtest.portfolio_research_audit import semantic_input_hash
from availability import available_curves
from screen import valid

ROOT, LOCAL, POLICY, P = ctx.ROOT, ctx.LOCAL, ctx.POLICY, ctx.P
save, read, sha = ctx.save, ctx.read, ctx.sha


def market(home):
    snapshot = ctx.current_snapshot(home)
    _, config, raw, legacy = ctx.runner["context"](snapshot)
    bars = ctx.load_snapshot_input(snapshot, config)
    prepared, calendar = available_curves(legacy.prepared, bars["macro"], read(LIB / "h10.json"))
    batch = ctx.BatchInputs(prepared)
    base = ctx.cells_from_formal_core_strategy(config["strategies"]["core_cny_multi_asset"])
    if batch.dates != legacy.dates or not valid(base):
        raise ValueError("window or baseline changed")
    state = read(home / "state.json")
    info = dict(
        path=str(snapshot.relative_to(ROOT)),
        sha256=sha(snapshot / "input-snapshot.json.gz"),
        revision=state["revision"],
        run=state["run_id"],
        cutoffs=state["market_cutoffs"],
        start=str(batch.dates[0]),
        end=str(batch.dates[-1]),
        n=len(batch.dates),
        economic=semantic_input_hash(raw, end_date=str(batch.dates[-1])),
    )
    return batch, base, calendar, info


def directory(name):
    path = LOCAL / "static-allocation-full" / name
    if not name.startswith("core-") or Path(name).name != name or path.is_symlink():
        raise ValueError("use a new core-... name")
    return path


def verify(out):
    plan = read(out / "plan.json")
    if any(sha(ROOT / k) != v for k, v in plan["files"].items()):
        raise ValueError("input or engine changed")
    x, b, calendar, info = market(ROOT / plan["home"])
    if info != plan["source"] or calendar != read(out / "calendar.json.gz") or b != plan["baseline"]:
        raise ValueError("governed snapshot changed")
    return x, b, plan
