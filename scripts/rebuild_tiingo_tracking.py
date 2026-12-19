"""Prepare, append and verify one version of a full-capital Tiingo replay per US account."""

import argparse
from datetime import UTC, datetime
import gzip
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant import tiingo_account_history as migration
from investment_assistant import tracking
from investment_assistant.market_clock import calendar, timing
from investment_assistant.pipeline import digest
from investment_assistant.storage import assert_symbol, connection


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def verify_effect_display(history, effects, view, rows, *, root=ROOT):
    from investment_assistant import qqqm_calibrated_model
    from investment_assistant.score_check_display import project, validate_saved_review_display

    display = project(dict(symbol=view["symbol"], tracking=view, score_history=history, score_effects=effects), root=root)
    validate_saved_review_display({**history, "four_check_display": display})
    monthly = display.get("monthly_evidence") or {}
    migration.require(display["source"] == "report" and monthly.get("n") == len(rows),
                      "quality report must cover this Tiingo monthly cohort")
    if view["model_version"] == qqqm_calibrated_model.VERSION:
        paired = effects["historical"].get("paired_prediction") or {}
        first_maturity = min(r["exit_date"] for r in rows)
        expected = sum(r["signal_date"] >= first_maturity for r in rows)
        migration.require(paired.get("n") == expected and paired.get("total") == len(rows)
                          and (not expected or paired.get("RMSE") is not None),
                          "frozen numeric predictions missing from the product")
    return {key: item["status"] for key, item in display["checks"].items()}


