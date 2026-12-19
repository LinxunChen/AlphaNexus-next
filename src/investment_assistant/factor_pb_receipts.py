"""Read-only, per-session witnesses for the CSI 800 PB observation used by 159361."""

import argparse
import gzip
import json
import math
import statistics
from datetime import UTC, datetime
from pathlib import Path

from . import a500_pb_cycle_model as model
from .a500_pb_cycle_sources import SEED_HASH, frozen_pb
from .artifact_store import sha
from .factor_ai_shadow import _store
from .factor_catalog_values import _quant_receipt
from .factor_production import _active_route
from .factor_production_inputs import instant
from .market_clock import calendar, sessions
from .market_notifications import score_deadline
from .pipeline import digest
from .storage import connection

ROOT = Path(__file__).resolve().parents[2]
SEED_RECEIPTS = Path("local-artifacts/score-research/159361/market-valuation-v9/sources")


def raw_receipt(path, calendar, *, archived=None):
    """Accept only content-addressed adapter receipts or inventoried supplier originals."""
    file_hash = sha(path)
    if archived and file_hash != archived["sha256"]:
        raise ValueError(f"归档文件指纹与清单不符: {path}")
    if path.suffix == ".gz":
        body = json.loads(gzip.decompress(path.read_bytes()))
        entries = json.loads((path.parent / "manifest.json").read_bytes())["calls"]
        meta: dict = next((r for r in entries if r["sha256"] == file_hash and r["name"] + ".json.gz" == path.name), {})
        if (meta.get("status") != "ok" or meta.get("parameters") != body["parameters"]
                or meta.get("rows") != len(body["rows"])):
            raise ValueError(f"来源清单和回执不一致: {path}")
    else:
        capture = json.loads(path.read_bytes())
        body = capture.get("market800_pb", capture)
        meta = body
        if not archived or len(path.stem) == 64:
            if digest(capture) != path.stem or body.get("seed_sha256") != SEED_HASH:
                raise ValueError(f"冻结来源指纹或种子不符: {path}")
        elif body.get("provider") != "lixinger":
            raise ValueError(f"未核实的来源提供方: {path}")
    params = meta["parameters"]
    if meta["endpoint"] != "cn/index/fundamental" or params["stockCodes"] != ["000906"] or "pb.mcw" not in params["metricsList"]:
        raise ValueError(f"回执的主体或字段不符: {path}")
    at = instant(meta.get("collected_at") or meta["captured_at"])
    if archived and at != instant(archived["stamp"]):
        raise ValueError(f"原件的收件时刻与清单不符: {path}")
    values = {}
    for row in body["rows"]:
        day, value = row["date"][:10], row.get("pb.mcw")
        if row["stockCode"] != "000906" or not params["startDate"] <= day <= params["endDate"]:
            raise ValueError(f"原始响应主体或日期不符: {path}")
        if value is None or day not in calendar:
            continue
        if day in values or type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"重复日期或无效原值: {path}")
        values[day] = value
    return dict(path=str(path.resolve()), sha256=file_hash, received_at=at.isoformat(), through=params["endDate"]), values


def assess_window(days, expected, receipts, cutoff):
    """For every frozen value, identify the first matching source vintage actually received."""
    witnessed = []
    for day in days:
        value = expected.get(day)
        reference = receipts.get((day, value))
        witnessed.append((day, value, reference))
    last_day, last_value, last = witnessed[-1]
    covered = [r for _, _, r in witnessed if r]
    timely = [r for r in covered if instant(r["received_at"]) <= cutoff]
    raw = dict(observation_date=last_day, value=last_value, receipt=last,
               timely=bool(last and instant(last["received_at"]) <= cutoff))
    derived = dict(window_start=days[0], window_end=last_day, required_points=model.WINDOW,
                   witnessed_points=len(covered), points_by_cutoff=len(timely),
                   timely=len(timely) == model.WINDOW, value=None)
    if len(covered) == model.WINDOW:
        values = [v for _, v, _ in witnessed]
        median = statistics.median(values)
        derived.update(median=median, value=5 - 5 * math.tanh(math.log(last_value / median) / math.log(model.SCALE)),
                       window_sha256=digest([(d, v, r["sha256"]) for d, v, r in witnessed]),
                       last_required_receipt=max(covered, key=lambda r: instant(r["received_at"])),
                       source_files=sorted({r["sha256"] for r in covered}))
    return raw, derived


