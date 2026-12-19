"""Copy an explicit static-research allowlist; never open either runtime DB.

Full historical ledgers stay in ignored local storage. The portable bundle
contains the exact calculation modules, frozen inputs and reference outputs.
"""

import argparse
import gzip
import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

VERSIONS = {
    "V14": "static-asset-allocation-research-v14-2026-09-08-r1",
    "V16": "static-asset-allocation-research-v16-2026-10-05-r1",
}
MODULES = [
    "backtest/core/__init__.py", "backtest/core/execution.py",
    "backtest/core/metrics.py", "backtest/core/prices.py",
    "backtest/portfolio_strategy.py", "backtest/static_allocation_research.py",
    "backtest/static_allocation_batch.py",
]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def migrate(source, root):
    source, root = source.resolve(), root.resolve()
    if source == root:
        raise ValueError("source must be a separate read-only checkout")
    bundle = root / "research/static-allocation"
    local = root / "data/local-artifacts/static-allocation/source"
    artifact = Path("data/local-artifacts/research-artifacts/portfolio-research-v1")
    tracked = set(subprocess.check_output(["git", "-C", str(source), "ls-files"], text=True).splitlines())
    dirty = set(subprocess.check_output(["git", "-C", str(source), "diff", "--name-only", "HEAD"], text=True).splitlines())
    inventory, portable, missing, declared, implementations = [], {}, [], [], {}

    def copy(relative, target, *, expected=None, compress=False):
        src = source / relative
        if not src.is_file() or src.is_symlink():
            missing.append(str(relative))
            return
        raw = src.read_bytes()
        digest = sha(raw)
        if expected:
            declared.append({"source": str(relative), "expected": expected, "actual": digest})
            if digest != expected:
                raise ValueError(f"declared input fingerprint mismatch: {relative}")
        data = gzip.compress(raw, mtime=0) if compress else raw
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.read_bytes() != data:
            raise ValueError(f"refusing to overwrite different migrated material: {target}")
        if not target.exists():
            target.write_bytes(data)
        if sha(target.read_bytes()) != sha(data):
            raise ValueError(f"copy verification failed: {target}")
        entry = {
            "source": str(relative), "destination": str(target.relative_to(root)),
            "source_sha256": digest, "source_bytes": len(raw),
            "destination_sha256": sha(data), "destination_bytes": len(data),
            "git_state": "modified" if str(relative) in dirty else "tracked" if str(relative) in tracked else "untracked_or_ignored",
        }
        inventory.append(entry)
        if target.is_relative_to(bundle):
            portable[str(target.relative_to(bundle))] = {"sha256": sha(data), "bytes": len(data)}

    for module in MODULES:
        copy(Path("src/alphanexus") / module, bundle / "engine/alphanexus" / module)
    # Avoid the legacy application package initializers and their runtime imports.
    for rel in ["engine/alphanexus/__init__.py", "engine/alphanexus/backtest/__init__.py"]:
        f = bundle / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('"""Isolated, read-only migrated calculation package."""\n')
        portable[rel] = {"sha256": sha(f.read_bytes()), "bytes": f.stat().st_size}
    copy(Path("config/portfolio_strategies.json"), bundle / "portfolio_strategies.json")
    experiments = {}
    for version, name in VERSIONS.items():
        rel = artifact / name
        contract = json.loads((source / rel / "run-contract.json").read_text())
        certification = json.loads((source / rel / "certification.json").read_text())
        implementations[version] = {}
        for name2, expected in contract["implementation_hashes"].items():
            path = Path(name2)
            copy(path, bundle / "source-evidence" / path)
            implementations[version][name2] = {"recorded_sha256": expected, "migrated_sha256": sha((source / path).read_bytes()), "matches_original_run": sha((source / path).read_bytes()) == expected}
        # Retain every shard, frontier, review cache and original audit file.
        for f in sorted((source / rel).rglob("*")):
            if f.is_file():
                copy(f.relative_to(source), local / name / f.relative_to(source / rel))
        for f in sorted((source / rel).iterdir()):
            if f.is_file():
                expected = contract["input_snapshot_sha256"] if f.name == "input-snapshot.json.gz" else certification["result_sha256"] if f.name == "result.json" else None
                copy(f.relative_to(source), bundle / version / (f.name + ".gz" if f.name == "result.json" else f.name), expected=expected, compress=f.name == "result.json")
        spec = json.loads((source / rel / "spec.json").read_text())
        for entry in [*spec.get("compatibility_inputs", []), *[spec[k] for k in ["frozen_input_reuse", "preflight_input"] if k in spec]]:
            path = Path(entry["path"])
            copy(path, local / "dependencies" / path, expected=entry["sha256"])
        experiments[version] = {"research_id": name, "directory": version}
    # Preserve prior completed V16 identities without duplicating their huge searches.
    for name in ["static-asset-allocation-research-v16-2026-09-12-r2", "static-asset-allocation-research-v16-2026-10-03-r2"]:
        for f in (source / artifact / name).iterdir():
            if f.is_file():
                copy(f.relative_to(source), local / "prior-versions" / name / f.name)
    docs = [Path("docs/operations") / n for n in ["portfolio-research-contract.md", "strategy-research-methodology.md", "static-allocation-report-quality.md"]]
    for parent in ["docs/records/research-notes", "docs/records/research-manifests/static-allocation", "docs/records/research-manifests/portfolio-research"]:
        docs.extend(f.relative_to(source) for f in (source / parent).glob("*") if f.is_file() and ("v14" in f.name.lower() or "v16" in f.name.lower()))
    for path in sorted(set(docs)):
        copy(path, bundle / "source-evidence" / path)
    for name in ["portfolio_research_audit.py", "static_allocation_v9.py"]:
        path = Path("src/alphanexus/backtest") / name
        copy(path, bundle / "source-evidence" / path)
    # Additional ignored independent audit evidence, explicitly selected.
    for name, names in {
        "static-allocation-review-2026-10-03-r3": ["evidence.json", "manifest.json", "full-audit-output.json", "current-window-check.json", "temporal-prefix-check.json", "ending-verification.json", "long-history.json", "frozen-curves.npz", "current-input.json.gz", "report.md", "technical-appendix.md"],
        "static-allocation-threshold-sensitivity-2026-10-05-r2": ["contract.json", "result.json", "selection-ledger.json", "verification.json", "conclusion.md"],
    }.items():
        for name2 in names:
            path = artifact / name / name2
            copy(path, local / "independent-audits" / name / name2)
    if missing:
        raise ValueError(f"required migration material missing: {missing}")
    # Git explicitly distinguishes ignored local evidence from untracked files.
    paths = sorted({r["source"] for r in inventory if r["git_state"] == "untracked_or_ignored"})
    ignored = set(subprocess.run(["git", "-C", str(source), "check-ignore", "--stdin"], input="\n".join(paths) + "\n", text=True, capture_output=True, check=False).stdout.splitlines())
    for row in inventory:
        if row["git_state"] == "untracked_or_ignored":
            row["git_state"] = "ignored" if row["source"] in ignored else "untracked"
    inv_data = gzip.compress((json.dumps(inventory, ensure_ascii=False, indent=2) + "\n").encode(), mtime=0)
    (bundle / "migration-inventory.json.gz").write_bytes(inv_data)
    portable["migration-inventory.json.gz"] = {"sha256": sha(inv_data), "bytes": len(inv_data)}
    result = {
        "schema": "static-allocation-migration-v1", "captured_at": datetime.now(UTC).isoformat(),
        "source_checkout": str(source), "source_head": subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip(),
        "source_dirty_material": "Per-file hashes identify selected working-tree content, not HEAD alone.",
        "experiments": experiments, "files": portable, "inventory_entries": len(inventory),
        "declared_dependencies": declared, "missing": missing,
        "original_run_implementation_comparison": implementations,
        "tolerances": {"nav_absolute_cny": 1e-5, "metric_absolute": 1e-6, "integer_counts": 0},
        "tolerance_source": "static_allocation_v9.scalar_parity: daily NAV 1e-5 CNY; metrics 1e-6; counts additionally exact",
        "not_migrated": ["legacy runtime DB, secrets, services and virtualenv", "incomplete V16 2026-09-12-r1 / 2026-10-03-r1 search runs", "superseded V16 full search shards; their top-level results/inputs/audits are retained locally"],
        "full_archive": str(local.relative_to(root)), "writes_legacy_database": False,
    }
    (bundle / "manifest.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"inventory_entries": len(inventory), "portable_files": len(portable), "missing": missing}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    args = parser.parse_args()
    migrate(args.source, Path(__file__).resolve().parents[1])
