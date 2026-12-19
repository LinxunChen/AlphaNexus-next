"""Independent score research, immutable studies and a separate promotion report ledger."""

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from investment_assistant.bounded_dividend_research import run_extension  # noqa: E402
from investment_assistant.dividend_boundary_search import run_boundary  # noqa: E402
from investment_assistant.dividend_optimization import run_optimization  # noqa: E402
from investment_assistant.dividend_rotation_search import run_rotation  # noqa: E402
from investment_assistant.dividend_structural_features import prepare_structural_inputs  # noqa: E402
from investment_assistant.native_score_research import run_native_research  # noqa: E402
from investment_assistant.score_experiments import (  # noqa: E402
    dividend_experiment,
    qqq_review,
    reproduce_qqq_review,
    qqqm_review,
    research_status,
)
from investment_assistant.score_sources import audit_dividend, capture_dividend  # noqa: E402


def main():
    if sys.argv[1:2] == ["shared"]:
        from investment_assistant.weekly_runtime import route
        if "--rehearsal" not in sys.argv and not any(a.startswith("--rehearsal=") for a in sys.argv):
            route(Path(__file__).name, sys.argv[1:])
        from investment_assistant.research_cycle import main as shared_main

        return shared_main(sys.argv[2:], manual=True)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["validate-score-batch", "freeze-promotion-study", "promotion-algorithm-review", "promotion-report", "freeze-algorithm-review", "review-algorithm", "freeze-score-iteration", "iterate-score", "prepare-score-release", "canonical-inputs", "freeze-generation", "generate", "multi-horizon-review", "meaning-audit", "meaning-audit-v2", "meaning-audit-v3", "meaning-audit-v4", "meaning-audit-v5", "meaning-audit-v6", "meaning-audit-v7", "valuation-inputs", "init", "asset-status", "register", "run", "report", "closeout", "verify", "reproduce", "status", "optimization-status", "reproduce-qqq-review", "qqq-review", "qqqm-review", "dividend-capture", "dividend-audit", "dividend-run", "dividend-native", "dividend-extension", "dividend-optimize", "dividend-boundary", "dividend-rotate", "dividend-structural-inputs"])
    parser.add_argument("--asset", help="research asset or declared product alias")
    parser.add_argument("--assets-root", type=Path, default=ROOT / "research/assets")
    parser.add_argument("--plan", type=Path, help="finite research plan JSON, or closeout conclusions")
    parser.add_argument("--experiment", type=Path, help="existing registered experiment to run/resume/read")
    parser.add_argument("--format", choices=["json", "markdown"], default="json", help="report output format; default preserves JSON API")
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--calendar", type=Path, help="native trading-session CSV for research valuation inputs")
    parser.add_argument("--profile", type=Path, help="versioned asset experiment profile for dividend-rotate")
    parser.add_argument("--supplement", type=Path, help="optional separate 515180/000922 frozen source capture")
    parser.add_argument("--macro-snapshot", type=Path)
    parser.add_argument("--source-db", type=Path, default=ROOT / "data/runtime.sqlite")
    parser.add_argument("--as-of", help="explicit closed source date, required for capture")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--secrets-file", type=Path)
    parser.add_argument("--settings", type=Path, default=ROOT / "data/private/static-research.json")
    parser.add_argument("--market", choices=["US", "CN"], help="explicit native market for legacy input conversion")
    parser.add_argument("--brief", action="store_true", help="concise current research pointers; asset-status only")
    parser.add_argument("--historical", action="store_true", help="explicit legacy meaning audit; does not grant current qualification")
    parser.add_argument("--timing-only", action="store_true", help="同资格的时效对照报告")
    args = parser.parse_args()
    if args.timing_only and args.action != "promotion-report":
        parser.error("--timing-only 只用于 promotion-report")
    if args.action == "validate-score-batch":
        from investment_assistant.score_validation_study import run

        if not args.plan or not args.directory:
            parser.error("逐项验证需要 --plan 和 --directory")
        print(json.dumps(run(args.plan.resolve(), args.directory.resolve()), ensure_ascii=False))
        return
    if args.action in {"freeze-promotion-study", "promotion-algorithm-review", "promotion-report"}:
        from investment_assistant import score_promotion_research as promotion
        if not args.plan or not args.directory:
            parser.error("晋升研究需要 --plan 和 --directory")
        try:
            if args.action == "freeze-promotion-study":
                result = promotion.register(args.plan, args.directory)
            elif args.action == "promotion-algorithm-review":
                result = promotion.algorithm_review(args.plan)
                promotion.write_new(args.directory/"algorithm-review.json", result)
            else:
                from investment_assistant.score_promotion_report import ledger_path
                if args.timing_only:
                    from investment_assistant.score_timing_research import build_timing_report
                    from investment_assistant.score_release_workflow import _verify_predecessor
                    report = build_timing_report(args.plan)
                    _verify_predecessor(args.source_db, report, market=report["market"])
                else:
                    registration = promotion.checked(args.plan.parent, promotion.read(args.plan)["registration"])
                    if promotion.read(registration).get("trial_path"):
                        raise ValueError("共用研究请通过 shared propose 提交并记录结论")
                    report = promotion.build_report(args.plan, primary=args.source_db)
                report_id, markdown = promotion.archive_report(report, ledger_path(args.source_db), args.directory)
                markdown = markdown["path"]
                result = {"report_id":report_id, "report":str(markdown), "checks":report["checks"]}
        except (KeyError, ValueError, TypeError, OSError) as exc:
            print(json.dumps({"status":"blocked","reason":str(exc)},ensure_ascii=False))
            return 1
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0 if result.get("passed",True) else 2
    if args.action in {'freeze-algorithm-review', 'review-algorithm'}:
        from investment_assistant import score_algorithm_review as algorithm
        try:
            if args.action == 'freeze-algorithm-review':
                if args.plan is None or args.directory is None:
                    parser.error('freeze-algorithm-review requires --plan and new --directory')
                result = algorithm.freeze(args.plan, args.directory)
            else:
                if args.experiment is None:
                    parser.error('review-algorithm requires frozen --experiment')
                result = algorithm.execute_frozen(args.experiment)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            print(json.dumps(dict(status='blocked', stage='评分算法研究阶段', reason=str(exc), changes_live_state=False), ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['status'] in {'frozen','passed'} else 2
    if args.action in {'freeze-score-iteration', 'iterate-score', 'prepare-score-release'}:
        from investment_assistant import score_iteration
        try:
            if args.action == 'freeze-score-iteration':
                if args.plan is None or args.directory is None:
                    parser.error('freeze-score-iteration requires --plan and new --directory')
                result = score_iteration.freeze(args.plan, args.directory)
            elif args.action == 'prepare-score-release':
                if args.experiment is None or args.directory is None:
                    parser.error('prepare-score-release requires --experiment and new --directory')
                report_file = args.experiment / 'report.json'
                from investment_assistant.score_promotion_report import ARCHIVED_STANDARDS, STANDARD
                if report_file.is_file() and json.loads(report_file.read_text()).get('standard_id') in {*ARCHIVED_STANDARDS, STANDARD}:
                    from investment_assistant.score_promotion_report import (
                        IDENTITY, candidate_package, latest_report, ledger_path, validate_package,
                    )
                    from investment_assistant.score_promotion_research import write_new
                    src = json.loads(report_file.read_text())
                    database = ledger_path(args.source_db)
                    stored = latest_report(database, *(src[k] for k in IDENTITY))
                    if not stored or src != {k: v for k, v in stored.items()
                                             if k not in {'report_id', 'approval', 'filed_at', 'decision'}}:
                        raise ValueError('所选文件与该版本已归档的最新报告不同')
                    package = candidate_package(database, stored['report_id'])
                    validate_package(package, database)
                    write_new(args.directory / 'preflight.json', package)
                    print(json.dumps(package, ensure_ascii=False, indent=2))
                    return 0
                result = score_iteration.execute_frozen(args.experiment, destination=args.directory)
                from investment_assistant.score_release_gate import validate
                result = validate(args.directory/"preflight.json")
            else:
                if args.experiment is None:
                    parser.error('iterate-score requires frozen --experiment')
                result = score_iteration.execute_frozen(args.experiment)
                from investment_assistant.score_workflow_review import classify
                # Derived navigation only: leave the frozen financial result unchanged.
                result = dict(result, workflow_diagnosis=classify(result))
        except (ValueError, KeyError, TypeError, OSError) as exc:
            from investment_assistant.score_workflow_review import classify
            print(json.dumps(dict(status='blocked', reason=str(exc), changes_live_state=False,
                workflow_diagnosis=classify(dict(execution_error=type(exc).__name__))), ensure_ascii=False))
            return 1
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0 if result['status'] in {'frozen','score_prerequisite_passed','limited_research_complete'} else 2
    if args.brief and args.action != "asset-status":
        parser.error("--brief requires asset-status")
    if args.action == 'multi-horizon-review':
        from investment_assistant.multi_horizon_research import review
        if args.experiment is None or args.directory is None:
            parser.error('multi-horizon-review requires completed --experiment and new --directory')
        try:
            result = review(args.experiment, args.directory)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            print(json.dumps({'status':'blocked','reason':str(exc)},ensure_ascii=False)); return 1
        print(json.dumps(dict(status='reviewed', report=str(args.directory/'report.json'),
            conclusion=result['primary_v6_conclusion'], stress_tests=result['stress_tests'], changes_live_state=False),ensure_ascii=False)); return 0
    if args.action in ("canonical-inputs", "freeze-generation", "generate"):
        from investment_assistant import forecast_generation as generation
        try:
            if args.action == "canonical-inputs":
                if args.snapshot is None or args.calendar is None or args.directory is None or args.market is None:
                    parser.error("canonical-inputs requires --snapshot --calendar --market and new --directory")
                result = generation.canonical_inputs(args.snapshot, args.calendar, args.directory, args.market)
            elif args.action == "freeze-generation":
                if args.plan is None or args.directory is None:
                    parser.error("freeze-generation requires --plan and a new --directory")
                result = generation.freeze(args.plan, args.directory)
            else:
                if args.experiment is None:
                    parser.error("generate requires --experiment")
                result = generation.run(args.experiment)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            print(json.dumps({"status": "blocked", "reason": str(exc)}, ensure_ascii=False)); return 1
        print(json.dumps(result, ensure_ascii=False, indent=2)); return 0
    if args.format != "json" and args.action != "report":
        parser.error("--format markdown requires report")
    if args.action in ('meaning-audit', 'meaning-audit-v2', 'meaning-audit-v3', 'meaning-audit-v4', 'meaning-audit-v5', 'meaning-audit-v6', 'meaning-audit-v7'):
        if args.action != 'meaning-audit-v7' and not args.historical:
            parser.error('new score acceptance requires meaning-audit-v7; legacy actions require --historical')
        if args.action == 'meaning-audit-v7' and args.historical:
            parser.error('meaning-audit-v7 uses the current contract; omit --historical')
        if args.action == 'meaning-audit-v7':
            from investment_assistant.score_meaning_v7 import audit_file
        elif args.action == 'meaning-audit-v6':
            from investment_assistant.score_meaning_v6 import audit_file
        elif args.action == 'meaning-audit-v5':
            from investment_assistant.score_meaning_v5 import audit_file
        elif args.action == 'meaning-audit-v4':
            from investment_assistant.score_meaning_v4 import audit_file
        elif args.action == 'meaning-audit-v3':
            from investment_assistant.score_meaning_v3 import audit_file
        elif args.action == 'meaning-audit-v2':
            from investment_assistant.score_meaning_v2 import audit_file
        else:
            from investment_assistant.score_meaning import audit_file
        if args.plan is None or args.directory is None:parser.error('meaning-audit requires --plan and a new --directory')
        try:
            result=audit_file(args.plan,args.directory)
        except (ValueError,KeyError,OSError,TypeError) as exc:
            print(json.dumps({'status':'blocked','reason':str(exc)},ensure_ascii=False));return 1
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 2 if args.action in ('meaning-audit-v2', 'meaning-audit-v3', 'meaning-audit-v4', 'meaning-audit-v5', 'meaning-audit-v6', 'meaning-audit-v7') and result['objective_status'] != 'passed' else 0
    if args.action == "valuation-inputs":
        from investment_assistant.valuation_research_inputs import prepare
        if args.snapshot is None or args.calendar is None or args.directory is None:
            parser.error("valuation-inputs requires raw --snapshot, --calendar and a new --directory")
        try:
            result = prepare(args.snapshot, args.calendar, args.directory)
        except (ValueError, OSError) as exc:
            print(json.dumps({"status": "blocked", "reason": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.action in ("init", "asset-status", "register", "run", "report", "closeout", "verify", "reproduce"):
        from investment_assistant import score_research_workflow as workflow
        try:
            if args.action in ("init", "asset-status", "register", "reproduce") and not args.asset:
                parser.error("this action requires --asset")
            if args.action == "init":
                result = workflow.initialize(args.asset, args.assets_root)
            elif args.action == "asset-status":
                result = workflow.status(args.asset, args.assets_root, verify_history=not args.brief)
                if args.brief:
                    from investment_assistant.research_navigation import brief
                    result = brief(result)
                    if args.assets_root.resolve() == (ROOT / "research/assets").resolve():
                        from investment_assistant.research_workflow import asset_activity

                        result["shared_activity"] = asset_activity(
                            ROOT / "data/local-artifacts/research-cycle", result.get("product_asset") or result["asset"]
                        )
            elif args.action in ("register", "reproduce"):
                if args.plan is None or args.directory is None:
                    parser.error("register/reproduce requires --plan and a new --directory")
                if args.action == "reproduce" and workflow.read(args.plan).get("purpose") != "reproduction":
                    parser.error("reproduce requires purpose=reproduction; it never searches new formulas")
                result = workflow.register(args.asset, args.plan, args.directory, args.assets_root)
                if args.action == "reproduce":
                    result = workflow.run(args.directory, args.assets_root)
            else:
                if args.experiment is None:
                    parser.error("this action requires --experiment")
                if args.action == "run":
                    result = workflow.run(args.experiment, args.assets_root)
                elif args.action == "report":
                    result = workflow.report(args.experiment)
                    if args.format == "markdown":
                        # Read the verified frozen text, never rewrite a historical report.
                        print((args.experiment / "report.md").read_text(), end="")
                        return 0
                elif args.action == "verify":
                    workflow.verify_bindings(args.experiment)
                    workflow.verify_results(args.experiment)
                    result = {"status": "verified", "changes_live_state": False}
                else:
                    if args.plan is None:
                        parser.error("closeout requires --plan containing conclusions and scoped lessons")
                    result = workflow.closeout(args.experiment, workflow.read(args.plan), args.assets_root)
        except (ValueError, KeyError, FileNotFoundError, FileExistsError) as exc:
            print(json.dumps({"status": "blocked", "reason": str(exc)}, ensure_ascii=False))
            return 1
        if args.action in ("run", "reproduce"):
            if result.get("evaluation_kind") == "long_horizon":
                if "forecast_evaluation" in result:
                    forecast = result["forecast_evaluation"]
                    fields = ("candidate_id", "clock", "scope", "n", "J", "RMSE", "baseline_RMSE", "delta",
                              "min_leave_year_J", "min_leave_year_delta", "status")
                    if "opportunity_review" in forecast:
                        fields += ("G", "group_means", "adjacent_gaps", "order_status", "risk_status",
                                   "prediction_diagnostic_status")
                    result = {"evaluation_kind": "long_horizon", "evaluation_standard": result["evaluation_standard"],
                              "forecast_metrics": [{k: row[k] for k in fields} for row in forecast["results"]],
                              "eligible_ranking": forecast["eligible_ranking"], "strategy": "not_evaluated",
                              "calculation_status": result["calculation_status"], "changes_live_state": False}
                    if "auxiliary_evaluations" in forecast:
                        result.update(primary_horizon_months=12, decision_clock=forecast["decision_clock"],
                                      auxiliary_forecast_metrics={h: [{k: row[k] for k in fields} for row in other["results"]]
                                                                  for h, other in forecast["auxiliary_evaluations"].items()})
                    if "same_score_three_year" in forecast:
                        result["same_score_three_year"] = [
                            {k: row[k] for k in ("candidate_id", "clock", "scope", "n", "missing_prediction_n", "delta", "direction")}
                            for row in forecast["same_score_three_year"]["results"]]
                        result["development_review"] = forecast["development_review"]
                    if "comparison_review" in forecast:
                        review = forecast["comparison_review"]
                        result["comparison_review"] = dict(
                            reference_candidate=review["reference_candidate"],
                            upgrade_ranking=review["upgrade_ranking"], stress_comparisons=review["stress_comparisons"],
                            results=[{k: row[k] for k in ("candidate_id", "reference_id", "clock", "prediction_conclusion",
                                "investment_conclusion", "robustness_conclusion", "overall_conclusion",
                                "min_stress_J_gain", "weakest_test")} for row in review["results"]])
                    if "opportunity_review" in forecast:
                        review = forecast["opportunity_review"]
                        result["primary_metric"] = "G"
                        result["opportunity_review"] = {
                            k: v for k, v in review.items() if k not in ("results", "candidate_reviews")}
                        result["opportunity_review"]["results"] = [
                            {k: v for k, v in row.items() if k != "tests"} for row in review["results"]]
                        result["opportunity_review"]["candidate_reviews"] = [
                            {k: v for k, v in row.items() if k != "tests"} for row in review["candidate_reviews"]]
                        result["same_score_three_year"] = [
                            {k: row.get(k) for k in ("candidate_id", "clock", "scope", "n", "missing_prediction_n",
                                                    "G", "delta", "direction", "group_means", "adjacent_gaps")}
                            for row in forecast["same_score_three_year"]["results"]]
                else:
                    result = {"evaluation_kind": "long_horizon", "descriptive_ranking": result["descriptive_ranking"],
                              "calculation_status": result["calculation_status"], "changes_live_state": False}
            else:
                result = {"summary": result["summary"], "economic_ranking": result["economic_ranking"],
                          "changes_live_state": False}
        print(json.dumps(workflow.clean(result), ensure_ascii=False, allow_nan=False, indent=2))
        return 0
    directory = args.directory or ROOT / "data/local-artifacts/score-research" / args.action / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    if args.action == "optimization-status":
        if args.directory is None:
            parser.error("optimization-status requires --directory")
        result = json.loads((args.directory / "status.json").read_text())
    elif args.action == "status":
        result = research_status()
    elif args.action == "dividend-boundary":
        result = run_boundary(directory)
    elif args.action == "dividend-rotate":
        result = run_rotation(directory, profile_path=args.profile)
    elif args.action == "dividend-structural-inputs":
        if args.snapshot is None or args.profile is None:
            parser.error("dividend-structural-inputs requires --snapshot and --profile")
        result = prepare_structural_inputs(args.snapshot.resolve(), directory, args.profile.resolve())
    elif args.action == "reproduce-qqq-review":
        result = reproduce_qqq_review(directory)
    elif args.action == "qqq-review":
        result = qqq_review(directory)
    elif args.action == "qqqm-review":
        result = qqqm_review(directory)
    elif args.action == "dividend-capture":
        if not args.as_of:
            parser.error("dividend-capture requires --as-of")
        secret = args.secrets_file
        settings = ROOT / "data/runtime-settings.json"
        if secret is None and settings.exists():
            value = json.loads(settings.read_text()).get("lixinger_secrets_file")
            if value:
                secret = Path(value).expanduser()
                if not secret.is_absolute():
                    secret = settings.parent / secret
        result = capture_dividend(directory, source_db=args.source_db, as_of=args.as_of, refresh=args.refresh,
                                  secrets_file=secret, settings_file=args.settings)
    else:
        if args.snapshot is None:
            parser.error("audit/run requires --snapshot")
        if args.action == "dividend-optimize":
            result = run_optimization(args.snapshot.resolve(), directory)
        elif args.action == "dividend-extension":
            if args.supplement is None or args.macro_snapshot is None:
                parser.error("dividend-extension requires --supplement and --macro-snapshot")
            result = run_extension(args.snapshot.resolve(), args.supplement.resolve(), args.macro_snapshot.resolve(), directory)
        elif args.action == "dividend-native":
            result = run_native_research(args.snapshot.resolve(), directory, supplement=args.supplement.resolve() if args.supplement else None)
        else:
            result = audit_dividend(args.snapshot) if args.action == "dividend-audit" else dividend_experiment(args.snapshot, directory)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    return 1 if result.get("status") == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
