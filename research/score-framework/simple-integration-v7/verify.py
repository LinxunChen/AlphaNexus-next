# ruff: noqa: E402
"""Verify frozen bindings, original evidence and protected records without writes to business data."""

import gzip
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data/local-artifacts/score-research/563020/simple-integration-v23"
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant.native_score_research import sha
from investment_assistant.quality import protection
from investment_assistant.storage import connection


def load(path):
    return json.loads(path.read_text())


def main():
    registration = load(OUT / "preregistration.json")
    before = load(OUT / "online-before.json")
    for path, value in {
        **registration["files"],
        **registration["input_files"],
        **before["src"],
        **before["reports"],
    }.items():
        assert sha(ROOT / path) == value, path
    supplement = load(OUT / "two-factor-registration.json")
    assert sha(Path(__file__).parent / "two_factor_audit.py") == supplement["script_sha256"]
    assert sha(OUT / "candidate-pool.json") == supplement["pool_sha256"]
    previous_manifest = load(OUT.parent / "simple-frontier-v22/evidence-manifest.json")
    for path, value in previous_manifest.items():
        assert sha(ROOT / path) == value, path
    protected = {}
    for database, old in before["business"].items():
        with connection(ROOT / "data" / database, readonly=True) as conn:
            new = protection(conn)
        assert all(
            new.get(table, {}).get(key) == value for table, records in old.items() for key, value in records.items()
        )
        protected[database] = {"old_rows_retained": sum(map(len, old.values())), "old_rows_changed": 0}
    pool = load(OUT / "candidate-pool.json")
    assert len(pool) == 62
    assert all(len(m["coefficients"]) <= 3 for m in pool)
    assert all(not ({"spread_absolute::high", "term_spread_change_60d::low"} <= set(m["coefficients"])) for m in pool)
    screen = json.load(gzip.open(OUT / "screen.json.gz", "rt"))
    scenarios = sum(len(case["scenarios"]) for row in screen.values() for case in row.values())
    assert scenarios == 1116
    main_result = load(OUT / "verification.json")
    extra_result = load(OUT / "two-factor-verification.json")
    maximum = max(main_result["max_error"], extra_result["maximum_error"])
    assert maximum < 1e-11
    assert main_result["parent_metrics_and_nine_daily_nav_paths_reproduced"] is True
    selected = load(OUT / "selection.json")
    assert selected["meet_three_parent_targets"] == []
    assert selected["also_preserve_SF013_main_return"] == []
    qualified = json.load(gzip.open(OUT / "qualified-reviews.json.gz", "rt"))
    for mid in ("SF008", "SF013", "SF036", "SG010", "SG041", "SG043", "SG006"):
        rows = qualified[mid]
        assert all(r["quality"]["status"] == "passed" for r in rows.values())
        assert all(v is True for v in rows["capped_proxy_39m"]["checks"].values())
        assert not any(
            v is False for r in rows.values() for scene in r["scenarios"].values() for v in scene["checks"].values()
        )
        assert any(v is None for v in rows["strict_native_21m"]["checks"].values())
    increments = load(OUT / "increment-summary.json")
    assert increments["SG010"]["delete:term_spread_change_60d::low"]["joint_nonnegative_increment"]
    assert increments["SG043"]["delete:term_spread_change_60d::low"]["joint_nonnegative_increment"]
    report = {
        "status": "passed",
        "experiment_id": registration["experiment_id"],
        "models": len(pool),
        "screen_scenarios": scenarios,
        "main_and_ablation_reference_scenarios": main_result["main_reference_scenarios"]
        + main_result["ablation_scenarios"]
        + extra_result["scenarios"],
        "maximum_reference_error": maximum,
        "parent_full_nav_paths_reproduced": 9,
        "v22_prior_manifest_files_unchanged": len(previous_manifest),
        "runtime_source_unchanged": True,
        "old_reports_preserved": len(before["reports"]),
        "business": protected,
        "research_only": True,
        "business_full_test_suite_run": False,
    }
    (OUT / "preservation-verification.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    files = [p for p in OUT.rglob("*") if p.is_file() and p.name != "evidence-manifest.json"]
    files += list(Path(__file__).parent.glob("*.py"))
    files += list((ROOT / "research/score-framework/reports").glob("563020-simple-integration-v23*.md"))
    manifest = {str(p.relative_to(ROOT)): sha(p) for p in files}
    (OUT / "evidence-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