def check(conn, plan, now, *, report_root=ROOT):
    version, symbol = plan["version"], plan["symbol"]
    active = tracking._tracking_version(conn, symbol, now)
    migration.require(active and active["id"] == version, "ordinary worker uses another account")
    meta = json.loads(active["payload"])
    snap = json.loads(
        conn.execute("select payload from tracking_inputs where id=?", (meta["history_snapshot_id"],)).fetchone()[0]
    )
    migration.require(
        meta["history_source"] == snap["source"] == "tiingo" and digest(snap) == digest(plan["snapshot"]),
        "source or history differs from reviewed replay",
    )
    migration.require(
        meta["rebuild_proof"] == digest(plan) and snap["price_receipt"] == plan["snapshot"]["price_receipt"],
        "replay certificate mismatch",
    )
    totals = {}
    for group in plan["scenarios"]:
        key = (group["friction"], group["strategy"])
        rows = conn.execute(
            "select date,payload from tracking_accounts where version=? and friction=? and strategy=? and date<=? order by date",
            (version, *key, plan["target"]),
        ).fetchall()
        for stored, reference in zip(rows, group["points"], strict=True):
            value = json.loads(stored["payload"])
            migration.require(
                value["input_id"] == meta["history_snapshot_id"] and stored["date"] == reference["date"],
                "price source/date mismatch",
            )
            for field in ("nav", "cash", "shares", "cost_paid", "drawdown", "peak", "price", "decision_nav"):
                migration.require(
                    value[field] == reference[field], "economic mismatch: " + field + " " + stored["date"]
                )
        totals[str(key)] = {"days": len(rows), "final_nav": value["nav"]}
    events = {}
    for day, signal in plan["signals"].items():
        rows = conn.execute(
            "select strategy,payload from tracking_executions where version=? and execution_date=?", (version, day)
        ).fetchall()
        migration.require(len(rows) == 6, "incomplete monthly execution ledger")
        for r in rows:
            trade = json.loads(r["payload"])
            expected = r["strategy"] == "fixed75" or signal["original"] is not None
            migration.require(
                (trade["status"] == "executed") == expected and trade["input_id"] == meta["history_snapshot_id"],
                "wrong executed status or price",
            )
        events[day] = sum(json.loads(r["payload"])["status"] == "executed" for r in rows)
    from investment_assistant.score_history import read_history
    from investment_assistant.score_effects import _native_observation, read_effects
    from investment_assistant.scoring import read_scores
    from investment_assistant.tracking_read import active_tracking

    view = tracking.public_tracking(active_tracking(conn, version, friction=0.0), now)
    migration.require(
        "previous_strategy" not in view and view["tracking_id"] == version, "product links old-price accounts"
    )
    history = read_history(conn, symbol, now, view)
    records = read_scores(conn, include_snapshots=False)["records"]
    effects = read_effects(conn, view, records, now)
    archive = conn.execute(
        "SELECT payload FROM score_history_archives WHERE id=?", (history.get("archive_id"),)
    ).fetchone()
    migration.require(
        archive and json.loads(archive[0])["points"] == plan["evidence"]["points"], "daily score history mismatch"
    )
    migration.require(
        effects["status"] == "available"
        and effects["historical"]["n"] == len(plan["evidence"]["rows"])
        and effects["source"]["market_input_id"] == meta["history_snapshot_id"],
        "historical holding effects mismatch",
    )
    migration.require(
        history["status"] == "available" and history["points"][-1]["date"] >= plan["target"],
        "current product history missing",
    )
    ratings = verify_effect_display(history, effects, view, plan["evidence"]["rows"], root=report_root)
    # Cross-check the effects panel against the independently selected daily
    # curve and the original model's start, even after creating a new account.
    parent = json.loads(conn.execute("SELECT payload FROM tracking_versions WHERE id=?",
                                     (meta["parent_tracking_id"],)).fetchone()[0])
    by_id = {r["id"]: r for r in records}
    expected_days = []
    floor = datetime.fromisoformat(parent["initialized_at"])
    cal = calendar("US")
    for point in history["points"]:
        if point["record_kind"] != "original" or point["date"] < meta["boundary"]:
            continue
        record = by_id[point["record_id"]]
        observed = datetime.fromisoformat(record["observed_at"])
        if (record["payload"]["model_definition_id"] == meta["model_definition_id"]
                and observed >= floor and observed >= cal.session_close(point["date"]).to_pydatetime()
                and _native_observation(conn, record, observed)):
            expected_days.append(point["date"])
    forward = effects["forward"]
    migration.require(forward["daily_dates"] == expected_days and forward["daily_records"] == len(expected_days),
                      "published original Tiingo score days differ between score history and forward observations")
    return dict(
        accounts=totals,
        daily_scores=len(history["points"]),
        mature_one_year_outcomes=effects["historical"]["n"],
        quality_checks=ratings,
        forward_original_days=effects["forward"]["daily_records"],
        latest_score=history["points"][-1]["score"],
        score_history_archive=history["archive_id"],
        effects_archive=effects["archive_id"],
        executed=events,
        source=snap["source"],
        source_sha256=snap["price_receipt"]["prices"]["raw_sha256"],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "publish", "verify"))
    parser.add_argument("--db", required=True, type=Path, help="Existing per-symbol account database")
    parser.add_argument("--symbol", choices=("QQQM", "BRK-B"), required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--plan", required=True, type=Path, help="Gzipped immutable replay artifact")
    parser.add_argument("--sha256", help="Reviewed compressed artifact digest, required for publish/verify")
    args = parser.parse_args()
    now = datetime.now(UTC)
    migration.require(args.target <= timing(now, "US")["expected_session"], "cannot settle an unclosed session")
    if args.mode == "prepare":
        with connection(args.db, readonly=True) as conn:
            assert_symbol(conn, args.symbol)
            plan = migration.prepare(conn, args.symbol, args.target, now)
        raw = gzip.compress(encode(plan), compresslevel=2, mtime=0)
        if args.plan.exists():
            migration.require(
                hashlib.sha256(args.plan.read_bytes()).digest() == hashlib.sha256(raw).digest(),
                "different replay already exists at destination",
            )
        else:
            args.plan.parent.mkdir(exist_ok=True, parents=True)
            with tempfile.NamedTemporaryFile(dir=args.plan.parent, delete=False) as stream:
                stream.write(raw)
                temporary = Path(stream.name)
            try:
                os.link(temporary, args.plan)
            finally:
                temporary.unlink(missing_ok=True)
        details = {"reference_errors": plan["meta"]["history_account_parity"], "scenarios": len(plan["scenarios"])}
        status = "prepared"
    else:
        raw = args.plan.read_bytes()
        migration.require(args.sha256 == hashlib.sha256(raw).hexdigest(), "reviewed replay artifact digest mismatch")
        plan = json.loads(gzip.decompress(raw))
        migration.require(plan["symbol"] == args.symbol and plan["target"] == args.target, "replay target mismatch")
        with connection(args.db, readonly=args.mode == "verify") as conn:
            assert_symbol(conn, args.symbol)
            if args.mode == "publish":
                conn.execute("BEGIN IMMEDIATE")
                status = migration.publish(conn, plan, now)
            else:
                status = "verified"
            details = check(conn, plan, now)
    print(
        json.dumps(
            dict(
                status=status,
                symbol=args.symbol,
                through=args.target,
                version=plan["version"],
                sha256=hashlib.sha256(raw).hexdigest(),
                **details,
            ),
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