def _precheck(window, expected, receipts, asof):
    """Never expose an uncorroborated seed value as an available input."""
    visible = {day: expected[day] for day in window if (day, expected.get(day)) in receipts}
    raw, cycle = assess_window(window, visible, receipts, asof)
    raw.pop('timely')
    cycle.pop('timely')
    cycle['received_points'] = cycle.pop('points_by_cutoff')
    return dict(as_of=asof.isoformat(), market800_pb=raw, pb_cycle=cycle)


def _original(db, path, day, asof, *, model=model):
    if not path:
        return None
    with connection(path, readonly=True) as conn:
        row = conn.execute("""SELECT r.observed_at,r.id FROM score_records r WHERE r.model_version=? AND r.symbol=?
            AND r.date=? AND r.record_kind='original' AND julianday(r.observed_at)<=julianday(?)
            ORDER BY r.rowid LIMIT 1""", (model.VERSION, model.SYMBOL, day, asof.isoformat())).fetchone()
        if row is None:
            return None
        admission = conn.execute("""SELECT checked_at FROM score_admissions WHERE record_id=?
            AND julianday(checked_at)<=julianday(?) ORDER BY julianday(checked_at) LIMIT 1""",
            (row["id"], asof.isoformat())).fetchone()
        if admission is None:
            raise ValueError("原分缺少在核验时点可见的准入记录")
        run = conn.execute("""SELECT runs.id,mode,started_at,finished_at FROM score_attempts a
            JOIN runs ON runs.target=a.target AND runs.finished_at=a.attempted_at
            WHERE a.target=? AND a.status='complete' AND runs.status='complete'
            AND json_extract(a.payload,'$.record_id')=? AND julianday(runs.finished_at)<=julianday(?)
            ORDER BY runs.started_at LIMIT 1""", (day, row["id"], asof.isoformat())).fetchone()
    observation_time = instant(row["observed_at"])
    # Validate the archived result, admission and snapshot on the route serving that original.
    admitted_at = max(observation_time, instant(admission["checked_at"])).astimezone(UTC)
    receipt = _quant_receipt(db, model.SYMBOL, day, admitted_at)
    evidence = receipt["evidence"]
    snapshot = receipt["snapshot"]
    if evidence["record_id"] != row["id"] or receipt["model"] != model.VERSION or not evidence["recomputed"]["inputs_match"]:
        raise ValueError("原分、输入或版本不匹配")
    capture = Path(snapshot["capture_path"])
    original = json.loads(capture.read_bytes())
    if (digest(original) != capture.stem
            or original.get("snapshot") != {k: v for k, v in snapshot.items() if k != "capture_path"}):
        raise ValueError("评分库的冻结输入与原始取数包不符")
    model.validate_snapshot(snapshot, day, observation_time)
    series = snapshot["series"]["market800_pb"]
    provider = original["market800_pb"]
    if (instant(series["collected_at"]) != instant(provider["collected_at"])
            or provider["parameters"]["endDate"] != day):
        raise ValueError("冻结输入和供应商原件的目标交易日或收件时间不符")
    return (dict(**evidence, observed_at=row["observed_at"], capture_kind=snapshot["kind"], raw_received_at=series["collected_at"],
                 raw_capture_path=str(capture), model_definition_id=receipt["definition_id"], run=dict(run) if run else None),
            {r["date"]: r["value"] for r in series["observations"]})


