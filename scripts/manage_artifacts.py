"""Project artifact inventory, explicit cleanup, exact recovery and snapshot CLI."""
import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def restore_tree(manifest, destination):
    from investment_assistant.artifact_jobs import job
    from investment_assistant.artifact_store import read_tree

    store, value = read_tree(manifest)
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise ValueError("restore-tree requires a new destination directory")
    with job(store.root, "archive-tree-restore", sum(r["bytes"] for r in value["files"].values()),
             failure_policy="summary"):
        destination.mkdir(parents=True, exist_ok=False)
        try:
            for name, item in value["files"].items():
                store.restore(item, destination / name)
        except BaseException:
            shutil.rmtree(destination)  # Only this invocation's newly created output.
            raise
    return dict(status="restored", path=str(destination), files=len(value["files"]))


def replay_inspection(db, run_id, destination):
    from investment_assistant.quality_snapshot_archive import export_snapshot
    from investment_assistant.storage import connection

    if not run_id or Path(run_id).name != run_id:
        raise ValueError("invalid inspection run ID")
    db = db.resolve(strict=True)
    with connection(db, readonly=True) as conn:
        report = conn.execute("SELECT snapshot_sha256 FROM quality_reports WHERE run_id=?", (run_id,)).fetchone()
    if report is None:
        raise ValueError("unknown inspection run ID")
    source = db.parent / "quality-snapshots" / (run_id + ".json.gz")
    exported = export_snapshot(source, report["snapshot_sha256"], destination)
    return dict(run_id=run_id, snapshot_sha256=report["snapshot_sha256"],
                export_sha256=exported["sha256"], bytes=exported["bytes"], path=exported["path"])


def main():
    from investment_assistant import artifact_maintenance as maintenance
    from investment_assistant.artifact_jobs import capacity, inspect_jobs
    from investment_assistant.artifact_snapshots import snapshot
    from investment_assistant.artifact_store import ObjectStore, store_root

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    p = commands.add_parser("inventory")
    p.add_argument("--path", type=Path, default=ROOT / "data/local-artifacts")
    p = commands.add_parser("plan")
    p.add_argument("--spec", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p = commands.add_parser("apply")
    p.add_argument("--plan", type=Path, required=True)
    p.add_argument("--receipt", type=Path, required=True)
    p = commands.add_parser("restore")
    p.add_argument("--marker", type=Path, required=True)
    p.add_argument("--to", type=Path)
    p = commands.add_parser("restore-tree")
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--to", type=Path, required=True)
    p = commands.add_parser("snapshot")
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--to", type=Path, required=True)
    p = commands.add_parser("replay-inspection", help="verify and export one complete inspection snapshot")
    p.add_argument("--db", type=Path, default=ROOT / "data/runtime.sqlite")
    p.add_argument("--run-id", required=True)
    p.add_argument("--to", type=Path, required=True)
    p = commands.add_parser("capture-tree")
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--manifest", type=Path, required=True)
    commands.add_parser("jobs")
    p = commands.add_parser("capacity", help="Show actual free space, reservations and inspection budget")
    p.add_argument("--record", action="store_true", help="Record the first observation of this local day")
    args = parser.parse_args()
    if args.action == "replay-inspection":
        result = replay_inspection(args.db, args.run_id, args.to)
    elif args.action == "plan":
        result = maintenance.plan(ROOT, args.spec, args.out)
    elif args.action == "apply":
        receipt = maintenance.apply(args.plan, args.receipt)
        result = dict(status="completed", files=len(receipt["items"]),
                      free_before=receipt["free_before"], free_after=receipt["free_after"], receipt=str(args.receipt))
    elif args.action == "restore":
        result = maintenance.restore(args.marker, args.to)
    elif args.action == "restore-tree":
        result = restore_tree(args.manifest, args.to)
    elif args.action == "snapshot":
        result = snapshot(args.source, args.to)
    elif args.action == "capture-tree":
        value = ObjectStore(store_root(ROOT)).capture_tree(args.source, args.manifest)
        result = dict(status="captured", files=len(value["files"]), manifest=str(args.manifest))
    elif args.action == "capacity":
        result = capacity(store_root(ROOT), record=args.record)
    elif args.action == "jobs":
        rows = inspect_jobs(store_root(ROOT))
        result = dict(total=len(rows), complete=sum(r["status"] == "complete" for r in rows),
                      attention=[r for r in rows if r["status"] != "complete"])
    else:
        groups = {}
        for path in args.path.rglob("*"):
            if path.is_file() and not path.is_symlink():
                key = path.relative_to(args.path).parts[0]
                entry = groups.setdefault(key, dict(files=0, logical_bytes=0, blocks=0))
                info = path.stat()
                entry["files"] += 1
                entry["logical_bytes"] += info.st_size
                entry["blocks"] += info.st_blocks * 512
        result = dict(sorted(groups.items(), key=lambda pair: -pair[1]["blocks"]))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
