"""Resolve a separately authorized first original from the pre-release capture, never from scores."""

import hashlib
import json
from pathlib import Path

from .factor_production_inputs import instant
from .storage import connection


def _verified(path, checksum):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != checksum:
        raise ValueError("切版前置证据文件指纹不符")
    return json.loads(data)


def release_expectations(paths, start, end):
    releases = []
    for path in paths:
        if not Path(path).is_file():
            continue
        with connection(Path(path), readonly=True) as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_activation'"
            ).fetchone():
                continue
            for row in conn.execute(
                """SELECT payload FROM model_activation WHERE julianday(activated_at)>julianday(?)
                    AND julianday(activated_at)<=julianday(?) ORDER BY julianday(activated_at),rowid""",
                (start.isoformat(), end.isoformat()),
            ):
                activation = json.loads(row[0])
                if not activation.get("research_package"):
                    continue
                package = Path(activation["research_package"]).resolve()
                facts = _verified(package, activation["research_package_sha256"])
                keys = ("model_version", "model_definition_id")
                if facts.get("asset") != activation.get("symbol") or any(
                    facts.get(k) != activation.get(k) for k in keys
                ):
                    raise ValueError("切版前置文件身份不符")
                if "current_snapshot" not in facts:
                    continue
                ref = facts["current_snapshot"]
                capture_path = (package.parent / ref["path"]).resolve()
                if not capture_path.is_relative_to(package.parent):
                    raise ValueError("切版前置输入路径不符")
                capture = _verified(capture_path, ref["sha256"])
                when = instant(activation["activated_at"])
                if capture.get("symbol") != activation["symbol"] or capture.get("kind") != "current_capture":
                    raise ValueError("切版前置输入身份不符")
                target = capture["requested_target"]
                releases.append(
                    dict(
                        symbol=activation["symbol"],
                        session=target,
                        activated_at=when.isoformat(),
                        model_version=activation["model_version"],
                        model_definition_id=activation["model_definition_id"],
                        path=path,
                        preflight_sha256=activation["research_package_sha256"],
                        planned_input_sha256=ref["sha256"],
                    )
                )
    return releases
