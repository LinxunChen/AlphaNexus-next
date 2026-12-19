"""Effective, per-model factor contracts written by the formal score switch."""

import json
import os
import plistlib
import pwd
import subprocess
from datetime import datetime
from pathlib import Path

from .factor_catalog import fingerprint
from .storage import connection

ROOT = Path(__file__).resolve().parents[2]
TABLE = "score_factor_registrations"


def register(conn, checked, path, now):
    receipt = checked["factor_inputs"]
    if (
        receipt["asset"] != checked["asset"]
        or receipt["use"] != "量化评分"
        or not receipt["fields"]
        or not receipt["version"]
    ):
        raise ValueError("正式切换缺少同标的量化评分 L2 登记")
    row = {k: checked[k] for k in ("asset", "model_version", "model_definition_id", "promotion_report_id", "target")}
    row.update(
        registered_at=now.isoformat(),
        path=str(Path(path).resolve()),
        factor_inputs=receipt,
        original_sha256=checked["original_sha256"],
        snapshot_sha256=checked["snapshot_sha256"],
    )
    conn.execute("""CREATE TABLE IF NOT EXISTS score_factor_registrations(
        asset TEXT NOT NULL, registered_at TEXT NOT NULL, sha256 TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(asset,registered_at))""")
    conn.execute(
        "INSERT INTO score_factor_registrations VALUES(?,?,?,?)",
        (row["asset"], row["registered_at"], fingerprint(row), json.dumps(row, ensure_ascii=False)),
    )
    return fingerprint(row)


def registrations(primary, end, *, symbol=None, route=None, start=None, expected_sha256=None):
    from .storage import isolated_route, restore_scope
    scope = restore_scope(primary)
    with connection(Path(primary), readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (TABLE,)).fetchone():
            return []
        query = "SELECT * FROM score_factor_registrations WHERE julianday(registered_at)<=julianday(?)"
        params = [end.isoformat()]
        if symbol is not None:
            query += " AND asset=?"
            params.append(symbol)
        if route:
            for key in ("path", "model_version", "model_definition_id"):
                query += f" AND json_extract(payload,'$.{key}')=?"
                value = route[key]
                if key == "path" and scope:
                    origins = {v: k for k, v in scope["routes"].items()}
                    value = origins[str(value)]
                params.append(value)
        if start is not None:
            query += " AND julianday(registered_at)>julianday(?)"
            params.append(start.isoformat())
        query += " ORDER BY julianday(registered_at) DESC,rowid DESC"
        if symbol is not None:
            query += " LIMIT 1"
        result = []
        for record in conn.execute(query, params):
            row = json.loads(record["payload"])
            if (
                fingerprint(row) != record["sha256"]
                or row["asset"] != record["asset"]
                or row["registered_at"] != record["registered_at"]
            ):
                raise ValueError("评分晋升的因子登记指纹或生效时间不符")
            if expected_sha256 is not None and record["sha256"] != expected_sha256:
                raise ValueError("正式切换的因子登记与批准报告或切换回执不符")
            if scope:
                row["path"] = isolated_route(scope, row["path"])
            result.append(row)
        return result


def verify_switch(primary, applied, qualification):
    when = datetime.fromisoformat(applied["applied_at"])
    # The switch signs the archived path. Only the verified result is routed to the isolated ledger.
    rows = registrations(primary, when, symbol=applied["asset"],
                         expected_sha256=applied.get("factor_registration_sha256") or "")
    if not rows:
        raise ValueError("正式切换缺少可回读的因子库登记")
    row = rows[0]
    if (
        row["registered_at"] != applied["applied_at"]
        or any(
            row[k] != applied.get(k)
            for k in (
                "asset",
                "model_definition_id",
                "model_version",
                "promotion_report_id",
                "target",
                "original_sha256",
                "snapshot_sha256",
            )
        )
        or row["factor_inputs"] != applied.get("factor_inputs")
        or any(row["factor_inputs"][k] != qualification[k] for k in ("asset", "use", "fields"))
    ):
        raise ValueError("正式切换的因子登记与批准报告或切换回执不符")


def expected_fields(symbol, route, legacy, registration):
    if not route:
        return []
    if registration and all(registration[k] == route[k] for k in ("path", "model_version", "model_definition_id")):
        return registration["factor_inputs"]["fields"]
    previous = legacy.get(route["model_version"], {})
    if previous.get("asset") != symbol:
        return []
    return [{**field, "role": "required"} for field in previous["fields"]]


def check_service_catalogues(primary, package, as_of, contract):
    """A checkout can see a newer L2 catalogue than the installed worker and Web."""
    if Path(primary).resolve() != (ROOT / "data/runtime.sqlite").resolve():
        return
    checked = {ROOT}
    for role in ("worker", "web"):
        plist = Path.home() / "Library/LaunchAgents" / f"com.{pwd.getpwuid(os.getuid()).pw_name}.alphanexus-next.{role}.plist"
        if not plist.is_file():
            continue
        root = Path(plistlib.loads(plist.read_bytes())["WorkingDirectory"]).resolve(strict=True)
        if root in checked:
            continue
        checked.add(root)
        if not (root / "src/investment_assistant/factor_model_registry.py").is_file():
            raise ValueError(f"{role} 正式发布目录尚未包含晋升因子登记")
        proc = subprocess.run(
            [
                str(root / ".venv/bin/python"),
                "-m",
                "investment_assistant.factor_candidate",
                "--asset",
                contract["asset"],
                "--use",
                contract["use"],
                "--as-of",
                as_of.isoformat(),
                "--package",
                str(Path(package).resolve(strict=True)),
            ],
            cwd=root,
            env={**os.environ, "PYTHONPATH": str(root / "src")},
            capture_output=True,
            text=True,
        )
        if proc.returncode or json.loads(proc.stdout) != contract:
            raise ValueError(f"{role} 正式发布目录的 L2 资格与晋升候选不一致")