def audit(db, start, end, asof, *, archive_index=None, model_version=None):
    """Audit one version at a time. Historical v1 windows keep their two-session lag."""
    from . import a500_pb_cycle_today_model as today
    from .a500_pb_cycle_sources import receipt_model
    if model_version is None:
        current = _active_route(db, model.SYMBOL, asof)
        model_version = today.VERSION if current and current["model_version"] == today.VERSION else model.VERSION
    return _audit(db, start, end, asof, archive_index=archive_index, model=receipt_model(model_version))


def _audit(db, start, end, asof, *, archive_index, model):
    if not instant(asof) or asof > datetime.now(UTC) or start > end or start < model.HISTORY_START:
        raise ValueError("非法核验时点或日期范围")
    asof = asof.astimezone(UTC)
    grid = sessions(model.PB_START, end, model.MARKET)
    targets = [d for d in grid if d >= start]
    route = _active_route(db, model.SYMBOL, asof)
    candidate_paths = {Path(route["path"])} if route and route["model_version"] == model.VERSION else set()
    with connection(db, readonly=True) as registry:
        if registry.execute("SELECT 1 FROM sqlite_master WHERE name='observation_model_history'").fetchone():
            historic = registry.execute("""SELECT DISTINCT path FROM observation_model_history WHERE symbol=?
                AND julianday(registered_at)<=julianday(?)""", (model.SYMBOL, asof.isoformat())).fetchall()
            for r in historic:
                old = Path(r["path"])
                if old not in candidate_paths and old.is_file():
                    with connection(old, readonly=True) as conn:
                        match = conn.execute("""SELECT 1 FROM model_activation
                            WHERE json_extract(payload,'$.model_version')=? LIMIT 1""", (model.VERSION,)).fetchone()
                    if match:
                        candidate_paths.add(old)
    files: dict = {}
    # The CSV pins numbers. Only a hash-verified original with its own receipt proves when it was visible.
    seed_archive = db.parent / SEED_RECEIPTS
    for p in seed_archive.glob("000906-*.json.gz"):
        files[p.resolve()] = None
    if archive_index:
        for item in json.loads(archive_index.read_bytes())["supplier_receipts"]:
            files[(ROOT / item["path"]).resolve()] = item
    # Independent PB receipts exist even when the subsequent price fetch or scoring run fails.
    cache = db.parent / (model.VERSION + "-inputs") / "market800-pb"
    for p in cache.glob("*.json"):
        if len(p.stem) == 64:
            files.setdefault(p.resolve(), None)
    originals: dict = {}
    for path in candidate_paths:
        # On the first session after a cutover, the preceding score can hold
        # the only adapter receipt bridging the frozen history and this week.
        with connection(path, readonly=True) as conn:
            prior = conn.execute("""SELECT r.date FROM score_records r WHERE r.symbol=? AND r.model_version=?
                AND r.record_kind='original' AND r.date<? AND julianday(r.observed_at)<=julianday(?)
                AND EXISTS (SELECT 1 FROM score_admissions a WHERE a.record_id=r.id AND julianday(a.checked_at)<=julianday(?))
                ORDER BY r.date DESC LIMIT 1""", (model.SYMBOL, model.VERSION, start, asof.isoformat(), asof.isoformat())).fetchone()
        if prior:
            proof, _ = _original(db, path, prior['date'], asof, model=model)
            files.setdefault(Path(proof['raw_capture_path']).resolve(), None)
    for day in targets:
        if day > asof.astimezone(score_deadline(model.MARKET, day).tzinfo).date().isoformat():
            continue
        for candidate_path in candidate_paths:
            original = _original(db, candidate_path, day, asof, model=model)
            if original:
                if day in originals and originals[day][0]["record_id"] != original[0]["record_id"]:
                    raise ValueError("相同模型交易日出现多个不同原分")
                originals[day] = original
                files.setdefault(Path(original[0]["raw_capture_path"]).resolve(), None)
    trading_days = set(grid)
    exchange = calendar(model.MARKET)
    archive = [raw_receipt(path, trading_days, archived=entry) for path, entry in files.items()]
    archive.sort(key=lambda item: (instant(item[0]["received_at"]), item[0]["sha256"]))
    evidence: dict
    evidence, expected, inventory = {}, frozen_pb(), []
    for meta, values in archive:
        received_at = instant(meta["received_at"])
        if received_at > asof:
            continue
        inventory.append(meta)
        received_day = received_at.astimezone(exchange.tz).date().isoformat()
        for day, value in values.items():
            # A pre-close estimate cannot occupy a daily close's first receipt,
            # even if the estimate happens to match the later official value.
            if day > received_day or (day == received_day and received_at < exchange.session_close(day).to_pydatetime()):
                continue
            # The adapter freezes existing values; later revisions are independently identifiable.
            expected.setdefault(day, value)
            evidence.setdefault((day, value), meta)
    rows = []
    for day in targets:
        cutoff = score_deadline(model.MARKET, day)
        idx = grid.index(day) - model.LAG
        window = grid[idx-model.WINDOW+1:idx+1]
        if len(window) != model.WINDOW:
            raise ValueError("目标交易日没有完整的已声明历史窗口")
        raw_day = window[-1]
        row = dict(session=day, cutoff=cutoff.isoformat(), expected_fields=["market800_pb", "pb_cycle"],
                   expected_observation_date=raw_day, expected_window_start=window[0])
        rows.append(row)
        if asof < cutoff:
            row.update(state="not_due", natural_proof=False, precheck=_precheck(window, expected, evidence, asof))
            continue
        active = _active_route(db, model.SYMBOL, cutoff)
        actual, values = originals.get(day, (None, expected))
        raw, derived = assess_window(window, values, evidence, cutoff)
        scheduled = False
        if actual:
            run = actual["run"]
            value = actual["recomputed"]["value"]
            actual["independent_window_reproduced"] = derived["value"] is not None and math.isclose(
                derived["value"], value, rel_tol=0, abs_tol=1e-8)
            actual["frozen_by_cutoff"] = instant(actual["collected_at"]) <= cutoff
            actual["original_by_cutoff"] = instant(actual["observed_at"]) <= cutoff
            scheduled = bool(actual["capture_kind"] == "current_capture" and run and run["mode"] == model.VERSION + "-scheduled"
                             and instant(run["started_at"]) <= instant(actual["raw_received_at"])
                             <= instant(actual["collected_at"]) <= instant(actual["observed_at"])
                             <= instant(run["finished_at"]) <= cutoff)
        effective = bool(active and active["model_version"] == model.VERSION)
        natural = bool(effective and scheduled and raw["timely"] and derived["timely"]
                       and actual["independent_window_reproduced"] and actual["model_definition_id"] == active["model_definition_id"])
        row.update(state="verified_natural_session" if natural else "awaiting_evidence" if effective else "model_not_active",
                   model_at_cutoff=(active or {}).get("model_version"), natural_proof=natural,
                   fields={"market800_pb": raw, "pb_cycle": derived}, original=actual)
    return dict(schema="factor-pb-receipts-v1", symbol=model.SYMBOL, model=model.VERSION,
                source="lixinger", source_version="cn/index/fundamental;pb.mcw;v1", subject="000906", unit="times",
                lag=model.LAG, carry=0, window=model.WINDOW, seed_sha256=SEED_HASH,
                as_of=asof.isoformat(), start=start, end=end, due=sum(r["state"] != "not_due" for r in rows),
                verified_natural_sessions=sum(r["natural_proof"] for r in rows), sources=inventory, sessions=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--as-of", type=datetime.fromisoformat, required=True)
    parser.add_argument("--archive-index", type=Path)
    parser.add_argument("--model-version", help="按指定版本取值，默认采用核验时点的生效版本")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = audit(args.db.resolve(), args.start, args.end, args.as_of, archive_index=args.archive_index,
                   model_version=args.model_version)
    revision = digest(report)
    path = args.out / (revision + ".json")
    _store(path, {"sha256": revision, "content": report})
    if digest(json.loads(path.read_bytes())["content"]) != revision:
        raise ValueError("核验回执回读失败")
    print(path)


if __name__ == "__main__":
    main()
