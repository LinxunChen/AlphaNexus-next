"""Process boundary for the full legacy V16 research engine."""
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run_workflow(action: str, directory: Path, *, snapshot: Path | None = None,
                 authorize_full_search: bool = False, timeout: int = 900) -> dict:
    if action in {"run", "resume"} and not authorize_full_search:
        raise ValueError("full search requires separate explicit authorization")
    if action not in {"preflight", "diagnose", "run", "resume", "audit", "render", "status", "check-snapshot"}:
        raise ValueError("unsupported V16 workflow action")
    if snapshot is None and action in {"preflight", "diagnose", "run", "check-snapshot"}:
        from .static_data import current_snapshot
        snapshot = current_snapshot((ROOT / "data/local-artifacts/static-data").resolve())
    directory = directory.resolve()
    # Direct Python callers may use isolated test directories. CLI confines
    # all experiments to the local-artifact tree.
    if directory == ROOT or directory.is_relative_to(ROOT / "research"):
        raise ValueError("workflow cannot overwrite source or frozen research")
    command = [sys.executable, str(ROOT / "research/static-allocation-v16/run.py"), action, "--directory", str(directory)]
    if snapshot:
        command += ["--snapshot", str(snapshot.resolve())]
    if authorize_full_search:
        command += ["--authorize-full-search"]
    log = directory.parent / (directory.name + "-worker.log")
    directory.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as stream:
        process = subprocess.Popen(command, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            return {"status": "budget_exhausted", "action": action, "log": str(log), "timeout_seconds": timeout, "formal_promotion": False}
    summary = directory / "workflow-status.json"
    if not summary.exists():
        return {"status": "failed", "action": action, "log": str(log), "reason": "worker did not produce a status"}
    report = json.loads(summary.read_text())
    if returncode:
        report["status"] = "failed"
    return report
