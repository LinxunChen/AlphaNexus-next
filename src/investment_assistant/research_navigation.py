"""Small navigation projection; research choices and deployment records stay distinct."""

import hashlib
import json
from pathlib import Path


def current_fingerprint(current):
    return hashlib.sha256(json.dumps({k: v for k, v in current.items() if k != "navigation"}, sort_keys=True).encode()).hexdigest()


def set_navigation(current, *, asset, retained_algorithm, latest_research_report, latest_activity):
    """Bind curated pointers to the current record; later edits invalidate them."""
    current["navigation"] = dict(asset=asset, retained_algorithm=retained_algorithm,
        latest_research_report=latest_research_report, latest_activity=latest_activity,
        basis_sha256=current_fingerprint(current))


def brief(result):
    current = result["current"]
    root = Path(result["root_profile"]).parent
    profile = json.loads(Path(result["profile"]).read_text())
    horizon = current.get("long_horizon", {})
    final = current.get("research_finalization", {})
    experiment = current.get("experimental_multi_horizon") or {}
    nav = current.get("navigation", {})
    if nav and nav.get("asset") != result["asset"]:
        raise ValueError("navigation asset differs")
    navigation_status = "bound" if nav and nav.get("basis_sha256") == current_fingerprint(current) else "stale" if nav else "legacy_fields"
    if navigation_status != "bound":
        nav = {}
    deployment = result.get("deployment_record") or {}
    retained = (nav.get("retained_algorithm") or experiment.get("retained_algorithm")
                or horizon.get("primary_clock_result", {}).get("retained_algorithm")
                or horizon.get("retained_algorithm")
                or horizon.get("retained_research_candidate") or horizon.get("research_reference")
                or final.get("retained_research_reference") or current.get("preferred_research_candidate"))
    overview = root / "OVERVIEW.md"
    if not overview.exists():
        overview = Path(result["active_assets_root"]) / result["asset"] / "OVERVIEW.md"
    deployed = {k: deployment.get(k) for k in ("status", "model_version", "model_definition_id", "tracking_id", "release_evidence", "deferred")}
    deployed["model_version"] = deployed["model_version"] or deployment.get("live_model")
    deployed["release_evidence"] = deployed["release_evidence"] or deployment.get("evidence")
    deployed["deferred"] = deployed["deferred"] or deployment.get("future_pending")
    return dict(asset=result["asset"], product_asset=profile.get("product_asset"),
                active_assets_root=result["active_assets_root"], profile_path=result["profile"],
                configuration_gaps=result["configuration_gaps"],
                overview=str(overview) if overview.exists() else None,
                research_status=horizon.get("status", current.get("research_status")),
                retained_algorithm=retained,
                latest_research_report=nav.get("latest_research_report") or experiment.get("presentation_report") or horizon.get("presentation_report") or horizon.get("latest_report") or current.get("latest_report"),
                latest_activity=nav.get("latest_activity"),
                navigation_status=navigation_status,
                research_pointer=horizon.get("latest_experiment"), experimental_research=current.get("experimental_multi_horizon"),
                deployment=deployed, deployment_record_path=result.get("deployment_record_path"),
                deployment_status_authority="deployment_record; historical research stages do not override it",
                historical_stage_records=current.get("historical_stage_records", {}),
                historical_bindings_checked=result.get("historical_bindings_checked", False),
                deployment_routing_verified=False, changes_live_state=False)
