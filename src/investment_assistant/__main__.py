"""Local runtime commands; no launchd installation or production integration."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from .cli_parser import build_parser
from .daily_scoring import update_score
from .dashboard_store import update_dashboard
from .display_refresh import wait_for_refresh_requests
from .futu_opend import FutuOpenDValuation
from .model_sources import NasdaqInputs
from .pipeline import collect, digest
from .product import read_product
from .quality import run_quality
from .quality_commands import process_commands
from .quality_notify import PushPlus, dispatch_notifications
from .r006_model import algorithm_definition
from .research import adapt, reproduce, tracking_seed
from .research_prices import freeze_snapshot, load_snapshot, read_archive, update_archive
from .runtime import finish_tick, quality_due, start_tick, worker_lock
from .storage import assert_symbol, connection, initialize
from .tiingo_prices import TiingoPrices
from .tiingo_sources import TiingoDashboard
from .tiingo_sources import TiingoTracking as TrackingInputs
from .tracking import advance_tracking, initialize_tracking
from .web import create_server


def dashboard_sources(args, directory):
    return TiingoDashboard(args.db.parent / directory, secrets_file=args.secrets_file, price_db=args.db,
                           futu_client=FutuOpenDValuation())


def observation_definition(bundle):
    from .qqqm_models import for_version
    path = bundle / "admission.json"
    version = json.loads(path.read_text()).get("model_version") if path.exists() else None
    return for_version(version, strict=True).algorithm_definition()


def main():
    parser = build_parser()
    args = parser.parse_args()
    from .storage import restore_scope
    if args.command != 'read' and restore_scope(args.db):
        parser.error("恢复副本仅供离线核验，禁止启动采集、模型调用和通知服务")
    archive_db = args.archive_db or args.db.parent / "qqq-research-tiingo.sqlite"
    if args.command == 'weekly-inspect':
        from .weekly_inspection import drive

        def inspect(request):
            return run_quality(args.db, datetime.now(UTC), mode=request['mode'],
                               source=dashboard_sources(args, "quality-inputs"),
                               model_source=NasdaqInputs(args.bundle, args.db.parent / 'quality-model-inputs', secrets_file=args.secrets_file),
                               price_source=TiingoPrices(args.db.parent / 'quality-price-cache'),
                               scheduled=request['mode'] == 'deep', resume_rereads=True, clock=lambda: datetime.now(UTC),
                               reread_keys=request['reread_keys'], weekly_request=request)
        print(json.dumps(drive(args.db, inspect, followup_only=args.followup_only), ensure_ascii=False, indent=2))
        return
    if args.command == 'quality':
        report = run_quality(args.db, datetime.now(UTC), mode=args.quality_mode,
                             source=dashboard_sources(args, "quality-inputs"),
                             model_source=NasdaqInputs(args.bundle, args.db.parent / 'quality-model-inputs', secrets_file=args.secrets_file),
                             price_source=TiingoPrices(args.db.parent / 'quality-price-cache'))
        print(json.dumps({k: v for k, v in report.items() if k not in {'checks', 'protected', 'events'}}, ensure_ascii=False, indent=2))
        raise SystemExit(0 if report.get('execution_status') == 'complete' else 1)
    if args.command == 'notify':
        if args.secrets_file is None:
            raise SystemExit('notification credential-file reference required')
        print(json.dumps(dispatch_notifications(args.db, datetime.now(UTC), PushPlus(args.secrets_file)), ensure_ascii=False, indent=2))
        return
    if args.command == "futu-authorize":
        from .futu_authorize import authorize
        authorize()
        return
    if args.command == "dashboard-collect":
        result = update_dashboard(args.db, dashboard_sources(args, "dashboard-inputs"), datetime.now(UTC), scheduled=False)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if result["status"] == "complete" else 1)
    elif args.command in {"qqq-collect", "qqq-read", "qqq-freeze"}:
        try:
            if archive_db.resolve() == args.db.resolve():
                raise ValueError("QQQ archive must be separate from QQQM database")
            if args.command == "qqq-collect":
                result = update_archive(archive_db, datetime.now(UTC), offline=args.offline_archive)
            elif args.command == "qqq-freeze":
                result = freeze_snapshot(archive_db, args.snapshot_dir or args.db.parent / "research-snapshots-tiingo/QQQ", datetime.now(UTC))
            elif args.snapshot:
                result = load_snapshot(args.snapshot)
            else:
                result = read_archive(archive_db, datetime.now(UTC))
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            result = {"symbol": "QQQ", "status": "failed", "reason": str(exc)}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if result["status"] in {"ready", "frozen"} or (args.command == "qqq-read" and "reason" not in result) else 1)
    elif args.command == "research":
        if args.research_mode.startswith("v16-"):
            from .static_snapshot import freeze_canonical
            from .static_workflow import ROOT, run_workflow

            action = args.research_mode.removeprefix("v16-")
            if args.out is None:
                args.out = ROOT / "data/local-artifacts/static-allocation-full" / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ") / "report.json"
            directory = (args.research_directory or args.out.parent).resolve()
            if not directory.is_relative_to(ROOT / "data/local-artifacts") or not args.out.resolve().is_relative_to(ROOT / "data/local-artifacts"):
                raise SystemExit("V16 research writes only data/local-artifacts")
            try:
                if action == "snapshot":
                    if args.source_db is None:
                        raise ValueError("v16-snapshot needs an explicit --source-db")
                    config = json.loads((ROOT / "research/static-allocation-v16/portfolio_strategies.json").read_text())
                    manifest = freeze_canonical(args.source_db, config, directory / "snapshot", as_of=datetime.now(UTC).date().isoformat())
                    result = {"status": "passed", "snapshot": str(directory / "snapshot"), "manifest": manifest}
                else:
                    result = run_workflow(action, directory, snapshot=args.static_snapshot, authorize_full_search=args.authorize_full_search)
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
                result = {"status": "blocked" if action == "snapshot" else "failed", "action": action, "reason": str(exc), "writes_database": False}
                if action == "snapshot":
                    result.update({"source_database": str(args.source_db.resolve()) if args.source_db else None, "checked_at": datetime.now(UTC).isoformat(), "source_access": "mode=ro; PRAGMA query_only=ON; transaction", "snapshot_published": False})
            passed = result["status"] in {"passed", "calculated"}
        elif args.research_mode.startswith("static-"):
            from .static_research import continue_static, reproduce_static, validate_static

            if args.out is None:
                args.out = Path("data/local-artifacts/static-allocation/runs") / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ") / "report.json"
            if args.out.resolve().is_relative_to(args.static_bundle.resolve()):
                raise SystemExit("static research output must be separate from the immutable bundle")
            try:
                if args.research_mode == "static-validate":
                    manifest = validate_static(args.static_bundle)
                    result = {"status": "passed", "mode": "static-validate", "verified_files": len(manifest["files"]), "experiments": manifest["experiments"], "writes_database": False}
                else:
                    output_directory = args.out.parent / (args.out.stem + "-artifacts")
                    result = reproduce_static(args.static_bundle, output_directory) if args.research_mode == "static-reproduce" else continue_static(args.static_bundle, output_directory, args.experiment)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                result = {"status": "failed", "mode": args.research_mode, "reason": str(exc), "writes_database": False}
            passed = result["status"] == "passed"
        elif args.research_mode == "tracking-seed":
            if not args.boundary:
                raise SystemExit("tracking-seed needs an explicit --boundary")
            result = tracking_seed(args.bundle, args.captures, args.boundary)
            if args.research_view_out:
                import hashlib

                from .tiingo_prices import persist
                view = result["research_views"][0]
                raw = json.dumps(view, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
                persist(args.research_view_out, raw)
                persist(Path(str(args.research_view_out) + ".sha256"), (hashlib.sha256(raw).hexdigest() + "\n").encode())
            passed = True
        elif args.research_mode == "reproduce":
            result = reproduce(args.bundle)
            passed = result["reproduction"]["passed"] and all(result["economic"]["checks"].values())
        elif args.research_mode == "adapt":
            result = adapt(args.bundle, args.captures, args.preregistration)
            passed = result["status"] == "passed"
        else:
            frozen_result = reproduce(args.bundle)
            adaptation = adapt(args.bundle, args.captures, args.preregistration)
            passed = (
                frozen_result["reproduction"]["passed"]
                and all(frozen_result["economic"]["checks"].values())
                and adaptation["status"] == "passed"
            )
            if not passed:
                raise SystemExit("research gates incomplete; model not admitted")
            reports = args.bundle / "reports"
            reports.mkdir(parents=True, exist_ok=True)
            for name, report in [("reproduction", frozen_result), ("adaptation", adaptation)]:
                (reports / (name + ".json")).write_text(json.dumps(report, indent=2) + "\n")
            result = {
                "research_checks_passed": True,
                "symbol": "QQQM",
                "model_version": "QQQM-R006-v1",
                "model_definition_id": digest(algorithm_definition()),
                "qualification": "research_ready_pending_current_inputs",
                "current_input_qualification": "per_day_required",
                "input_manifest_digest": digest(json.loads((args.bundle / "manifest.json").read_text())),
                "reproduction": {"path": "reports/reproduction.json", "digest": digest(frozen_result)},
                "adaptation": {"path": "reports/adaptation.json", "digest": digest(adaptation)},
                "historical_pit": "unverified",
                "independent_evidence": "unverified",
                "formal_promotion": False,
            }
            (args.bundle / "admission.json").write_text(json.dumps(result, indent=2) + "\n")
        output = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(output)
        print(output)
        raise SystemExit(0 if passed else 1)
    elif args.command == "track-init":
        from .daily_scoring import load_admission
        if not args.seed:
            raise SystemExit("track-init needs a verified --seed")
        seed = json.loads(args.seed.read_text())
        admission = load_admission(args.bundle / "admission.json")
        if (seed["model_version"], seed["model_definition_id"]) != (admission["model_version"], admission["model_definition_id"]):
            raise SystemExit("seed and admitted model identity differ")
        result = initialize_tracking(args.db, seed, datetime.now(UTC), tracking_version=args.tracking_version)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if result["status"] in {"initialized", "already_initialized"} else 1)
    elif args.command == "track":
        result = advance_tracking(args.db, TrackingInputs(args.db.parent / "tracking-inputs"), datetime.now(UTC), model_definition_id=digest(observation_definition(args.bundle)))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if result["status"] in {"complete", "already_recorded"} else 1)
    elif args.command == "score":
        score_source = NasdaqInputs(args.bundle, args.db.parent / "score-inputs", secrets_file=args.secrets_file)
        result = update_score(args.db, score_source, datetime.now(UTC), args.bundle / "admission.json", scheduled=False)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if result["status"] == "complete" else 1)
    elif args.command == "init":
        initialize(args.db)
    elif args.command == "serve":
        server = create_server(args.db, port=args.port)
        print(f"product http://127.0.0.1:{args.port}", flush=True)
        try:
            server.serve_forever()
        finally:
            server.server_close()
    elif args.command == "read":
        print(json.dumps(read_product(args.db, datetime.now(UTC)), ensure_ascii=False, indent=2))
    else:
        with connection(args.db, readonly=True) as conn:
            assert_symbol(conn, 'QQQM')
        worker_handle = worker_lock(args.db) if args.command == 'worker' else None
        ai_observations = None
        us_core = None
        if args.command == 'worker':
            import atexit
            import signal

            from .score_notifications import activate
            if not args.once:
                from .personal_services import announce
                lease = announce(args.db, "worker")
                if lease is not None:
                    atexit.register(lease.close)
            activate(args.db, datetime.now(UTC))
            if not args.once:
                from .dividend_brief_schedule import DividendBriefService
                dividend_briefs = DividendBriefService(args.db, args.secrets_file)
                atexit.register(dividend_briefs.close)
                try:
                    from .ai_observation import AIObservationService
                    ai_observations = AIObservationService(args.db)
                except (OSError, RuntimeError, ImportError) as exc:
                    print(f'AI observation worker unavailable: {type(exc).__name__}', flush=True)
                else:
                    atexit.register(ai_observations.close)
                    print('daily dashboard AI observation worker ready', flush=True)

            def stop_worker(signum, frame):
                raise SystemExit(0)  # Both independent services close via atexit.

            if not args.once or args.secrets_file:
                signal.signal(signal.SIGTERM, stop_worker)
            if args.secrets_file:
                from .market_notifications import NotificationService
                try:
                    notifications = NotificationService(args.db, PushPlus(args.secrets_file), ai_enabled=ai_observations is not None)
                except (OSError, ValueError, sqlite3.Error):
                    notifications = None
                    print('market notification metadata unavailable; legacy senders remain disabled', flush=True)
                if notifications is not None:
                    atexit.register(notifications.close)

            if not args.once:
                from .us_core_schedule import USCoreService
                from .us_dashboard import refresh_us_dashboard
                us_core = USCoreService(args, lambda symbol, target, now: refresh_us_dashboard(
                    args, symbol, target, now, ai_observations=ai_observations))
                atexit.register(us_core.close)

        source = TiingoPrices(args.db.parent / "provider-cache")
        opening_tick = None
        while True:
            if args.command == "worker":
                from .market_publications import schedule
                schedule()
            from .opening_schedule import pending as pending_openings
            from .opening_schedule import poll as poll_openings
            from .runtime import mark_progress
            opening_due = pending_openings(args.db, datetime.now(UTC)) if args.command == 'worker' else []
            if opening_due:
                if opening_tick is None:
                    opening_tick = start_tick(args.db, datetime.now(UTC), scheduled=True)
                mark_progress(args.db, opening_tick, datetime.now(UTC), 'month_opening')
                opening = poll_openings(args.db, datetime.now(UTC), secrets_file=args.secrets_file)
                if opening['results']:
                    print(json.dumps({'opening_priority': opening}, ensure_ascii=False), flush=True)
                import time
                time.sleep(1)
                continue
            if opening_tick is not None:
                finish_tick(args.db, opening_tick, datetime.now(UTC), {'status': 'finished', 'stage': 'month_opening'})
                opening_tick = None
            tick_id = start_tick(args.db, datetime.now(UTC), scheduled=args.command == 'worker')
            def progress(stage, *, tick_id=tick_id):
                mark_progress(args.db, tick_id, datetime.now(UTC), stage)
            def opening_preempts(*, tick_id=tick_id):
                if args.command == 'worker' and pending_openings(args.db, datetime.now(UTC)):
                    finish_tick(args.db, tick_id, datetime.now(UTC), {'status': 'yielded', 'stage': 'month_opening'})
                    return True
                return False
            from .observation_models import inputs_for, inputs_for_active_model, registered_symbols
            from .observation_schedule import run_observation
            progress('primary_collection')
            primary_checked_at = datetime.now(UTC)
            admission_path = args.bundle / "admission.json"
            def collect_primary(*, admission_path=admission_path, primary_checked_at=primary_checked_at):
                result = collect(args.db, source, primary_checked_at, scheduled=args.command == "worker")
                if result["status"] in {"complete", "already_attempted"} and admission_path.exists():
                    score_result = update_score(
                        args.db,
                        NasdaqInputs(args.bundle, args.db.parent / "score-inputs", secrets_file=args.secrets_file),
                        datetime.now(UTC),
                        admission_path,
                        scheduled=args.command == "worker",
                    )
                    if score_result["status"] != "already_attempted":
                        result["score"] = score_result
                return result
            from .market_clock import timing as market_timing
            unavailable: dict[str, dict] = {}
            for market in ("CN", "US"):
                try:
                    market_timing(primary_checked_at, market)
                except ValueError as exc:
                    unavailable[market] = dict(status="calendar_unavailable", reason=str(exc))
            if "US" in unavailable:
                result = unavailable["US"].copy()
            else:
                result = us_core.guarded('QQQM', collect_primary, acknowledge_current=True) if us_core else collect_primary()
            if opening_preempts():
                continue
            progress('brkb')
            brkb_result={"status":"not_started"}
            if "US" in unavailable:
                brkb_result = unavailable["US"]
            elif "BRK-B" in registered_symbols(args.db):
                try:
                    def collect_berkshire():
                        return run_observation(args.db, inputs_for(args.db, secrets_file=args.secrets_file, symbol="BRK-B"),
                                               datetime.now(UTC), scheduled=args.command == "worker", symbol="BRK-B")
                    brkb_result = us_core.guarded('BRK-B', collect_berkshire, acknowledge_current=True) if us_core else collect_berkshire()
                except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
                    brkb_result={"status":"failed","reason":str(exc)[:350]}
            if opening_preempts():
                continue
            if args.command == 'worker':
                from .futu_morning_sample import collect_morning_samples
                from .futu_quote_fallback import needs_quote
                from .product import read_blind_dashboard_asset
                def needs_futu_quote(symbol, session):
                    panel = read_blind_dashboard_asset(args.db, datetime.now(UTC), symbol)
                    return needs_quote(panel, session)
                try:
                    samples = collect_morning_samples(args.db.parent, datetime.now(UTC), stale=needs_futu_quote)
                    if samples:
                        result['futu_quote_samples'] = samples
                        if ai_observations is not None and 'observed' in samples.values():
                            ai_observations.dashboard_refreshed()
                except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
                    result['futu_quote_samples'] = {'error_type': type(exc).__name__}
            progress('observation_models')
            try:
                observation_result = unavailable.get("CN") or run_observation(args.db, inputs_for(args.db, secrets_file=args.secrets_file),
                                                   datetime.now(UTC), scheduled=args.command == 'worker')
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                observation_result = {'status': 'failed', 'reason': str(exc)[:350]}
            if opening_preempts():
                continue
            progress('gold')
            gold_result={"status":"not_started"}
            if "CN" in unavailable:
                gold_result = unavailable["CN"]
            elif "518850" in registered_symbols(args.db):
                try:
                    gold_result=run_observation(args.db,inputs_for_active_model(args.db,secrets_file=args.secrets_file,symbol="518850"),
                                                datetime.now(UTC),scheduled=args.command=="worker",symbol="518850")
                except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
                    gold_result={"status":"failed","reason":str(exc)[:350]}
            if opening_preempts():
                continue
            progress('a500')
            a500_result={"status":"not_started"}
            if "CN" in unavailable:
                a500_result = unavailable["CN"]
            elif "159361" in registered_symbols(args.db):
                try:
                    a500_result=run_observation(args.db,inputs_for(args.db,secrets_file=args.secrets_file,symbol="159361"),datetime.now(UTC),scheduled=args.command=="worker",symbol="159361")
                except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
                    a500_result={"status":"failed","reason":str(exc)[:350]}
            if opening_preempts():
                continue
            progress('dividend_quality')
            dividend_quality_result={"status":"not_started"}
            if "CN" in unavailable:
                dividend_quality_result = unavailable["CN"]
            elif "159209" in registered_symbols(args.db):
                try:
                    from .dividend_brief_schedule import hold_regular_capture
                    dividend_now = datetime.now(UTC)
                    scheduled = args.command == "worker"
                    if scheduled and hold_regular_capture(args.db, dividend_now):
                        dividend_quality_result = {"status": "missing", "reason": "等待独立定时任务核对全收益指数"}
                    else:
                        dividend_source = inputs_for(args.db, secrets_file=args.secrets_file, symbol="159209",
                                                     scheduled_macro=scheduled)
                        dividend_quality_result = run_observation(args.db, dividend_source, dividend_now,
                                                                  scheduled=scheduled, symbol="159209")
                except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
                    dividend_quality_result={"status":"failed","reason":str(exc)[:350]}
                    if isinstance(exc, sqlite3.Error):
                        from .inspection_failure import inspection_failure
                        dividend_quality_result['failure'] = inspection_failure(exc, 'dividend_quality')
            if opening_preempts():
                continue
            if (args.db.parent / "personal/installed.json").is_file():
                from .personal_install import start_accounts
                try:
                    starts = start_accounts(args.db, datetime.now(UTC), secrets_file=args.secrets_file)
                    if starts:
                        print(json.dumps({"personal_accounts": starts}), flush=True)
                except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                    print(f"个人账户待核查 {type(exc).__name__}", flush=True)
            progress('primary_view')
            from .web_read_cache import projected_reads
            if "US" in unavailable:
                score = tracking_result = unavailable["US"]
                complete = False
            else:
                with projected_reads(args.db):
                    score = read_product(args.db, datetime.now(UTC), asset_symbol="QQQM",
                                         include_overview=False, include_evidence=False)["assets"][0]["score"]
                complete = (
                    result["status"] in {"complete", "already_attempted"}
                    and result.get("score", {}).get("status", "complete") in {"complete", "already_attempted"}
                    and admission_path.exists()
                    and score["status"] == "current"
                    and not score.get("reason")
                )
                from .worker_tracking import advance_primary
                tracking_result = advance_primary(
                    args.db, TrackingInputs(args.db.parent / "tracking-inputs"), datetime.now(UTC),
                    model_version=score.get("model_version"), model_definition_id=digest(observation_definition(args.bundle)),
                    scheduled=args.command == "worker",
                )
            result["tracking"] = tracking_result
            if tracking_result["status"] not in {"not_started", "complete", "already_recorded", "pending_settlement"}:
                complete = False
            result["daily_status"] = "complete" if complete else "failed"
            result["input_status"] = (score.get("refresh") or {}).get("status", "unverified")
            result["daily_reason"] = None if complete else (
                result.get("reason") or score.get("reason") or tracking_result.get("reason") or "当期评分尚未完成。"
            )
            if opening_preempts():
                continue
            progress('dashboard')
            # Display failures are reported separately from the already saved
            # QQQM score/accounts. No display collector calls model execution.
            try:
                display = update_dashboard(args.db, dashboard_sources(args, "dashboard-inputs"), datetime.now(UTC), scheduled=args.command == "worker")
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                display = {"status": "failed", "reason": str(exc)}
            result["dashboard"] = display
            if ai_observations is not None and 'results' in display:
                ai_observations.dashboard_refreshed()
            # The gate can reopen during the earlier phases of a long worker tick.
            # Give a missing core score one fresh turn before general archive/inspection reads.
            if ('US' not in unavailable and args.command == 'worker' and hasattr(source, 'yahoo_cooldown')
                    and (score['status'] != 'current' or brkb_result.get('status') == 'missing')):
                from .refresh_policy import core_retry_ready_during_tick
                archive_at = datetime.now(UTC)
                if core_retry_ready_during_tick(result.get('target'), primary_checked_at, archive_at,
                                                source.yahoo_cooldown.status(archive_at)):
                    finish_tick(args.db, tick_id, archive_at, {'status': 'yielded', 'stage': 'us_price_retry'})
                    continue
            progress('research_archive')
            # QQQ is research data, not a required R006 scoring input. Finish
            # and save QQQM first; failures in the separate archive are visible
            # without changing daily_status or discarding a valid score.
            try:
                if archive_db.resolve() == args.db.resolve():
                    raise ValueError("QQQ archive must be separate from QQQM database")
                archive = update_archive(archive_db, datetime.now(UTC), scheduled=args.command == "worker")
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                archive = {"symbol": "QQQ", "status": "failed", "reason": str(exc)}
            result["research_archive"] = archive
            if args.command == "worker":
                from .gold_dollar_basket_ecb import start_if_due as capture_ecb_basket

                try:
                    result["gold_ecb_basket_receipt"] = capture_ecb_basket(args.db, datetime.now(UTC))
                except (OSError, ValueError, RuntimeError) as exc:
                    result["gold_ecb_basket_receipt"] = {"status": "failed", "reason": str(exc)[:180]}
                from .gold_treasury_capture import start_if_due as capture_gold_rates

                try:
                    result["gold_treasury_receipt"] = capture_gold_rates(args.db, datetime.now(UTC))
                except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError, sqlite3.Error) as exc:
                    result["gold_treasury_receipt"] = {"status": "failed", "reason": type(exc).__name__}
            result['563020'] = observation_result
            result['518850'] = gold_result
            result['BRK-B'] = brkb_result
            result['159361'] = a500_result
            result['159209'] = dividend_quality_result
            result['quality'] = []
            from .opening_schedule import pending as pending_openings
            opening_due = pending_openings(args.db, datetime.now(UTC)) if args.command == 'worker' else []
            progress('quality')
            for audit_mode in ([] if opening_due else quality_due(args.db, datetime.now(UTC))):
                try:
                    report = run_quality(args.db, datetime.now(UTC), mode=audit_mode, scheduled=args.command == 'worker',
                                         source=dashboard_sources(args, "quality-inputs"),
                                         model_source=NasdaqInputs(args.bundle, args.db.parent / 'quality-model-inputs', secrets_file=args.secrets_file),
                                         clock=lambda: datetime.now(UTC), resume_rereads=True,
                                         price_source=TiingoPrices(args.db.parent / 'quality-price-cache'))
                    result['quality'].append({k: report[k] for k in ('run_id', 'status', 'execution_status', 'conclusion', 'counts', 'failure') if k in report})
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                    from .inspection_failure import failure_cause, inspection_failure
                    failure = inspection_failure(exc, 'inspection_dispatch', path=args.db)
                    result['quality'].append({'execution_status': 'failed', 'reason': failure_cause(failure),
                                              'failure': failure})
            if args.command == 'worker' and args.secrets_file:
                from .notification_store import read_status, synchronize_legacy
                try:
                    synchronize_legacy(args.db)
                except (OSError, ValueError, sqlite3.Error):
                    pass
                result['market_notifications'] = read_status(args.db)['status']
            finish_tick(args.db, tick_id, datetime.now(UTC), result)
            archive_changed = archive.get("collection", {}).get("status") != "already_attempted"
            display_changed = any(item.get("status") != "already_attempted" for item in display.get("results", {}).values())
            if result["status"] != "already_attempted" or "score" in result or args.once or archive_changed or tracking_result["status"] == "complete" or display_changed:
                print(json.dumps(result, ensure_ascii=False), flush=True)
            if args.command == "collect" or args.once:
                if worker_handle:
                    worker_handle.close()
                raise SystemExit(0 if complete else 1)
            def inspect_commands():
                process_commands(args.db,
                                 lambda: dashboard_sources(args, "quality-inputs"),
                                 source, NasdaqInputs(args.bundle, args.db.parent / 'quality-model-inputs', secrets_file=args.secrets_file),
                                 args.bundle / 'admission.json', datetime.now(UTC))

            if args.command == 'worker' and pending_openings(args.db, datetime.now(UTC)):
                continue
            wait_for_refresh_requests(
                args.db,
                lambda: dashboard_sources(args, "dashboard-inputs"),
                source,
                on_wake=inspect_commands,
            )


if __name__ == "__main__":
    main()
