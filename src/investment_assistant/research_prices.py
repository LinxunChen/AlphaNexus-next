"""QQQ research archive; independent of QQQM scoring and frozen R006 inputs."""

import hashlib
import json
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .market_clock import timing
from .pipeline import collect, digest, validate
from .storage import assert_symbol, connection, initialize, latest
from .technical import coverage
from .tiingo_prices import HistoryUnavailable, TiingoPrices, verify

HISTORY_START = "1999-03-10"
SNAPSHOT_CONTRACT = "qqq-research-prices-v1"


def read_archive(path: Path, now: datetime) -> dict[str, Any]:
    target = timing(now)["expected_session"]
    if not path.exists():
        return {"symbol": "QQQ", "status": "missing", "expected_session": target, "publication": None, "runs": []}
    with connection(path, readonly=True) as conn:
        assert_symbol(conn, "QQQ")
        publication = latest(conn)
        runs = [dict(row) for row in conn.execute("SELECT * FROM runs ORDER BY rowid")]
        versions = []
        for row in conn.execute("SELECT * FROM publications ORDER BY id"):
            saved = json.loads(row["payload"])
            versions.append({"revision": row["revision"], "run_id": row["run_id"],
                             "published_at": row["published_at"], "coverage": saved["coverage"],
                             "reconciliation": saved["reconciliation"]})
        batches = [dict(row) for row in conn.execute(
            "SELECT id,run_id,collected_at,source,source_version,start,end,digest FROM raw_batches ORDER BY id"
        )]
    status = "missing"
    if publication:
        status = "ready" if publication["rows"][-1]["date"] == target else "stale"
        if not publication["coverage"]["complete"]:
            status = "gaps"
    if runs and runs[-1]["status"] in {"failed", "running", "interrupted"}:
        status = runs[-1]["status"]
    return {"symbol": "QQQ", "status": status, "expected_session": target, "publication": publication,
            "runs": runs, "versions": versions, "raw_batches": batches}


class RetainedArchivePrices(TiingoPrices):
    def fetch(self, start, end, *, retained=False):
        from .tiingo_prices import failure
        try:
            return self.read_history(start, end)
        except HistoryUnavailable as exc:
            raise failure("local_history_unavailable", symbol=self.symbol, target=end) from exc


def update_archive(path: Path, now: datetime, *, scheduled: bool = False, offline: bool = False) -> dict[str, Any]:
    if path.exists():
        with connection(path, readonly=True) as conn:
            assert_symbol(conn, "QQQ")
            previous = conn.execute("SELECT json_extract(payload, '$.source') FROM publications ORDER BY id DESC LIMIT 1").fetchone()
            if previous and previous[0] != "tiingo":
                raise ValueError("historical research archive is read-only; use the new Tiingo archive")
    initialize(path, symbol="QQQ")
    prices = RetainedArchivePrices if offline else TiingoPrices
    collected = collect(
        path, prices(symbol="QQQ", include_open=True), now,
        history_start=HISTORY_START, symbol="QQQ", scheduled=scheduled, pause=time.sleep,
    )
    current = read_archive(path, now)
    publication = current["publication"]
    return {
        "symbol": "QQQ", "status": current["status"], "expected_session": current["expected_session"],
        "collection": collected, "last_run": current["runs"][-1] if current["runs"] else None,
        "revision": publication["revision"] if publication else None,
        "coverage": publication["coverage"] if publication else None,
        "reconciliation": publication["reconciliation"] if publication else None,
    }


def load_snapshot(path: Path) -> dict[str, Any]:
    manifest = json.loads((path / "manifest.json").read_text())
    raw = (path / "prices.json").read_bytes()
    identity = {key: value for key, value in manifest.items() if key != "snapshot_id"}
    if (manifest.get("contract") != SNAPSHOT_CONTRACT or manifest.get("symbol") != "QQQ"
            or digest(identity) != manifest.get("snapshot_id")
            or hashlib.sha256(raw).hexdigest() != manifest.get("prices_sha256")):
        raise ValueError("research snapshot fingerprint mismatch")
    publication = json.loads(raw)
    rows = publication["rows"]
    validate(rows, HISTORY_START, manifest["end"], research_prices=True)
    if (publication["symbol"] != "QQQ" or publication["history_start"] != HISTORY_START
            or not coverage(rows, HISTORY_START, manifest["end"])["complete"] or rows[-1]["date"] != manifest["end"]
            or digest({"rows": rows, "source": publication["source"], "version": publication["source_version"]})
            != publication["revision"]):
        raise ValueError("research snapshot dataset mismatch")
    if any(manifest.get(key) != publication.get(key) for key in (
        "market", "currency", "source", "source_version", "collected_at", "reconciled_at"
    )) or manifest.get("start") != HISTORY_START:
        raise ValueError("research snapshot source contract mismatch")
    return {"symbol": "QQQ", "status": "frozen", "snapshot_id": manifest["snapshot_id"],
            "snapshot_path": str(path.resolve()), "manifest": manifest, "publication": publication}


def freeze_snapshot(path: Path, directory: Path, now: datetime) -> dict[str, Any]:
    current = read_archive(path, now)
    if current["status"] != "ready":
        raise ValueError(f"research snapshot blocked: archive {current['status']}")
    publication = current["publication"]
    if publication.get("source") != "tiingo":
        raise ValueError("new QQQ snapshots require a Tiingo publication")
    verify(publication)
    raw = json.dumps(publication, sort_keys=True, allow_nan=False).encode()
    manifest = {
        "contract": SNAPSHOT_CONTRACT, "symbol": "QQQ", "market": "US", "currency": "USD",
        "start": HISTORY_START, "end": publication["rows"][-1]["date"],
        "price_basis": "split-normalized open and close; provider dividend-and-split-adjusted adjOpen and adjClose",
        "source": publication["source"], "source_version": publication["source_version"],
        "collected_at": publication["collected_at"], "reconciled_at": publication["reconciled_at"],
        "historical_pit": "unverified", "prices_sha256": hashlib.sha256(raw).hexdigest(),
    }
    manifest["snapshot_id"] = digest(manifest)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / manifest["snapshot_id"]
    if not target.exists():
        # Publish a complete directory atomically; interrupted writes cannot
        # turn a partial pair into a usable frozen snapshot.
        with tempfile.TemporaryDirectory(dir=directory) as staging:
            staged = Path(staging)
            (staged / "prices.json").write_bytes(raw)
            (staged / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
            try:
                staged.rename(target)
            except OSError:
                if not target.exists():
                    raise
    frozen = load_snapshot(target)
    if frozen["snapshot_id"] != manifest["snapshot_id"]:
        raise ValueError("research snapshot identity collision")
    return {key: value for key, value in frozen.items() if key != "publication"}
