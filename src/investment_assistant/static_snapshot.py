"""Immutable research snapshots from explicit, query-only canonical sources."""
import gzip
import hashlib
import io
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def decode_snapshot(path: Path) -> dict:
    data = json.loads(gzip.decompress(path.read_bytes()))
    return {
        "bars": pd.read_json(io.StringIO(data["frames"]["bars"]), orient="table"),
        "macro": pd.read_json(io.StringIO(data["frames"]["macro"]), orient="table"),
        "calendars": {k: pd.read_json(io.StringIO(v), orient="table") for k, v in data["calendars"].items()},
        "scores": pd.DataFrame(), "market_data_revision_id": data["market_data_revision_id"],
        "external_snapshot": data.get("external_snapshot"),
    }


def load_snapshot_input(path: Path, config: dict) -> dict:
    """Audit input is always an explicitly frozen snapshot, never a live DB."""
    if path.is_dir():
        manifest = json.loads((path / "manifest.json").read_text())
        if manifest.get("schema") != "canonical-static-snapshot-v1" or not manifest.get("gate_states") or any(r["status"] != "clean" or not r["revision_id"] for r in manifest["gate_states"]):
            raise ValueError("snapshot canonical governance evidence missing")
        file = path / "input-snapshot.json.gz"
        if digest(file.read_bytes()) != manifest["sha256"]:
            raise ValueError("snapshot fingerprint mismatch")
        if manifest["config_sha256"] != digest(json.dumps(config, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()):
            raise ValueError("snapshot baseline configuration differs")
        path = file
    elif path.suffix != ".gz":
        raise ValueError("research audit requires a frozen snapshot, not a live database")
    return decode_snapshot(path)


def freeze_canonical(source: Path, config: dict, destination: Path, *, as_of: str) -> dict:
    """Read all original assets/proxies plus FX/rates in one read transaction.

    Governance failure stops before reading numerical inputs. No network
    fallback, DB write, implicit source substitution or source repair.
    """
    cutoff = datetime.fromisoformat(as_of).date().isoformat()
    if cutoff > datetime.now(UTC).date().isoformat():
        raise ValueError("snapshot cutoff cannot be in the future")
    if destination.exists():
        raise ValueError("use a fresh immutable snapshot destination")
    components = config["strategies"]["core_cny_multi_asset"]["components"]
    physical = {c["symbol"]: c for c in [*components, *[c["historical_proxy"] for c in components if c.get("historical_proxy")]]}
    with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        states, blocked = [], []
        for symbol, component in sorted(physical.items()):
            rows = [dict(r) for r in connection.execute("SELECT * FROM market_adjustment_reconciliation_state WHERE market=? AND symbol=? AND enforcement_enabled=1", (component["market"], symbol))]
            states.extend(rows)
            if len(rows) != 1 or any(r["status"] != "clean" or not r["revision_id"] for r in rows):
                blocked.append(symbol)
        if blocked:
            raise ValueError("前复权门禁未通过：" + ", ".join(blocked))
        from .market_clock import calendar, timing
        now = datetime.now(UTC)
        market_cutoffs = {market: min(cutoff, timing(now, market)["closed_session"]) for market in {c["market"] for c in physical.values()}}
        market_cutoffs = {market: calendar(market).date_to_session(day, direction="previous").date().isoformat() for market, day in market_cutoffs.items()}
        frames = []
        for state in states:
            frame = pd.read_sql_query("SELECT symbol,market,trade_date,open,high,low,close,adj_close,volume,source_name,source_timestamp FROM market_bars WHERE market=? AND symbol=? AND source_name=? AND trade_date<=? ORDER BY trade_date", connection, params=[state["market"], state["symbol"], state["source_name"], market_cutoffs[state["market"]]])
            if frame.empty or frame.duplicated(["symbol", "trade_date"]).any():
                raise ValueError("canonical price coverage invalid: " + state["symbol"])
            frames.append(frame)
        calendars = {market: pd.read_sql_query("SELECT market,trade_date,is_open,session_name FROM market_calendar WHERE market=? AND is_open=1 AND trade_date<=? ORDER BY trade_date", connection, params=[market, market_cutoffs[market]]) for market in market_cutoffs}
        for market, frame in calendars.items():
            if frame.empty:
                raise ValueError("snapshot calendar missing: " + market)
            exchange = calendar(market)
            last = exchange.date_to_session(market_cutoffs[market], direction="previous")
            first = max(str(frame.trade_date.min()), exchange.first_session.date().isoformat())
            expected_sessions = set(exchange.sessions_in_range(first, last).strftime("%Y-%m-%d"))
            if expected_sessions - set(frame.trade_date):
                raise ValueError("canonical calendar coverage gap: " + market)
        logical = {c["symbol"] for c in components}
        for state, frame in zip(states, frames, strict=True):
            prices = frame[["open", "close", "adj_close"]].apply(pd.to_numeric, errors="coerce")
            if not np.isfinite(prices).all().all() or (prices <= 0).any().any():
                raise ValueError("canonical prices contain missing/nonpositive values")
            end = market_cutoffs[state["market"]]
            if state["symbol"] not in logical:
                end = min(end, max(c["historical_proxy"]["effective_through"] for c in components if c.get("historical_proxy", {}).get("symbol") == state["symbol"]))
            expected = {d for d in calendars[state["market"]].trade_date if str(frame.trade_date.min()) <= d <= end}
            missing = sorted(expected - set(frame.trade_date))
            if missing:
                raise ValueError(f"canonical price/calendar gap: {state['symbol']} {missing[:3]}")
        keys = [config["data_inputs"][k]["series_key"] for k in ["usd_cny_spot", "cny_cash_rate", "usd_cash_rate"]]
        macro = pd.read_sql_query("SELECT market,series_key,observation_date,release_date,observation_value,source_name,source_timestamp FROM raw_macro_observations WHERE series_key IN (?,?,?) AND release_date<=? ORDER BY series_key,release_date,observation_date", connection, params=[*keys, cutoff])
        if set(macro.series_key) != set(keys) or any(v.empty for v in calendars.values()):
            raise ValueError("snapshot macro/calendar inputs missing")
        if macro.duplicated(["market", "series_key", "observation_date", "release_date"]).any():
            raise ValueError("ambiguous macro vintage; snapshot rejected")
    revision = digest(json.dumps([(r["market"], r["symbol"], r["revision_id"]) for r in states], separators=(",", ":")).encode())
    payload = {"spec_hash": None, "market_data_revision_id": revision, "external_snapshot": None, "frames": {"bars": pd.concat(frames, ignore_index=True).to_json(orient="table", date_format="iso", double_precision=15), "macro": macro.to_json(orient="table", date_format="iso", double_precision=15)}, "calendars": {k: v.to_json(orient="table", date_format="iso", double_precision=15) for k, v in calendars.items()}}
    raw = gzip.compress(json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False).encode(), mtime=0)
    # Validate full original price/macro execution semantics before publishing.
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".pending")
    temporary.mkdir()
    try:
        (temporary / "input-snapshot.json.gz").write_bytes(raw)
        manifest = {"schema": "canonical-static-snapshot-v1", "as_of": cutoff, "market_cutoffs": market_cutoffs, "captured_at": datetime.now(UTC).isoformat(), "source_database": str(source.resolve()), "sha256": digest(raw), "config_sha256": digest(json.dumps(config, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()), "gate_states": states, "price_coverage": {r["symbol"]: {"start": str(f.trade_date.min()), "end": str(f.trade_date.max()), "rows": len(f)} for r, f in zip(states, frames, strict=True)}, "historical_pit": "unverified", "writes_source_database": False}
        (temporary / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        from .static_workflow import run_workflow
        validation = run_workflow("check-snapshot", temporary / "validation", snapshot=temporary, timeout=60)
        if validation["status"] != "passed":
            raise ValueError("snapshot execution semantics rejected: " + validation.get("reason", validation["status"]))
        temporary.rename(destination)
    except BaseException:
        # Preserve an incomplete directory for inspection; never publish it.
        raise
    return manifest
