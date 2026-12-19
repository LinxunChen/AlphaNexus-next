"""Shared, pinned research inputs. Only imported in a dedicated research process."""

# ruff: noqa: E402
import gzip
import hashlib
import json
import runpy
from pathlib import Path

from availability import available_curves

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FROZEN = ROOT / "research/static-allocation/V16"
ENGINE = HERE.parent / "static-allocation-v16"
LOCAL = ROOT / "data/local-artifacts"
runner = runpy.run_path(str(ENGINE / "run.py"))
runner["verify"]()

from alphanexus.backtest.static_allocation_batch import BatchInputs
from alphanexus.backtest.static_allocation_parameters import cells_from_formal_core_strategy
from alphanexus.backtest.static_allocation_v14 import monthly_3_30_policy
from alphanexus.backtest.static_allocation_v16 import V16_PROTOCOL

from investment_assistant.static_data import current_snapshot
from investment_assistant.static_snapshot import load_snapshot_input

POLICY = monthly_3_30_policy(0.8)
P = V16_PROTOCOL


def read(path):
    raw = path.read_bytes()
    return json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, value):
    raw = json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False, default=str).encode()
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(gzip.compress(raw, compresslevel=2, mtime=0) if path.suffix == ".gz" else raw)
    tmp.replace(path)


def winner(result):
    rows = [r["parameters"] for r in result["representatives"] if r["style"] == "全局均衡型"]
    if len(rows) != 1:
        raise ValueError("no single central selection")
    return rows[0]


def prepare(home, prior):
    snapshot = current_snapshot(home)
    _, config, raw, original = runner["context"](snapshot)
    # Recover the governed pre-start macro history solely for warm-up.
    frame = load_snapshot_input(snapshot, config)["macro"]
    prepared, audit = available_curves(original.prepared, frame, read(HERE / "h10.json"))
    x = BatchInputs(prepared)
    old = read(FROZEN / "result.json.gz")
    adopted = read(FROZEN / "human-correction-audit.json")["a_share_core_representation"]
    rows = [r["parameters"] for r in adopted["primary_controlled_variants"] if r["a500_share"] == 0.1]
    current = read(prior / "result.json")
    controls = {
        "base": cells_from_formal_core_strategy(config["strategies"]["core_cny_multi_asset"]),
        "adopted": rows[0],
        "old": winner(old),
        "latest": winner(current),
    }
    if len(rows) != 1 or original.dates != x.dates or not current["search"]["search_complete"]:
        raise ValueError("unverified study or inconsistent sample")
    return x, original, controls, audit, snapshot, raw["market_data_revision_id"]
