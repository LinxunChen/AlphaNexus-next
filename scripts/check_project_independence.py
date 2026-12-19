"""Read-only post-restore checks for the local installation, without the source checkout."""

import json
import os
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_assistant.artifact_store import sha  # noqa: E402
from investment_assistant.research_boundary import check_path  # noqa: E402

INDEX_SHA = "b1fdb75f6992e8e8a42fd0187fee6a71c3cf8542ce69fc555aa9c94cf09cf521"
LOADER_SHA = "a492489f0572d744ff18702cbc20ea312bcbc34605d50cb4c1d5316bd7e6ed05"


def regular(path):
    check_path(path)
    if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("expected a standalone regular file")
    return path


def check_settings(root):
    settings = json.loads(regular(root / "data/runtime-settings.json").read_bytes())
    regular(root / "data/private/static-research.json")
    # Only check the reference and file metadata. Never load or print the keys.
    private = regular(Path(settings["lixinger_secrets_file"]).expanduser())
    if private.stat().st_uid != os.getuid() or stat.S_IMODE(private.stat().st_mode) & 0o077:
        raise ValueError("private runtime file is not restricted to its owner")
    bundle = root / settings["qqqm_observation_bundle"]
    check_path(bundle)
    if not bundle.resolve(strict=True).is_relative_to(root) or not bundle.is_dir():
        raise ValueError("active model bundle is outside this project")
    regular(bundle.resolve() / "admission.json")


def check_history(folder):
    catalog = regular(folder / "index.json")
    if sha(catalog) != INDEX_SHA or sha(regular(folder / "historical_material.py")) != LOADER_SHA:
        raise ValueError("independent input catalog or loader changed")
    files = json.loads(catalog.read_bytes())["files"]
    for name, proof in files.items():
        path = folder / name
        if not path.is_relative_to(folder) or ".." in path.parts:
            raise ValueError("input outside local archive")
        if regular(path).stat().st_size != proof["bytes"] or sha(path) != proof["sha256"]:
            raise ValueError(f"independent input differs: {name}")
    return len(files)


if __name__ == "__main__":
    check_settings(ROOT)
    count = check_history(ROOT / "data/local-artifacts/independent-inputs-v1")
    print(json.dumps(dict(status="passed", settings=True, historical_inputs=count)))
