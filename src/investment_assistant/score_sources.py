"""Research-only source capture and admission; never writes an operational DB."""

from __future__ import annotations

import gzip
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from .dashboard_sources import DashboardSources
from .dashboard_store import read_dashboard
from .market_clock import sessions
from .score_evaluation import ROOT, STANDARD
from .static_data_sources import ResearchSources
from .storage import connection

REQUIRED = ("index", "etf", "bond", "cash")


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n")


def capture_dividend(directory: Path, *, source_db: Path, as_of: str, refresh: bool = False,
                     secrets_file: Path | None = None, settings_file: Path | None = None) -> dict:
    """Copy committed publications, optionally probe already configured providers."""
    directory = directory.resolve()
    if not directory.is_relative_to(ROOT / "data/local-artifacts") or directory.exists():
        raise ValueError("capture needs a fresh directory under data/local-artifacts")
    date.fromisoformat(as_of)
    directory.mkdir(parents=True)
    profile_path = ROOT / "research/contracts/assets/563020.json"
    profile = json.loads(profile_path.read_text())
    dataset = {}
    errors = {}
    with connection(source_db, readonly=True) as conn:
        publications = read_dashboard(conn)["publications"]
        for name, key in [("valuation_display", "h30269_dy"), ("etf", "price:563020")]:
            if key in publications:
                dataset[name] = publications[key]
    if refresh:
        source = DashboardSources(directory / "provider-cache", secrets_file=secrets_file)
        # National-debt uses open date endpoints. Overlap and compare the
        # boundary instead of silently dropping the first day of a chunk.
        last_day = (date.fromisoformat(as_of) + timedelta(days=1)).isoformat()
        windows = []
        first = date(2010, 1, 1)
        final = date.fromisoformat(last_day)
        while first < final:
            last = min(first.replace(year=first.year + 8), final)
            windows.append((first.isoformat(), last.isoformat()))
            if last == final:
                break
            first = last - timedelta(days=7)
        requests: list[tuple[str, str, dict[str, Any]]] = [
            ("index", "cn/index/fundamental", {"stockCodes": ["H30269"],
              "metricsList": ["dyr.mcw", "dyr.y5.mcw.cvpos", "cp", "r_cp", "launchDate"]}),
            ("bond", "macro/national-debt", {"areaCode": "cn", "metricsList": ["tcm_y10"]}),
        ]
        for name, endpoint, parameters in requests:
            try:
                records = []
                for window_start, window_end in windows:
                    if window_start <= window_end:
                        records.extend(source._lixinger(endpoint, {**parameters, "startDate": window_start, "endDate": window_end}))
                unique: dict[str, dict] = {}
                for row in records:
                    day = row["date"][:10]
                    if day > as_of:
                        continue
                    if day in unique and unique[day] != row:
                        raise ValueError("source boundary revision mismatch")
                    unique[day] = row
                records = [unique[day] for day in sorted(unique)]
                if any(r.get("stockCode") != "H30269" for r in records) if name == "index" else any(r.get("areaCode") != "cn" for r in records):
                    raise ValueError("source subject mismatch")
                dataset[name] = {"source": "lixinger", "subject": "H30269" if name == "index" else "CN10Y",
                                 "unit": "mixed_declared_metrics" if name == "index" else "ratio",
                                 "definition_url": "https://www.lixinger.com/api/open-api/html-doc/" + endpoint,
                                 "collected_at": datetime.now(UTC).isoformat(), "observations": records,
                                 "historical_visibility": "current-vintage; historical PIT unverified",
                                 "source_available_at": None}
            except (ValueError, RuntimeError, KeyError) as exc:
                errors[name] = type(exc).__name__ + ": source capture unavailable"
        if (settings_file is not None and settings_file.exists()) or secrets_file is not None:
            from .x0599_sources import personal_api_keys

            settings = (json.loads(settings_file.read_text()) if settings_file is not None and settings_file.is_file()
                        else personal_api_keys(secrets_file))
            provider = ResearchSources(directory / "provider-cache", settings)
            for name in ("etf", "cash"):
                try:
                    if name == "etf":
                        value = provider.prices({"symbol": "563020", "market": "CN", "source": "tushare_cn_fund_market"},
                                                profile["native_start"], as_of)
                        value.update(subject="563020", unit="CNY/share")
                    else:
                        value = provider.macro({"key": "cn_shibor_3m", "id": "3m", "market": "CN", "source": "tushare"},
                                               "2010-01-01", as_of)
                        value.update(subject="cn_shibor_3m", unit="percent")
                    value.update(collected_at=datetime.now(UTC).isoformat(), source_available_at=None,
                                 historical_visibility="current-vintage; historical PIT unverified")
                    dataset[name] = value
                except (ValueError, RuntimeError, OSError) as exc:
                    errors[name] = type(exc).__name__ + ": source capture unavailable"
    files = {}
    for name, payload in dataset.items():
        path = directory / (name + ".json.gz")
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        path.write_bytes(gzip.compress(raw, mtime=0))
        files[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest = {"asset": "563020", "as_of": as_of, "captured_at": datetime.now(UTC).isoformat(), "files": files,
                "standard_id": profile["standard_id"], "standard_sha256": hashlib.sha256(STANDARD.read_bytes()).hexdigest(),
                "profile_sha256": hashlib.sha256(profile_path.read_bytes()).hexdigest(),
                "errors": errors, "refresh_requested": refresh, "source_database_access": "mode=ro; query_only; read transaction",
                "writes_database": False}
    write_json(directory / "manifest.json", manifest)
    return audit_dividend(directory)


def read_capture(directory: Path) -> tuple[dict, dict]:
    manifest = json.loads((directory / "manifest.json").read_text())
    if manifest["asset"] != "563020" or manifest["standard_sha256"] != hashlib.sha256(STANDARD.read_bytes()).hexdigest():
        raise ValueError("capture common-standard mismatch; new review required")
    profile = ROOT / "research/contracts/assets/563020.json"
    if manifest["profile_sha256"] != hashlib.sha256(profile.read_bytes()).hexdigest():
        raise ValueError("capture asset-profile mismatch; new capture required")
    dataset = {}
    for name, digest in manifest["files"].items():
        path = directory / name
        if path.parent.resolve() != directory.resolve() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("capture fingerprint mismatch")
        dataset[name.removesuffix(".json.gz")] = json.loads(gzip.decompress(path.read_bytes()))
    return manifest, dataset


def audit_dividend(directory: Path) -> dict:
    manifest, dataset = read_capture(directory)
    report = {"asset": "563020", "standard_id": manifest["standard_id"], "input_snapshot": manifest,
              "sources": {}, "blockers": [], "writes_database": False, "experiments_run": 0}
    for name in REQUIRED:
        data = dataset.get(name)
        if not data:
            report["blockers"].append(name + ": required source missing")
            continue
        rows = data.get("observations", data.get("rows", []))
        days = [r.get("date", r.get("trade_date", r.get("observation_date", "")))[:10] for r in rows]
        days = sorted(set(days))
        missing = []
        if days:
            missing = sorted(set(sessions(max(days[0], "2010-01-01"), days[-1], "CN")) - set(days))
        values = {"records": len(rows), "start": days[0] if days else None, "end": days[-1] if days else None,
                  "missing_cn_sessions": len(missing), "first_missing_sessions": missing[:10],
                  "source": data.get("source"), "subject": data.get("subject"), "unit": data.get("unit"),
                  "historical_visibility": data.get("historical_visibility"),
                  "historical_pit": "unverified", "daily_update_verified": False}
        if not rows or missing:
            report["blockers"].append(name + ": missing source history or trading sessions")
        if name == "index":
            trading_days = set(sessions(days[0], days[-1], "CN")) if days else set()
            values["nontrading_placeholders"] = [r["date"][:10] for r in rows if r["date"][:10] not in trading_days]
            rows = [r for r in rows if r["date"][:10] in trading_days]
            for field in ("cp", "r_cp", "dyr.mcw", "dyr.y5.mcw.cvpos"):
                valid = [r for r in rows if isinstance(r.get(field), (float, int)) and np.isfinite(r[field])]
                values[field] = {"count": len(valid), "start": valid[0]["date"][:10] if valid else None,
                                 "end": valid[-1]["date"][:10] if valid else None}
            if values["r_cp"]["count"] != len(rows):
                report["blockers"].append("index: total-return series incomplete")
            values["percentile_full_window_start_no_earlier_than"] = "2018-12-19"
            values["executable_open"] = False
            values["launch_date"] = "2013-12-19"
            values["prelaunch_backtest_distinct"] = True
            report["blockers"].append("index: total-return close is not a next-session executable open")
        if name == "etf":
            values["executable_open"] = bool(rows) and all(isinstance(r.get("open"), (float, int)) and r["open"] > 0 for r in rows)
            if not values["executable_open"]:
                report["blockers"].append("etf: canonical opening prices not captured")
        if name in {"bond", "cash"}:
            field = "tcm_y10" if name == "bond" else "observation_value"
            invalid = [r.get("date", r.get("observation_date")) for r in rows
                       if not isinstance(r.get(field), (int, float)) or isinstance(r.get(field), bool) or not np.isfinite(r[field])]
            values["missing_or_nonfinite_values"] = len(invalid)
            if invalid:
                report["blockers"].append(name + ": missing or nonfinite rate values")
        if name == "bond":
            values["source_metric"] = "tcm_y10"
            values["normalization"] = "ratio; dividend ratio minus yield ratio, display difference *100 as pp"
        report["sources"][name] = values
        # Existing research exceptions are explicitly not inherited by new factors.
        report["blockers"].append(name + ": historical knowledge time/vintages and ongoing update not certified")
    report["status"] = "blocked" if report["blockers"] else "ready"
    report["restart_requirements"] = json.loads((ROOT / "research/contracts/assets/563020.json").read_text())["restart_requirements"]
    return report
