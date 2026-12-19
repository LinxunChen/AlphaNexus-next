# ruff: noqa: E402
"""Verify immutable bindings, numerical evidence and protected business records."""

import gzip
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "data/local-artifacts/score-research/563020/simple-frontier-v22"
sys.path.insert(0, str(ROOT / "src"))
from investment_assistant.native_score_research import sha
from investment_assistant.quality import protection
from investment_assistant.storage import connection


def load(path):
    return json.loads(path.read_text())


def main():
    registration = load(OUT / "preregistration.json")
    before = load(OUT / "online-before.json")
    for path, expected in {
        **registration["files"],
        **registration["input_files"],
        **before["src"],
        **before["reports"],
    }.items():
        assert sha(ROOT / path) == expected, path
    for registration_name, script in (
        ("extra-ablation-registration.json", "extra_information_ablation.py"),
        ("extra-diagnostics-registration.json", "extra_diagnostics.py"),
    ):
        assert sha(Path(__file__).parent / script) == load(OUT / registration_name)["script_sha256"]
    protected = {}
    for database, old in before["business"].items():
        with connection(ROOT / "data" / database, readonly=True) as conn:
            new = protection(conn)
        assert all(
            new.get(table, {}).get(key) == value for table, records in old.items() for key, value in records.items()
        )
        protected[database] = {"old_rows_retained": sum(map(len, old.values())), "old_rows_changed": 0}
    screen = json.load(gzip.open(OUT / "screen.json.gz", "rt"))
    assert len(screen) == 68
    scenarios = sum(len(case["scenarios"]) for rows in screen.values() for case in rows.values())
    assert scenarios == 1224
    main_verification = load(OUT / "verification.json")
    extra_verification = load(OUT / "extra-ablation-verification.json")
    assert max(main_verification["max_error"], extra_verification["maximum_error"]) < 1e-11
    assert main_verification["parent_metrics_and_six_daily_nav_paths_reproduced"] is True
    increments = load(OUT / "increment-summary.json")
    assert [mid for mid, row in increments.items() if row["known_joint_increment"]] == ["SF035", "SF036"]
    selected = load(OUT / "selection.json")
    assert selected["joint_improve_F067"] == ["SF013"]
    assert selected["also_defend_F055"] == []
    qualified = json.load(gzip.open(OUT / "qualified-reviews.json.gz", "rt"))
    for mid in ("F055", "F067", "SF008", "SF013", "SF036"):
        rows = qualified[mid]
        assert all(row["quality"]["status"] == "passed" for row in rows.values())
        assert all(v is True for v in rows["capped_proxy_39m"]["checks"].values())
        assert any(v is None for v in rows["strict_native_21m"]["checks"].values())
    report = {
        "status": "passed",
        "experiment_id": registration["experiment_id"],
        "pool": len(screen),
        "screen_scenarios": scenarios,
        "reference_and_ablation_scenarios": main_verification["main_reference_scenarios"]
        + main_verification["ablation_scenarios"]
        + extra_verification["scenarios"],
        "reference_max_error": max(main_verification["max_error"], extra_verification["maximum_error"]),
        "parent_full_nav_reproduced": 6,
        "old_reports_preserved": len(before["reports"]),
        "runtime_source_unchanged": True,
        "business": protected,
        "research_only": True,
        "business_full_test_suite_run": False,
    }
    (OUT / "preservation-verification.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    files = [p for p in OUT.rglob("*") if p.is_file() and p.name != "evidence-manifest.json"]
    files += list(Path(__file__).parent.glob("*.py"))
    files += list((ROOT / "research/score-framework/reports").glob("563020-simple-frontier-v22*.md"))
    manifest = {str(p.relative_to(ROOT)): sha(p) for p in files}
    (OUT / "evidence-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
