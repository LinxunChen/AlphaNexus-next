"""Verify the ignored full migration archive without accessing the source DB."""

import gzip
import hashlib
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant.static_research import validate_static  # noqa: E402


def verify():
    bundle = ROOT / "research/static-allocation"
    manifest = validate_static(bundle)
    inventory = json.loads(gzip.decompress((bundle / "migration-inventory.json.gz").read_bytes()))
    errors, stages = [], []
    for row in inventory:
        path = (ROOT / row["destination"]).resolve()
        if not path.is_relative_to(ROOT):
            raise ValueError("archive inventory path escapes repository")
        if not path.is_file() or path.stat().st_size != row["destination_bytes"] or hashlib.sha256(path.read_bytes()).hexdigest() != row["destination_sha256"]:
            errors.append(row["destination"])
    for entry in manifest["experiments"].values():
        directory = ROOT / manifest["full_archive"] / entry["research_id"]
        for path in sorted(directory.glob("screening-*/stage-manifest.json")):
            stage = json.loads(path.read_text())
            rows = 0
            for shard in stage["shards"].values():
                target = (path.parent / shard["path"]).resolve()
                if not target.is_relative_to(directory.resolve()):
                    raise ValueError("stage shard path escapes archive")
                if hashlib.sha256(target.read_bytes()).hexdigest() != shard["sha256"]:
                    errors.append(str(target.relative_to(ROOT)))
                with np.load(target, allow_pickle=False) as data:
                    rows += len(data["indices"])
            count_ok = rows == stage["unique_replays"]
            if not count_ok or stage["status"] != "complete":
                errors.append(str(path.relative_to(ROOT)))
            stages.append({"experiment": entry["research_id"], "stage": path.parent.name, "rows": rows, "recorded_rows": stage["unique_replays"], "passed": count_ok and stage["status"] == "complete"})
    report = {"status": "passed" if not errors else "failed", "inventory_entries": len(inventory), "verified_destination_bytes": sum(r["destination_bytes"] for r in inventory), "git_states": {s: sum(r["git_state"] == s for r in inventory) for s in sorted({r["git_state"] for r in inventory})}, "stages": stages, "errors": errors, "reads_legacy_database": False}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(verify())
