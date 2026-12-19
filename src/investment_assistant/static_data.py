"""Independent original-pool refresh: raw captures → verified revision → frozen input.

Each run is immutable. A single atomic state pointer adopts only a fully
validated revision. Product storage and legacy repositories are never opened.
"""

import fcntl
import gzip
import hashlib
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from .market_clock import calendar, sessions, timing
from .static_data_contract import ROOT, contract, fingerprint
from .static_data_governance import compare, semantic, validate_macro, validate_prices
from .static_snapshot import freeze_canonical

APP_ID = 0x53544154


def write(path, data):
    raw = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(raw)
    temporary.replace(path)


def status(home: Path):
    return json.loads((home / "state.json").read_text())


def current_snapshot(home: Path):
    state = status(home)
    if state["status"] != "passed":
        raise ValueError("latest research refresh is not governed/clean")
    run = (home / "runs" / state["run_id"]).resolve()
    if not run.is_relative_to((home / "runs").resolve()):
        raise ValueError("invalid research revision directory")
    report = _verify_run(run)
    if report.get("contract_sha256") != fingerprint(contract()):
        raise ValueError("static research inputs require a refresh under the current source contract")
    from .static_snapshot import load_snapshot_input

    load_snapshot_input(run / "snapshot", contract()["config"])
    return run / "snapshot"


def _verify_run(run):
    report = json.loads((run / "report.json").read_text())
    files = {
        "snapshot/manifest.json": report["snapshot_manifest_sha256"],
        "canonical.sqlite3": report["database_sha256"],
        "accepted-inputs.json.gz": report["accepted_inputs_sha256"],
        **report["captures"],
    }
    for name, expected in files.items():
        path = (run / name).resolve()
        if not path.is_relative_to(run.resolve()) or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("governed input fingerprint changed")
    return report


def _capture(source, spec, ends, directory):
    data, hashes = {}, {}
    for item in [*spec["assets"], *spec["series"]]:
        price = "symbol" in item
        key = item["symbol"] if price else item["key"]
        start = item["start"] if price else spec["macro_start"]
        end = ends[item["market"]]
        write(directory.parent / "progress.json", {"round": directory.name, "dataset": key})
        payload = source.prices(item, start, end) if price else source.macro(item, start, end)
        payload["rows"] = validate_prices(payload, item, end) if price else validate_macro(payload, item, start, end)
        file = directory / (key + ".json.gz")
        file.write_bytes(gzip.compress(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(), mtime=0))
        hashes[file.name] = hashlib.sha256(file.read_bytes()).hexdigest()
        data[key] = payload
    return data, hashes


