"""Local project entry; stores only an authorized credential-file reference."""

import json
import os
import sys
from pathlib import Path


def configured_bundle(root, settings_file):
    if settings_file.exists():
        configured = json.loads(settings_file.read_text()).get("qqqm_observation_bundle")
        if configured is not None:
            return root / configured
    return None


def main():
    root = Path(__file__).resolve().parents[1]
    os.chdir(root)
    sys.path.insert(0, str(root / "src"))
    arguments = sys.argv[1:] or ["worker"]
    if ((root / "config/methods/index.json").is_file() and "--help" not in arguments
            and not (root / "data/runtime-settings.json").is_file()
            and not any(a == "--db" or a.startswith("--db=") for a in arguments)):
        raise SystemExit("请先运行 scripts/setup_local.py init --accept-methods")
    if arguments[0] == 'weekly-inspect':
        from investment_assistant.weekly_runtime import route
        route('run_qqqm.py', arguments)
    settings_file = root / "data/runtime-settings.json"
    if (arguments[0] in {"worker", "collect", "score", "quality", "weekly-inspect", "track", "track-init"}
            and not any(a == "--bundle" or a.startswith("--bundle=") for a in arguments)
            and settings_file.exists()):
        bundle = configured_bundle(root, settings_file)
        if bundle is not None:
            arguments += ["--bundle", str(bundle)]
    explicit = any(arg == "--secrets-file" or arg.startswith("--secrets-file=") for arg in arguments)
    if arguments[0] in {"worker", "collect", "score", "dashboard-collect", "quality", "weekly-inspect", "notify"} and not explicit and "--help" not in arguments and settings_file.exists():
        try:
            settings = json.loads(settings_file.read_text())
            source = settings.get("lixinger_secrets_file")
            if source is not None:
                if not isinstance(source, str) or not source.strip():
                    raise ValueError("credential-file reference must be a path")
                source_path = Path(source).expanduser()
                if not source_path.is_absolute():
                    source_path = settings_file.parent / source_path
                arguments += ["--secrets-file", str(source_path)]
        except (OSError, ValueError, TypeError, AttributeError):
            raise SystemExit("local runtime settings unavailable; check credential-file reference") from None
    sys.argv = ["investment_assistant", *arguments]
    if arguments[0] == 'serve':
        from investment_assistant.web import serve_main as run
    else:
        from investment_assistant.__main__ import main as run

    run()


if __name__ == "__main__":
    main()
