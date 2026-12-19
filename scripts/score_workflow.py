"""Offline review and resumable release preparation; never activates a model."""

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from investment_assistant import score_release_workflow as workflow  # noqa: E402
from investment_assistant import score_workflow_review as review  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "snapshot", "monitor", "review"])
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        spec = workflow.read(args.spec)
        if args.action == "prepare":
            result = workflow.prepare(args.spec, args.output)
        elif args.action == "snapshot":
            with workflow.release_lock(spec["primary_db"]):
                workflow.resources(spec["primary_db"], args.output.parent, **spec["space_budget"])
                result = workflow.snapshot(spec["primary_db"], args.output)
                workflow.write_new(args.output.with_suffix(".receipt.json"), result)
        elif args.action == "monitor":
            from investment_assistant.tracking_metric_audit import release_acceptance, served_pages
            result = workflow.collect_monitor(spec["primary_db"], spec["identity"], spec["since"])
            result['tracking_metrics'] = release_acceptance(
                Path(spec['primary_db']), datetime.now(UTC), page=served_pages(spec.get('product_url', 'http://127.0.0.1:8767')))
            workflow.write_new(args.output, result)
        else:
            result = dict(scope="offline workflow review; no financial trials or live changes", sources={})
            for key in ("result", "distribution", "feasibility"):
                if key in spec:
                    result["sources"][key] = workflow.ref(workflow.check_ref(spec[key]))
            if "result" in spec:
                result["diagnosis"] = review.classify(
                    workflow.read(workflow.check_ref(spec["result"])),
                    feasibility=workflow.read(workflow.check_ref(spec["feasibility"]))
                    if "feasibility" in spec
                    else None,
                )
            if "distribution" in spec:
                report = workflow.read(workflow.check_ref(spec["distribution"]))
                result["distribution"] = review.margins(report.get("distribution_review", report))
            if "change" in spec:
                change = spec["change"]
                result["change"] = review.attribution(
                    change["before"],
                    change["after"],
                    workflow.check_ref(change["old_rows"]),
                    workflow.check_ref(change["new_rows"]),
                )
                result["sources"]["change"] = change
            if "product" in spec:
                source = workflow.check_ref(spec["product"])
                captured = workflow.read(source)
                product = captured if "assets" in captured else dict(assets=[captured], read_at=spec["as_of"])
                asset = workflow.product_identity(product, spec["identity"])
                history = asset["score_history"]
                display = history.get("four_check_display") or {}
                if "checks" in display and "ratings" not in display and "daily_distribution" not in display:
                    # Replay the saved report and curve without consulting today's model bindings.
                    from investment_assistant.score_history_evidence import daily_distribution

                    display["ratings"] = review.economic_ratings(display["checks"])
                    display["daily_distribution"] = daily_distribution(history["points"])
                html = workflow.render_check(product, spec["identity"])
                html_path = args.output.with_suffix(".html")
                with html_path.open("x") as handle:
                    handle.write(html)
                result["historical_product_replay"] = dict(
                    status="passed",
                    html=workflow.ref(html_path),
                    scope="saved actual product replay; NOT new isolated or live browser acceptance",
                )
                quality = history["diagnostics"].get("quality_v5", {})
                if "current_distribution" in quality:
                    result["distribution"] = review.margins(quality["current_distribution"])
                result["history_quality"] = dict(
                    standard=review.standard()["standard_id"], ratings=display["ratings"],
                    daily_distribution=display["daily_distribution"],
                )
                result["sources"]["product"] = workflow.ref(source)
            if len(result) == 2:
                raise ValueError("review requires result, distribution or change evidence")
            workflow.write_new(args.output, result)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except (ValueError, KeyError, OSError, TypeError) as exc:
        print(json.dumps(dict(status="blocked", reason=str(exc), changes_live_state=False), ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
