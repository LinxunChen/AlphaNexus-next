"""Independent original-pool refresh/status/diagnose; always denies legacy access."""

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant.research_boundary import LEGACY, install  # noqa: E402

install()
from investment_assistant.static_data import current_snapshot, refresh, status  # noqa: E402
from investment_assistant.static_data_sources import ResearchSources  # noqa: E402
from investment_assistant.static_workflow import run_workflow  # noqa: E402


def main():
    if sys.argv[1:2] == ["quarterly"]:
        folder = ROOT / "research/static-allocation-quarterly"
        initial = ROOT / "data/local-artifacts/static-allocation-quarterly/initial"
        worker = folder / ("quarter.py" if initial.exists() else "independent.py")
        if not worker.is_file():
            raise SystemExit("请先完成本机初始化，已有账本请检查恢复状态")
        os.execv(sys.executable, [sys.executable, "-B", str(worker), *sys.argv[2:]])
    parser = argparse.ArgumentParser(epilog="Quarterly workflow: quarterly --help")
    parser.add_argument("action", choices=["refresh", "status", "freeze", "diagnose", "probe-boundary"])
    parser.add_argument("--home", type=Path, default=ROOT / "data/local-artifacts/static-data")
    parser.add_argument("--settings", type=Path, default=ROOT / "data/private/static-research.json")
    parser.add_argument("--as-of", default=datetime.now(UTC).date().isoformat())
    parser.add_argument("--directory", type=Path)
    args = parser.parse_args()
    home = args.home.resolve()
    artifact_root = (ROOT / "data/local-artifacts").resolve()
    inside_checkout_copy = ROOT.is_relative_to(artifact_root) and home.is_relative_to(ROOT)
    if home == artifact_root or not home.is_relative_to(artifact_root) or inside_checkout_copy:
        parser.error("research home must be in the dedicated local-artifact tree")
    if args.action == "probe-boundary":
        try:
            (LEGACY / "AGENTS.md").read_text()
        except PermissionError:
            result = {"status": "passed", "legacy_access": "denied", "guard": "active in CLI and calculation child"}
        else:
            raise RuntimeError("legacy boundary failed")
    elif args.action == "refresh":
        settings = json.loads(args.settings.read_text()) if args.settings.exists() else {}
        if (not args.settings.exists() and args.settings == ROOT / "data/private/static-research.json"
                and (ROOT / "data/personal/installed.json").exists()):
            settings = json.loads((ROOT / "data/private/secrets.json").read_text()).get("api_keys", {})
        home.mkdir(parents=True, exist_ok=True)
        result = refresh(home, ResearchSources(home / "provider-cache", settings), as_of=args.as_of)
    elif args.action == "status":
        result = status(home) if (home / "state.json").is_file() else {"status":"not_started"}
    elif args.action == "freeze":
        # Refresh already prepares and verifies an immutable frozen input.
        result = {"status": "passed", "snapshot": str(current_snapshot(home))}
    else:
        snapshot = current_snapshot(home)
        directory = (args.directory or home / "experiments" / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")).resolve()
        if not directory.is_relative_to(home / "experiments"):
            parser.error("diagnostic output must be under home/experiments")
        result = run_workflow("diagnose", directory, snapshot=snapshot)
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