def _database(path, spec, data, ends, revision):
    with sqlite3.connect(path) as c:
        c.execute(f"PRAGMA application_id={APP_ID}")
        prices = pd.DataFrame([row for item in spec["assets"] for row in data[item["symbol"]]["rows"]])
        # Consistent schema: optional US corporate actions must not turn CN missing
        # action fields into NaNs in the canonical input contract.
        prices = prices.drop(columns=["dividend", "split"], errors="ignore")
        prices.to_sql("market_bars", c, index=False)
        macro = pd.DataFrame([row for item in spec["series"] for row in data[item["key"]]["rows"]])
        macro.to_sql("raw_macro_observations", c, index=False)
        calendars = [
            {"market": market, "trade_date": day, "is_open": 1, "session_name": "regular"}
            for market in ends
            for day in sessions(spec["macro_start"], ends[market], market)
        ]
        pd.DataFrame(calendars).to_sql("market_calendar", c, index=False)
        c.execute(
            "CREATE TABLE market_adjustment_reconciliation_state (market TEXT,symbol TEXT,source_name TEXT,status TEXT,revision_id TEXT,enforcement_enabled INT,checked_at TEXT)"
        )
        c.executemany(
            "INSERT INTO market_adjustment_reconciliation_state VALUES (?,?,?,'clean',?,1,?)",
            [(a["market"], a["symbol"], a["source"], revision, datetime.now(UTC).isoformat()) for a in spec["assets"]],
        )
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def refresh(home: Path, source, *, as_of: str, now=None):
    home = home.resolve()
    if home == ROOT or not home.is_relative_to(ROOT / "data/local-artifacts"):
        # Tests use isolated temp homes; never permit an existing product DB
        # or any source directory to be adopted as a research repository.
        if home.is_relative_to(ROOT):
            raise ValueError("research data home must be under data/local-artifacts")
    if (home / "canonical.sqlite3").exists():
        raise ValueError("unversioned warehouse refused")
    home.mkdir(parents=True, exist_ok=True)
    with (home / ".writer.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("research writer busy") from None
        old = status(home) if (home / "state.json").exists() else {}
        run_id = str(uuid.uuid4())
        run = home / "runs" / run_id
        run.mkdir(parents=True)
        accepted = old.get("accepted")
        state = {"status": "running", "run_id": run_id, "as_of": as_of, "accepted": accepted}
        write(home / "state.json", state)
        try:
            now = now or datetime.now(UTC)
            if as_of > now.date().isoformat():
                raise ValueError("future acquisition cutoff refused")
            spec = contract()
            implementation = {
                name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                for name in [
                    "src/investment_assistant/" + n + ".py"
                    for n in [
                        "static_data",
                        "static_data_contract",
                        "static_data_sources",
                        "tiingo_prices",
                        "static_data_governance",
                        "static_snapshot",
                        "source_inputs",
                        "market_clock",
                        "research_boundary",
                    ]
                ]
            }

            ends = {
                m: calendar(m)
                .date_to_session(min(as_of, timing(now, m)["closed_session"]), direction="previous")
                .date()
                .isoformat()
                for m in ["CN", "US"]
            }
            prior = _verify_run(home / "runs" / accepted) if accepted else None
            if prior and any(ends[m] < prior["market_cutoffs"][m] for m in ends):
                raise ValueError("cannot replace latest revision with an older cutoff")
            rounds, captures = [], {}
            for i in [1, 2]:
                folder = run / str(i)
                folder.mkdir()
                data, hashes = _capture(source, spec, ends, folder)
                rounds.append(data)
                captures.update({f"{i}/{name}": sha for name, sha in hashes.items()})
            differences, warnings = compare(*rounds)
            if differences:
                raise ValueError("two complete source reads unstable: " + ",".join(differences[:10]))
            data = rounds[1]
            if accepted:
                _verify_run(home / "runs" / accepted)
                previous = json.loads(
                    gzip.decompress((home / "runs" / accepted / "accepted-inputs.json.gz").read_bytes())
                )
                for key, payload in data.items():
                    field = "trade_date" if key in {a["symbol"] for a in spec["assets"]} else "observation_date"
                    if {r[field] for r in previous[key]["rows"]} - {r[field] for r in payload["rows"]}:
                        raise ValueError("canonical history deletion forbidden: " + key)
            content = {k: semantic(v) for k, v in data.items()}
            revision = fingerprint({"contract": spec, "content": content})
            (run / "accepted-inputs.json.gz").write_bytes(
                gzip.compress(json.dumps(content, allow_nan=False).encode(), mtime=0)
            )
            db = run / "canonical.sqlite3"
            _database(db, spec, data, ends, revision)
            manifest = freeze_canonical(db, spec["config"], run / "snapshot", as_of=as_of)
            if implementation != {
                name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in implementation
            }:
                raise ValueError("collector implementation changed during refresh")
            manifest["independent_governance"] = {
                "revision": revision,
                "stable_reads": 2,
                "contract_sha256": fingerprint(spec),
                "implementation": implementation,
                "captures": captures,
                "macro_visibility": spec["macro_visibility"],
            }
            write(run / "snapshot/manifest.json", manifest)
            report = {
                **state,
                "status": "passed",
                "accepted": run_id,
                "revision": revision,
                "market_cutoffs": ends,
                "snapshot": str(run / "snapshot"),
                "captures": captures,
                "contract_sha256": fingerprint(spec),
                "implementation": implementation,
                "volume_warnings": warnings,
                "previous_revision": old.get("revision"),
                "database_sha256": hashlib.sha256(db.read_bytes()).hexdigest(),
                "accepted_inputs_sha256": hashlib.sha256((run / "accepted-inputs.json.gz").read_bytes()).hexdigest(),
                "input_sha256": manifest["sha256"],
                "snapshot_manifest_sha256": hashlib.sha256((run / "snapshot/manifest.json").read_bytes()).hexdigest(),
                "macro_visibility": spec["macro_visibility"],
                "writes_product_database": False,
                "stage": json.loads((run / "progress.json").read_text()) if (run / "progress.json").exists() else None,
            }
            write(run / "report.json", report)
            write(home / "state.json", report)
            return report
        except Exception as exc:
            # Raw external exceptions may echo credentials. Only adapters'
            # explicitly sanitized ValueErrors are retained verbatim.
            reason = (
                str(exc)[:400]
                if isinstance(exc, ValueError)
                else type(exc).__name__ + ": refresh failed; inspect stage evidence"
            )
            report = {
                **state,
                "status": "blocked",
                "reason": reason,
                "writes_product_database": False,
                "stage": json.loads((run / "progress.json").read_text()) if (run / "progress.json").exists() else None,
                "captures": {
                    str(p.relative_to(run)): hashlib.sha256(p.read_bytes()).hexdigest() for p in run.glob("*/*.json.gz")
                },
            }
            write(run / "report.json", report)
            write(home / "state.json", report)
            return report
